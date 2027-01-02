"""Who owns each part of each light, so an older command never undoes a newer one.

A light has three parts: power, look (scene or colour) and level (brightness). Every
command takes a number for the parts it sets; the highest number owns that part.
Parts are separate because "40%" during a theme must win the level without costing
the light its colour. Off takes all three.

`lane(name)` is held while one command talks to one light, so two never interleave.
"""
import threading
import time

PARTS = ("power", "look", "level")
SHOW_FOR = 20.0         # seconds a wish outranks an older reading in /live

_lock = threading.Lock()
_turn = 0
_want: dict[str, dict] = {}         # light -> part -> {"turn", "value", "at"}
_lanes: dict[str, threading.Lock] = {}


def claim(wants: dict[str, dict]) -> int:
    """{light: {part: value}}. A light going off takes every part."""
    global _turn
    now = time.time()
    with _lock:
        _turn += 1
        for name, parts in wants.items():
            row = _want.setdefault(name, {})
            if parts.get("power") is False:
                parts = {"power": False, "look": None, "level": None}
            for part, value in parts.items():
                row[part] = {"turn": _turn, "value": value, "at": now}
        return _turn


def owns(name: str, part: str, turn: int | None) -> bool:
    if turn is None:
        return True
    with _lock:
        row = (_want.get(name) or {}).get(part)
        return row is None or row["turn"] <= turn


def level(name: str, turn: int | None, mine):
    """The level to send after a look: a newer one if somebody asked for it since."""
    if turn is None:
        return mine
    with _lock:
        row = (_want.get(name) or {}).get("level")
        return mine if row is None or row["turn"] <= turn or row["value"] is None else row["value"]


def lane(name: str) -> threading.Lock:
    with _lock:
        return _lanes.setdefault(name, threading.Lock())


def pending(name: str, read_at: float) -> dict:
    """Parts asked for after this reading was taken: {"power": bool, "brightness": int}."""
    now, out = time.time(), {}
    with _lock:
        for part, key in (("power", "power"), ("level", "brightness")):
            row = (_want.get(name) or {}).get(part)
            if row and row["value"] is not None and row["at"] >= read_at and now - row["at"] < SHOW_FOR:
                out[key] = row["value"]
    return out
