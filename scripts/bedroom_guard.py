"""Claude's test, probe, audit and repair scripts can never reach the two bedroom lights.

Every script that can send to a light imports this first. It stops the send itself, by device ID, on all four roads:
Bluetooth, Govee's cloud, direct Wi-Fi, and the dashboard / lightd web addresses. Reading is still allowed there.
lightd does not import it, so themes picked by hand, the bedroom TV rule and the 7 AM rule work as before.

Self-test, sends nothing: python scripts/bedroom_guard.py
"""
import functools
import json
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

IDS = {"AA:BB:CC:45:66:64:00:01": "Kitchen light 2", "AA:BB:CC:9D:CC:EE:00:01": "TV Light Bars"}
MACS = {i[6:]: n for i, n in IDS.items()}            # the last six bytes are the Bluetooth address
HA = {"Kitchen light 2": "light.h600a", "TV Light Bars": "light.h6046"}    # start of their Home Assistant names
# one request that moves every light, so it would move these two as well
WHOLE_HOME = re.compile(r"/(themes/[^/]+(/apply)?|lights/\w+|daycycle/apply|automations/[^/]+/run|bulk)/?$")


class BedroomLight(RuntimeError):
    pass


def refuse(device):
    """Raise if this ID or Bluetooth address belongs to a bedroom light."""
    d = str(device).upper().replace("-", ":")
    for mac, name in MACS.items():
        if d.endswith(mac):
            raise BedroomLight(f"{name} is in the bedroom: scripts never touch it")


def check_request(method, url, body=b""):
    u = urllib.parse.urlsplit(url)
    if (method or "GET").upper() in ("GET", "HEAD") or u.port not in (8787, 8790):
        return
    text = urllib.parse.unquote(u.path + "?" + u.query) + " " + (body or b"").decode("utf-8", "replace")
    up = text.upper()
    for i, name in IDS.items():
        if i in up or i[6:] in up or name.upper() in up or HA[name] in text.lower():
            raise BedroomLight(f"{name} is in the bedroom: scripts never touch it")
    if WHOLE_HOME.search(urllib.parse.unquote(u.path)) and "dry_run=true" not in u.query:
        raise BedroomLight("this changes every light, the two in the bedroom too: scripts name their lights instead")


def _first_arg(cls, method, pick):
    old = getattr(cls, method, None)
    if old is None or getattr(old, "_guarded", False):
        return

    @functools.wraps(old)
    def new(self, *a, **k):
        refuse(pick(a, k))
        return old(self, *a, **k)
    new._guarded = True
    setattr(cls, method, new)


def install():
    if not getattr(urllib.request.OpenerDirector.open, "_guarded", False):
        old = urllib.request.OpenerDirector.open

        def guarded_open(self, req, data=None, *a, **k):
            r = req if isinstance(req, urllib.request.Request) else urllib.request.Request(req, data)
            check_request(r.get_method(), r.full_url, r.data if isinstance(r.data, bytes) else data)
            return old(self, req, data, *a, **k)
        guarded_open._guarded = True
        urllib.request.OpenerDirector.open = guarded_open
    try:
        import bleak
        _first_arg(bleak.BleakClient, "__init__", lambda a, k: getattr(a[0] if a else k.get("address_or_ble_device"), "address", a[0] if a else k.get("address_or_ble_device")))
    except ImportError:
        pass
    root = str(Path(__file__).resolve().parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    try:
        from lightd import ble, cloud, lan
    except ImportError:
        return                                       # a script without lightd's libraries has no other road
    _first_arg(ble.GoveeBLE, "__init__", lambda a, k: a[0] if a else k.get("address"))
    _first_arg(cloud.Govee, "control", lambda a, k: a[1] if len(a) > 1 else k.get("device"))
    for m in ("power", "brightness", "color", "kelvin", "put"):
        _first_arg(lan.LanBus, m, lambda a, k: a[0] if a else k.get("device_id"))


install()


def _selftest():
    from unittest import mock
    import bleak
    from lightd import ble, cloud, lan
    sent, bad = [], 0

    def t(name, call, blocked):
        nonlocal bad
        n = len(sent)
        try:
            call(); got = False
        except BedroomLight:
            got = True
        except Exception as e:
            got = f"{type(e).__name__}: {e}"
        good = got is blocked and (len(sent) == n) is blocked
        bad += not good
        print("  ok   " if good else "  FAIL ", name, "" if good else f"(blocked={got}, sent={len(sent) - n})")

    B = "http://127.0.0.1:8790/api/lightd"
    def post(path, body):
        r = urllib.request.Request(B + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(r)
    with mock.patch.object(urllib.request.HTTPHandler, "http_open", lambda s, r: sent.append(r.full_url) or _reply(r)), \
            mock.patch.object(cloud.Govee, "_post", lambda s, *a, **k: sent.append(a) or {}), \
            mock.patch.object(lan.LanBus, "_send", lambda s, *a, **k: sent.append(a)):
        g = cloud.Govee(); bus = lan.LanBus(); other = "AA:BB:CC:A8:BB:8A:00:01"
        for i, name in IDS.items():
            bus.ips = getattr(bus, "ips", {})
            q = urllib.parse.quote(i, safe="")
            t(f"{name}: cloud", lambda: g.control("x", i, "t", "powerSwitch", 1), True)
            t(f"{name}: cloud power", lambda: g.power("x", i, True), True)
            t(f"{name}: direct Wi-Fi", lambda: bus.put(i, power=True), True)
            t(f"{name}: Bluetooth", lambda: bleak.BleakClient(i[6:]), True)
            t(f"{name}: lightd's Bluetooth", lambda: ble.GoveeBLE(i[6:]), True)
            t(f"{name}: dashboard, by ID", lambda: post(f"/devices/{q}/command", {"action": "power", "value": True}), True)
            t(f"{name}: dashboard, by name", lambda: post("/devices/" + urllib.parse.quote(name) + "/command", {}), True)
        t("whole-home theme", lambda: post("/themes/fire/apply", {}), True)
        t("whole-home theme, short form", lambda: post("/themes/fire", {}), True)
        t("running an automation", lambda: post("/automations/abc/run", {}), True)
        t("through Home Assistant", lambda: post("/ha/service", {"entity_id": "light.h6046"}), True)
        t("whole-home level", lambda: post("/lights/level?pct=10", {}), True)
        t("another light: cloud", lambda: g.control("x", other, "t", "powerSwitch", 1), False)
        t("another light: dashboard", lambda: post("/devices/Table%20Lamp/command", {}), False)
        t("reading a bedroom light", lambda: urllib.request.urlopen(B + "/devices/TV%20Light%20Bars/state"), False)
    print("BEDROOM GUARD", "FAIL" if bad else "PASS")
    return bad


def _reply(req):
    import email.message
    import io
    import urllib.response
    r = urllib.response.addinfourl(io.BytesIO(b"{}"), email.message.Message(), req.full_url, 200)
    r.msg = "OK"
    return r


if __name__ == "__main__":
    raise SystemExit(bool(_selftest()))
