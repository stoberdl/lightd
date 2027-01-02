"""Govee LAN control - the fast path.

Cloud commands round-trip to Govee's servers and take 1-3 seconds. The same
light on the local network answers in single-digit milliseconds. Scenes only
exist in the cloud API, but power, brightness and colour do not need it, and
those are the controls people actually touch.

So: power/brightness/colour go over UDP when the device supports it, scenes
still go to the cloud, and a background poller keeps a cache of live state so
the UI can render instantly instead of waiting on a request.

Protocol (unicast; multicast discovery does not cross bands on this network):

    -> device:4003   {"msg":{"cmd":"turn","data":{"value":1}}}
                     {"msg":{"cmd":"brightness","data":{"value":50}}}
                     {"msg":{"cmd":"colorwc","data":{"color":{...},
                                                     "colorTemInKelvin":0}}}
                     {"msg":{"cmd":"devStatus","data":{}}}
    <- host:4002     replies, including unsolicited status

One socket is shared for everything. Govee devices always reply to port 4002,
so an ephemeral port is no use, and only one process on the machine can hold
it - the Govee Desktop app grabs it too, which is why binding can fail.
"""

import json
import socket
import threading
import time
from pathlib import Path

from . import lazyfile

LAN_ENABLED = True

CMD_PORT = 4003
REPLY_PORT = 4002

POLL_INTERVAL = 5.0        # seconds between status sweeps
STALE_AFTER = 30.0         # a device unheard from this long is not "live"
LOOK_AGAIN = 600.0         # how often to sweep for lights that are new, moved or back
STORE = Path(__file__).resolve().parent.parent / "data" / "lan.json"     # light id -> address


class LanUnavailable(Exception):
    """Port 4002 could not be bound - usually the Govee Desktop app holds it."""


class LanBus:
    """Owns the shared UDP socket, sends commands, caches what comes back."""

    def __init__(self):
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._state: dict[str, dict] = {}       # ip -> last status + timestamp
        self._found: dict[str, dict] = {}       # device id -> discovery reply
        self._ip_by_device: dict[str, str] = {}  # govee device id -> ip
        self._stop = threading.Event()
        self._news = threading.Condition()       # told whenever any light reports
        self._thread: threading.Thread | None = None
        self.error: str | None = None

    # -- socket ------------------------------------------------------------

    def _bind(self) -> socket.socket:
        last = None
        for host in ("0.0.0.0", "192.168.1.69"):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                s.bind((host, REPLY_PORT))
                s.settimeout(0.4)
                return s
            except OSError as e:
                last = e
                s.close()
        raise LanUnavailable(
            f"cannot bind UDP {REPLY_PORT} ({last}). The Govee Desktop app "
            "holds this port while running; close it for the fast path."
        )

    def start(self, devices: list[dict]):
        """devices: manifest entries that have a lan_ip."""
        if not LAN_ENABLED:
            self.error = ("disabled: Home Assistant owns Govee LAN control. "
                          "Basic light control belongs there; lightd keeps "
                          "scenes and themes.")
            return False
        try:
            self._ip_by_device = json.loads(STORE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._ip_by_device = {}
        self._ip_by_device.update({d["id"]: d["lan_ip"] for d in devices if d.get("lan_ip")})
        try:
            self._sock = self._bind()
            self.error = None
        except LanUnavailable as e:
            self.error = str(e)
            return False

        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="lan-bus")
        self._thread.start()
        threading.Thread(target=self._keep_looking, daemon=True, name="lan-look").start()
        return True

    def _keep_looking(self):
        while not self._stop.wait(2.0 if not self._found else LOOK_AGAIN):
            try:
                self.discover(wait=3.0)
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        if self._sock:
            self._sock.close()

    # -- traffic -----------------------------------------------------------

    def _send(self, ip: str, payload: dict):
        if not self._sock:
            raise LanUnavailable(self.error or "LAN bus not running")
        data = json.dumps(payload).encode()
        with self._lock:
            self._sock.sendto(data, (ip, CMD_PORT))

    def _run(self):
        """Receive replies and re-poll on a timer, forever."""
        next_poll = 0.0
        while not self._stop.is_set():
            now = time.monotonic()
            if now >= next_poll:
                for ip in list(self._ip_by_device.values()):
                    try:
                        self._send(ip, {"msg": {"cmd": "devStatus", "data": {}}})
                    except Exception:
                        pass
                next_poll = now + POLL_INTERVAL

            try:
                raw, addr = self._sock.recvfrom(2048)
            except (socket.timeout, OSError):
                continue
            try:
                msg = json.loads(raw.decode())["msg"]
            except Exception:
                continue
            cmd = msg.get("cmd")
            data = msg.get("data", {})
            if cmd == "devStatus":
                with self._news:
                    self._state[addr[0]] = {**data, "_seen": time.time()}
                    self._news.notify_all()
            elif cmd == "scan" and data.get("device"):
                # discovery reply - remember it so the manifest can be rebuilt
                # without opening a second socket on port 4002, which would
                # fail because this one already holds it
                self._found[data["device"]] = {
                    "ip": data.get("ip", addr[0]),
                    "sku": data.get("sku"),
                    "_seen": time.time(),
                }
                ip = data.get("ip", addr[0])
                if self._ip_by_device.get(data["device"]) != ip:
                    self._ip_by_device = {**self._ip_by_device, data["device"]: ip}
                    lazyfile.soon("lan", self._remember)

    def _remember(self):
        from . import atomic
        atomic.write_text(STORE, json.dumps(self._ip_by_device, indent=1), encoding="utf-8")

    # -- public ------------------------------------------------------------

    def has(self, device_id: str) -> bool:
        return bool(self._sock) and device_id in self._ip_by_device

    def state(self, device_id: str) -> dict | None:
        """Cached state. None if we have never heard from it, or it is stale."""
        ip = self._ip_by_device.get(device_id)
        if not ip:
            return None
        st = self._state.get(ip)
        if not st or time.time() - st["_seen"] > STALE_AFTER:
            return None
        return st

    def power(self, device_id: str, on: bool):
        self._send(self._ip_by_device[device_id],
                   {"msg": {"cmd": "turn", "data": {"value": 1 if on else 0}}})

    def brightness(self, device_id: str, pct: int):
        self._send(self._ip_by_device[device_id],
                   {"msg": {"cmd": "brightness", "data": {"value": int(pct)}}})

    def color(self, device_id: str, r: int, g: int, b: int):
        self._send(self._ip_by_device[device_id], {"msg": {"cmd": "colorwc", "data": {
            "color": {"r": int(r), "g": int(g), "b": int(b)},
            "colorTemInKelvin": 0}}})

    def kelvin(self, device_id: str, k: int):
        self._send(self._ip_by_device[device_id], {"msg": {"cmd": "colorwc", "data": {
            "color": {"r": 0, "g": 0, "b": 0},
            "colorTemInKelvin": int(k)}}})

    def read(self, device_id: str, wait: float = 0.35) -> dict | None:
        """Ask the light itself, now. None if it does not answer in time."""
        ip = self._ip_by_device.get(device_id)
        if not self._sock or not ip:
            return None
        asked = time.time()
        for _ in range(2):
            self._send(ip, {"msg": {"cmd": "devStatus", "data": {}}})
            end = time.time() + wait / 2
            with self._news:
                while time.time() < end:
                    st = self._state.get(ip)
                    if st and st["_seen"] >= asked:
                        return st
                    self._news.wait(max(0.0, end - time.time()))
        return None

    def put(self, device_id: str, *, power=None, pct=None, rgb=None, kelvin=None,
            wait: float = 1.0) -> bool:
        """Set this and have the light confirm it. False means use another way.

        UDP is not acknowledged, so sending proves nothing: each round sends only what
        the light does not report yet, then asks it again.
        """
        ip = self._ip_by_device.get(device_id)
        if not self._sock or not ip:
            return False

        def wrong(st):
            c, out = st.get("color") or {}, []
            if power is not None and bool(st.get("onOff")) != bool(power):
                out.append("power")
            if rgb is not None and [c.get(k) for k in "rgb"] != [int(x) for x in rgb]:
                out.append("rgb")
            if kelvin is not None and abs((st.get("colorTemInKelvin") or 0) - int(kelvin)) > 60:
                out.append("kelvin")
            if pct is not None and abs((st.get("brightness") or 0) - int(pct)) > 1:
                out.append("pct")
            return out

        st = self.read(device_id)
        if st is None:
            return False
        # A colour is always sent once: a light playing a scene still reports its last
        # plain colour, so "already right" cannot be believed for colour.
        todo = wrong(st)
        if rgb is not None and "rgb" not in todo:
            todo.append("rgb")
        if kelvin is not None and "kelvin" not in todo:
            todo.append("kelvin")
        end = time.time() + wait
        while todo:
            if "power" in todo:
                self.power(device_id, bool(power))
            if "rgb" in todo:
                self.color(device_id, *rgb)
            if "kelvin" in todo:
                self.kelvin(device_id, kelvin)
            if "pct" in todo:
                self.brightness(device_id, pct)
            resend = time.time() + 0.4
            while time.time() < resend:
                time.sleep(0.05)
                st = self.read(device_id, wait=0.25)
                todo = wrong(st) if st else todo
                if not todo:
                    return True
            if time.time() > end:
                return False
        return True

    def refresh(self, device_id: str):
        """Ask one device to report now, rather than waiting for the sweep."""
        ip = self._ip_by_device.get(device_id)
        if ip:
            self._send(ip, {"msg": {"cmd": "devStatus", "data": {}}})

    def discover(self, subnet: str = "192.168.0", wait: float = 6.0) -> dict:
        """Sweep the subnet for LAN-capable devices using the shared socket.

        The manifest used to open its own socket on port 4002 for this, which
        stopped working the moment this bus started holding that port. Routing
        discovery through the running bus avoids the collision entirely.
        """
        if not self._sock:
            raise LanUnavailable(self.error or "LAN bus not running")
        scan = {"msg": {"cmd": "scan", "data": {"account_topic": "reserve"}}}
        data = json.dumps(scan).encode()
        known = list(self._ip_by_device.values())
        rest = [ip for ip in (f"{subnet}.{i}" for i in range(1, 255)) if ip not in known]
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as ask:
            ask.setblocking(False)
            for ip in known + rest:
                for _ in range(40):
                    try:
                        ask.sendto(data, (ip, CMD_PORT - 2))
                        break
                    except BlockingIOError:
                        time.sleep(0.1)
                    except OSError:
                        break
                time.sleep(0.004)
        time.sleep(wait)            # the receive loop files replies into _found
        return dict(self._found)

    def adopt(self, devices: list[dict]):
        """Update the device->ip map after a manifest rebuild."""
        self._ip_by_device = {**self._ip_by_device,
                              **{d["id"]: d["lan_ip"] for d in devices if d.get("lan_ip")}}

    def summary(self) -> dict:
        live = sum(1 for ip in self._ip_by_device.values()
                   if ip in self._state
                   and time.time() - self._state[ip]["_seen"] <= STALE_AFTER)
        return {
            "running": bool(self._sock),
            "error": self.error,
            "devices": len(self._ip_by_device),
            "live": live,
            "poll_seconds": POLL_INTERVAL,
        }


bus = LanBus()
