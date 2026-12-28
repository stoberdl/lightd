"""The living room TV owns its lights while it is on.

"i want a watcher on that tv. it can follow the theme but
only when off. otherwise dreamview."

This replaces the edge-triggered "Living room TV on -> DreamView" automation,
which had three holes: it fired nothing when lightd started with the TV
already on (a first sighting is never a transition), a Cast flap re-fired it,
and nothing handed the lights back to the theme when the TV went off.

Each TV in data/tvs.json with a "dreamview" block is watched on every
automation poll tick (5s):

  on for ON_AFTER seconds   -> DreamView on (also on lightd startup with the TV on)
  off for OFF_AFTER seconds -> DreamView off, and the TV's "holds" devices get
                               the current time-of-day theme

The mode is read back, retried every RETRY seconds while the TV is on until the
light confirms it, and checked once more CONFIRM_AFTER seconds later. After that
it is left alone, so a mode chosen by hand stays.

While the settled state is on, tvs.holds() keeps those devices out of every
theme and scheduled change. OFF_AFTER is long because Cast reports a few
seconds of off/unavailable between titles.
"""

import asyncio
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from . import tvs

ON_AFTER = 5
OFF_AFTER = 120
RETRY = 60
CONFIRM_AFTER = 45

_raw: dict[str, dict] = {}       # entity -> {"value", "since"}
_jobs: dict[str, asyncio.Task] = {}   # entity -> the running Bluetooth job


async def tick(tv_states: dict, runner, tzname: str):
    now = time.time()
    for entity, tv in tvs._load().items():
        if entity.startswith("_") or not isinstance(tv, dict) or not tv.get("dreamview"):
            continue
        value = (tv_states.get(entity) or {}).get("state")
        if value not in ("on", "off"):
            continue
        seen = _raw.get(entity)
        if not seen or seen["value"] != value:
            _raw[entity] = seen = {"value": value, "since": now}
        settled = tvs._settled.get(entity)
        if value == settled:
            continue
        if now - seen["since"] < (ON_AFTER if value == "on" else OFF_AFTER):
            continue
        tvs._settled[entity] = value
        if value == "on":
            await _dreamview(entity, tv, True, runner, settled)
        elif settled == "on":
            # A first sighting of "off" does nothing: whatever the lights are
            # doing was not caused by this TV.
            await _dreamview(entity, tv, False, runner, settled)
            from . import away
            if away.active():       # nobody home: its lights go off like the rest
                steps = [{"type": "command", "device": d, "action": "power", "value": False}
                         for d in tv.get("holds") or [] if d not in away._bedroom()]
                await runner({"type": "sequence", "steps": steps})
            else:
                await _follow_theme(entity, tv, tzname)


async def _dreamview(entity, tv, on: bool, runner, previous):
    from . import auth
    dv = tv["dreamview"]
    job = _jobs.pop(entity, None)
    if job and not job.done():
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    if on and dv.get("ble"):
        # In the background: Bluetooth takes seconds and the tick must not wait.
        _jobs[entity] = asyncio.create_task(_keep_video(entity, dv, previous))
    steps = [{"type": "command", "device": g, "action": "power", "value": on}
             for g in dv.get("groups", [])]
    steps += [{"type": "capability", "device": d, "instance": "dreamViewToggle",
               "value": on} for d in dv.get("toggles", [])]
    if on and dv.get("ble"):
        steps = [s for s in steps if s["type"] == "capability"]
    elif on:
        cycle = [{"type": "command", "device": g, "action": "power", "value": False}
                 for g in dv.get("groups", [])]
        if cycle:
            cycle.append({"type": "wait", "seconds": 4})
        steps = [{"type": "command", "device": d, "action": "power", "value": True}
                 for d in dv.get("power_on", [])] + cycle + steps
    try:
        result = await runner({"type": "sequence", "steps": steps})
        auth.audit(event="tv_watch", tv=entity, tv_state="on" if on else "off",
                   previous=previous, dreamview=on, summary=(result or {}).get("summary"))
    except Exception as e:
        auth.audit(event="tv_watch_failed", tv=entity, dreamview=on,
                   error=f"{type(e).__name__}: {e}")


async def _keep_video(entity, dv, previous):
    """Start video mode, and do not stop trying until the light confirms it."""
    from . import auth, dreamble
    address, style = dv["ble"], dv.get("style", "part_movie")
    while True:
        result = await dreamble.video_on(address, style)
        auth.audit(event="tv_video_mode", tv=entity, previous=previous, **result)
        if result["ok"]:
            break
        await asyncio.sleep(RETRY)
    await asyncio.sleep(CONFIRM_AFTER)
    try:
        now = await dreamble.read(address)
    except Exception as e:
        auth.audit(event="tv_video_check", tv=entity, error=f"{type(e).__name__}: {e}")
        return
    auth.audit(event="tv_video_check", tv=entity, **now)
    if not now["video"]:
        result = await dreamble.video_on(address, style)
        auth.audit(event="tv_video_mode", tv=entity, previous="lost", **result)


async def _follow_theme(entity, tv, tzname):
    """Give the TV's lights back to whatever the day cycle says right now."""
    from . import apply, auth, daycycle, themes
    devices = set(tv.get("holds") or [])
    try:
        choice = daycycle.pick(tzname=tzname)
        bright = choice["brightness"]
        # The night rules dim everything lit to 1% from 23:00 to 07:00 and
        # would not see this light come back, so match them here.
        from . import nightdim
        bright = nightdim.level(datetime.now(ZoneInfo(tzname)), bright)
        res = themes.resolve(choice["theme"], bright)
        res.steps = [s for s in res.steps if s.device in devices]
        # These lights were the TV's a moment ago; the hold that DreamView's own
        # changes left on them is not a person's choice, so it is overridden.
        result = await apply.run(res, power_on=bool(choice.get("power_on")),
                                 respect_holds=False)
        auth.audit(event="tv_watch", tv=entity, tv_state="off", followed=choice["theme"],
                   brightness=bright, devices=sorted(devices), summary=result.get("summary"))
    except Exception as e:
        auth.audit(event="tv_watch_failed", tv=entity, followed="theme",
                   error=f"{type(e).__name__}: {e}")
