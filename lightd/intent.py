"""What lightd last told each device to look like.

Home Assistant is the right source for *power* and *brightness*: it observes
them over the LAN and it is fast and correct. It is the wrong source for
colour, and quietly so.

`govee_light_local` speaks the Govee LAN protocol, which has no concept of a
scene. When lightd sends "Rainbow" it goes over the cloud API, the bulb obeys,
and Home Assistant never hears about it - so HA keeps reporting whatever colour
was last set *through HA*. Verified directly: a lamp physically running Rainbow
continued to report rgb 255,206,166 / 4000K, the value from an earlier white
apply, indefinitely.

Nothing can fix that reading. Govee does not report the running scene either
(the Platform API has no read for it), so there is no source of truth to fall
back on. What does exist is what lightd sent, and lightd is the only thing
issuing commands here besides a person at a wall switch.

So this records intent, and `/live` reports it *as* intent - clearly separated
from the observed fields - rather than letting a stale colour masquerade as

a reading. A card can then say "Rainbow, set 4 minutes ago" instead of showing
a confident and wrong hex.

Intent IS persisted, unlike holds' original reasoning might suggest. Restarting
lightd does not change what a bulb is running - the scene carries on - so
forgetting across a restart would throw away a true fact and leave every card
claiming a stale HA colour instead. What does invalidate it is somebody
changing the light by hand, and that is already detected: the override watcher
calls clear() when it notices a change lightd did not make.
"""

import json
import time
from pathlib import Path
from threading import Lock

from . import atomic, lazyfile

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "intent.json"

# device name -> what we last asked it to look like
_intent: dict[str, dict] = {}
_lock = Lock()
_loaded = False


def _load():
    global _loaded, _intent
    if _loaded:
        return
    _loaded = True
    if STORE.exists():
        try:
            _intent = json.loads(STORE.read_text(encoding="utf-8"))
        except Exception:
            _intent = {}


def _save():
    try:
        STORE.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(_intent, indent=2)
        lazyfile.soon("intent", lambda: atomic.write_text(STORE, text, encoding="utf-8"))
    except Exception:
        pass        # a lost record is not worth failing a light command over

# Instances that change how a light *looks*, as opposed to whether it is on or
# how bright. Only these are worth recording: power and brightness are read
# back accurately from HA and need no shadow copy.
APPEARANCE = {"lightScene", "diyScene", "snapshot", "colorRgb",
              "colorTemperatureK", "segmentedColorRgb", "musicMode"}

# The ones Home Assistant can both drive and observe. A colour set through HA
# is still readable from HA afterwards, so it does not poison the reading the
# way a scene does.
HA_OBSERVABLE = {"colorRgb", "colorTemperatureK"}


def note(device: str, instance: str, *, label: str = "", theme: str = "",
         rgb: list | None = None, kelvin: int | None = None,
         transport: str = ""):
    """Record what this device was just told to look like.

    `label` is the human name of a scene where there is one - that is the whole
    point, since it is the only description of the light's appearance that will
    exist anywhere once the command has gone out.
    """
    if instance not in APPEARANCE:
        return
    with _lock:
        _load()
        _intent[device] = {
            "instance": instance,
            "label": label or None,
            "theme": theme or None,
            "rgb": rgb,
            "kelvin": kelvin,
            "transport": transport or None,
            "at": time.time(),
            "stale": False,
            # A scene is invisible to Home Assistant; a colour set over HA is
            # not. This is what tells a client whether to trust the reading.
            "readable": instance in HA_OBSERVABLE and transport in ("ha", "lan"),
        }
        _save()


def clear(device: str):
    """Switched off. A dark light has no appearance to describe."""
    with _lock:
        _load()
        if _intent.pop(device, None) is not None:
            _save()


def mark_stale(device: str):
    """Somebody changed this light and it was not us.

    Deliberately not a clear(). The override watcher fires on *any* change it
    did not make, and the most common one by far is brightness - a night rule
    dimming to 1%, or someone reaching for a dimmer. That says nothing about
    which scene is running, and dropping the record made the light fall back
    to Home Assistant's stale colour, which is exactly the wrong answer.

    So the record is kept and flagged. "Fire, until something changed it" is
    both honest and more useful than a confident wrong hex.
    """
    with _lock:
        _load()
        entry = _intent.get(device)
        if entry and not entry.get("stale"):
            entry["stale"] = True
            _save()


def get(device: str) -> dict | None:
    with _lock:
        _load()
        entry = _intent.get(device)
        if not entry:
            return None
        out = dict(entry)
        out["age_seconds"] = round(time.time() - entry["at"], 1)
        out.pop("at", None)
        return out


def all_intents() -> dict[str, dict]:
    with _lock:
        _load()
        names = list(_intent)
    return {n: get(n) for n in names}
