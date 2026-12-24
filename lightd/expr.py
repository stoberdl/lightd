"""Conditions written as expressions, evaluated safely on this host.

Every new kind of condition so far has meant a new declarative type and a code
change here: `state`, then `numeric`, then `time`, then `weekday`, then `band`,
then `weather`. That does not scale, and it means the agent on the main PC can
only ever express ideas somebody already anticipated.

An expression closes that. The main PC writes the logic as a string:

    tv('bedroom') == 'on' and hour() >= 17 and not held('Bedroom Lamp')
    rained_within(3) or forecast_rain(3)
    weekend() and hour() < 2
    brightness('Floor Lamp') > 50 and band() == 'evening'

and it is evaluated here, against live state, with no round trip and no new
endpoint per idea.

SAFETY. This is not eval(). The string is parsed to an AST and every node is
checked against a whitelist before anything runs: literals, comparisons,
boolean and arithmetic operators, and calls to the fixed set of functions
below. There are no names, no attribute access, no subscripting, no lambdas,
no comprehensions, and no imports - so there is nothing to reach through to.
An expression cannot open a file, make a request, or see any Python object
that is not a plain value handed back by one of these functions.

The functions are all read-only. An expression decides whether something
should happen; it never makes it happen.
"""

import ast
import operator
import time as _time
from datetime import datetime
from zoneinfo import ZoneInfo

MAX_LENGTH = 500
MAX_NODES = 120
TZNAME = "America/New_York"

# Only these node types may appear. Anything else is refused before execution.
ALLOWED_NODES = (
    ast.Expression, ast.BoolOp, ast.UnaryOp, ast.BinOp, ast.Compare, ast.Call,
    ast.Constant, ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd,
    ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.In, ast.NotIn,
    # `is None` / `is not None` is how anyone naturally tests an unset flag or
    # a sensor that could not be read. Identity on plain values is harmless.
    ast.Is, ast.IsNot,
    ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Mod, ast.FloorDiv,
    ast.List, ast.Tuple, ast.Name, ast.Load, ast.IfExp,
)

BINOPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.Mod: operator.mod,
    ast.FloorDiv: operator.floordiv,
}
COMPARES = {
    ast.Eq: operator.eq, ast.NotEq: operator.ne, ast.Lt: operator.lt,
    ast.LtE: operator.le, ast.Gt: operator.gt, ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_, ast.IsNot: operator.is_not,
}

# Bare names that resolve to constants. Everything else must be a call, so a
# typo is an error rather than a silent None.
CONSTANTS = {"True": True, "False": False, "None": None}


class ExprError(ValueError):
    """The expression is malformed, unsafe, or names something unknown."""


# ------------------------------------------------------------------ the API
# Everything an expression can see. Read-only by construction: none of these
# touch a device, and none return anything but plain values.

def _now() -> datetime:
    return datetime.now(ZoneInfo(TZNAME))


def _entity_state(entity: str):
    from . import ha
    return ha.state_of(entity)


def _functions() -> dict:
    from . import automations, daycycle, ha, overrides, registry, weather

    def state(entity):
        """Raw HA state string, e.g. state('media_player.bedroom_tv')."""
        return _entity_state(entity)

    def attr(entity, name):
        return ha.attr_of(entity, name)

    def is_on(entity):
        """True for an HA entity that is on. Unknown entities are False."""
        return _entity_state(entity) == "on"

    def tv(which):
        """tv('bedroom') / tv('living_room'). Cast devices report
        'unavailable' when off, which is the trap this hides."""
        from . import tvs
        got = tvs._last.get(f"tv.{which}") or _entity_state(f"media_player.{which}_tv")
        return got if got else "unknown"

    def tv_on(which):
        return tv(which) in ("on", "playing", "paused", "buffering")

    def device(name):
        """Govee device power state by friendly name: on / off / offline.

        Prefers Home Assistant, which is live. Falls back to the last value
        the cloud watcher saw, which is how the bathroom and kitchen bulbs -
        invisible to HA because they have no LAN Control - are still
        answerable here, just up to two minutes stale.
        """
        entities = ha.entity_map()
        for d in registry.load()["devices"]:
            if d["name"].lower() != str(name).lower():
                continue
            entity = entities.get(d["id"])
            if entity:
                got = _entity_state(entity)
                return got if got in ("on", "off") else "offline"
            from . import cloudstate
            row = cloudstate.get(d["id"])
            if not row:
                return automations._observed.get(d["name"], "unknown")
            if not row["raw"].get("online"):
                return "offline"
            return "on" if row["raw"].get("powerSwitch") == 1 else "off"
        return "unknown"

    def device_seen(name):
        """Seconds since the cloud watcher last read this device, or None."""
        return automations._observed_age(str(name))

    def brightness(name):
        """0-100 for a Govee device HA can see, else None."""
        entities = ha.entity_map()
        for d in registry.load()["devices"]:
            if d["name"].lower() == str(name).lower():
                entity = entities.get(d["id"])
                if not entity:
                    from . import cloudstate
                    row = cloudstate.get(d["id"])
                    return row["raw"].get("brightness") if row else None
                raw = ha.attr_of(entity, "brightness")
                return round(int(raw) * 100 / 255) if raw is not None else None
        return None

    def held(name):
        """True if a manual override is protecting this device right now."""
        return overrides.held(str(name))

    def hour():
        return _now().hour

    def minute():
        return _now().minute

    def weekday():
        """Three-letter lowercase: mon, tue, ..."""
        return automations.WEEKDAYS[_now().weekday()]

    def weekend():
        return weekday() in ("sat", "sun")

    def between(start, end):
        """between('22:00','07:00') - wraps midnight correctly."""
        return automations._in_window(_now().time(), start, end)

    def band():
        return daycycle.pick(tzname=TZNAME)["band"]

    def theme():
        return daycycle.pick(tzname=TZNAME)["theme"]

    # --- sun. "half an hour before sunset" is the single most common thing a
    # lighting rule wants to say, and dark() alone could not express it.
    def _sun_time(which: str):
        raw = _entity_state(f"sensor.sun_next_{which}")
        try:
            return datetime.fromisoformat(raw).astimezone(ZoneInfo(TZNAME))
        except (TypeError, ValueError):
            # Home Assistant is away. The sun is not: work it out, or the whole
            # apartment and the dashboard believe it is daytime all night.
            t = _sun_by_hand(which, _now())
            return t.astimezone(ZoneInfo(TZNAME)) if t else None

    def sunset():
        """Today's sunset as 'HH:MM' local, or None."""
        t = _sun_time("setting")
        return t.strftime("%H:%M") if t else None

    def sunrise():
        t = _sun_time("rising")
        return t.strftime("%H:%M") if t else None

    def minutes_to_sunset():
        """Minutes until sunset. Negative once it has passed."""
        t = _sun_time("setting")
        if not t:
            return None
        left = (t - _now()).total_seconds() / 60
        # sensor.sun_next_setting is always the NEXT one, so the moment the sun
        # goes down it jumps to tomorrow evening and this never went negative -
        # which left after_sunset() permanently False and the night theme
        # unreachable all evening. The sun is down exactly when it rises again
        # before it next sets; "over half a day out" got that wrong before dawn.
        up = _sun_time("rising")
        if up < t if up else left > 12 * 60:
            left -= 24 * 60
        return round(left, 1)

    def minutes_to_sunrise():
        """Minutes until sunrise. Negative once the sun is up, until it sets."""
        t = _sun_time("rising")
        if not t:
            return None
        left = (t - _now()).total_seconds() / 60
        down = _sun_time("setting")
        if down < t if down else left > 14 * 60:
            left -= 24 * 60
        return round(left, 1)

    def after_sunset(offset_min=0):
        """True once the sun is down. after_sunset(-30) is 30 min early."""
        left = minutes_to_sunset()
        if left is None:
            return dark()
        # Negated on purpose: the docstring promises that a *negative* offset
        # is early, and `left <= offset_min` meant the opposite - -30 asked for
        # half an hour after sunset, not before it.
        return left <= -float(offset_min)

    def before_sunrise(offset_min=0):
        left = minutes_to_sunrise()
        return dark() if left is None else left > float(offset_min)

    def sun_elevation():
        """Degrees above the horizon; negative at night."""
        return ha.attr_of("sun.sun", "elevation")

    # --- dates
    def month():
        return _now().month

    def day():
        return _now().day

    def date():
        """'MM-DD', so date() == '12-25' reads the way you would say it."""
        return _now().strftime("%m-%d")

    def year():
        return _now().year

    # --- how long something has been the way it is. Second most common thing
    # after sun offsets: "the TV has been off for half an hour".
    def since_changed(entity):
        """Minutes since this entity last changed state, or None."""
        e = ha.states().get(str(entity))
        if not e or not e.get("last_changed"):
            return None
        try:
            when = datetime.fromisoformat(
                e["last_changed"].replace("Z", "+00:00"))
        except Exception:
            return None
        return round((_now() - when.astimezone(ZoneInfo(TZNAME)))
                     .total_seconds() / 60, 1)

    def for_minutes(entity, want, minutes):
        """True if `entity` has held state `want` for at least `minutes`."""
        if _entity_state(str(entity)) != str(want):
            return False
        age = since_changed(entity)
        return age is not None and age >= float(minutes)

    # --- numbers off any entity
    def num(entity, default=None):
        """A sensor's state as a float, or `default` if it is not numeric."""
        try:
            return float(_entity_state(str(entity)))
        except (TypeError, ValueError):
            return default

    def temperature():
        return ha.attr_of(weather.ENTITY, "temperature")

    def humidity():
        return ha.attr_of(weather.ENTITY, "humidity")

    def wind_speed():
        return ha.attr_of(weather.ENTITY, "wind_speed")

    # --- media
    def playing(entity):
        return _entity_state(str(entity)) == "playing"

    def media(entity):
        return ha.attr_of(str(entity), "media_title")

    def source(entity):
        return ha.attr_of(str(entity), "source")

    # --- groups of devices, since there are no comprehensions in here
    def _members(target):
        from . import groups as _groups
        return _groups.expand(target)

    def count_on(target):
        """How many devices in a group or list are on."""
        return sum(1 for n in _members(target) if device(n) == "on")

    def any_on(target):
        return count_on(target) > 0

    def all_on(target):
        names = _members(target)
        return bool(names) and count_on(target) == len(names)

    # --- what this system itself has done
    def last_run(name):
        """Minutes since the named automation last fired, or None."""
        for a in automations.load():
            if a["name"].lower() == str(name).lower() and a.get("last_run"):
                try:
                    when = datetime.fromisoformat(a["last_run"])
                except Exception:
                    return None
                return round((_now() - when.astimezone(ZoneInfo(TZNAME)))
                             .total_seconds() / 60, 1)
        return None

    def flag(name):
        """A flag set by a `flag` action. None if unset or expired."""
        from . import flags
        return flags.get(str(name))

    def flag_age(name):
        """Minutes since a flag was set - the 'once per day' building block."""
        from . import flags
        return flags.age_minutes(str(name))

    def raining():
        return weather.raining_now()

    def rained_within(hours):
        return weather.rained_within(float(hours))

    def forecast_rain(hours):
        return weather.rain_expected_within(float(hours))

    def condition():
        """The raw HA weather condition, e.g. 'sunny', 'rainy'."""
        return weather.summary()["condition"]

    def sun():
        """'above_horizon' or 'below_horizon'."""
        return _entity_state("sun.sun")

    def dark():
        return sun() == "below_horizon"

    def anyone_home():
        states = ha.states()
        return any(e.get("state") == "home" for k, e in states.items()
                   if k.startswith("person."))

    def lights_on():
        """How many Govee lights are on, as far as anything here can tell."""
        return sum(1 for d in registry.load()["devices"]
                   if not d["virtual"] and "brightness" in (d.get("capability_spec") or {})
                   and device(d["name"]) == "on")

    return {
        "state": state, "attr": attr, "is_on": is_on,
        "tv": tv, "tv_on": tv_on, "device": device, "brightness": brightness,
        "device_seen": device_seen, "held": held,
        "hour": hour, "minute": minute, "weekday": weekday, "weekend": weekend,
        "between": between, "band": band, "theme": theme,
        "month": month, "day": day, "date": date, "year": year,
        "sunset": sunset, "sunrise": sunrise,
        "minutes_to_sunset": minutes_to_sunset,
        "minutes_to_sunrise": minutes_to_sunrise,
        "after_sunset": after_sunset, "before_sunrise": before_sunrise,
        "sun_elevation": sun_elevation,
        "since_changed": since_changed, "for_minutes": for_minutes,
        "num": num, "temperature": temperature, "humidity": humidity,
        "wind_speed": wind_speed,
        "playing": playing, "media": media, "source": source,
        "count_on": count_on, "any_on": any_on, "all_on": all_on,
        "last_run": last_run, "flag": flag, "flag_age": flag_age,
        "raining": raining, "rained_within": rained_within,
        "forecast_rain": forecast_rain, "condition": condition,
        "sun": sun, "dark": dark, "anyone_home": anyone_home,
        "lights_on": lights_on,
        # Harmless helpers people reach for.
        "abs": abs, "min": min, "max": max, "len": len, "round": round,
        "int": int, "float": float, "str": str, "bool": bool,
    }


def _sun_by_hand(which: str, now: datetime) -> datetime | None:
    """The next sunrise or sunset from the date and the saved home position.
    The usual sunrise equation, good to a minute or two."""
    import math
    from datetime import timedelta, timezone
    from . import weather
    here = weather._home_latlon()
    if not here:
        return None
    lat, lon = math.radians(here[0]), here[1]
    noon2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
    first = round((now - noon2000).total_seconds() / 86400 + lon / 360) - 1
    for n in range(first, first + 4):
        j = n - lon / 360
        m = math.radians((357.5291 + 0.98560028 * j) % 360)
        c = 1.9148 * math.sin(m) + 0.02 * math.sin(2 * m) + 0.0003 * math.sin(3 * m)
        lam = math.radians((math.degrees(m) + c + 282.9372) % 360)
        mid = j + 0.0053 * math.sin(m) - 0.0069 * math.sin(2 * lam)
        sind = math.sin(lam) * math.sin(math.radians(23.4397))
        cosw = ((math.sin(math.radians(-0.833)) - math.sin(lat) * sind)
                / (math.cos(lat) * math.cos(math.asin(sind))))
        if abs(cosw) > 1:
            return None
        half = math.degrees(math.acos(cosw)) / 360
        t = noon2000 + timedelta(days=mid + (half if which == "setting" else -half))
        if t > now:
            return t
    return None


def functions() -> dict:
    """Names an expression may call, for documentation and validation."""
    return _functions()


# ------------------------------------------------------------------ checking

def check(source: str) -> list[str]:
    """Problems with an expression. Empty list means it is safe to evaluate."""
    problems = []
    if not source or not source.strip():
        return ["expression is empty"]
    if len(source) > MAX_LENGTH:
        return [f"expression is longer than {MAX_LENGTH} characters"]

    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as e:
        return [f"syntax error: {e.msg}"]

    nodes = list(ast.walk(tree))
    if len(nodes) > MAX_NODES:
        problems.append(f"expression has more than {MAX_NODES} nodes")

    known = set(_functions()) | set(CONSTANTS)
    for node in nodes:
        if not isinstance(node, ALLOWED_NODES):
            problems.append(
                f"{type(node).__name__} is not allowed in an expression"
            )
            continue
        if isinstance(node, ast.Name):
            if node.id not in known:
                problems.append(
                    f"unknown name {node.id!r}; available: {sorted(known)}"
                )
        if isinstance(node, ast.Call) and not isinstance(node.func, ast.Name):
            problems.append("only direct calls to the listed functions are allowed")
        if isinstance(node, ast.Call) and node.keywords:
            problems.append("keyword arguments are not supported")
    return problems


# ---------------------------------------------------------------- evaluating

def _eval(node, fns):
    if isinstance(node, ast.Expression):
        return _eval(node.body, fns)
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in CONSTANTS:
            return CONSTANTS[node.id]
        return fns[node.id]
    if isinstance(node, ast.List):
        return [_eval(e, fns) for e in node.elts]
    if isinstance(node, ast.Tuple):
        return tuple(_eval(e, fns) for e in node.elts)
    if isinstance(node, ast.UnaryOp):
        v = _eval(node.operand, fns)
        if isinstance(node.op, ast.Not):
            return not v
        return -v if isinstance(node.op, ast.USub) else +v
    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result = True
            for v in node.values:
                result = _eval(v, fns)
                if not result:
                    return result
            return result
        result = False
        for v in node.values:
            result = _eval(v, fns)
            if result:
                return result
        return result
    if isinstance(node, ast.BinOp):
        return BINOPS[type(node.op)](_eval(node.left, fns),
                                     _eval(node.right, fns))
    if isinstance(node, ast.Compare):
        left = _eval(node.left, fns)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval(comparator, fns)
            if not COMPARES[type(op)](left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.IfExp):
        return (_eval(node.body, fns) if _eval(node.test, fns)
                else _eval(node.orelse, fns))
    if isinstance(node, ast.Call):
        fn = fns.get(node.func.id)
        if fn is None:
            raise ExprError(f"unknown function {node.func.id!r}")
        return fn(*[_eval(a, fns) for a in node.args])
    raise ExprError(f"{type(node).__name__} is not allowed")


def evaluate(source: str) -> dict:
    """Run an expression. Returns the value, and how long it took.

    Never raises for a failing expression - a condition that cannot be
    evaluated has to fail closed, not take the scheduler down with it.
    """
    problems = check(source)
    if problems:
        return {"ok": False, "value": False, "error": "; ".join(problems)}

    started = _time.monotonic()
    try:
        value = _eval(ast.parse(source, mode="eval"), _functions())
        return {
            "ok": True,
            "value": value,
            "truthy": bool(value),
            "ms": round((_time.monotonic() - started) * 1000, 1),
        }
    except Exception as e:
        return {"ok": False, "value": False,
                "error": f"{type(e).__name__}: {e}"}
