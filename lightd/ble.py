"""Direct Bluetooth LE control for Govee lights.

Reaches devices the Platform API cannot see at all - Govee's cloud only returns
Wi-Fi devices, so Bluetooth-only lights are invisible to it. Needs no API key,
no internet and no LAN API toggle; only radio range.

Frame format - fixed 20 bytes on characteristic ...2b11:

    byte  0     0x33 to set, 0xAA to query
    byte  1     command id
    bytes 2-18  payload, zero padded
    byte 19     XOR of bytes 0..18

Devices report state back on characteristic ...2b10 using the same layout, which
is how every command below was verified rather than assumed.

VERIFIED on H617A (Govee_H617A_0001), by device readback:
    power           0x01 <00|01>                    confirmed
    brightness      0x04 <0-255>                    confirmed, 5/5 values
    colour temp     0x05 0x0A <K hi> <K lo>         confirmed, 3/3 values

The earlier
                    "0x15 is rejected" finding was the frame, not the firmware:
                    an RGBIC strip wants the segment form, with the trailing
                    segment mask - without it the write is silently dropped.

BROKEN on that model, so not used:
    colour temp     the 0x0A mode is accepted and reads back, but the LEDs show
                    GREEN at 2700K. kelvin() therefore sends the equivalent RGB.
    The H6022 lamps ignore writes entirely, including power and brightness.

THE DARK-MODE TRAP: the strip remembers its last mode across power cycles.
Left in a scene/music mode by the Govee app (colour mode 4 here), power on and
brightness 100 read back perfectly and the strip stays dark. For months every
"on" from lightd landed in exactly that state. So power(True) is always
followed by a colour - see GoveeBLE.on().
"""

import asyncio
import json
import time
from pathlib import Path

from bleak import BleakClient

from . import atomic, lazyfile

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "data" / "ble_asserted.json"

CTL_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
STATUS_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

CMD_POWER = 0x01
CMD_BRIGHTNESS = 0x04
CMD_COLOR = 0x05

MODE_RGB = 0x15      # works in the segment form; see rgb()
MODE_KELVIN = 0x0A   # accepted, but shows green on the H617A - not used

# What "warm white" looks like when it has to be sent as a colour.
WARM_RGB = (255, 120, 30)


def _xor(b) -> int:
    c = 0
    for x in b:
        c ^= x
    return c


def multi_packet(data: bytes, proto: int = 0xA3, header: bytes = b"\x02") -> list[bytes]:
    first = bytearray(20)
    first[0], first[1], first[2] = proto, 0x00, 0x01
    first[4:4 + len(header)] = header
    room = 15 - len(header)
    first[4 + len(header):4 + len(header) + min(room, len(data))] = data[:room]
    rest = data[room:]
    chunks = [rest[i:i + 17] for i in range(0, len(rest), 17)] or [b""]
    mids = []
    for i, ch in enumerate(chunks[:-1], 1):
        b = bytearray(20)
        b[0], b[1] = proto, i
        b[2:2 + len(ch)] = ch
        b[19] = _xor(b[:19])
        mids.append(bytes(b))
    last = bytearray(20)
    last[0], last[1] = proto, 0xFF
    last[2:2 + len(chunks[-1])] = chunks[-1]
    last[19] = _xor(last[:19])
    first[3] = len(mids) + 2
    first[19] = _xor(first[:19])
    return [bytes(first)] + mids + [bytes(last)]


def kelvin_rgb(k: int) -> tuple[int, int, int]:
    """See the code below."""
    import math
    t = max(1000, min(40000, int(k))) / 100.0
    if t <= 66:
        r = 255
        g = 99.4708025861 * math.log(t) - 161.1195681661
        b = 0 if t <= 19 else 138.5177312231 * math.log(t - 10) - 305.0447927307
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
        b = 255
    c = lambda v: int(max(0, min(255, round(v))))
    return c(r), c(g), c(b)

SET, QUERY = 0x33, 0xAA


def frame(head: int, cmd: int, *payload: int) -> bytes:
    if len(payload) > 17:
        raise ValueError("payload too long for a 20-byte Govee frame")
    f = bytearray(20)
    f[0], f[1] = head, cmd
    for i, b in enumerate(payload):
        f[2 + i] = b & 0xFF
    checksum = 0
    for b in f[:19]:
        checksum ^= b
    f[19] = checksum
    return bytes(f)


# A light that is off, asleep or out of range costs a full connection timeout,
# and Bluetooth work is serial because there is one radio. Two dead devices at
# the old 25s timeout made a theme apply take longer than everything else put
# together. Fail fast instead, and stop retrying a device that just failed.
CONNECT_TIMEOUT = 8.0
FAILURE_COOLDOWN = 120.0
LONGEST_COOLDOWN = 1800.0       # a strip with no power for days costs the radio 8 s twice an hour, not every tap

_recent_failures: dict[str, float] = {}
_streak: dict[str, int] = {}


def recently_failed(address: str) -> bool:
    until = _recent_failures.get(address, 0)
    return time.time() < until


def note_failure(address: str):
    n = _streak[address] = _streak.get(address, 0) + 1
    _recent_failures[address] = time.time() + min(LONGEST_COOLDOWN, FAILURE_COOLDOWN * 2 ** (n - 1))


def note_success(address: str):
    _recent_failures.pop(address, None)
    _streak.pop(address, None)


# ------------------------------------------------------- the physical switch
# These strips have an inline power switch on the controller, downstream of the
# radio. With it off the controller still has mains power: it advertises, takes
# a connection, accepts every command and reports power:True on readback, while
# the LEDs are dark. `power` here means "the controller is on", and there is no
# way to see the physical switch over Bluetooth at all.
#
# The consequence that IS fixable is what happens when the switch is thrown back
# on. A physical power cycle wipes the strip's state and it returns at the
# firmware default below, throwing away whatever theme was running - so the
# light comes back bright, cold and wrong, hours after anyone chose that.
#
# So the last state lightd asserted on each strip is remembered, and a slow
# watcher puts it back when it sees the default return. Narrowly: only when the
# readback is EXACTLY the power-on default and that is not what we asked for.
# Anything else is someone making a choice, and gets left alone.
DEFAULT_ON = {"power": True, "brightness_pct": 100, "kelvin": 4000}

# One radio, and a connection takes seconds. Applies and the watcher must never
# reach for it at the same time, or both pay a timeout and one of them loses.
radio = asyncio.Lock()
_hanging_up: set = set()

_asserted: dict[str, dict] = {}
_asserted_loaded = False


def _load_asserted():
    global _asserted, _asserted_loaded
    if _asserted_loaded:
        return
    _asserted_loaded = True
    try:
        _asserted = json.loads(STORE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _asserted = {}


def note_asserted(address: str, state: dict):
    """Remember what lightd last told this strip to look like.

    Persisted, because a lightd restart does not change what a strip is
    running - and losing this would mean the watcher restores nothing after
    the one event most likely to coincide with a restart, a power cut.
    """
    _load_asserted()
    _asserted[address] = {k: v for k, v in state.items() if v is not None}
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(_asserted, indent=2)
        lazyfile.soon("ble", lambda: atomic.write_text(STORE, text, encoding="utf-8"))
    except OSError:
        pass


def asserted(address: str) -> dict | None:
    _load_asserted()
    return _asserted.get(address)


# The last few restores, so "why did that light change on its own" has an
# answer without turning on debug logging. In memory only; this is a diagnostic,
# not a record.
_restores: list[dict] = []


def note_restored(device: str, want: dict, after: dict):
    _restores.insert(0, {
        "device": device,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "restored": {k: want.get(k) for k in ("brightness_pct", "kelvin", "theme")},
        "readback": after,
        "why": "came back at the power-on default after losing power",
    })
    del _restores[8:]


def summary() -> dict:
    _load_asserted()
    return {
        "asserted": _asserted,
        "recent_restores": _restores,
        "power_on_default": DEFAULT_ON,
        "note": "power:True from a readback means the CONTROLLER is on. These "
                "strips have an inline physical switch downstream of the radio "
                "that lightd cannot see.",
    }


def looks_default(state: dict) -> bool:
    """Is this the state a strip comes back at after losing power?"""
    return (bool(state.get("power")) is True
            and state.get("brightness_pct") == DEFAULT_ON["brightness_pct"]
            and state.get("kelvin") == DEFAULT_ON["kelvin"])


class GoveeBLE:
    """One connection to one light. Use as an async context manager."""

    def __init__(self, address: str, timeout: float = CONNECT_TIMEOUT):
        self.address = address
        self._timeout = min(timeout, 5.0) if _streak.get(address) else timeout
        self._client: BleakClient | None = None
        self._replies: list[bytes] = []

    async def __aenter__(self):
        asked = time.time()
        await radio.acquire()
        # Whoever held the radio may just have found this light missing. Waiting in the
        # same queue only to wait out the same 8 s again is how 2 taps took 28 s.
        if _recent_failures.get(self.address, 0) > asked + FAILURE_COOLDOWN - 1:
            radio.release()
            raise TimeoutError("not answering over Bluetooth")
        try:
            self._client = BleakClient(self.address, timeout=self._timeout)
            await self._client.connect()
        except BaseException:
            radio.release()
            raise
        try:
            await self._client.start_notify(
                STATUS_UUID, lambda _, d: self._replies.append(bytes(d))
            )
        except Exception:
            pass  # some models never report; commands still apply
        return self

    async def __aexit__(self, *exc):
        # Hanging up takes about two seconds and nobody needs to watch. The radio is
        # still only passed on once it is done.
        async def hang_up():
            try:
                if self._client and self._client.is_connected:
                    await asyncio.wait_for(self._client.disconnect(), 10)
            except Exception:
                pass
            finally:
                radio.release()
        t = asyncio.create_task(hang_up())
        _hanging_up.add(t)
        t.add_done_callback(_hanging_up.discard)

    async def _send(self, f: bytes):
        await self._client.write_gatt_char(CTL_UUID, f, response=False)
        await asyncio.sleep(0.3)   # back-to-back frames get dropped

    async def query(self, cmd: int) -> bytes | None:
        """Ask the device for its current state. Returns the raw reply frame."""
        self._replies.clear()
        await self._client.write_gatt_char(CTL_UUID, frame(QUERY, cmd), response=False)
        await asyncio.sleep(0.9)
        return next(
            (r for r in self._replies if r[0] == QUERY and r[1] == cmd), None
        )

    async def power(self, on: bool):
        await self._send(frame(SET, CMD_POWER, 0x01 if on else 0x00))

    async def brightness(self, pct: int):
        """pct is 0-100, scaled to the 0-255 range the firmware uses."""
        await self._send(frame(SET, CMD_BRIGHTNESS, round(pct * 255 / 100)))

    async def rgb(self, r: int, g: int, b: int):
        await self._send(frame(SET, CMD_COLOR, MODE_RGB, 0x01, r, g, b,
                               0, 0, 0, 0, 0, 0xFF, 0x7F))

    async def plain_rgb(self, r: int, g: int, b: int):
        """Whole-strip colour for H6159: it has no segments, and ignores the cloud's colour."""
        await self._send(frame(SET, CMD_COLOR, 0x0D, r, g, b))

    async def kelvin(self, k: int):
        r, g, bl = kelvin_rgb(k)
        await self.rgb(r, int(g * 0.72), int(bl * 0.35))

    async def scene(self, value: dict):
        """Play one of Govee's own scenes. value is {"ble_code", "param"}.

        Simple scenes are just 33 05 04 <code lo> <code hi>. Most RGBIC scenes
        also carry effect data (scenceParam, base64), uploaded first as a
        multi-packet a3 transfer: a3 00 01 <count> 02 <data...>, then a3 <i>
        <17 bytes> for each middle packet, then a3 ff <rest>.
        """
        import base64
        code = int(value["ble_code"])
        param = value.get("param") or ""
        await self.power(True)
        if param:
            for pkt in multi_packet(base64.b64decode(param)):
                await self._client.write_gatt_char(CTL_UUID, pkt, response=False)
                await asyncio.sleep(0.05)
        await self._send(frame(SET, CMD_COLOR, 0x04, code & 0xFF, (code >> 8) & 0xFF))

    async def on(self, rgb: tuple | None = None):
        """Power on into a mode that actually lights. See the dark-mode trap."""
        await self.power(True)
        await self.rgb(*(rgb or WARM_RGB))

    async def state(self) -> dict:
        out = {}
        if (r := await self.query(CMD_POWER)):
            out["power"] = bool(r[2])
        if (r := await self.query(CMD_BRIGHTNESS)):
            out["brightness_pct"] = round(r[2] * 100 / 255)
        if (r := await self.query(CMD_COLOR)):
            out["color_mode"] = r[2]
            if r[2] == MODE_KELVIN:
                out["kelvin"] = (r[3] << 8) | r[4]
        return out
