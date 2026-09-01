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

# DISABLED, deliberately.
#
# Govee's LAN API serves one controller at a time. Home Assistant's
# govee_light_local integration now owns these devices and reaches seven of
# them - three more than this bus ever managed - at the same 20-80 ms. Two
# controllers competing for the same devices just means whoever asked last
# wins, and the devices stopped answering this host entirely once HA claimed
# them.
#
# So the split is: Home Assistant owns power, brightness and colour over LAN;
# lightd owns scenes, themes and the day cycle, which are cloud-only and have
# no local equivalent. Set this True only if the HA integration is removed.
LAN_ENABLED = False

CMD_PORT = 4003
REPLY_PORT = 4002

POLL_INTERVAL = 5.0        # seconds between status sweeps
STALE_AFTER = 30.0         # a device unheard from this long is not "live"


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
        self._ip_by_device = {
            d["id"]: d["lan_ip"] for d in devices if d.get("lan_ip")
        }
        try:
            self._sock = self._bind()
            self.error = None
        except LanUnavailable as e:
            self.error = str(e)
            return False

        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="lan-bus")
        self._thread.start()
        return True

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
                self._state[addr[0]] = {**data, "_seen": time.time()}
            elif cmd == "scan" and data.get("device"):
                # discovery reply - remember it so the manifest can be rebuilt
                # without opening a second socket on port 4002, which would
                # fail because this one already holds it
                self._found[data["device"]] = {
                    "ip": data.get("ip", addr[0]),
                    "sku": data.get("sku"),
                    "_seen": time.time(),
                }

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
        for i in range(1, 255):
            try:
                self._send(f"{subnet}.{i}", scan)
            except Exception:
                pass
        time.sleep(wait)            # the receive loop files replies into _found
        return dict(self._found)

    def adopt(self, devices: list[dict]):
        """Update the device->ip map after a manifest rebuild."""
        self._ip_by_device = {
            d["id"]: d["lan_ip"] for d in devices if d.get("lan_ip")
        }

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
