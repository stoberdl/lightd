"""Time-of-day lighting: pick a theme and a brightness that suit the hour.

Two things vary through the day. Which themes are appropriate - cool and
functional at noon, warm and dim late - and how bright they should be. Both
live in config/daycycle.yaml so they can be tuned without touching code.
"""

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "daycycle.yaml"


class _Dumper(yaml.SafeDumper):
    """Quotes every time-like string on the way out.

    YAML 1.1 reads a bare `10:00` as sexagesimal 600, and a bare `off` as the
    boolean false - which is exactly how the overnight device list silently
    vanished from this file once already. PyYAML quotes most of these on its
    own, but "most" is not a property worth relying on in the file that
    decides what the apartment does at 3am.
    """


def _quoted_times(dumper, value):
    style = "'" if (":" in value or value.lower() in
                    ("on", "off", "yes", "no", "true", "false")) else None
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style=style)


_Dumper.add_representer(str, _quoted_times)


def _minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def load_bands() -> list[dict]:
    doc = yaml.safe_load(CONFIG.read_text(encoding="utf-8")) or {}
    bands = doc.get("bands") or []
    if not bands:
        raise ValueError(f"no bands defined in {CONFIG}")
    return sorted(bands, key=lambda b: _minutes(b["from"]))


def save_bands(doc: dict):
    """Write the band config back, preserving the explanatory header.

    The comments in that file are the only record of *why* the pace and
    power_on settings are what they are, and an agent editing bands through
    the API would otherwise silently delete them.
    """
    header = []
    if CONFIG.exists():
        for line in CONFIG.read_text(encoding="utf-8").splitlines():
            if line.startswith("bands:"):
                break
            header.append(line)
    body = yaml.dump(doc, Dumper=_Dumper, sort_keys=False,
                     allow_unicode=True, default_flow_style=False)
    atomic.write_text(CONFIG, "\n".join(header).rstrip() + "\n\n" + body,
                      encoding="utf-8")


def current_band(now: datetime | None = None, tzname: str = "America/New_York") -> dict:
    """The band covering this moment.

    Bands are half-open [from, next_from). Before the first band's start we
    wrap to the last band of the day, which is what makes an overnight band
    spanning midnight work without special-casing it.
    """
    now = now or datetime.now(ZoneInfo(tzname))
    minute_of_day = now.hour * 60 + now.minute
    bands = load_bands()

    chosen = bands[-1]                      # wrap-around for pre-first-band
    for b in bands:
        if _minutes(b["from"]) <= minute_of_day:
            chosen = b
        else:
            break
    return chosen


def pick(cursor: int = 0, now: datetime | None = None,
         tzname: str = "America/New_York") -> dict:
    """Choose the theme and brightness for a given moment.

    The theme rotates by *day*, not by hour. It used to advance every hour
    within a band, which made sense when the cycle fired hourly; now that a
    band gets one apply, an hour-based index would pin every band to its first
    theme forever. Keying on the day keeps the whole thing deterministic - the
    same date always resolves the same way, so the schedule can be published
    and reasoned about - while still varying from one day to the next.

    `cursor` is accepted for compatibility and deliberately ignored.
    """
    now = now or datetime.now(ZoneInfo(tzname))
    band = current_band(now, tzname)
    themes = band["themes"]

    minute_of_day = now.hour * 60 + now.minute
    start = _minutes(band["from"])
    if minute_of_day < start:          # band began yesterday (wraps midnight)
        elapsed = minute_of_day + 1440 - start
    else:
        elapsed = minute_of_day - start

    bands = load_bands()
    band_index = next((i for i, b in enumerate(bands)
                       if b["name"] == band["name"]), 0)
    # Offset by the band so consecutive bands on the same day do not all land
    # on the same entry of their (often overlapping) theme lists.
    # The day is the one the band began on: at 1am it is still last evening's theme.
    # Lights handed back by a TV after midnight used to get the next day's.
    began = now - timedelta(days=1) if minute_of_day < start else now
    index = (began.timetuple().tm_yday + band_index) % len(themes)

    return {
        "band": band["name"],
        "from": band["from"],
        "theme": themes[index],
        "brightness": int(band["brightness"]),
        # False means: restyle what is lit, never switch a dark light on.
        "power_on": bool(band.get("power_on", False)),
        "hour_in_band": elapsed // 60,
        "pool": themes,
        # NB the config key is `off_devices`, not `off`: YAML 1.1 parses a bare
        # `off` key as the boolean false, so the list silently disappeared.
        "off": list(band.get("off_devices") or []),
    }


def apply_hours() -> list[int]:
    """The hours the "Time of day" automation really fires, read from the rule
    itself. This used to be a list kept here by hand, and it still said six
    times a day weeks after the rule had gone down to two."""
    from . import automations
    hours: set[int] = set()
    for a in automations.load():
        t = a.get("trigger") or {}
        if (a.get("action") or {}).get("type") == "timeofday" and t.get("type") == "cron" \
                and a.get("enabled") and a.get("status") == "approved":
            h = t.get("hour")
            hours |= {int(x) for x in (h if isinstance(h, list) else [h]) if str(x).isdigit()}
    return sorted(hours) or [7, 16]


def schedule(tzname: str = "America/New_York",
             hours: list[int] | None = None) -> list[dict]:
    """What the cycle will do today, one row per apply. Deterministic, so this
    is exactly what will run - not an example."""
    from datetime import date
    today = date.today()
    rows = []
    for hour in (hours if hours is not None else apply_hours()):
        moment = datetime(today.year, today.month, today.day, hour, 0,
                          tzinfo=ZoneInfo(tzname))
        choice = pick(now=moment, tzname=tzname)
        rows.append({"hour": f"{hour:02d}:00", **choice})
    return rows


def describe(tzname: str = "America/New_York") -> dict:
    """The whole day's plan, for showing a human or an agent what to expect."""
    bands = load_bands()
    now = datetime.now(ZoneInfo(tzname))
    active = current_band(now, tzname)
    return {
        "now": now.strftime("%Y-%m-%d %H:%M %Z"),
        "active_band": active["name"],
        "applies_at": [f"{h:02d}:00" for h in apply_hours()],
        "pace": "at the hours in applies_at, and not at all overnight",
        "bands": [
            {
                "name": b["name"],
                "from": b["from"],
                "brightness": b["brightness"],
                "power_on": bool(b.get("power_on", False)),
                "themes": b["themes"],
                "active": b["name"] == active["name"],
            }
            for b in bands
        ],
    }
