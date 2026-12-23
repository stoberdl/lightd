"""Named sets of devices, so an automation can say "the bathroom bulbs".

Without this, a rule about three bulbs has to name all three, and fixing a
mistake means editing the rule. With it, the rule targets `bathroom_bulbs` and
the membership is a separate thing anyone can correct from the frontend in a
few seconds.

That matters here specifically because the device names came from the Govee app
and do not all match the room the light is actually in - some bulbs were moved
between the kitchen and the bathroom without being renamed. The group is the
place to fix that, once.
"""

import json
from pathlib import Path
from threading import Lock

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "groups.json"

_lock = Lock()

# Seeded on first run. These are a starting guess from the Govee names, not
# ground truth - see the module docstring.
DEFAULTS = {
    "bathroom_bulbs": {
        "devices": ["Bathroom light 1", "Bathroom light 2", "Bathroom light 3"],
        "note": "The three bathroom bulbs. Govee names may not match the room "
                "- check this list against what actually lights up.",
    },
    "bulbs": {
        "devices": ["Bathroom light 1", "Bathroom light 2", "Bathroom light 3",
                    "Bathroom light 4", "Kitchen light 1", "Kitchen light 2",
                    "Bedroom Lamp"],
        "note": "Every screw-in bulb in the apartment.",
    },
    # By id, not by name: all three DreamView groups are called "Scenic
    # DreamView", so a name addresses only whichever one is found first.
    "dreamview": {
        "devices": ["10148891", "10148892", "10148897"],
        "note": "Govee DreamView groups. Powering one on resumes whichever "
                "mode was last chosen in the Govee app - the Platform API "
                "exposes only powerSwitch and cannot select the AI filter.",
    },
}


def load() -> dict:
    with _lock:
        if not STORE.exists():
            STORE.parent.mkdir(parents=True, exist_ok=True)
            atomic.write_text(STORE, json.dumps({"groups": DEFAULTS}, indent=2),
                             encoding="utf-8")
            return dict(DEFAULTS)
        return json.loads(STORE.read_text(encoding="utf-8")).get("groups", {})


def save(groups: dict):
    with _lock:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_text(STORE, json.dumps({"groups": groups}, indent=2),
                         encoding="utf-8")


def members(name: str) -> list[str]:
    """Device names in a group. Unknown group is an empty list, not an error."""
    return list(load().get(name, {}).get("devices") or [])


def put(name: str, devices: list[str], note: str = "") -> dict:
    groups = load()
    entry = {"devices": devices, "note": note or groups.get(name, {}).get("note", "")}
    groups[name] = entry
    save(groups)
    return entry


def delete(name: str) -> bool:
    groups = load()
    if name not in groups:
        return False
    groups.pop(name)
    save(groups)
    return True


def expand(target: str | list[str]) -> list[str]:
    """Resolve a device name, a group name, or a list of either, to devices.

    A group name wins over a device name if both exist, which is why groups are
    given underscore names and devices are not.
    """
    if isinstance(target, list):
        out = []
        for t in target:
            out.extend(expand(t))
        return list(dict.fromkeys(out))
    got = members(target)
    return got if got else [target]
