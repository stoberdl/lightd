"""Weather conditions, with a memory of when it last rained.

"Rainy blue scenes on rainy days, around the time of the rain and for a while
after" needs two things the current weather state alone cannot give:

    - it must stay true after the rain stops, or the lights snap back to
      normal the moment a shower passes;
    - it must not depend on catching the exact moment it started, because the
      poll runs every few minutes and rain does not wait for it.

So this records the last time Home Assistant reported rain and answers "has it
rained within N hours", which is a question with a stable answer. The forecast
is consulted too, so a wet afternoon is recognised before the first drop
rather than fifteen minutes into it.
"""

import json
import math
import re
import time
from pathlib import Path
from threading import Lock

import httpx

ROOT = Path(__file__).resolve().parent.parent
STORE = ROOT / "config" / "weather_state.json"

ENTITY = "weather.forecast_home"

# Home Assistant's weather vocabulary for "water is falling on you".
WET = {"rainy", "pouring", "lightning-rainy", "hail", "snowy-rainy",
       "snowy", "exceptional"}

# How much water in an hour counts as rain, in mm. Below this the sky is damp,
# not raining, and the lights should not turn blue over it.
WET_MM = 0.1

# How long a precipitation reading is reused. The hourly forecast is a fetch,
# and it does not change more often than this.
PRECIP_TTL = 300.0

_lock = Lock()
_state: dict = {}
_loaded = False
_precip: float | None = None
_precip_at = 0.0


def _load():
    global _loaded, _state
    if _loaded:
        return
    _loaded = True
    if STORE.exists():
        try:
            _state = json.loads(STORE.read_text(encoding="utf-8"))
        except Exception:
            _state = {}


def _save():
    STORE.parent.mkdir(parents=True, exist_ok=True)
    part = STORE.with_suffix(".part")
    part.write_text(json.dumps(_state, indent=2), encoding="utf-8")
    part.replace(STORE)


def _forecast_rows(kind: str = "hourly") -> list[dict]:
    """The forecast rows, or [] if they cannot be fetched.

    Best effort by design: every caller here has a "we do not know" path, and
    a weather question is never worth raising out of the scheduler.
    """
    from . import ha
    if ha._down():
        return []
    try:
        r = httpx.post(
            f"{ha.BASE}/api/services/weather/get_forecasts?return_response",
            headers=ha._headers(),
            json={"entity_id": ENTITY, "type": kind},
            timeout=ha.TIMEOUT,
        )
        r.raise_for_status()
        body = r.json()
        rows = (body.get("service_response") or body).get(ENTITY, {})
        return list(rows.get("forecast") or [])
    except Exception as e:
        ha._trip(e)
        return []


def precip_now() -> float | None:
    """Millimetres of rain in the current forecast hour, or None if unknown.

    This exists because the condition string on its own is a liar. Home
    Assistant reported `rainy` for five and a half hours on a day it rained for
    twenty minutes - the condition is a summary of the hour's *character*, not
    an observation of water falling, and it sticks. Every light in the
    apartment went blue and stayed blue.

    The hourly forecast carries an actual number, so the number is what decides.
    """
    global _precip, _precip_at
    if time.time() - _precip_at < PRECIP_TTL:
        return _precip
    rows = _forecast_rows()
    _precip_at = time.time()
    if not rows:
        # Leave the previous reading in place rather than inventing a dry hour:
        # unknown must not be able to clear rain that is actually falling.
        return _precip
    try:
        _precip = float(rows[0].get("precipitation") or 0.0)
    except (TypeError, ValueError):
        _precip = None
    return _precip


def observe(condition: str | None):
    """Record the current condition. Called by the automation poller."""
    if not condition:
        return
    mm = precip_now() if condition in WET else None
    with _lock:
        _load()
        _state["last_condition"] = condition
        _state["last_seen"] = time.time()
        _state["precip_mm"] = mm
        # A wet condition only counts as rain when the forecast agrees there is
        # water in this hour. When the forecast is unavailable (mm is None) the
        # condition is believed, because failing to notice real rain is the
        # worse mistake of the two.
        if condition in WET and (mm is None or mm >= WET_MM):
            # `last_rain`, not the old `last_wet`. The stamps already on disk
            # were written by the rule this replaces - one of them recorded a
            # five-hour "rainy" spell with zero millimetres in it - and there is
            # no way to tell a good one from a bad one after the fact. A new key
            # starts the memory clean; the old one is simply never read again.
            _state["last_rain"] = time.time()
            _state["last_wet_condition"] = condition
            _state["wet_confirmed"] = True
        else:
            _state["wet_confirmed"] = False
        _save()


def raining_now() -> bool:
    with _lock:
        _load()
        return bool(_state.get("wet_confirmed")) and _state.get("last_condition") in WET


def rained_within(hours: float) -> bool:
    """True if rain was observed in the last `hours`. Survives restarts."""
    with _lock:
        _load()
        last = _state.get("last_rain")
        return bool(last) and (time.time() - last) < hours * 3600


def rain_expected_within(hours: float) -> bool:
    """True if the forecast calls for rain in the next `hours`.

    Best effort: if the forecast cannot be fetched this returns False rather
    than raising, so a weather condition degrades to "what is happening right
    now" instead of failing the whole automation.
    """
    cutoff = time.time() + hours * 3600
    for entry in _forecast_rows()[:24]:
        # Same rule as observe(): the condition alone is not evidence of rain,
        # the millimetres are.
        if entry.get("condition") not in WET:
            continue
        try:
            mm = float(entry.get("precipitation") or 0.0)
        except (TypeError, ValueError):
            mm = WET_MM
        if mm < WET_MM:
            continue
        try:
            from datetime import datetime
            when = datetime.fromisoformat(entry["datetime"]).timestamp()
        except Exception:
            continue
        if when <= cutoff:
            return True
    return False


# The hourly rows themselves, for anything that wants to draw the day rather
# than ask a yes/no question about it. Cached for longer than precip_now uses
# them: a wall panel repaints every minute and the hourly forecast does not
# change on that scale, so without this every repaint would be an HA fetch.
FORECAST_TTL = 900.0
_hours: list[dict] = []
_hours_at = 0.0
_hours_src = "ha"          # which source the rows in hand came from


# ------------------------------------------------------------- chance of rain
# The house weather entity does not carry one. Checked rather than assumed: the
# rows it sends are condition, temperature, precipitation, humidity,
# cloud_coverage, uv_index and wind - and no precipitation_probability, which is
# a property of the source behind the entity (met.no) rather than of Home
# Assistant. Open-Meteo publishes the probability for a coordinate with no key,
# no account and no quota, so a percentage can be had honestly by asking it.
#
# Outbound only, twice an hour at most, and it carries the same coordinate Home
# Assistant already sends met.no for the forecast it is drawing beside. Nothing
# here listens for anything.
OPEN_METEO = "https://api.open-meteo.com/v1/forecast"
PROB_TTL = 1800.0
_prob: dict[str, int] = {}
_prob_at = 0.0


def _home_latlon() -> tuple[float, float] | None:
    """Where home is, remembered across Home Assistant being down.

    The coordinate comes from `zone.home`, but it is the one fact here that
    never changes - the apartment does not move - and every outside source
    depends on it. Reading it live meant an HA outage took the station
    observations and the whole nowcast down with it, even though NWS and
    Open-Meteo were answering perfectly well. So the last good answer is kept
    on disk and used whenever HA cannot be asked.
    """
    from . import ha
    try:
        lat = ha.attr_of("zone.home", "latitude")
        lon = ha.attr_of("zone.home", "longitude")
        if lat is not None and lon is not None:
            here = (float(lat), float(lon))
            with _lock:
                _load()
                if _state.get("home_latlon") != list(here):
                    _state["home_latlon"] = list(here)
                    _save()
            return here
    except Exception:
        pass
    with _lock:
        _load()
        saved = _state.get("home_latlon")
    try:
        return (float(saved[0]), float(saved[1])) if saved else None
    except Exception:
        return None


def _hour_key(when: str) -> str | None:
    """An ISO hour in UTC, the key both sides of the join agree on."""
    from datetime import timezone, datetime
    try:
        d = datetime.fromisoformat(str(when))
    except Exception:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:00")


def probabilities() -> dict[str, int]:
    """Chance of precipitation per UTC hour, or {} if it cannot be fetched.

    Best effort like everything else in this file: no probability is a shape
    the dashboard already handles (it prints the millimetres instead), and a
    third party being slow is never worth failing a lighting decision over.
    """
    global _prob, _prob_at
    if time.time() - _prob_at < PROB_TTL:
        return _prob
    _prob_at = time.time()
    here = _home_latlon()
    if not here:
        return _prob
    try:
        r = httpx.get(OPEN_METEO, timeout=8.0, params={
            "latitude": round(here[0], 3), "longitude": round(here[1], 3),
            "hourly": "precipitation_probability",
            "forecast_days": 3, "timezone": "UTC",
        })
        r.raise_for_status()
        h = (r.json() or {}).get("hourly") or {}
        times, vals = h.get("time") or [], h.get("precipitation_probability") or []
        got = {}
        for t, v in zip(times, vals):
            if v is None:
                continue
            k = _hour_key(t)
            if k:
                got[k] = int(round(float(v)))
        if got:
            _prob = got
    except Exception:
        pass                        # keep whatever was last known, or nothing
    return _prob


# Open-Meteo's WMO codes, folded into the vocabulary the rest of this file and
# the dashboard's artwork already speak.
WMO_COND = {
    0: "sunny", 1: "sunny", 2: "partlycloudy", 3: "cloudy",
    45: "fog", 48: "fog",
    51: "rainy", 53: "rainy", 55: "rainy", 56: "snowy-rainy", 57: "snowy-rainy",
    61: "rainy", 63: "rainy", 65: "pouring", 66: "snowy-rainy", 67: "snowy-rainy",
    71: "snowy", 73: "snowy", 75: "snowy", 77: "snowy",
    80: "rainy", 81: "rainy", 82: "pouring", 85: "snowy", 86: "snowy",
    95: "lightning-rainy", 96: "hail", 99: "hail",
}


def _openmeteo_rows() -> list[dict]:
    """The hourly forecast straight from Open-Meteo, shaped like HA's rows.

    A standby, not a replacement: Home Assistant is the normal source and its
    entity is what the rest of the house keys off. But the forecast lives on
    the HA box, and when that box is off the dashboard lost its whole chart
    while two public APIs sat there answering - so there is now something to
    fall back to. Units are requested to match what HA is configured to emit
    here (Fahrenheit, mph, millimetres) so the rows are interchangeable.
    """
    here = _home_latlon()
    if not here:
        return []
    try:
        from datetime import datetime, timezone
        r = httpx.get(OPEN_METEO, timeout=10.0, params={
            "latitude": round(here[0], 3), "longitude": round(here[1], 3),
            "hourly": ("temperature_2m,precipitation,precipitation_probability,"
                       "weather_code,cloud_cover,relative_humidity_2m,wind_speed_10m"),
            "temperature_unit": "fahrenheit", "wind_speed_unit": "mph",
            "forecast_days": 2, "timezone": "UTC",
        })
        r.raise_for_status()
        h = (r.json() or {}).get("hourly") or {}
        times = h.get("time") or []
        now_ts = time.time() - 3600           # keep the hour we are standing in
        rows = []
        for i, t in enumerate(times):
            when = datetime.fromisoformat(t)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when.timestamp() < now_ts:
                continue

            def at(key, default=None):
                v = (h.get(key) or [])
                return v[i] if i < len(v) else default

            code = at("weather_code")
            rows.append({
                "datetime": when.isoformat(),
                "temperature": at("temperature_2m"),
                "condition": WMO_COND.get(int(code)) if code is not None else None,
                "precipitation": at("precipitation") or 0.0,
                "humidity": at("relative_humidity_2m"),
                "cloud_coverage": at("cloud_cover"),
                "wind_speed": at("wind_speed_10m"),
                "precipitation_probability": at("precipitation_probability"),
            })
        return rows
    except Exception:
        return []


def _current(rows: list[dict]) -> list[dict]:
    """Without the hours that are already over, for when no newer answer came."""
    from datetime import datetime, timezone
    out = []
    for row in rows:
        try:
            when = datetime.fromisoformat(str(row.get("datetime")))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            if when.timestamp() <= time.time() - 3600:
                continue
        except ValueError:
            pass
        out.append(row)
    return out


def hourly(limit: int = 24) -> list[dict]:
    """The next `limit` forecast hours, trimmed to what a caller can draw.

    Best effort like everything else here: an empty list means "we could not
    ask", and the caller is expected to have a shape for that rather than an
    error. Times are passed through exactly as Home Assistant writes them -
    ISO with an offset - because the only consumer so far is a browser, which
    parses those natively.
    """
    global _hours, _hours_at, _hours_src
    if time.time() - _hours_at >= FORECAST_TTL:
        rows, src = _forecast_rows(), "ha"
        if not rows:
            # Home Assistant could not be asked, or had nothing. Rather than
            # show an empty chart, ask the public model directly - the one
            # outage this covers is the HA box itself being down, which is
            # exactly when the rest of the internet is still fine.
            rows, src = _openmeteo_rows(), "open-meteo"
        if rows:                      # keep the last good answer over nothing
            _hours, _hours_src = rows, src
        _hours_at = time.time()
    prob = probabilities()
    out = []
    for row in _current(_hours)[:limit]:
        try:
            temp = float(row["temperature"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            mm = float(row.get("precipitation") or 0.0)
        except (TypeError, ValueError):
            mm = 0.0
        out.append({
            "time": row.get("datetime"),
            "temperature": round(temp, 1),
            "condition": row.get("condition"),
            "precipitation": mm,
            # Passed through because they are already in the row and a UI that
            # only has temperature cannot say anything about the sky.
            "humidity": row.get("humidity"),
            "cloud": row.get("cloud_coverage"),
            "wind": row.get("wind_speed"),
            # Chance of rain: the entity's own if it ever grows one, else the
            # figure Open-Meteo publishes for this hour at this coordinate.
            # null means nobody could say, which is not the same as zero.
            "probability": row.get("precipitation_probability")
                           if row.get("precipitation_probability") is not None
                           else prob.get(_hour_key(row.get("datetime")) or ""),
        })

    # The hour we are standing in is the one hour nobody has to model, and the
    # model is the thing that gets it wrong. If a station is reporting weather
    # the row disagrees with, the station wins for that row only - everything
    # after it is still a forecast and is left alone.
    o = observed()
    cond = o.get("condition")
    if cond and out:
        row = out[0]
        row["observed"] = True
        row["observed_text"] = o.get("text")
        row["condition"] = cond
        if cond in OBS_MM and row["precipitation"] < WET_MM:
            row["precipitation"] = OBS_MM[cond]
        if cond in WET:
            # It is raining; a "20% chance" beside it reads as a contradiction.
            # Dry `lightning` is deliberately excluded - it used to land here
            # too, printing "100%" chance of rain against a 0.0mm hour.
            row["probability"] = 100
        if o.get("cloud") is not None:
            row["cloud"] = o["cloud"]
    return out


# --------------------------------------------------------- what is happening
# Everything above this line is a *forecast*. A forecast is a model's opinion
# of an hour, and models lose convection: on a September evening when there was
# a thunderstorm overhead, met.no said "cloudy, 0.0mm, 26% chance" and
# Open-Meteo agreed with it - while the airport eight miles away was reporting
# rain. A dashboard that draws a model and calls it "outside" is going to be
# confidently wrong exactly when the weather is worth looking at.
#
# So the current condition comes from an *observation* instead. The National
# Weather Service publishes both the METAR reports from every reporting station
# and the active warnings for a point, free, with no key and no account. A
# station report is a person-or-instrument at an airport saying what is falling
# right now, which is the only thing that settles it.
#
# Outbound only, a few requests every few minutes, and it carries the same
# coordinate met.no already has. Nothing here listens for anything.
NWS = "https://api.weather.gov"
NWS_UA = {"User-Agent": "lightd-dashboard/1.0",
          "Accept": "application/geo+json"}
OBS_TTL = 240.0            # stations report every 15-20 min; a storm arriving
                           # should still show up inside a few minutes
STATIONS_TTL = 86400.0     # which stations are nearest never changes
OBS_STALE_MIN = 80.0       # an older report is not "now" any more

_obs: dict = {}
_obs_at = 0.0
_obs_good = 0.0            # when a station last really answered
_stations: list[str] = []
_stations_at = 0.0

# Warnings that mean "there is a thunderstorm here", in the order they win.
# A warning outranks a station report: the warning is issued because radar sees
# the storm, and the nearest station may be miles from the cell.
STORM_ALERTS = ("Tornado Warning", "Severe Thunderstorm Warning",
                "Special Marine Warning", "Severe Weather Statement")


def _nws(path: str):
    r = httpx.get(f"{NWS}{path}" if path.startswith("/") else path,
                  headers=NWS_UA, timeout=12.0, follow_redirects=True)
    r.raise_for_status()
    return r.json()


def _station_ids() -> list[str]:
    """The nearest reporting stations, nearest first. Cached for a day."""
    global _stations, _stations_at
    if _stations and time.time() - _stations_at < STATIONS_TTL:
        return _stations
    here = _home_latlon()
    if not here:
        return _stations
    try:
        pt = _nws(f"/points/{round(here[0], 4)},{round(here[1], 4)}")
        url = pt["properties"]["observationStations"]
        feats = _nws(url).get("features") or []
        ids = [f["properties"]["stationIdentifier"] for f in feats[:6]]
        if ids:
            _stations, _stations_at = ids, time.time()
    except Exception:
        pass                          # keep whatever was last known, or nothing
    return _stations


# METAR's vocabulary, folded into the one Home Assistant uses. Checked against
# `presentWeather` codes first because those are the machine-readable field;
# `textDescription` is the human sentence and is used as the fallback.
def _map_metar(text: str, weathers: list[str], clouds: list[str],
               gust_kph: float | None) -> str:
    t = " ".join([text or ""] + (weathers or [])).lower()
    if "thunder" in t or "tstm" in t or "squall" in t:
        # "Thunderstorm" with no water still gets the storm sky; the rain layer
        # is a separate decision the dashboard makes from the same word.
        return "lightning-rainy" if ("rain" in t or "shower" in t) else "lightning"
    if "hail" in t or "ice pellet" in t or "graupel" in t:
        return "hail"
    if "freezing" in t or "sleet" in t or ("snow" in t and "rain" in t):
        return "snowy-rainy"
    if "snow" in t or "flurr" in t:
        return "snowy"
    if "heavy rain" in t or "heavy shower" in t or "torrential" in t:
        return "pouring"
    if "rain" in t or "drizzle" in t or "shower" in t or "precip" in t:
        return "rainy"
    if "fog" in t or "mist" in t or "haze" in t or "smoke" in t or "dust" in t:
        return "fog"
    # Nothing is falling. The sky cover decides, from the cloud layers rather
    # than from the sentence - "Mostly Cloudy" and "Partly Cloudy" are the same
    # word to a substring test and opposite skies to a person.
    amounts = {c.upper() for c in (clouds or [])}
    if gust_kph and gust_kph >= 45 and not (amounts & {"OVC", "BKN"}):
        return "windy"
    if "OVC" in amounts:
        return "cloudy"
    if "BKN" in amounts:
        return "cloudy"
    if "SCT" in amounts or "FEW" in amounts:
        return "partlycloudy"
    if amounts & {"CLR", "SKC", "NCD", "NSC"} or not amounts:
        return "sunny"       # the dashboard swaps this for clear-night itself
    return "cloudy"


# Thunder in the coded report, which is the only place it reliably appears.
#
# NWS's parsed fields are not enough and this cost a second thunderstorm to
# learn: with two stations coding lightning, `textDescription` read "Cloudy" and
# "Light Rain and Fog/Mist" and `presentWeather` was empty at both. Neither
# field carries `VCTS` (thunderstorm in the vicinity, i.e. 5-10 miles out - the
# storm one street over), and neither carries anything from the RMK section,
# where an automated station puts `LTG DSNT NE` when its sensor is watching
# strikes. So the raw string gets read as well.
TS_RE = re.compile(r"\b[-+]?(?:VC)?TS(?:RA|SN|GR|GS|PL)?\b")
LTG_RE = re.compile(r"\bLTG[A-Z]*\b")


def _raw_thunder(raw: str) -> str | None:
    """How close the thunder is, by what the coded report actually claims.

    The three answers are deliberately different strengths, because conflating
    them painted a thunderstorm over a cloudless sky:

    - 'ts'   a thunderstorm at the station (TS, TSRA, +TSRA).
    - 'vcts' in the vicinity: 5-10 statute miles out. A real storm, not here.
    - 'ltg'  a lightning remark. `LTG DSNT` means *distant*, which METAR defines
             as more than 10 miles from that station - and the station may
             itself be twenty miles away. This is "storms in the region", and
             it is the weakest signal here, not a synonym for the first.
    """
    if not raw:
        return None
    body, _, rmk = raw.upper().partition(" RMK")
    if TS_RE.search(body):
        return "vcts" if "VCTS" in body else "ts"
    if TS_RE.search(rmk):
        return "vcts"
    # `LTG DSNT` is explicitly distant; a bare `LTG`/`LTGCG` is at or near the
    # field, so the two are not worth the same.
    if LTG_RE.search(rmk):
        return "ltg" if "DSNT" in rmk else "vcts"
    return None


# How near a station has to be for its weather to be *this* apartment's. A cell
# is a few miles across, so a coded storm twenty miles west is a real storm
# happening to somebody else. Past these radii a report still counts as weather
# in the area - it just does not repaint the sky overhead.
THUNDER_NEAR_MI = 15.0
WET_NEAR_MI = 12.0

# A thunderstorm has to outlive one report cycle: stations publish every 15-20
# minutes and the thunder tokens come and go between cycles while the cell sits
# overhead. But the hold is only as strong as the signal that started it. A
# storm at the field is worth holding through a quiet cycle; a distant-lightning
# remark is not, and holding one for forty minutes is what left a thunderstorm
# on screen under a clear sky.
THUNDER_HOLD = {"ts": 40 * 60.0, "vcts": 25 * 60.0, "ltg": 0.0, "model": 30 * 60.0}
THUNDER_RANK = {"ltg": 1, "model": 2, "vcts": 3, "ts": 4}
# Which sightings are allowed to repaint the sky. `ltg` never is: it is a
# distant-lightning remark, which METAR defines as over ten miles from a
# station that may itself be twenty miles away. Distance is checked separately,
# so the kind stays an honest record of what was seen rather than being
# quietly downgraded to encode where it was seen.
THUNDER_PAINTS = {"ts", "vcts", "model"}
_last_thunder = 0.0
_last_thunder_src: tuple[str, str] | None = None


def _miles(a: tuple[float, float], b: tuple[float, float]) -> float:
    R = 3958.8
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    dp, dl = p2 - p1, math.radians(b[1] - a[1])
    h = (math.sin(dp / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2)
    return 2 * R * math.asin(math.sqrt(h))


_station_xy: dict[str, tuple[float, float]] = {}


def _station_miles(sid: str) -> float | None:
    """How far a station is from home, cached for the life of the process."""
    here = _home_latlon()
    if not here:
        return None
    if sid not in _station_xy:
        try:
            geo = _nws(f"/stations/{sid}").get("geometry") or {}
            lon, lat = (geo.get("coordinates") or [None, None])[:2]
            if lat is None:
                return None
            _station_xy[sid] = (float(lat), float(lon))
        except Exception:
            return None
    return _miles(here, _station_xy[sid])


def _better_thunder(a: tuple, b: tuple) -> tuple:
    """Pick the more relevant of two thunder sightings.

    A sighting that can repaint the sky beats one that cannot, however loudly
    the second is coded: a storm at a field six miles away matters more here
    than a storm twenty miles west, and both matter more than a remark about
    lightning somewhere on the horizon. Nearness breaks ties.
    """
    def key(t):
        sid, kind, mi = t
        if not sid:
            return (-1, -1, 0.0)
        near = mi is None or mi <= THUNDER_NEAR_MI
        return (int(near and kind in THUNDER_PAINTS),
                THUNDER_RANK.get(kind, 0),
                -(mi if mi is not None else 999.0))
    return b if key(b) > key(a) else a


def _clear_here(got: dict) -> bool:
    """Is the nearest station reporting a sky that cannot be storming?

    The last line of defence, and the one that was missing. No amount of
    second-hand thunder should repaint a sky that the closest instrument to
    this apartment is calling clear and dry.
    """
    if got.get("condition") in WET or got.get("condition") == "fog":
        return False
    cloud = got.get("cloud")
    return cloud is not None and cloud <= 25


# What to call a condition when no station gave us a sentence - model thunder
# with every nearby airport silent, mostly.
COND_WORD = {
    "lightning": "Thunderstorm", "lightning-rainy": "Thunderstorm",
    "pouring": "Heavy rain", "rainy": "Rain", "hail": "Hail",
    "snowy": "Snow", "snowy-rainy": "Sleet", "fog": "Fog",
    "cloudy": "Overcast", "partlycloudy": "Partly cloudy",
    "windy": "Windy", "sunny": "Clear",
}


def _clean_metar(text: str) -> list[str]:
    """A station's sentence broken into plain-English parts.

    METAR text is written for pilots reading a strip, not for a wall display:
    "Rain and Fog/Mist", "Light Rain Fog/Mist". The slash is an abbreviation
    for an ambiguity - NWS writes "Fog/Mist" for both FG and BR, and telling
    them apart needs a visibility we do not fetch - so it collapses to the one
    that is nearly always right at these visibilities.
    """
    t = (text or "").lower().replace("fog/mist", "mist")
    parts, out = [p.strip() for p in re.split(r",|\band\b|/", t) if p.strip()], []
    for p in parts:
        if p in ("fog", "mist") and ("fog" in out or "mist" in out):
            continue
        if p not in out:
            out.append(p)
    return out


def _phrase(cond: str, text: str) -> str:
    """How to say `cond` out loud, keeping whatever detail the station gave.

    The condition wins over the sentence, because the condition is what the sky
    on screen is drawn from and the two disagreeing is what made the board say
    "Rain and Fog/Mist" through a thunderstorm: the nearest station had not
    heard the thunder that a neighbour did, and its words outlived the
    escalation.
    """
    raw = _clean_metar(text)
    parts = [p for p in raw if "thunder" not in p and "tstm" not in p]
    # Thunder leads if either the condition or the station's own words say so -
    # a station reporting "Thunderstorm, Hail and Rain" maps to `hail`, and
    # dropping the thunderstorm from the sentence would lose the headline.
    if cond in ("lightning", "lightning-rainy") or len(parts) != len(raw):
        # Sky cover stops being worth saying once a storm is the subject:
        # "Thunderstorm and mostly cloudy" is not something a person says.
        parts = [p for p in parts if "cloud" not in p and p not in ("clear", "fair")]
        parts.insert(0, "thunderstorm")
    if not parts:
        return COND_WORD.get(cond) or (cond or "").replace("-", " ").capitalize()
    said = (parts[0] if len(parts) == 1
            else ", ".join(parts[:-1]) + " and " + parts[-1])
    return said[:1].upper() + said[1:]


def _cover_pct(clouds: list[str]) -> int | None:
    """Sky cover as a percentage, from the METAR octa words."""
    best = {"CLR": 0, "SKC": 0, "NCD": 0, "NSC": 0,
            "FEW": 19, "SCT": 44, "BKN": 75, "OVC": 100}
    seen = [best[c.upper()] for c in (clouds or []) if c.upper() in best]
    return max(seen) if seen else None


def observed() -> dict:
    """What is actually happening outside right now, or {} if nobody said.

    Best effort like everything else in this file. An empty answer means the
    dashboard falls back to the forecast, which is the behaviour it had before
    this existed - never an error, and never a guess dressed up as a reading.
    """
    global _obs, _obs_at
    if time.time() - _obs_at < OBS_TTL:
        return dict(_obs)
    _obs_at = time.time()
    here = _home_latlon()
    if not here:
        return dict(_obs)

    # The warning first: it is the one source that knows about a cell the
    # nearest station is not standing under.
    alert = None
    try:
        feats = _nws(f"/alerts/active?point={round(here[0], 4)},"
                     f"{round(here[1], 4)}").get("features") or []
        for f in feats:
            ev = (f.get("properties") or {}).get("event") or ""
            # The exact names. Matching the start of them let a "Severe Thunderstorm
            # Watch" (storms possible, for half a day) paint a storm overhead.
            if ev in STORM_ALERTS:
                alert = ev
                break
    except Exception:
        pass

    got: dict = {}
    thunder_at = None          # any nearby station hearing thunder, see below
    thunder_kind = None        # "ts" here, "vcts" nearby, "ltg" in the region
    thunder_mi = None          # how far the reporting station is, in miles
    for sid in _station_ids():
        try:
            o = _nws(f"/stations/{sid}/observations/latest").get("properties") or {}
        except Exception:
            continue
        text = (o.get("textDescription") or "").strip()
        # Age first: a station stuck on an hours-old thunderstorm must not keep
        # one overhead, and the thunder below is read before anything else is.
        age = None
        try:
            from datetime import datetime, timezone
            when = datetime.fromisoformat(str(o.get("timestamp")))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            age = (time.time() - when.timestamp()) / 60.0
        except Exception:
            pass
        if age is not None and age > OBS_STALE_MIN:
            continue
        # Thunder is looked for before the sentence is required. A station can
        # publish a coded report with no `textDescription` at all (KTZR and KMRT
        # both do), and skipping it for that would throw away the one field that
        # actually mentions the storm.
        kind = _raw_thunder(o.get("rawMessage") or "")
        if kind:
            thunder_at, thunder_kind, thunder_mi = _better_thunder(
                (thunder_at, thunder_kind, thunder_mi),
                (sid, kind, _station_miles(sid)))
        if not text:
            continue
        clouds = [(l or {}).get("amount") or "" for l in (o.get("cloudLayers") or [])]
        wx = [(w or {}).get("weather") or "" for w in (o.get("presentWeather") or [])]
        gust = ((o.get("windGust") or {}).get("value"))
        cond = _map_metar(text, wx, clouds, gust)
        # Thunder anywhere in the group counts, and it is looked for at *every*
        # station rather than only the nearest. A thunderstorm is a cell a few
        # miles across: the airport can be reporting plain rain while it is
        # banging overhead here, which is precisely the evening that started
        # this. Rain is local enough to take from the nearest report; thunder is
        # not, so it is collected separately and escalated below.
        if cond in ("lightning", "lightning-rainy"):
            thunder_at, thunder_kind, thunder_mi = _better_thunder(
                (thunder_at, thunder_kind, thunder_mi),
                (sid, "ts", _station_miles(sid)))
        report = {
            "condition": cond, "text": _phrase(cond, text),
            "station_text": text, "station": sid,
            "age_min": None if age is None else round(age, 1),
            "cloud": _cover_pct(clouds),
            "temp_c": (o.get("temperature") or {}).get("value"),
            "wind_kph": (o.get("windSpeed") or {}).get("value"),
            "gust_kph": gust,
            "source": f"NWS {sid}",
        }
        # The nearest usable report is the default answer, and a wet one from
        # anywhere in the group replaces it. A dry nearest station settles very
        # little when a neighbour half a county away is standing under the cell,
        # and failing to notice real rain is the worse mistake of the two.
        if not got:
            got = report
        # ...but only from a station close enough for its rain to be this
        # apartment's rain. Without the radius a storm twenty miles west became
        # the answer outright, which is how a cloudless evening was reported as
        # a thunderstorm: the distance checks below were never reached, because
        # the far station's condition had already been adopted as the reading.
        d = _station_miles(sid)
        if ((cond in WET or cond == "lightning") and not got.get("_wet")
                and (d is None or d <= WET_NEAR_MI)):
            got = {**report, "_wet": True}
        # Deliberately no `break` on a wet report: the loop has to reach every
        # station to find thunder at the far one, which is the whole point of
        # reading more than the nearest.

    # Thunder from a neighbour, from a coded report, or from the model escalates
    # whatever the nearest station said, and keeps doing so for THUNDER_HOLD
    # after the last sighting. `lightning` (dry) only if nothing wet came in.
    global _last_thunder, _last_thunder_src
    if thunder_at:
        _last_thunder = time.time()
        _last_thunder_src = (thunder_at, thunder_kind, thunder_mi)
    elif _model_thunder():
        _last_thunder, _last_thunder_src = time.time(), ("model", "model", None)

    sid, kind, t_mi = _last_thunder_src or (None, None, None)
    held = bool(sid) and (time.time() - _last_thunder) < THUNDER_HOLD.get(kind, 0.0)
    near = t_mi is None or t_mi <= THUNDER_NEAR_MI

    # Only a storm that is actually *here* repaints the sky. Anything weaker or
    # farther is still reported - it is why the dashboard can say "storms in the
    # area" - but it does not get to contradict the sky overhead.
    if held and near and kind in THUNDER_PAINTS and not _clear_here(got or {}):
        got = dict(got or {})
        wet = got.get("condition") in WET
        got["condition"] = "lightning-rainy" if wet else "lightning"
        got["source"] = ("Open-Meteo (thunderstorm)" if sid == "model"
                         else f"NWS {sid} (thunderstorm)")
        # Re-say it, rather than setdefault: there is already a sentence here
        # from the nearest station, and that station is exactly the one that did
        # not hear the thunder. Leaving its words in place is how the board came
        # to read "Rain and Fog/Mist" under a storm sky.
        got["text"] = _phrase(got["condition"], got.get("station_text") or "")
    if held and sid:
        # Recorded either way, so the bubble can say what is happening nearby
        # without the sky having to lie about what is happening here.
        got = dict(got or {})
        got["thunder_from"] = sid
        got["thunder_kind"] = kind
        got["thunder_mi"] = None if t_mi is None else round(t_mi, 1)
        got["thunder_age_min"] = round((time.time() - _last_thunder) / 60.0, 1)
        got["thunder_near"] = got.get("condition") in ("lightning",
                                                       "lightning-rainy")

    if alert:
        # A warning is radar seeing the storm. It outranks the sky over the
        # airport, but the station's own numbers are still the best reading of
        # temperature and cloud, so they are kept.
        got = dict(got or {})
        got["condition"] = "lightning-rainy"
        got["alert"] = alert
        got["source"] = f"NWS {alert}"
        got["text"] = alert          # already written for people to read

    got.pop("_wet", None)               # bookkeeping, not part of the answer
    global _obs_good
    if got:
        _obs, _obs_good = got, time.time()
    elif time.time() - _obs_good > OBS_STALE_MIN * 60:
        _obs = {}                   # nobody has answered for over an hour: that is not "now" any more
    return dict(_obs)


# ------------------------------------------------------------- the nowcast
# What the phone widget says: not "what is today like" but "what is about to
# happen to me in the next hour". That is a different question with a different
# answer, and the hourly forecast cannot give it - an hour that is 30% and
# 0.4mm is the same row whether the rain starts now or in fifty minutes.

MINUTELY_TTL = 420.0
_minutely: list[tuple[float, float]] = []       # (epoch, mm) in 15-minute steps
_minutely_at = 0.0
NOWCAST_WINDOW = 120                            # minutes ahead worth saying
STEP = 15                                       # Open-Meteo's finest free grid


def _minutely_rain() -> list[tuple[float, float]]:
    """Precipitation in 15-minute steps for the next few hours.

    Open-Meteo's `minutely_15` is the finest grid available without a key. It
    is not the phone's per-minute radar nowcast, so the wording it feeds says
    "about" and rounds - claiming "rain in 7 minutes" off a 15-minute grid
    would be inventing precision.
    """
    global _minutely, _minutely_at
    if time.time() - _minutely_at < MINUTELY_TTL:
        return _minutely
    _minutely_at = time.time()
    here = _home_latlon()
    if not here:
        return _minutely
    try:
        from datetime import datetime, timezone
        r = httpx.get(OPEN_METEO, timeout=8.0, params={
            "latitude": round(here[0], 3), "longitude": round(here[1], 3),
            "minutely_15": "precipitation", "forecast_minutely_15": 16,
            "timezone": "UTC",
        })
        r.raise_for_status()
        m = (r.json() or {}).get("minutely_15") or {}
        rows = []
        for t, v in zip(m.get("time") or [], m.get("precipitation") or []):
            when = datetime.fromisoformat(t)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            rows.append((when.timestamp(), float(v or 0.0)))
        if rows:
            _minutely = sorted(rows)
    except Exception:
        pass                                    # keep the last good grid
    return _minutely


# Everything NWS has out for this point, strongest first. Unlike STORM_ALERTS
# this keeps all of them: a Flood Watch is exactly the kind of thing the bubble
# exists to show, and it is not a thunderstorm.
ALERT_RANK = {"Extreme": 4, "Severe": 3, "Moderate": 2, "Minor": 1}
ALERTS_TTL = 180.0
_alerts: list[dict] = []
_alerts_at = 0.0


def _alert_text(p: dict) -> tuple[str | None, str | None, str | None]:
    """What an alert is actually about, in words that fit on the tile.

    The event name says nothing for the catch-all products - "Special Weather
    Statement" can be dense fog, a squall line or smoke - and the `headline`
    field is only "issued at 9:16AM by NWS Wilmington". The forecaster's own
    one-liner (NWSheadline) and the first sentence of the description are what
    a person needs. Returns (what, summary, advice)."""
    import re
    nh = ((p.get("parameters") or {}).get("NWSheadline") or [None])[0]
    what = None
    if nh:
        what = re.sub(r"\s+", " ", nh).strip(" .")
        what = what[:1].upper() + what[1:].lower()

    def first(text, cap=200):
        if not text:
            return None
        t = re.sub(r"\s+", " ", text).strip()
        m = re.search(r"\* WHAT\.\.\.(.+?)(?: \* [A-Z ]+\.\.\.|$)", t)
        if m:
            t = m.group(1).strip()
        t = re.split(r"(?<=[.!])\s", t)[0].strip()
        return t if len(t) <= cap else t[:cap - 1].rstrip() + "…"

    return what, first(p.get("description")), first(p.get("instruction"))


def _unexpired(rows: list[dict]) -> list[dict]:
    """Without the ones that have run out: NWS may stop answering, alerts still end."""
    from datetime import datetime, timezone
    out = []
    for a in rows:
        try:
            end = datetime.fromisoformat(a["until"])
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            if end.timestamp() <= time.time():
                continue
        except (KeyError, TypeError, ValueError):
            pass                    # no end given: keep it
        out.append(a)
    return out


def alerts() -> list[dict]:
    """Active NWS alerts for home, most serious first."""
    global _alerts, _alerts_at
    if time.time() - _alerts_at < ALERTS_TTL:
        return _unexpired(_alerts)
    _alerts_at = time.time()
    here = _home_latlon()
    if not here:
        return _unexpired(_alerts)
    try:
        feats = _nws(f"/alerts/active?point={round(here[0], 4)},"
                     f"{round(here[1], 4)}").get("features") or []
        out = []
        for f in feats:
            p = f.get("properties") or {}
            ev = p.get("event") or ""
            if not ev:
                continue
            what, summary, advice = _alert_text(p)
            out.append({
                "event": ev,
                "what": what,
                "summary": summary,
                "advice": advice,
                "severity": p.get("severity"),
                "urgency": p.get("urgency"),
                "until": p.get("ends") or p.get("expires"),
                "headline": (p.get("headline") or "").strip() or None,
                "storm": ev in STORM_ALERTS,
            })
        out.sort(key=lambda a: (ALERT_RANK.get(a["severity"] or "", 0),
                                a["storm"]), reverse=True)
        _alerts = out
    except Exception:
        pass
    return _unexpired(_alerts)


def _until_words(iso: str | None) -> str | None:
    """"until 8 PM", the way a person would say when a watch expires."""
    if not iso:
        return None
    try:
        from datetime import datetime, timezone
        when = datetime.fromisoformat(iso)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        local = when.astimezone()
        mins = (when.timestamp() - time.time()) / 60.0
        if mins <= 0:
            return None
        if mins < 90:
            return f"for {max(5, round(mins / 5) * 5):.0f} more min"
        # Built by hand: the strip-leading-zero flag differs per platform.
        hour = local.hour % 12 or 12
        return f"until {hour}{local.strftime(':%M') if local.minute else ''}" \
               f"{'am' if local.hour < 12 else 'pm'}"
    except Exception:
        return None


def _mins_words(m: int) -> str:
    """Minutes as the widget says them, never implying unearned precision."""
    if m >= 120:
        return "over 2 hours"
    if m >= 90:
        return "over an hour"
    if m >= 55:
        return "about an hour"
    return f"{int(round(m / 5.0) * 5)} min"


def _snow_likely(o: dict, minutes: int = 0) -> bool:
    """Will what falls be snow? The 15-minute grid gives water, not its kind.

    The forecast hour it falls in decides; failing that, a freezing station.
    """
    from datetime import datetime, timezone
    at = time.time() + minutes * 60
    for row in _hours:
        try:
            when = datetime.fromisoformat(str(row.get("datetime")))
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if 0 <= at - when.timestamp() < 3600 and row.get("condition") in WET:
            return row["condition"] in ("snowy", "snowy-rainy")
    t = o.get("temp_c")
    return t is not None and t <= 0.5


def nowcast() -> dict:
    """The one line the bubble shows: what rain is about to do here.

    Mirrors what a phone widget puts on the lock screen - "Rain starting in 20
    min", "Rain for the next hour", "Flood Watch" - because that is the only
    weather question the board is ever asked in passing.
    """
    o = now()
    cond = o.get("condition") or ""
    act = alerts()
    grid = _minutely_rain()
    t0 = time.time()
    ahead = [(int(round((ts - t0) / 60.0)), mm) for ts, mm in grid
             if ts + STEP * 60 > t0 and (ts - t0) / 60.0 <= NOWCAST_WINDOW]

    wet_now = cond in WET
    # The grid's own opinion of right now, used only when no station saw rain.
    if not wet_now and ahead and ahead[0][0] <= 0:
        wet_now = ahead[0][1] >= WET_MM * 2

    starts_in = stops_in = lasts = None
    fut = [(m, mm) for m, mm in ahead if m > 0]
    if wet_now:
        for m, mm in fut:
            if mm < WET_MM:
                stops_in = max(m, 5)
                break
    else:
        for m, mm in fut:
            if mm >= WET_MM:
                starts_in = max(m, 5)
                break
        if starts_in is not None:
            end = None
            for m, mm in fut:
                if m > starts_in and mm < WET_MM:
                    end = m
                    break
            lasts = None if end is None else end - starts_in

    kind, headline, detail = "clear", None, None

    if wet_now:
        kind = "stopping" if stops_in is not None else "ongoing"
        heavy = cond == "pouring"
        snow = cond in ("snowy", "snowy-rainy") or (cond not in WET and _snow_likely(o))
        word = "Heavy rain" if heavy else "Snow" if snow else "Rain"
        headline = (f"{word} stopping in {_mins_words(stops_in)}"
                    if stops_in is not None else f"{word} for the next hour")
        detail = o.get("text")
    elif starts_in is not None:
        kind = "starting"
        word = "Snow" if _snow_likely(o, starts_in) else "Rain"
        headline = f"{word} starting in {_mins_words(starts_in)}"
        detail = (f"about {_mins_words(lasts)} of it" if lasts
                  else "expected to continue")
    else:
        headline = _phrase(cond, o.get("station_text") or "")
        detail = (f"No {'snow' if _snow_likely(o) else 'rain'} for the next 2 hours"
                  if ahead else None)

    # Thunder that is real but not overhead gets said out loud rather than
    # silently repainting the sky - the mistake that put a thunderstorm on a
    # cloudless board.
    if o.get("thunder_kind") and not o.get("thunder_near"):
        mi = o.get("thunder_mi")
        kind = "nearby-storm" if kind == "clear" else kind
        detail = ("Lightning %s away" % _mi_words(mi)) if mi else "Storms in the area"
    elif cond in ("lightning", "lightning-rainy"):
        # The storm is the headline even when it is also raining. "Rain
        # stopping in 10 min" is true during a thunderstorm and is not what
        # somebody glancing at the board needs to be told; the timing moves
        # down to the detail line, where it still gets said.
        kind = "thunder"
        when = (f"{word.lower()} stopping in {_mins_words(stops_in)}"
                if wet_now and stops_in is not None else None)
        detail = when or o.get("text") or detail
        headline = "Thunderstorm"

    # An alert outranks everything: it is the thing the user needs to know.
    if act:
        a = act[0]
        kind = "alert"
        headline = a["event"]
        detail = " · ".join(x for x in (a.get("what"), _until_words(a.get("until")))
                                if x) or a.get("headline") or detail

    return {
        "kind": kind, "headline": headline, "detail": detail,
        "condition": cond, "observed": bool(o.get("observed")),
        "source": o.get("source"), "text": o.get("text"),
        "temp_c": o.get("temp_c"),
        "starts_in": starts_in, "stops_in": stops_in, "lasts": lasts,
        "alerts": act,
        "minutes": [{"in": m, "mm": round(mm, 2)} for m, mm in ahead],
        "grid_min": STEP,
    }


def _mi_words(mi: float | None) -> str:
    if mi is None:
        return "nearby"
    return f"{int(round(mi))} mi"


# WMO codes for thunderstorm: 95 plain, 96 and 99 with hail.
WMO_THUNDER = {95, 96, 99}
_thunder = False
_thunder_at = 0.0


def _model_thunder() -> bool:
    """Is a model calling this a thunderstorm right now?

    The last line of defence, and the weakest one - it is still a model, and a
    model is what missed the storm in the first place. It earns its place only
    because it fails in the opposite direction to the station reports: a METAR
    says "thunder" when somebody at that airport *hears* it, so a cell two miles
    from the runway and directly overhead here goes unreported. Between the two,
    something has to notice.
    """
    global _thunder, _thunder_at
    if time.time() - _thunder_at < OBS_TTL:
        return _thunder
    _thunder_at = time.time()
    here = _home_latlon()
    if not here:
        return _thunder
    try:
        r = httpx.get(OPEN_METEO, timeout=8.0, params={
            "latitude": round(here[0], 3), "longitude": round(here[1], 3),
            "current": "weather_code", "timezone": "UTC",
        })
        r.raise_for_status()
        code = ((r.json() or {}).get("current") or {}).get("weather_code")
        _thunder = int(code) in WMO_THUNDER if code is not None else _thunder
    except Exception:
        pass                            # keep whatever was last known
    return _thunder


def now() -> dict:
    """The single answer to "what is it doing outside", and where it came from.

    Observation first, forecast second. The `source` field is part of the
    answer on purpose: a dashboard that cannot say where a number came from
    cannot be checked, and this one was wrong for a whole thunderstorm before
    anybody could see which layer to blame.
    """
    o = observed()
    if o.get("condition"):
        return {**o, "observed": True}
    with _lock:
        _load()
        cond = _state.get("last_condition")
    return {"condition": cond, "observed": False, "text": None,
            "source": f"forecast ({ENTITY})",
            "station": None, "age_min": None, "cloud": None}


# How much water to put in the current hour when the station says it is raining
# and the model says it is not. These are not measurements - the METAR
# intensity words are what there is - but they put the hour on the right side
# of WET_MM so the strip draws rain where rain is falling, and they are
# labelled `observed` in the row so nothing downstream mistakes them for a
# gauge reading.
OBS_MM = {"rainy": 1.0, "pouring": 6.0, "lightning-rainy": 4.0,
          "hail": 3.0, "snowy": 1.0, "snowy-rainy": 1.5}


def raw_keys() -> list[str]:
    """Every key the current hourly rows actually carry.

    Diagnostic: what a weather integration sends differs by source, and the
    only honest way to know whether a field exists here is to look.
    """
    return sorted(_hours[0].keys()) if _hours else []


_daily: dict = {}
_daily_at = 0.0


def today() -> dict:
    """The daily row for today: high, low, and the day's own condition.

    The hourly rows only run forward from now, so by the evening they cannot
    say what the day's high was. This can.
    """
    global _daily, _daily_at
    if time.time() - _daily_at >= FORECAST_TTL:
        rows = _forecast_rows(kind="daily")
        _daily_at = time.time()
        if rows:
            r = rows[0]
            _daily = {"condition": r.get("condition"),
                      "high": r.get("temperature"), "low": r.get("templow"),
                      "precipitation": r.get("precipitation"),
                      "humidity": r.get("humidity"), "uv": r.get("uv_index")}
    return dict(_daily)


def forecast_source() -> str:
    """"ha" or "open-meteo" - where the rows in hand actually came from."""
    return _hours_src


def summary() -> dict:
    with _lock:
        _load()
        last = _state.get("last_rain")
        return {
            "entity": ENTITY,
            "condition": _state.get("last_condition"),
            "raining_now": bool(_state.get("wet_confirmed"))
                           and _state.get("last_condition") in WET,
            "condition_says_wet": _state.get("last_condition") in WET,
            "precip_mm": _state.get("precip_mm"),
            "last_wet_condition": _state.get("last_wet_condition") if last else None,
            "hours_since_rain": round((time.time() - last) / 3600, 2) if last else None,
            "wet_conditions": sorted(WET),
        }
