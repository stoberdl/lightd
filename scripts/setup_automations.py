"""Install the apartment's automation set.

Idempotent: an automation with the same name is replaced rather than
duplicated, so this can be re-run after editing the list below.

Everything here is also editable from the frontend - this file only decides
what exists on a fresh install.
"""

import json
import sys
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
import httpx

BASE = "http://127.0.0.1:8787"
TOKEN = (Path(__file__).resolve().parent.parent / "secrets" / "host.token"
         ).read_text(encoding="utf-8").strip()
H = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
     "X-Actor": "host:setup"}

# Weekday nights end at 23:00; Friday and Saturday nights end at midnight.
# Sunday appears in both lists on purpose: Sunday *midnight* closes Saturday
# night, and Sunday *23:00* closes Sunday night before the working week.
LATE_NIGHTS = ["sat", "sun"]          # 00:00 - i.e. Fri night and Sat night
EARLY_NIGHTS = ["mon", "tue", "wed", "thu", "sun"]

AUTOMATIONS = [
    # ---------------------------------------------------------- the day cycle
    {
        "name": "Time of day",
        "trigger": {"type": "cron", "hour": [7, 10, 13, 16, 19, 22],
                    "minute": 0},
        "action": {"type": "timeofday"},
    },

    # ------------------------------------------------------------ the TV rules
    # Two rules on the same trigger, split by time of day, because the bedroom
    # TV means opposite things morning and evening: waking up, or settling in
    # to watch something. Without the split they would contradict each other
    # over the bedroom lamp every morning.
    {
        "name": "Bedroom TV on in the morning -> everything on, 100%",
        "trigger": {"type": "state", "entity": "media_player.bedroom_tv",
                    "to": "on", "for_seconds": 5},
        "conditions": [{"type": "time", "after": "05:00", "before": "12:00"}],
        # timeofday rather than a fixed theme, so the wake-up uses whatever
        # the day cycle would have chosen anyway - just earlier, and lit.
        "action": {"type": "timeofday", "power_on": True, "brightness": 100},
    },
    {
        "name": "Bedroom TV on -> bedroom lamp off",
        "trigger": {"type": "state", "entity": "media_player.bedroom_tv",
                    "to": "on", "for_seconds": 5},
        "conditions": [{"type": "time", "after": "12:00", "before": "05:00"}],
        "action": {"type": "command", "device": "Bedroom Lamp",
                   "action": "power", "value": False},
    },
    # The living room TV drives the LIVING ROOM lights. The Bedroom Lamp was
    # in here briefly and should not have been - it has a dreamViewToggle, but
    # a TV in another room is no reason to change it.
    #
    # The TV backlight (H6099) has no dreamViewToggle of its own: on that
    # model DreamView is owned by the DreamViewScenic group, so powering the
    # groups on is what puts the backlight into DreamView, resuming whichever
    # mode the Govee app last had - the AI filter included. The Floor Lamp
    # does expose the toggle, so it gets it directly.
    {
        "name": "Living room TV on -> DreamView",
        "trigger": {"type": "state", "entity": "media_player.living_room_tv",
                    "to": "on", "for_seconds": 5},
        "action": {"type": "sequence", "steps": [
            {"type": "command", "device": "Living Room TV Backlig",
             "action": "power", "value": True},
            {"type": "command", "device": "dreamview",
             "action": "power", "value": True},
            {"type": "capability", "device": "Floor Lamp",
             "instance": "dreamViewToggle", "value": True},
        ]},
    },

    # --------------------------------------------------------- bathroom bulbs
    # The scene comes first and the brightness second: a Govee scene carries
    # its own level, so setting brightness first just gets overwritten.
    {
        "name": "Bathroom bulbs on -> candlelight 100%",
        "trigger": {"type": "device", "device": "bathroom_bulbs", "to": "on"},
        "conditions": [{"type": "time", "after": "07:00", "before": "23:00"}],
        "action": {"type": "sequence", "steps": [
            {"type": "command", "device": "bathroom_bulbs",
             "action": "scene", "value": "Candlelight"},
            {"type": "command", "device": "bathroom_bulbs",
             "action": "brightness", "value": 100},
        ]},
    },
    {
        "name": "Bathroom bulbs on at night -> 1%",
        "trigger": {"type": "device", "device": "bathroom_bulbs", "to": "on"},
        "conditions": [{"type": "time", "after": "23:00", "before": "07:00"}],
        "action": {"type": "command", "device": "bathroom_bulbs",
                   "action": "brightness", "value": 1},
    },

    # ------------------------------------------------------------------ rain
    # Checked on the same 3-hourly rhythm as the day cycle, one minute later so
    # it lands after it and wins. `within_hours: 3` is what makes it stay put
    # after a shower passes instead of snapping back the moment the sun returns.
    {
        "name": "Rainy day -> rain blues",
        "trigger": {"type": "cron", "hour": [7, 10, 13, 16, 19], "minute": 1},
        "conditions": [{"type": "weather", "within_hours": 3}],
        "action": {"type": "theme", "theme": "rainy", "brightness": 100},
    },

    # ----------------------------------------------------------------- night
    {
        "name": "Weeknight 23:00 -> dim what is lit to 1%",
        "trigger": {"type": "cron", "hour": 23, "minute": 0},
        "conditions": [{"type": "weekday", "days": EARLY_NIGHTS}],
        "action": {"type": "dim_on_lights", "value": 1},
    },
    {
        "name": "Weekend midnight -> dim what is lit to 1%",
        "trigger": {"type": "cron", "hour": 0, "minute": 0},
        "conditions": [{"type": "weekday", "days": LATE_NIGHTS}],
        "action": {"type": "dim_on_lights", "value": 1},
    },
    {
        # One rule for every light, present and future: {{trigger}} is replaced
        # with whichever entity actually changed.
        "name": "Any light switched on at night -> 1%",
        "trigger": {"type": "any_state", "domain": "light", "to": "on",
                    "for_seconds": 3},
        "conditions": [{"type": "time", "after": "23:00", "before": "07:00"}],
        "action": {"type": "ha", "service": "light.turn_on",
                   "entity": "{{trigger}}", "data": {"brightness_pct": 1}},
    },
]


def main():
    existing = httpx.get(f"{BASE}/automations", headers=H, timeout=20).json()
    by_name = {a["name"]: a["id"] for a in existing["automations"]}

    wanted = {a["name"] for a in AUTOMATIONS}
    for name, auto_id in by_name.items():
        if name not in wanted:
            r = httpx.delete(f"{BASE}/automations/{auto_id}", headers=H, timeout=20)
            print(f"removed  {name}  ({r.status_code})")

    for spec in AUTOMATIONS:
        if spec["name"] in by_name:
            httpx.delete(f"{BASE}/automations/{by_name[spec['name']]}",
                         headers=H, timeout=20)
        r = httpx.post(f"{BASE}/automations", headers=H, json=spec, timeout=30)
        if r.status_code >= 400:
            print(f"FAILED   {spec['name']}: {r.status_code} {r.text}")
            continue
        body = r.json()
        print(f"{body['status']:9} {spec['name']}")

    print()
    final = httpx.get(f"{BASE}/automations", headers=H, timeout=20).json()
    for job in final["scheduled"]:
        print("  armed:", json.dumps(job))


if __name__ == "__main__":
    sys.exit(main())
