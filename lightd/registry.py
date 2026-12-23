"""Build the manifest: one cached document describing every light and every
option available on it.

This exists so an agent does not have to rediscover the apartment on every
request. It merges three sources that each know something the others do not:

    cloud   23 devices, capabilities, 1,340 scenes, 44 DIY scenes
    lan     which devices answer UDP locally (fast path availability)
    ble     devices the cloud cannot see at all
"""

import json
import socket
import time
from pathlib import Path

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
MANIFEST = DATA / "manifest.json"

# Devices found over Bluetooth that are absent from the cloud inventory.
# Verified reachable; see lightd/ble.py for the protocol.
BLE_ONLY = [
    {
        # Named "Table Light" on the strength of it being the nearer of the two
        # (-54 dBm vs -75 dBm). If the wrong one is labelled, swap the two
        # names here and POST /manifest/refresh.
        "id": "ble:AA:BB:CC:C1:32:F9",
        "name": "Table Light",
        "sku": "H617A",
        "address": "AA:BB:CC:C1:32:F9",
        "capabilities": ["powerSwitch", "brightness", "colorRgb", "colorTemperatureK", "lightScene"],
        "notes": "Bluetooth only - invisible to the Govee cloud API. "
                 "The strip under the table. Plays Govee's own scenes over BLE "
                 "(data/ble_scenes.json, flashing ones removed)."
                 "  Holds 1% brightness exactly. "
                 "Full RGB works (segment frame, verified 2026-10-15); colour "
                 "temperature is sent as RGB because its native mode shows green.",
    },
    {
        "id": "ble:AA:BB:CC:BF:CB:FA",
        "name": "Under bed strip",
        "sku": "H617A",
        "address": "AA:BB:CC:BF:CB:FA",
        "capabilities": ["powerSwitch", "brightness", "colorRgb", "colorTemperatureK", "lightScene"],
        "notes": "Bluetooth only - invisible to the Govee cloud API. "
                 "The strip under the bed. Powered through the 'Under bed lights' "
                 "plug, which is kept on and treated as an alias for this strip "
                 "(gates.json always_on). Same model and protocol as Table Light.",
    },
]

VIRTUAL_SKUS = {"BaseGroup", "DreamViewScenic", "GeneralGroup"}

# ------------------------------------------------------------------- gates
# Several lights here are not wired to anything lightd can talk to. They are
# Bluetooth strips and dumb-ish bulbs plugged into a Govee smart socket, and
# while that socket is off the light is not merely dark - it is *absent*. It
# does not answer the cloud, it does not answer Bluetooth, and a scene sent to
# it is accepted with HTTP 200 and dropped on the floor.
#
# So a socket that feeds lights has to be opened first and given a moment,
# before anything downstream of it is worth addressing at all. That is what a
# gate is. Sockets are found by the type Govee reports (devices.types.socket)
# rather than by name, so a new plug is a gate the day it is added.
#
# NOT_LIGHTS is the exception list: a socket that runs something which is not a
# light must never be switched on by a lighting theme. The fan is on one.
GATES = DATA / "gates.json"
SOCKET_TYPE = "devices.types.socket"
_GATE_DEFAULTS = {
    "not_lights": ["Living room fan"],
    # Govee's BT bulbs take a moment to boot after mains power returns; a scene
    # sent inside that window is lost. Measured generously - the cost is paid
    # once per apply, and only when a gate was actually off.
    "settle_seconds": 3.0,
}


def gate_config() -> dict:
    try:
        doc = json.loads(GATES.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return dict(_GATE_DEFAULTS)
    return {**_GATE_DEFAULTS, **doc}


def always_on() -> dict[str, str]:
    """Sockets that must never be switched off, mapped to the light they feed.

    Commands addressed to one of these are carried out on that light instead.
    """
    return dict(gate_config().get("always_on") or {})


def gates() -> tuple[set[str], set[str]]:
    """(names of sockets that feed lights, names of sockets that do not)."""
    cfg = gate_config()
    skip = {n.strip().lower() for n in cfg.get("not_lights", [])}
    feeds, others = set(), set()
    for d in load()["devices"]:
        if d.get("type") != SOCKET_TYPE or d.get("virtual"):
            continue
        (others if d["name"].strip().lower() in skip else feeds).add(d["name"])
    return feeds, others

LAN_SCAN_PORT = 4001
LAN_REPLY_PORT = 4002
LAN_SCAN = b'{"msg":{"cmd":"scan","data":{"account_topic":"reserve"}}}'


class LanUnavailable(Exception):
    """Port 4002 could not be bound - usually the Govee Desktop app holds it."""


def _bind_reply_socket() -> socket.socket:
    """Govee devices always reply to port 4002, so an ephemeral port is no use.
    Try the wildcard first, then this host's LAN address."""
    last = None
    for host in ("0.0.0.0", "192.168.1.69"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, LAN_REPLY_PORT))
            return s
        except OSError as e:
            last = e
            s.close()
    raise LanUnavailable(
        f"cannot bind UDP {LAN_REPLY_PORT} ({last}). The Govee Desktop app "
        "holds this port exclusively while running - close it to enable the "
        "LAN fast path, or rely on the cloud transport."
    )


def lan_probe(subnet: str = "192.168.0", timeout: float = 6.0) -> dict:
    """Unicast sweep for LAN-API devices. Multicast does not cross bands here,
    so every host is addressed directly."""
    found = {}
    sock = _bind_reply_socket()
    try:
        sock.settimeout(0.2)
        for i in range(1, 255):
            try:
                sock.sendto(LAN_SCAN, (f"{subnet}.{i}", LAN_SCAN_PORT))
            except OSError:
                pass
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                data, addr = sock.recvfrom(2048)
            except (socket.timeout, ConnectionResetError):
                continue
            try:
                msg = json.loads(data.decode())["msg"]["data"]
            except Exception:
                continue
            if "device" in msg:
                found[msg["device"]] = {"ip": msg["ip"], "sku": msg.get("sku")}
    finally:
        sock.close()
    return found


def build(include_lan: bool = True) -> dict:
    devices = json.loads((DATA / "devices.json").read_text(encoding="utf-8"))
    scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
    diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))

    lan, lan_status = {}, "skipped"
    if include_lan:
        # Prefer the running bus: it already owns port 4002, so a standalone
        # probe here would always fail to bind while the service is up.
        from .lan import bus as _bus
        if getattr(_bus, "_sock", None):
            try:
                lan = _bus.discover()
                lan_status = f"ok (via bus, {len(lan)} found)"
            except Exception as e:
                lan_status = f"bus discovery failed: {e}"
        else:
            try:
                lan = lan_probe()
                lan_status = "ok (standalone probe)"
            except LanUnavailable as e:
                lan_status = f"unavailable: {e}"

    entries = []
    for d in devices:
        sku, name = d["sku"], d["deviceName"]
        caps = {c["instance"] for c in d.get("capabilities", [])}

        transports = ["cloud"]
        lan_hit = lan.get(d["device"])
        if lan_hit:
            transports.append("lan")

        ranges = {}
        for c in d.get("capabilities", []):
            rng = c.get("parameters", {}).get("range")
            if rng:
                ranges[c["instance"]] = {"min": rng["min"], "max": rng["max"]}

        # The full spec for every capability, not just the ones with a numeric
        # range. Without this, driving anything beyond power/brightness/colour
        # means hardcoding a payload shape per instance - which is how
        # dreamViewToggle, musicMode and the segment controls stayed
        # unreachable despite Govee exposing them all along.
        spec = {}
        for c in d.get("capabilities", []):
            p = c.get("parameters", {}) or {}
            spec[c["instance"]] = {
                "type": c["type"],
                "dataType": p.get("dataType"),
                "range": p.get("range"),
                "options": [
                    {"name": o.get("name"), "value": o.get("value")}
                    for o in (p.get("options") or [])
                ],
                "fields": [
                    {
                        "name": f.get("fieldName"),
                        "dataType": f.get("dataType"),
                        "required": f.get("required", False),
                        "range": f.get("range"),
                        "options": [
                            {"name": o.get("name"), "value": o.get("value")}
                            for o in (f.get("options") or [])
                        ],
                    }
                    for f in (p.get("fields") or [])
                ],
            }

        entries.append({
            "id": d["device"],
            "name": name,
            "sku": sku,
            "type": d.get("type", "unknown"),
            "virtual": sku in VIRTUAL_SKUS,
            "transports": transports,
            "lan_ip": lan_hit["ip"] if lan_hit else None,
            "capabilities": sorted(caps),
            "capability_spec": spec,
            "ranges": ranges,
            "scene_count": len(scenes.get(name, {}).get("scenes", [])),
            "diy_count": len(diy.get(name, {}).get("scenes", [])),
        })

    for b in BLE_ONLY:
        entries.append({
            **b,
            "type": "devices.types.light",
            "virtual": False,
            "transports": ["ble"],
            "lan_ip": None,
            "capability_spec": {
                "powerSwitch": {"type": "devices.capabilities.on_off",
                                "dataType": "ENUM",
                                "options": [{"name": "on", "value": 1},
                                            {"name": "off", "value": 0}],
                                "fields": [], "range": None},
                "brightness": {"type": "devices.capabilities.range",
                               "dataType": "INTEGER",
                               "range": {"min": 1, "max": 100},
                               "options": [], "fields": []},
                "colorTemperatureK": {"type": "devices.capabilities.color_setting",
                                      "dataType": "INTEGER",
                                      "range": {"min": 2000, "max": 9000},
                                      "options": [], "fields": []},
                "colorRgb": {"type": "devices.capabilities.color_setting",
                             "dataType": "INTEGER",
                             "range": {"min": 0, "max": 16777215},
                             "options": [], "fields": []},
                "lightScene": {"type": "devices.capabilities.dynamic_scene",
                               "dataType": "STRUCT", "range": None,
                               "options": [], "fields": []},
            },
            "ranges": {"brightness": {"min": 1, "max": 100},
                       "colorTemperatureK": {"min": 2000, "max": 9000}},
            "scene_count": 0,
            "diy_count": 0,
        })

    real = [e for e in entries if not e["virtual"]]
    return {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "lan_probe": lan_status,
        "counts": {
            "total": len(entries),
            "controllable": len(real),
            "virtual": len(entries) - len(real),
            "lan_reachable": sum(1 for e in entries if "lan" in e["transports"]),
            "ble_only": len(BLE_ONLY),
            "scenes": sum(e["scene_count"] for e in entries),
            "diy_scenes": sum(e["diy_count"] for e in entries),
        },
        "devices": entries,
        "notes": [
            "lightScene is never reported in device state - a light cannot be "
            "asked which scene it is running.",
            "HTTP 200 from a control call means accepted, not delivered. "
            "Check 'online' and read state back.",
            "Scene names contain U+00A0 non-breaking spaces and DIY names "
            "repeat; always address a scene by its id/paramId pair.",
        ],
    }


def write(include_lan: bool = True) -> dict:
    m = build(include_lan)
    DATA.mkdir(parents=True, exist_ok=True)
    atomic.write_text(MANIFEST, json.dumps(m, indent=2, ensure_ascii=False), encoding="utf-8")
    return m


def load() -> dict:
    if not MANIFEST.exists():
        return write(include_lan=False)
    return json.loads(MANIFEST.read_text(encoding="utf-8"))


def scenes_for(device_name: str) -> list:
    scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
    diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))
    out = [{**s, "kind": "builtin"} for s in scenes.get(device_name, {}).get("scenes", [])]
    out += [{**s, "kind": "diy"} for s in diy.get(device_name, {}).get("scenes", [])]
    return out


def search_scenes(query: str, limit: int = 200) -> list:
    """Search every device's catalogue. This is how an agent finds what is
    possible without pulling 1,340 scene records into its context."""
    q = query.replace("\xa0", " ").strip().lower()
    scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
    diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))
    hits = []
    for kind, catalogue in (("builtin", scenes), ("diy", diy)):
        for dev, info in catalogue.items():
            for s in info["scenes"]:
                if q in s["name"].replace("\xa0", " ").lower():
                    hits.append({
                        "device": dev,
                        "sku": info["sku"],
                        "kind": kind,
                        "name": s["name"].replace("\xa0", " "),
                        "value": s["value"],
                    })
                    if len(hits) >= limit:
                        return hits
    return hits
