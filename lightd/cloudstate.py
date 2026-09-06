"""Govee cloud state, polled in the background, for when Home Assistant is gone.

There are three ways to learn what a light is doing, and until now /live only
knew two. Home Assistant sees them over the LAN and is fast and correct, but
only while this machine is on the same network. lightd's own LAN bus is
switched off, because HA's integration owns those devices. And the Govee cloud
knows too - the lights talk to it over their own Wi-Fi at home, from wherever
this laptop happens to be.

So taking this laptop off the home network made every card read "no live
state", and the page said "Nothing is on" while the apartment was sitting there
lit. The lights had not gone anywhere; we had simply stopped asking the one
source that could still answer.

Why this is a poller and not a call inside /live: a cloud state read takes one
to three seconds, /live covers twenty devices, and /live promises to answer in
milliseconds without touching the network. So a sweep runs on a thread and
/live reads whatever the sweep last put in the cache, exactly as it already
does for the LAN bus.

Why it only runs when HA is down: the Govee Platform API has a daily request
budget, and spending it duplicating something Home Assistant already does
locally and instantly would be silly. Twenty devices every five minutes is
~5,800 requests a day if it ran flat out, which is inside the budget with room
to spare - and it normally runs not at all.
"""

import threading
import time

from .cloud import Govee

# Long, on purpose. This is the degraded path: five-minute-old truth beats an
# empty page, and the daily request budget is the thing being protected.
POLL_INTERVAL = 300.0

# A sweep is twenty sequential cloud reads and can take most of a minute, so a
# second one must not start on top of it.
_sweep_lock = threading.Lock()

_lock = threading.Lock()
_state: dict[str, dict] = {}      # device id -> {"raw": {...}, "at": epoch}
_last_sweep = 0.0
_last_error: str | None = None
_thread: threading.Thread | None = None
_needed = None                    # callable set by start(); "is HA not covering us?"


def get(device_id: str) -> dict | None:
    """The last cloud reading for one device, with its age."""
    with _lock:
        row = _state.get(device_id)
        if not row:
            return None
        return {"raw": dict(row["raw"]),
                "age_seconds": round(time.time() - row["at"], 1)}


def summary() -> dict:
    with _lock:
        n = len(_state)
    return {
        "running": bool(_thread and _thread.is_alive()),
        "polling": bool(_needed and _needed()),
        "devices": n,
        "last_sweep_seconds_ago": (round(time.time() - _last_sweep, 1)
                                   if _last_sweep else None),
        "error": _last_error,
        "poll_seconds": POLL_INTERVAL,
        "why": "Govee's cloud, used only while Home Assistant cannot be "
               "reached. Slower and coarser than HA - it sees power and "
               "brightness, and no more of the colour than anything else does.",
    }


def sweep(devices) -> int:
    """Read every device from the cloud. Returns how many answered.

    One failure does not end the sweep: unreachable lights are normal here -
    six of nineteen are on wall switches - and the whole point is to collect
    the ones that do answer.
    """
    global _last_sweep, _last_error
    if not _sweep_lock.acquire(blocking=False):
        return 0
    try:
        ok = 0
        try:
            with Govee() as g:
                for d in devices:
                    if d.get("virtual") or "cloud" not in d.get("transports", []):
                        continue
                    try:
                        raw = g.state(d["sku"], d["id"])
                    except Exception:
                        continue          # offline, or a wall switch is off
                    with _lock:
                        _state[d["id"]] = {"raw": raw, "at": time.time()}
                    ok += 1
            _last_error = None
        except Exception as e:
            # No API key, or no internet either. Either way there is nothing
            # more to try, and the cache keeps whatever it already had.
            _last_error = f"{type(e).__name__}: {e}"
        _last_sweep = time.time()
        return ok
    finally:
        _sweep_lock.release()


def _loop(load_devices):
    # A short wait first, so this never delays startup and so the HA poller has
    # had a chance to prove it is working before we decide it is not.
    time.sleep(20)
    while True:
        try:
            if _needed and _needed():
                sweep(load_devices())
        except Exception:
            pass          # a poller that dies takes the fallback with it
        time.sleep(POLL_INTERVAL if (_needed and _needed()) else 30.0)


def start(load_devices, needed):
    """Run the poller. `needed()` says whether HA is currently covering us."""
    global _thread, _needed
    _needed = needed
    if _thread and _thread.is_alive():
        return
    _thread = threading.Thread(target=_loop, args=(load_devices,),
                               name="cloudstate", daemon=True)
    _thread.start()
