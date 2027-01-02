"""Automations: triggers, conditions and actions, all evaluated on this host.

Everything runs here. Home Assistant supplies the facts - what the TV is doing,
whether a switch is on - and lightd decides what to do about them, because the
scenes, themes and day-cycle that make a decision worth anything only exist
here.

Three kinds of trigger:

    cron / interval / sun      the clock
    state                      an entity in HA changing, polled every few
                               seconds ("when the bedroom TV turns on")

Conditions are checked at fire time, so a state trigger and a time condition
compose: "when the TV turns on, *and* it is after sunset, dim the lamp."

Approval still exists, but the boundary moved. It was written when the least
trusted machine here was a VM anyone with tool access could rewrite. That VM
can no longer reach this service. What remains is the owner's own PC, which is
trusted exactly as much as this host is, so automations it creates arm
immediately - see TRUSTED_ORIGINS in api.py. The caps below still cannot be
raised by anyone.
"""

import asyncio
import json
import uuid
from datetime import datetime, time as dtime, timezone
from pathlib import Path
from threading import Lock
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "automations.json"

# Hard caps. No scope, token or request can raise these.
MAX_AUTOMATIONS = 40
MIN_INTERVAL_MINUTES = 1
MAX_CONDITIONS = 8

# How often HA is asked what changed. Below ~3s this is just noise on the
# network for no perceptible gain; a light reacting to the TV within 5 seconds
# reads as instant.
POLL_SECONDS = 5

# Govee devices with no LAN Control never reach Home Assistant, so they are
# polled through the cloud instead. That is a metered API and these are bulbs
# on wall switches, so two minutes is plenty - nobody flips a bathroom light
# expecting a scene in under five seconds.
DEVICE_POLL_SECONDS = 120

# The Bluetooth strips, checked for a state they did not get from us. There is
# one radio and a connection costs seconds, so this is deliberately the slowest
# watcher in the service: the event it exists to catch is somebody's hand on a
# physical switch, and a light correcting itself within three minutes of that is
# fine. Anything faster spends the radio that applies need.
BLE_POLL_SECONDS = 180

# Used for sunrise/sunset triggers. Your City, your area.
LATITUDE, LONGITUDE, TZNAME = 40.7128, -74.0060, "America/New_York"

_lock = Lock()
_scheduler: AsyncIOScheduler | None = None
_runner = None      # set by the API: async fn(action: dict) -> dict


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load() -> list[dict]:
    if not STORE.exists():
        return []
    return json.loads(STORE.read_text(encoding="utf-8")).get("automations", [])


def save(items: list[dict]):
    STORE.parent.mkdir(parents=True, exist_ok=True)
    # Written beside and swapped in, so a crash mid-write cannot lose the rules.
    tmp = STORE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"automations": items}, indent=2,
                              ensure_ascii=False), encoding="utf-8")
    tmp.replace(STORE)


def _record(auto_id: str, **fields):
    """Update one rule's bookkeeping against the file as it is now.

    An action can take half a minute. Saving the list read before it started
    undid any edit made meanwhile, such as switching the rule off.
    """
    items = load()
    for it in items:
        if it["id"] == auto_id:
            it.update(fields)
            save(items)
            return


# ----------------------------------------------------------------- validation

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _hour_list(hour) -> list[int] | str:
    """Normalise a cron hour to '*' or a list of ints. Raises on nonsense."""
    if hour == "*":
        return "*"
    if isinstance(hour, str) and "," in hour:
        hour = [h.strip() for h in hour.split(",")]
    if not isinstance(hour, list):
        hour = [hour]
    out = [int(h) for h in hour]
    if not out or any(not 0 <= h <= 23 for h in out):
        raise ValueError("hours must be 0-23")
    return sorted(set(out))


def _hours_ok(hour) -> bool:
    try:
        _hour_list(hour)
        return True
    except Exception:
        return False


def _bad_time(value) -> bool:
    try:
        h, m = str(value).split(":")
        return not (0 <= int(h) <= 23 and 0 <= int(m) <= 59)
    except Exception:
        return True


def check_conditions(conditions) -> list[str]:
    """Validate a condition list. Empty or absent is always valid."""
    problems = []
    if conditions in (None, []):
        return problems
    if not isinstance(conditions, list):
        return ["conditions must be a list"]
    if len(conditions) > MAX_CONDITIONS:
        problems.append(f"at most {MAX_CONDITIONS} conditions")

    for c in conditions:
        if not isinstance(c, dict):
            problems.append("each condition must be an object")
            continue
        ctype = c.get("type")
        if ctype == "state":
            if not c.get("entity"):
                problems.append("state condition needs an entity")
            if "is" not in c and "is_not" not in c:
                problems.append("state condition needs 'is' or 'is_not'")
        elif ctype == "numeric":
            if not c.get("entity"):
                problems.append("numeric condition needs an entity")
            if c.get("above") is None and c.get("below") is None:
                problems.append("numeric condition needs 'above' or 'below'")
        elif ctype == "time":
            for key in ("after", "before"):
                if c.get(key) is not None and _bad_time(c[key]):
                    problems.append(f"time condition {key} must be HH:MM")
            if c.get("after") is None and c.get("before") is None:
                problems.append("time condition needs 'after' or 'before'")
        elif ctype == "weekday":
            days = c.get("days")
            if not isinstance(days, list) or not days:
                problems.append(f"weekday condition needs days from {list(WEEKDAYS)}")
            elif set(d.lower() for d in days) - set(WEEKDAYS):
                problems.append(f"weekday days must be from {list(WEEKDAYS)}")
        elif ctype == "band":
            if not isinstance(c.get("bands"), list) or not c["bands"]:
                problems.append("band condition needs a list of day-cycle bands")
        elif ctype == "expr":
            from . import expr
            problems += [f"expr: {p}" for p in expr.check(c.get("expr", ""))]
        elif ctype == "weather":
            within = c.get("within_hours", 0)
            if not isinstance(within, (int, float)) or not (0 <= within <= 24):
                problems.append("weather within_hours must be 0-24")
            if c.get("is") is not None and not isinstance(c["is"], list):
                problems.append("weather 'is' must be a list of HA conditions")
        elif ctype == "any":
            # One level of OR. Deeper nesting buys expressiveness nobody asked
            # for and makes a condition impossible to read back in a UI.
            inner = c.get("conditions")
            if not isinstance(inner, list) or len(inner) < 2:
                problems.append("'any' needs a list of at least 2 conditions")
            elif any(i.get("type") == "any" for i in inner if isinstance(i, dict)):
                problems.append("'any' conditions cannot be nested inside each other")
            else:
                problems += check_conditions(inner)
        else:
            problems.append(
                f"unknown condition type {ctype!r}; use expr, state, numeric, "
                "time, weekday, band, weather or any"
            )
    return problems


def check(trigger: dict, action: dict, conditions=None) -> list[str]:
    problems = check_conditions(conditions)
    ttype = trigger.get("type")

    if ttype == "state":
        if not trigger.get("entity"):
            problems.append("state trigger needs an entity, e.g. "
                            "media_player.sony or light.bedroom")
        if trigger.get("to") is None and trigger.get("from") is None:
            problems.append("state trigger needs 'to' and/or 'from', e.g. "
                            "{'type':'state','entity':'media_player.sony',"
                            "'to':'on'}")
        held = trigger.get("for_seconds", 0)
        if not isinstance(held, int) or not (0 <= held <= 3600):
            problems.append("for_seconds must be an integer 0-3600")
    elif ttype == "interval":
        minutes = trigger.get("minutes")
        if not isinstance(minutes, int) or minutes < MIN_INTERVAL_MINUTES:
            problems.append(
                f"interval must be an integer >= {MIN_INTERVAL_MINUTES} minutes"
            )
    elif ttype == "any_state":
        if not trigger.get("domain"):
            problems.append("any_state trigger needs a domain, e.g. 'light'")
        if trigger.get("to") is None and trigger.get("from") is None:
            problems.append("any_state trigger needs 'to' and/or 'from'")
    elif ttype == "device":
        if not trigger.get("device"):
            problems.append("device trigger needs a device or group name")
        if trigger.get("to") not in ("on", "off", "offline", None):
            problems.append("device trigger 'to' must be on, off or offline")
        if trigger.get("to") is None and trigger.get("from") is None:
            problems.append("device trigger needs 'to' and/or 'from'")
    elif ttype == "cron":
        hour = trigger.get("hour", -1)
        # `hour` may be a single hour, "*", or several: [7,10,13] or "7,10,13".
        # Three-hourly schedules are the normal case here, and expressing one
        # as six separate automations made them impossible to read or edit.
        if not _hours_ok(hour):
            problems.append("cron needs hour 0-23, a list like [7,10,13], "
                            "or '*' for every hour")
        if not (0 <= int(trigger.get("minute", -1)) <= 59):
            problems.append("cron needs minute 0-59")
    elif ttype == "sun":
        if trigger.get("event") not in ("sunrise", "sunset", "dusk", "dawn"):
            problems.append("sun event must be sunrise, sunset, dusk or dawn")
        if abs(int(trigger.get("offset_min", 0))) > 180:
            problems.append("sun offset must be within +/- 180 minutes")
    else:
        problems.append(f"unknown trigger type {ttype!r}")

    atype = action.get("type")
    if atype == "theme":
        if not action.get("theme"):
            problems.append("theme action needs a theme id")
    elif atype == "rotate":
        names = action.get("themes")
        if not isinstance(names, list) or len(names) < 2:
            problems.append("rotate action needs a list of at least 2 theme ids")
    elif atype == "timeofday":
        try:
            from . import daycycle
            daycycle.load_bands()
        except Exception as e:
            problems.append(f"daycycle config unusable: {e}")
    elif atype == "command":
        if not action.get("device") or not action.get("action"):
            problems.append("command action needs device and action")
    elif atype == "ha":
        from . import ha
        service = action.get("service", "")
        if service.count(".") != 1:
            problems.append("ha action needs service as 'domain.service', "
                            "e.g. switch.turn_off or media_player.pause")
        else:
            domain = service.split(".", 1)[0]
            if domain not in ha.SERVICE_DOMAINS:
                problems.append(
                    f"domain {domain!r} is not one an automation may call; "
                    f"allowed: {sorted(ha.SERVICE_DOMAINS)}"
                )
        if not action.get("entity"):
            problems.append("ha action needs an entity")
    elif atype == "wait":
        secs = action.get("seconds")
        if not isinstance(secs, (int, float)) or not (0 < secs <= 300):
            problems.append("wait needs seconds 1-300")
    elif atype == "flag":
        if not action.get("name"):
            problems.append("flag action needs a name")
        ttl = action.get("ttl_minutes")
        if ttl is not None and not (0 < float(ttl) <= 44640):
            problems.append("flag ttl_minutes must be 1-44640 (31 days)")
    elif atype == "if":
        from . import expr
        problems += [f"if: {p}" for p in expr.check(action.get("expr", ""))]
        for branch in ("then", "else"):
            steps = action.get(branch) or []
            if not isinstance(steps, list):
                problems.append(f"if.{branch} must be a list of steps")
                continue
            for s in steps:
                problems += check({"type": "interval", "minutes": 60}, s)
        if not action.get("then") and not action.get("else"):
            problems.append("if needs 'then' and/or 'else'")
    elif atype == "capability":
        from . import caps
        if not action.get("device") or not action.get("instance"):
            problems.append("capability action needs device and instance")
        else:
            for name in __import__("lightd.groups", fromlist=["groups"]) \
                    .expand(action["device"]):
                dev = caps.find(name)
                if not dev:
                    problems.append(f"unknown device {name!r}")
                elif action["instance"] not in (dev.get("capability_spec") or {}):
                    problems.append(
                        f"{name!r} has no capability {action['instance']!r}; "
                        f"it exposes {sorted(dev.get('capability_spec') or {})}"
                    )
    elif atype == "dim_on_lights":
        pct = action.get("value")
        if not isinstance(pct, int) or not (1 <= pct <= 100):
            problems.append("dim_on_lights needs an integer value 1-100")
    elif atype == "sequence":
        steps = action.get("steps")
        if not isinstance(steps, list) or not steps:
            problems.append("sequence action needs a list of steps")
        elif len(steps) > 10:
            problems.append("a sequence may have at most 10 steps")
        elif any(s.get("type") == "sequence" for s in steps if isinstance(s, dict)):
            problems.append("a sequence cannot contain another sequence")
        else:
            for s in steps:
                problems += check({"type": "interval", "minutes": 60}, s)
    else:
        problems.append(f"unknown action type {atype!r}; use theme, rotate, "
                        "timeofday, command, capability, ha, dim_on_lights, "
                        "wait, flag, if or sequence - automations cannot call "
                        "external URLs")
    return problems


TRIGGER_TOKEN = "{{trigger}}"


def substitute(action: dict, because: dict | None) -> dict:
    """Replace {{trigger}} with the entity that fired this automation.

    This is what lets one rule cover every light in the flat: "when any light
    turns on after 11pm, set *that* light to 1%" needs to know which one, and
    naming them individually would mean seven near-identical automations that
    all have to be edited when a light is added.
    """
    entity = (because or {}).get("entity")
    if not entity:
        return action

    def walk(value):
        if isinstance(value, str):
            return value.replace(TRIGGER_TOKEN, entity)
        if isinstance(value, dict):
            return {k: walk(v) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return walk(action)


def create(name: str, trigger: dict, action: dict, created_by: str,
           actor: str | None, conditions=None) -> dict:
    problems = check(trigger, action, conditions)
    items = load()
    if len(items) >= MAX_AUTOMATIONS:
        problems.append(f"at the cap of {MAX_AUTOMATIONS} automations")
    if problems:
        raise ValueError(problems)

    item = {
        "id": uuid.uuid4().hex[:12],
        "name": name,
        "trigger": trigger,
        "conditions": conditions or [],
        "action": action,
        "status": "pending",        # armed by create_automation for trusted callers
        "enabled": True,
        "created_by": created_by,
        "actor": actor,
        "created": _now(),
        "last_run": None,
        "last_result": None,
    }
    items.append(item)
    save(items)
    return item


def update(auto_id: str, name: str | None = None, trigger: dict | None = None,
           action: dict | None = None, conditions=None) -> dict | None:
    """Edit an existing automation. Re-validates whatever changed.

    Passing conditions=[] clears them; omitting the field leaves them alone.
    """
    items = load()
    for it in items:
        if it["id"] != auto_id:
            continue
        new_trigger = trigger if trigger is not None else it["trigger"]
        new_action = action if action is not None else it["action"]
        new_conds = (conditions if conditions is not None
                     else it.get("conditions", []))
        problems = check(new_trigger, new_action, new_conds)
        if problems:
            raise ValueError(problems)
        if name is not None:
            it["name"] = name
        it["trigger"] = new_trigger
        it["action"] = new_action
        it["conditions"] = new_conds
        it["cursor"] = 0            # the rotation no longer means what it did
        _watch.pop(auto_id, None)   # its trigger may watch something else now
        save(items)
        _sync()
        return it
    return None


def get(auto_id: str) -> dict | None:
    return next((i for i in load() if i["id"] == auto_id), None)


def set_status(auto_id: str, status: str) -> dict | None:
    items = load()
    for it in items:
        if it["id"] == auto_id:
            it["status"] = status
            save(items)
            _sync()
            return it
    return None


def set_enabled(auto_id: str, enabled: bool) -> dict | None:
    items = load()
    for it in items:
        if it["id"] == auto_id:
            it["enabled"] = enabled
            save(items)
            _sync()
            return it
    return None


def delete(auto_id: str) -> bool:
    items = load()
    remaining = [i for i in items if i["id"] != auto_id]
    if len(remaining) == len(items):
        return False
    save(remaining)
    _sync()
    return True


def panic() -> int:
    """Disable everything at once."""
    items = load()
    for it in items:
        it["enabled"] = False
    save(items)
    _sync()
    return len(items)


# ------------------------------------------------------------------ conditions

def _in_window(now: dtime, after: str | None, before: str | None) -> bool:
    """True if `now` is inside the window, which may wrap past midnight.

    after=22:00 before=07:00 means the night, not the empty set - a window that
    could not cross midnight would be useless for exactly the automations
    people want at night.
    """
    def parse(v):
        h, m = str(v).split(":")
        return dtime(int(h), int(m))

    if after is not None and before is not None:
        a, b = parse(after), parse(before)
        return (a <= now < b) if a <= b else (now >= a or now < b)
    if after is not None:
        return now >= parse(after)
    return now < parse(before)


def evaluate(conditions, tzname: str = None) -> tuple[bool, list[dict]]:
    """Check every condition. Returns (all passed, per-condition detail).

    A condition that cannot be evaluated - HA unreachable, entity missing -
    counts as failed. An automation whose preconditions are unknown must not
    run; silently treating "I don't know" as "yes" is how a light ends up on
    at 4am because a network blip made a condition unreadable.
    """
    from . import ha

    tz = ZoneInfo(tzname or TZNAME)
    now = datetime.now(tz)
    detail = []

    for c in conditions or []:
        ctype = c.get("type")
        passed, why = False, None
        try:
            if ctype == "state":
                actual = ha.state_of(c["entity"])
                if actual is None:
                    why = "entity unknown to Home Assistant"
                elif "is" in c:
                    passed = actual == str(c["is"])
                else:
                    passed = actual != str(c["is_not"])
                why = why or f"is {actual!r}"

            elif ctype == "numeric":
                raw = ha.state_of(c["entity"])
                if c.get("attribute"):
                    raw = ha.attr_of(c["entity"], c["attribute"])
                try:
                    value = float(raw)
                except (TypeError, ValueError):
                    why = f"{raw!r} is not a number"
                else:
                    passed = True
                    if c.get("above") is not None:
                        passed = passed and value > float(c["above"])
                    if c.get("below") is not None:
                        passed = passed and value < float(c["below"])
                    why = f"is {value}"

            elif ctype == "time":
                passed = _in_window(now.time(), c.get("after"), c.get("before"))
                why = f"local time is {now:%H:%M}"

            elif ctype == "weekday":
                today = WEEKDAYS[now.weekday()]
                passed = today in [d.lower() for d in c["days"]]
                why = f"today is {today}"

            elif ctype == "band":
                from . import daycycle
                band = daycycle.pick(tzname=tzname or TZNAME)["band"]
                passed = band in c["bands"]
                why = f"current band is {band!r}"

            elif ctype == "expr":
                from . import expr
                got = expr.evaluate(c["expr"])
                passed = bool(got.get("truthy"))
                why = (f"{c['expr']} -> {got.get('value')!r}"
                       if got["ok"] else got.get("error"))

            elif ctype == "weather":
                from . import weather
                within = float(c.get("within_hours", 0))
                wanted = c.get("is")
                if wanted:
                    # An explicit condition list is checked against right now
                    # only; "has it been X for a while" is not a question the
                    # HA weather entity can answer.
                    passed = weather.summary()["condition"] in wanted
                    why = f"weather is {weather.summary()['condition']!r}"
                elif within:
                    # The useful form. Rain that stopped an hour ago should
                    # still count, or a passing shower flips the apartment back
                    # and forth.
                    passed = (weather.rained_within(within)
                              or weather.rain_expected_within(within))
                    hrs = weather.summary()["hours_since_rain"]
                    why = (f"last rain {hrs}h ago" if hrs is not None
                           else "no rain on record")
                else:
                    passed = weather.raining_now()
                    why = f"weather is {weather.summary()['condition']!r}"
                if c.get("negate"):
                    passed, why = not passed, why + " (negated)"

            elif ctype == "any":
                inner_ok, inner_detail = evaluate(c["conditions"], tzname)
                passed = any(d["passed"] for d in inner_detail)
                why = f"{sum(d['passed'] for d in inner_detail)} of "\
                      f"{len(inner_detail)} matched"
        except Exception as e:
            passed, why = False, f"{type(e).__name__}: {e}"

        detail.append({"condition": c, "passed": passed, "why": why})

    return all(d["passed"] for d in detail), detail


# -------------------------------------------------------------- state watching
# APScheduler handles the clock. Nothing handles "the TV turned on", so one
# job polls Home Assistant and fires state triggers itself.
#
# _watch remembers, per automation, what the entity was last seen doing and
# when it started doing it. It is deliberately in memory: after a restart every
# watcher re-baselines rather than firing, so a reboot cannot replay this
# morning's transitions into tonight.

_watch: dict[str, dict] = {}


WATCHED_TRIGGERS = ("state", "any_state")


def _state_tick_targets() -> list[dict]:
    return [i for i in load()
            if i["trigger"].get("type") in WATCHED_TRIGGERS
            and i["status"] == "approved" and i["enabled"]]


def _device_tick_targets() -> list[dict]:
    return [i for i in load()
            if i["trigger"].get("type") == "device"
            and i["status"] == "approved" and i["enabled"]]


def _state_is(value, want) -> bool:
    if want is None:
        return True
    if isinstance(want, (list, tuple, set)):
        return value in {str(w) for w in want}
    return value == str(want)


async def _check_transition(key: str, auto_id: str, spec: dict, entity: str,
                            current, now: float):
    """Shared transition logic for every kind of watcher.

    `key` scopes the memory: a per-automation key for a single-entity watcher,
    a per-automation-per-entity key when one automation watches many.
    """
    seen = _watch.get(key)

    if seen is None or seen.get("entity") != entity:
        # First sight. Record where it is and fire nothing - whatever happened
        # before we looked is not ours to react to.
        _watch[key] = {"entity": entity, "value": current, "since": now,
                       "armed": False}
        return

    if current != seen["value"]:
        # "to"/"from" may each be one state or a list of them. A TV that is on
        # reports playing/paused/idle, never "on", so "TV turned on" has to be
        # {"from": ["off","unavailable"], "to": ["on","idle","playing",...]}.
        matches = (_state_is(current, spec.get("to"))
                   and _state_is(seen["value"], spec.get("from")))
        _watch[key] = {"entity": entity, "value": current, "since": now,
                       "armed": matches, "previous": seen["value"]}
        seen = _watch[key]
    elif not seen.get("armed"):
        return

    # A matching transition is pending. Hold it until the entity has stayed put
    # for for_seconds, so "TV on for 30s" ignores channel surfing.
    wait = int(spec.get("for_seconds", 0))
    if seen.get("armed") and now - seen["since"] >= wait:
        _watch[key]["armed"] = False
        _fire_soon(auto_id, {
            "entity": entity,
            "from": seen.get("previous"),
            "to": current,
            "held_seconds": round(now - seen["since"], 1),
        })


# Rules set off by a watcher run one after another, in order, but not inside the
# watcher: an apply takes up to a minute and nothing was being watched meanwhile.
_firing = asyncio.Lock()
_running: set = set()


def _fire_soon(auto_id: str, because: dict):
    async def go():
        async with _firing:
            await _fire(auto_id, because=because)
    t = asyncio.create_task(go())
    _running.add(t)
    t.add_done_callback(_running.discard)


TV_OFF_AFTER = 60
_tv_steady: dict[str, dict] = {}


def _steady_tvs(tv_states: dict, now: float) -> dict:
    out = {}
    for entity, e in tv_states.items():
        value = e.get("state")
        seen = _tv_steady.setdefault(entity, {"value": value, "off_since": None})
        if value == "on":
            seen.update(value="on", off_since=None)
        elif seen["value"] == "on":
            seen["off_since"] = seen["off_since"] or now
            if now - seen["off_since"] >= TV_OFF_AFTER:
                seen.update(value=value, off_since=None)
        else:
            seen["value"] = value
        out[entity] = {**e, "state": seen["value"]}
    return out


async def _poll_states():
    """One pass over every armed HA-backed trigger. Runs every POLL_SECONDS."""
    from . import ha, overrides, weather

    items = _state_tick_targets()
    states = await asyncio.to_thread(ha.states, True)

    from . import tvs, tvwatch
    tv_states = {}
    try:
        tv_states = await tvs.states(states or {})
        await tvwatch.tick(tv_states, _runner, TZNAME)
    except Exception:
        pass
    now = datetime.now(timezone.utc).timestamp()
    tv_states = _steady_tvs(tv_states, now)
    if not states:
        # HA unreachable. The TVs are asked directly, so their rules still work.
        items = [i for i in items if i["trigger"].get("entity") in tv_states]
    states = {**states, **tv_states}

    # Weather is read on the same tick rather than on its own timer. It costs
    # nothing extra - it is already in the states payload - and it is what
    # gives `weather` conditions their memory of when it last rained.
    wx = states.get(weather.ENTITY)
    if wx:
        weather.observe(wx.get("state"))

    # Notice lights changed by anything other than lightd, and hold the
    # schedule off them. This is the whole point of the override system, and
    # this poller is the only thing here that watches state continuously.
    _note_manual_changes(states, overrides)

    for item in items:
        spec = item["trigger"]
        if spec["type"] == "state":
            entity = spec["entity"]
            e = states.get(entity)
            await _check_transition(item["id"], item["id"], spec, entity,
                                    e.get("state") if e else None, now)
        else:
            # any_state: one automation covering a whole domain, so a rule
            # written once keeps applying to lights added later.
            prefix = f"{spec['domain']}."
            exclude = set(spec.get("exclude") or [])
            for entity, e in states.items():
                if not entity.startswith(prefix) or entity in exclude:
                    continue
                await _check_transition(f"{item['id']}::{entity}", item["id"],
                                        spec, entity, e.get("state"), now)


# Lights lightd knows about, remembered between ticks so a change can be
# spotted. Separate from _watch, which belongs to automations.
_last_light_state: dict[str, str] = {}

# Last seen on/off/offline for each bulb, for the observation log and for
# expression conditions asking about a device Home Assistant cannot see.
_observed: dict[str, str] = {}
_observed_at: dict[str, float] = {}


def _observed_age(name: str) -> float | None:
    """Seconds since the cloud watcher last read this device."""
    at = _observed_at.get(name)
    return round(datetime.now(timezone.utc).timestamp() - at, 1) if at else None


def _note_manual_changes(states: dict, overrides):
    """Hold any light that changed without lightd having asked it to."""
    from . import ha, registry

    entities = ha.known_map()
    if not entities:
        return
    by_entity = {}
    names = {d["id"]: d["name"] for d in registry.load()["devices"]}
    for gid, entity in entities.items():
        if gid in names:
            by_entity[entity] = names[gid]

    for entity, device in by_entity.items():
        e = states.get(entity)
        if not e or e.get("state") not in ("on", "off"):
            # Out of reach. Whatever it looks like when it returns is news, not
            # a person's change, so forget the old picture.
            _last_light_state.pop(entity, None)
            continue
        # Brightness matters as much as power: setting a lamp to plain white
        # at 40% is exactly the override this has to notice.
        attrs = e.get("attributes") or {}
        fingerprint = f"{e.get('state')}/{attrs.get('brightness')}/" \
                      f"{attrs.get('color_temp_kelvin')}/{attrs.get('rgb_color')}"
        previous = _last_light_state.get(entity)
        _last_light_state[entity] = fingerprint
        if previous is None or previous == fingerprint:
            continue
        overrides.note_manual(device, f"changed outside lightd ({e.get('state')})")


OBSERVE_GROUP = "bulbs"
OBSERVATIONS = ROOT / "config" / "bulb_observations.json"


def _observe(name: str, previous: str, current: str):
    """Record a bulb going on or off, so the bathroom group identifies itself.

    Which three bulbs are in the bathroom is not knowable from the Govee names
    - some were moved between rooms without being renamed - and the answer
    cannot be looked up anywhere. But bulbs on the same wall switch come online
    together, so a few days of transitions makes the grouping obvious without
    anyone having to stand in the bathroom naming lights.

    Append-only and tiny. Delete the file to stop caring.
    """
    try:
        log = (json.loads(OBSERVATIONS.read_text(encoding="utf-8"))
               if OBSERVATIONS.exists() else {"observations": []})
        log["observations"].append({
            "ts": _now(), "device": name, "from": previous, "to": current,
        })
        log["observations"] = log["observations"][-500:]
        atomic.write_text(OBSERVATIONS, json.dumps(log, indent=2), encoding="utf-8")
    except Exception:
        pass        # observation is a convenience; never let it break a tick


def observed_groups(window_seconds: int = 180) -> list[dict]:
    """Bulbs that came on together, clustered by time.

    Bulbs sharing a wall switch transition within seconds of each other, so a
    cluster is a strong hint at a physical group.
    """
    if not OBSERVATIONS.exists():
        return []
    log = json.loads(OBSERVATIONS.read_text(encoding="utf-8"))
    turned_on = [o for o in log.get("observations", []) if o["to"] == "on"]

    clusters: list[dict] = []
    for o in turned_on:
        when = datetime.fromisoformat(o["ts"]).timestamp()
        for c in clusters:
            if abs(c["at"] - when) <= window_seconds:
                if o["device"] not in c["devices"]:
                    c["devices"].append(o["device"])
                break
        else:
            clusters.append({"at": when, "when": o["ts"],
                             "devices": [o["device"]]})
    return [{"when": c["when"], "devices": sorted(c["devices"])}
            for c in clusters if len(c["devices"]) > 1]


async def _poll_ble():
    """Put a Bluetooth strip back the way it was after a physical power cycle.

    These strips have an inline switch on the controller, downstream of the
    radio. lightd cannot see it - the controller answers Bluetooth either way -
    but it can see the aftermath: throwing that switch wipes the strip's state
    and it returns at the firmware default, 100% and 4000K, discarding whatever
    theme was running. So the light comes back bright and cold hours after
    anyone chose that, and no apply is due until the next band.

    The rule is deliberately narrow. Only a readback that is EXACTLY the
    power-on default, and only when that is not what lightd last asked for, is
    treated as a reset. Any other value is somebody making a choice - the Govee
    app, the remote - and is left alone, as is a device on hold.
    """
    from . import ble as ble_mod
    from . import overrides, registry
    from .ble import GoveeBLE

    for dev in registry.load()["devices"]:
        addr = dev.get("address")
        if not addr or "ble" not in dev.get("transports", []):
            continue
        want = ble_mod.asserted(addr)
        if not want or not want.get("power"):
            continue                      # never set, or last told to be off
        if ble_mod.recently_failed(addr):
            continue
        if overrides.held(dev["name"]):
            continue                      # changed by hand; leave it be

        try:
            if True:
                async with GoveeBLE(addr) as light:
                    state = await light.state()
                    if not state:
                        continue
                    if not ble_mod.looks_default(state):
                        continue
                    same = (state.get("brightness_pct") == want.get("brightness_pct")
                            and state.get("kelvin") == want.get("kelvin"))
                    if same:
                        continue          # the default IS the theme; nothing to do
                    await light.power(True)
                    if want.get("brightness_pct"):
                        await light.brightness(int(want["brightness_pct"]))
                    if want.get("kelvin"):
                        await light.kelvin(int(want["kelvin"]))
                    after = await light.state()
            ble_mod.note_success(addr)
            ble_mod.note_restored(dev["name"], want, after)
        except Exception:
            ble_mod.note_failure(addr)


async def _poll_devices():
    """Watch Govee devices Home Assistant cannot see.

    The bathroom and kitchen bulbs have no LAN Control, so they never appear in
    Home Assistant and the fast poller above is blind to them. They are also
    the ones on wall switches, which means "someone turned the light on" is
    exactly the event worth reacting to. The only way to see it is to ask
    Govee's cloud, so this does - slowly, because it is a metered API and a
    bulb on a wall switch does not need five-second resolution.
    """
    from . import groups, registry
    from .cloud import Govee

    items = _device_tick_targets()

    wanted: dict[str, list[dict]] = {}
    for item in items:
        for name in groups.expand(item["trigger"]["device"]):
            wanted.setdefault(name, []).append(item)

    # Also watch every bulb, whether or not a rule wants it, purely to record
    # which ones come on together. Polling the union costs nothing extra for
    # the ones already being watched.
    for name in groups.members(OBSERVE_GROUP):
        wanted.setdefault(name, [])

    if not wanted:
        return

    by_name = {d["name"]: d for d in registry.load()["devices"]}
    now = datetime.now(timezone.utc).timestamp()

    def read_all():
        from . import cloudstate
        got = {}
        with Govee() as g:
            for name in wanted:
                dev = by_name.get(name)
                if not dev:
                    continue
                try:
                    got[name] = g.state(dev["sku"], dev["id"])
                    cloudstate.put(dev["id"], got[name])
                except Exception:
                    continue
        return got

    # In a thread: seven cloud reads in the event loop froze everything else.
    readings = await asyncio.to_thread(read_all)
    if True:
        for name, st in readings.items():
            watchers = wanted[name]
            # A bulb on a wall switch reports offline when the switch is off,
            # so "offline -> on" is the transition that means someone walked in
            # and flipped it. Modelling offline as a third state rather than as
            # an error is what makes that expressible.
            if not st.get("online"):
                current = "offline"
            else:
                current = "on" if st.get("powerSwitch") == 1 else "off"

            # Record the transition once per device, independently of whether
            # any automation is watching it.
            seen = _observed.get(name)
            _observed[name] = current
            _observed_at[name] = now
            if seen is not None and seen != current:
                _observe(name, seen, current)

            if seen == "offline" and current == "on":
                from . import nightdim
                nightdim.forget(name)
                if not watchers:        # a rule of its own beats the day's theme
                    await _catch_up(name)

            for item in watchers:
                await _check_transition(f"{item['id']}::{name}", item["id"],
                                        item["trigger"], name, current, now)


_looking = asyncio.Lock()


async def _poll_devices_once():
    async with _looking:
        await _poll_devices()


async def _poll_presence():
    """A bulb a rule waits for got its power back: ask the cloud now, not in two minutes."""
    from . import groups, presence, registry
    ids = {d["name"]: d["id"] for d in registry.load()["devices"]}
    names = {n for i in _device_tick_targets() for n in groups.expand(i["trigger"]["device"])}
    back = await presence.returned([ids[n] for n in names if n in ids])
    if not back:
        return
    by_id = {v: k for k, v in ids.items()}
    waiting = {by_id[i] for i in back}

    async def look():
        # The cloud learns of it a little after the network does.
        for wait in (1, 3, 5, 8):
            await asyncio.sleep(wait)
            await _poll_devices_once()
            if all(_observed.get(n) == "on" for n in waiting):
                return
    t = asyncio.create_task(look())
    _running.add(t)
    t.add_done_callback(_running.discard)


async def _catch_up(name: str):
    from . import apply, away, nightdim
    if away.active():
        return                  # the lights are off because nobody is home
    now = datetime.now(ZoneInfo(TZNAME))
    try:
        await apply.catch_up(name, nightdim.LEVEL if nightdim.active(now) else None)
    except Exception:
        pass


# ----------------------------------------------------------------- the night

_ble_seen: dict[str, dict] = {}      # Bluetooth strip -> last reading
_ble_next: dict[str, float] = {}
BLE_NIGHT_SECONDS = 600


async def _poll_night():
    """Keep every lit light at 1% through the night. See nightdim.py."""
    from . import auth, cloudstate, ha, lan, nightdim, registry, turns, tvs
    from .ble import GoveeBLE
    from .cloud import Govee

    now = datetime.now(ZoneInfo(TZNAME))
    if not nightdim.active(now):
        await nightdim.tick(now, {}, None, None)
        return
    lights = {d["name"]: d for d in registry.load()["devices"]
              if not d["virtual"] and ("ble" in d["transports"]
                                       or "brightness" in (d.get("capability_spec") or {}))}
    entities, states = ha.entity_map(), ha.states()
    cloud = [d for d in lights.values()
             if "cloud" in d["transports"] and d["id"] not in entities]
    await asyncio.to_thread(cloudstate.read, cloud, 110)

    readings, clock = {}, datetime.now(timezone.utc).timestamp()
    for name, d in lights.items():
        near = lan.bus.state(d["id"])
        if near:
            readings[name] = {"power": bool(near.get("onOff")), "brightness": near.get("brightness"),
                              "at": near["_seen"]}
        elif d["id"] in entities:
            e = states.get(entities[d["id"]]) or {}
            raw = (e.get("attributes") or {}).get("brightness")
            readings[name] = {"power": {"on": True, "off": False}.get(e.get("state")),
                              "brightness": round(int(raw) * 100 / 255) if raw is not None else None,
                              "at": clock}
        elif "ble" in d["transports"]:
            if clock >= _ble_next.get(name, 0):
                _ble_next[name] = clock + BLE_NIGHT_SECONDS
                try:
                    async with GoveeBLE(d["address"]) as light:
                        st = await light.state()
                    _ble_seen[name] = {"power": st.get("power"), "brightness": st.get("brightness_pct"),
                                       "at": datetime.now(timezone.utc).timestamp()}
                except Exception:
                    _ble_seen.pop(name, None)
            if name in _ble_seen:
                readings[name] = _ble_seen[name]
        else:
            row = cloudstate.get(d["id"])
            if row:
                raw = row["raw"]
                readings[name] = {"power": bool(raw.get("online")) and raw.get("powerSwitch") == 1,
                                  "brightness": raw.get("brightness"),
                                  "at": clock - row["age_seconds"]}

    async def send(name, pct):
        from . import overrides
        d = lights[name]
        overrides.record_command(name)
        turn = turns.claim({name: {"level": pct}})
        if "ble" in d["transports"]:
            async with GoveeBLE(d["address"]) as light:
                await light.brightness(pct)
            _ble_next[name] = 0            # read it back on the next tick
            return
        if d["id"] in entities and await asyncio.to_thread(ha.turn_on, entities[d["id"]], pct):
            return

        def go():
            with turns.lane(name), Govee() as g:
                if turns.owns(name, "level", turn) and not lan.bus.put(d["id"], pct=pct):
                    g.brightness(d["sku"], d["id"], pct)
        await asyncio.to_thread(go)

    for event in await nightdim.tick(now, readings, send, tvs.holds):
        auth.audit(event="night_dim", **event)


# ------------------------------------------------------------------ scheduling

def _trigger_for(spec: dict):
    if spec["type"] == "interval":
        return IntervalTrigger(minutes=int(spec["minutes"]))
    if spec["type"] == "cron":
        hours = _hour_list(spec["hour"])
        hour = "*" if hours == "*" else ",".join(str(h) for h in hours)
        return CronTrigger(hour=hour, minute=int(spec["minute"]), timezone=TZNAME)
    if spec["type"] == "sun":
        # Recomputed daily by a cron tick; astral resolves the actual time.
        from astral import LocationInfo
        from astral.sun import sun
        loc = LocationInfo(latitude=LATITUDE, longitude=LONGITUDE)
        times = sun(loc.observer, date=datetime.now().date(), tzinfo=TZNAME)
        when = times[spec["event"] if spec["event"] in times else "sunset"]
        offset = int(spec.get("offset_min", 0))
        minute = (when.minute + offset) % 60
        hour = (when.hour + (when.minute + offset) // 60) % 24
        return CronTrigger(hour=hour, minute=minute, timezone=TZNAME)
    raise ValueError(spec["type"])


def _bedroom_skip(because: dict | None) -> list:
    """Bedroom lights an unattended theme must leave alone; see config/bedroom_only.json.

    The bedroom TV coming on is the one trigger that means someone is in there."""
    if "bedroom_tv" in str((because or {}).get("entity")) or (because or {}).get("entity") == "tv.bedroom":
        return []
    try:
        path = Path(__file__).resolve().parent.parent / "config" / "bedroom_only.json"
        return list(json.loads(path.read_text(encoding="utf-8"))["devices"])
    except Exception:
        return ["Kitchen light 2", "TV Light Bars"]


async def _fire(auto_id: str, because: dict | None = None):
    items = load()
    item = next((i for i in items if i["id"] == auto_id), None)
    if not item or item["status"] != "approved" or not item["enabled"]:
        return

    # Nobody home: the clock may not switch lights on in an empty apartment. Coming
    # back applies the day's theme (away.py). A TV or wall switch still counts, since
    # that means a person.
    from . import away
    if item["trigger"].get("type") in ("cron", "sun", "interval") \
            and item["action"].get("type") != "flag" and away.active():
        from . import auth
        _record(auto_id, last_run=_now(), last_result={"ok": True, "skipped": "nobody home"})
        auth.audit(event="automation_skipped", automation=auto_id, name=item["name"], why="nobody home")
        return

    # Conditions gate the action, not the trigger: the automation still counts
    # as having been considered, and the reason it did nothing is recorded.
    # Without that, a conditional automation that never runs is indistinguishable
    # from one that is broken.
    passed, detail = evaluate(item.get("conditions"))
    if not passed:
        from . import auth
        blocked = [d for d in detail if not d["passed"]]
        _record(auto_id, last_run=_now(),
                last_result={"ok": True, "skipped": "conditions not met",
                             "blocked_by": blocked, "trigger": because})
        auth.audit(event="automation_skipped", automation=auto_id,
                   name=item["name"], blocked_by=blocked, trigger=because)
        return

    action = item["action"]
    chosen = None
    band = None

    if action["type"] == "rotate":
        # Advance the cursor first, so a failing theme cannot wedge the
        # rotation on one entry forever.
        names = action["themes"]
        cursor = int(item.get("cursor", 0)) % len(names)
        chosen = names[cursor]
        item["cursor"] = (cursor + 1) % len(names)
        action = {"type": "theme", "theme": chosen}

    elif action["type"] == "timeofday":
        from . import daycycle
        choice = daycycle.pick(tzname=TZNAME)
        chosen, band = choice["theme"], choice["band"]
        # The automation may force power_on regardless of what the band says,
        # which is how "wake the place up when the bedroom TV comes on" reuses
        # the current theme instead of hardcoding one.
        action = {"type": "theme", "theme": chosen,
                  "brightness": action.get("brightness", choice["brightness"]),
                  "power_on": action.get("power_on",
                                         choice.get("power_on", False)),
                  "off": choice.get("off")}

    if action["type"] == "theme":
        action = {**action, "skip": _bedroom_skip(because)}

    action = substitute(action, because)

    # Automations bypass the API layer, so they must record their own audit
    # entry - otherwise the log only shows what a human or the bot asked for
    # and is silent about everything that ran unattended.
    from . import auth

    try:
        result = await _runner(action)
        item["last_result"] = {"ok": True, "theme": chosen, "band": band,
                               "brightness": action.get("brightness"),
                               "trigger": because,
                               "summary": result.get("summary")}
        auth.audit(event="automation_fired", automation=auto_id,
                   name=item["name"], theme=chosen or action.get("theme"),
                   band=band, brightness=action.get("brightness"),
                   trigger=because, summary=result.get("summary"),
                   failed=[(f"{r.get('device')}: {r.get('error') or r.get('why') or '?'}"[:160] if isinstance(r, dict)
                            else str(r)[:160]) for r in (result.get("failed") or [])])
    except Exception as e:
        item["last_result"] = {"ok": False, "theme": chosen, "band": band,
                               "trigger": because,
                               "error": f"{type(e).__name__}: {e}"}
        auth.audit(event="automation_failed", automation=auto_id,
                   name=item["name"], theme=chosen, band=band,
                   trigger=because, error=f"{type(e).__name__}: {e}")
    done = {"last_run": _now(), "last_result": item["last_result"]}
    if "cursor" in item:
        done["cursor"] = item["cursor"]
    _record(auto_id, **done)


def _sync():
    """Rebuild the schedule from the store. Only approved+enabled items run.

    State triggers get no job here - they are driven by the poller instead -
    but their watchers are pruned so a disabled automation stops holding a
    stale baseline it would otherwise fire against when re-enabled.
    """
    if _scheduler is None:
        return
    live_watchers = set()
    for job in _scheduler.get_jobs():
        if not job.id.startswith("__"):
            _scheduler.remove_job(job.id)

    for it in load():
        if it["status"] != "approved" or not it["enabled"]:
            continue
        if it["trigger"].get("type") in WATCHED_TRIGGERS + ("device",):
            live_watchers.add(it["id"])
            continue
        try:
            _scheduler.add_job(_fire, _trigger_for(it["trigger"]),
                               args=[it["id"]], id=it["id"],
                               replace_existing=True, misfire_grace_time=300)
        except Exception:
            continue

    # Watcher keys are either "<id>" or "<id>::<entity>", so compare on the id.
    for key in [k for k in _watch if k.split("::")[0] not in live_watchers]:
        _watch.pop(key, None)


def start(runner):
    global _scheduler, _runner
    _runner = runner
    _scheduler = AsyncIOScheduler(timezone=TZNAME)
    _scheduler.start()
    # Sun triggers drift daily, so rebuild the schedule each morning.
    _scheduler.add_job(_sync, CronTrigger(hour=3, minute=15, timezone=TZNAME),
                       id="__resync", replace_existing=True)
    # The state watcher. One job for every state trigger, not one each, so
    # twenty conditional automations still cost one HA request per tick.
    _scheduler.add_job(_poll_states, IntervalTrigger(seconds=POLL_SECONDS),
                       id="__watch", replace_existing=True,
                       max_instances=1, coalesce=True)
    # The slow watcher, for Govee devices Home Assistant cannot see.
    _scheduler.add_job(_poll_devices_once,
                       IntervalTrigger(seconds=DEVICE_POLL_SECONDS),
                       id="__watch_devices", replace_existing=True,
                       max_instances=1, coalesce=True)
    _scheduler.add_job(_poll_presence, IntervalTrigger(seconds=3),
                       id="__presence", replace_existing=True,
                       max_instances=1, coalesce=True)
    from . import away
    _scheduler.add_job(away.tick, IntervalTrigger(seconds=away.TICK), args=[_runner, TZNAME],
                       id="__away", replace_existing=True,
                       max_instances=1, coalesce=True)
    _scheduler.add_job(_poll_night, IntervalTrigger(seconds=20),
                       id="__night", replace_existing=True,
                       max_instances=1, coalesce=True)
    # The slowest watcher: Bluetooth strips that lost their theme to a physical
    # power cycle. max_instances=1 matters more here than anywhere else - a
    # second copy would sit blocked on the radio lock behind the first.
    _scheduler.add_job(_poll_ble, IntervalTrigger(seconds=BLE_POLL_SECONDS),
                       id="__watch_ble", replace_existing=True,
                       max_instances=1, coalesce=True)
    _sync()
    return _scheduler


def jobs() -> list[dict]:
    """What is actually armed right now, clock-driven and state-driven both."""
    out = []
    if _scheduler is not None:
        out += [{"id": j.id, "next_run": str(j.next_run_time)}
                for j in _scheduler.get_jobs() if not j.id.startswith("__")]

    for it in _state_tick_targets():
        spec = it["trigger"]
        if spec["type"] == "state":
            seen = _watch.get(it["id"], {})
            out.append({
                "id": it["id"],
                "watching": spec["entity"],
                "currently": seen.get("value", "not yet read"),
                "next_run": "when it changes",
            })
        else:
            live = {k.split("::", 1)[1]: v.get("value")
                    for k, v in _watch.items() if k.startswith(it["id"] + "::")}
            out.append({
                "id": it["id"],
                "watching": f"every {spec['domain']}.* entity",
                "currently": live or "not yet read",
                "next_run": "when any of them changes",
            })

    from . import groups
    for it in _device_tick_targets():
        names = groups.expand(it["trigger"]["device"])
        live = {k.split("::", 1)[1]: v.get("value")
                for k, v in _watch.items() if k.startswith(it["id"] + "::")}
        out.append({
            "id": it["id"],
            "watching": names,
            "currently": live or "not yet read",
            "poll_seconds": DEVICE_POLL_SECONDS,
            "next_run": "when one of them changes",
        })
    return out
