"""Manual overrides: when you change a light by hand, the schedule backs off.

The complaint this exists to fix: set a lamp to plain white from Google Home,
and the next scheduled apply overwrites it minutes later. The schedule was
written as if nothing else in the apartment had an opinion.

So every scheduled apply now asks first whether a device is *held*. A device
becomes held when it changes and lightd did not do it - which, since lightd is
the only thing here issuing commands on a schedule, means a person did.

Detection is by elimination rather than by asking Govee who sent what, because
the Platform API does not report that. lightd records every command it issues;
the Home Assistant poller notices state changes; anything that changed without
a matching recent command from us was somebody else. The window has to be
generous - a cloud command can take a second to land and another few to show up
in HA - and the cost of guessing wrong is only that one manual change is missed,
so err on the side of calling a change ours.

Holds expire. A light you tinkered with this afternoon should rejoin the
schedule tonight, not stay frozen until someone remembers to clear it.
"""

import json
import time
from pathlib import Path
from threading import Lock

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "overrides.json"

# How long a manual change keeps the schedule off a device.
DEFAULT_HOLD_HOURS = 3.0

# A state change seen within this long after lightd commanded the same device
# is assumed to be that command landing, not a person.
SELF_WINDOW = 25.0

_lock = Lock()
_commanded: dict[str, float] = {}      # device name -> when lightd last acted
_holds: dict[str, dict] = {}           # device name -> {"until", "why", "at"}
_loaded = False


def _load():
    """Read holds from disk once, on first use.

    Holds survive a restart deliberately: lightd restarting is not a reason to
    steamroll a change someone made ten minutes ago.
    """
    global _loaded, _holds
    if _loaded:
        return
    _loaded = True
    if STORE.exists():
        try:
            raw = json.loads(STORE.read_text(encoding="utf-8"))
            now = time.time()
            _holds = {k: v for k, v in raw.get("holds", {}).items()
                      if v.get("until", 0) > now}
        except Exception:
            _holds = {}


def _save():
    STORE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(STORE, json.dumps({"holds": _holds}, indent=2), encoding="utf-8")


def record_command(device: str):
    """lightd is about to drive this device. Call before the command goes out."""
    with _lock:
        _commanded[device] = time.time()


def commanded_at(device: str) -> float:
    """When lightd last sent this light anything; 0 if never."""
    return _commanded.get(device, 0.0)


def was_ours(device: str) -> bool:
    return time.time() - _commanded.get(device, 0) < SELF_WINDOW


def hold(device: str, why: str, hours: float = DEFAULT_HOLD_HOURS) -> dict:
    """Put a device out of the schedule's reach for a while."""
    with _lock:
        _load()
        entry = {
            "until": time.time() + hours * 3600,
            "hours": hours,
            "why": why,
            "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        _holds[device] = entry
        _save()
        return entry


def note_manual(device: str, detail: str = "") -> dict | None:
    """A device changed. Hold it unless lightd is the one that changed it."""
    if was_ours(device):
        return None
    # Somebody else drove this light, so what lightd last told it to look like
    # may no longer hold - but this fires on any change, and most of them are
    # brightness, which says nothing about the scene. Flag it rather than
    # forget it. Imported here rather than at module scope: intent is a leaf
    # module and this keeps the dependency one-way.
    from . import intent
    intent.mark_stale(device)
    return hold(device, why=detail or "changed outside lightd")


def held(device: str) -> bool:
    # A TV's backlight belongs to the TV while it is on: DreamView is driving
    # it, and a scheduled theme would knock it out of DreamView. See tvs.py.
    from . import tvs
    if tvs.holds(device):
        return True
    with _lock:
        _load()
        entry = _holds.get(device)
        if not entry:
            return False
        if entry["until"] < time.time():
            _holds.pop(device, None)
            _save()
            return False
        return True


def clear(device: str | None = None) -> int:
    """Release one hold, or all of them. Returns how many were released."""
    with _lock:
        _load()
        if device is None:
            n = len(_holds)
            _holds.clear()
            _save()
            return n
        n = 1 if _holds.pop(device, None) else 0
        if n:
            _save()
        return n


def active() -> dict[str, dict]:
    """Every live hold, with how much longer it has to run."""
    with _lock:
        _load()
        now = time.time()
        expired = [k for k, v in _holds.items() if v["until"] < now]
        for k in expired:
            _holds.pop(k)
        if expired:
            _save()
        return {
            k: {**v, "minutes_left": round((v["until"] - now) / 60, 1)}
            for k, v in _holds.items()
        }
