"""Named flags, so an automation can remember something between firings.

Everything else here is stateless: a rule looks at the world, decides, acts.
That cannot express the most ordinary requests people actually have -

    "only once per day"
    "not again for two hours"
    "if I already dimmed for the night, leave it"

because each needs the rule to know what it did last time. A flag is the
smallest thing that fixes it: a name, a value, and an optional expiry.

Set one with the `flag` action, read it with `flag()` or `flag_age()` in an
expression. Flags expire on their own, which is what makes "once per day" a
one-liner rather than a scheduled cleanup.
"""

import json
import time
from pathlib import Path
from threading import Lock

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "flags.json"

MAX_FLAGS = 100

_lock = Lock()
_flags: dict[str, dict] = {}
_loaded = False


def _load():
    global _loaded, _flags
    if _loaded:
        return
    _loaded = True
    if STORE.exists():
        try:
            _flags = json.loads(STORE.read_text(encoding="utf-8")).get("flags", {})
        except Exception:
            _flags = {}


def _save():
    STORE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(STORE, json.dumps({"flags": _flags}, indent=2), encoding="utf-8")


def _live(name: str) -> dict | None:
    entry = _flags.get(name)
    if not entry:
        return None
    if entry.get("expires") and entry["expires"] < time.time():
        _flags.pop(name, None)
        _save()
        return None
    return entry


def put(name: str, value=True, ttl_minutes: float | None = None) -> dict:
    with _lock:
        _load()
        if name not in _flags and len(_flags) >= MAX_FLAGS:
            raise ValueError(f"at the cap of {MAX_FLAGS} flags")
        entry = {
            "value": value,
            "set_at": time.time(),
            "expires": time.time() + ttl_minutes * 60 if ttl_minutes else None,
            "ttl_minutes": ttl_minutes,
        }
        _flags[name] = entry
        _save()
        return entry


def get(name: str):
    """The flag's value, or None if unset or expired."""
    with _lock:
        _load()
        entry = _live(name)
        return entry["value"] if entry else None


def age_minutes(name: str) -> float | None:
    """How long ago it was set, or None if unset or expired."""
    with _lock:
        _load()
        entry = _live(name)
        return round((time.time() - entry["set_at"]) / 60, 2) if entry else None


def clear(name: str | None = None) -> int:
    with _lock:
        _load()
        if name is None:
            n = len(_flags)
            _flags.clear()
            _save()
            return n
        n = 1 if _flags.pop(name, None) else 0
        if n:
            _save()
        return n


def active() -> dict:
    with _lock:
        _load()
        now = time.time()
        for k in [k for k, v in _flags.items()
                  if v.get("expires") and v["expires"] < now]:
            _flags.pop(k)
        _save()
        return {
            k: {"value": v["value"],
                "age_minutes": round((now - v["set_at"]) / 60, 2),
                "expires_in_minutes": (round((v["expires"] - now) / 60, 2)
                                       if v.get("expires") else None)}
            for k, v in _flags.items()
        }
