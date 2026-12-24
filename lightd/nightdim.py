"""Night dimming that keeps at it until each light says it is dim.

The 23:00 rule fired once, counted every light it could not read as
"off", and never looked back: 2-4 lights were dimmed and about 14 stayed at full. This runs every TICK seconds through the night and treats each light on its own:

  seen on, brighter than LEVEL   -> brightness LEVEL, then read back next time round
  confirmed at LEVEL             -> done; left alone, so turning it up by hand sticks
  seen off or unreachable        -> forgotten, so it is dimmed when it comes back on

Only brightness is ever sent. The scene, colour and power are not touched, and a
TV's lights are left to DreamView while that TV is on.
"""
import asyncio
import time
from datetime import datetime, timedelta

LEVEL = 1
TICK = 20
RESEND = 60          # seconds between two tries on one light
MAX_TRIES = 8
RETRY_AFTER = 1800  # a light given up on gets a fresh start after this; an internet blip must not leave it bright all night
FLOOR = 10
END_HOUR = 7

_done: dict[str, float] = {}     # light -> when it was confirmed (or left to a person)
_tries: dict[str, list] = {}     # light -> [count, last try]
_failed: dict[str, float] = {}   # light -> when it was given up on


def active(now: datetime) -> bool:
    """23:00 to 07:00; on Friday and Saturday nights from midnight."""
    if now.hour < END_HOUR:
        return True
    return now.hour >= 23 and now.weekday() not in (4, 5)


def level(now: datetime | None, normal: int) -> int:
    """The brightness anything automatic should use at this hour."""
    if now is None:
        from zoneinfo import ZoneInfo
        from .automations import TZNAME
        now = datetime.now(ZoneInfo(TZNAME))
    return LEVEL if active(now) else normal


def leave(device: str):
    """A person just set this light. Theirs until it is switched off."""
    _done[device] = time.time()
    _tries.pop(device, None)
    _failed.pop(device, None)


def forget(device: str):
    _done.pop(device, None)
    _tries.pop(device, None)
    _failed.pop(device, None)


def summary() -> dict:
    return {"done": sorted(_done), "trying": {k: v[0] for k, v in _tries.items()},
            "gave_up": sorted(_failed)}


async def tick(now: datetime, readings: dict, send, held) -> list[dict]:
    """readings: {light: {"power": True|False|None, "brightness": int|None, "at": epoch}}.
    A power of None means nobody knows, which is not the same as off."""
    if not active(now):
        _done.clear(); _tries.clear(); _failed.clear()
        return []
    out = []
    for name, r in readings.items():
        if r["power"] is None:
            continue
        if not r["power"]:
            forget(name)
            continue
        if name in _done or held(name):
            continue
        if name in _failed:
            if time.time() - _failed[name] < RETRY_AFTER:
                continue
            _failed.pop(name)
        count, last = _tries.get(name, [0, 0.0])
        if r["brightness"] is not None and r["brightness"] <= LEVEL and (not count or r["at"] > last):
            _done[name] = time.time()
            _tries.pop(name, None)
            if count:
                out.append({"device": name, "confirmed": True, "tries": count})
            continue
        if time.time() - last < RESEND or r["at"] <= last:
            continue            # wait for a reading taken after the last try
        if count >= 3 and r["brightness"] is not None and r["brightness"] <= FLOOR:
            _done[name] = time.time()       # told three times and still a few percent: that is as low as it goes
            _tries.pop(name, None)
            out.append({"device": name, "confirmed": True, "tries": count, "lowest": r["brightness"]})
            continue
        if count >= MAX_TRIES:
            _failed[name] = time.time(); _tries.pop(name, None)
            out.append({"device": name, "confirmed": False, "tries": count,
                        "brightness": r["brightness"]})
            continue
        _tries[name] = [count + 1, time.time()]
        try:
            await send(name, LEVEL)
        except Exception as e:
            out.append({"device": name, "error": f"{type(e).__name__}: {e}"})
        _tries[name][1] = time.time()
    return out
