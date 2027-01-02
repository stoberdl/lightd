"""Seed the shared context with what this session established.

Everything here cost real work to find out and none of it is derivable from
live state, so it is exactly what the other agent should not have to
rediscover. Re-running is safe: facts are keyed and overwrite.
"""

from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
import httpx

BASE = "http://127.0.0.1:8787"
TOKEN = (Path(__file__).resolve().parent.parent / "secrets" / "host.token"
         ).read_text(encoding="utf-8").strip()
H = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json",
     "X-Actor": "host:claude"}

FACTS = {
    "dreamview_is_reachable": {
        "value": "DreamView IS controllable through the API. `dreamViewToggle` "
                 "is a real capability on Bedroom Lamp (H607C) and Floor Lamp "
                 "(H60B0). The three DreamViewScenic *groups* separately "
                 "expose only powerSwitch, and powering those on resumes "
                 "whichever mode the Govee app last had - including the AI "
                 "filter. Drive both: the toggle on the lamps, power on the "
                 "groups.",
        "why": "Corrects an earlier wrong entry. The first probe only listed "
               "capabilities for the DreamViewScenic groups and concluded "
               "DreamView was unreachable. Enumerating capabilities across "
               "ALL devices on 2026-09-04 found toggle/dreamViewToggle on two "
               "lamps. Verified by firing it: HTTP 200, transport cloud. "
               "LESSON: check the whole device set before concluding a Govee "
               "feature is absent - capabilities are per-device.",
    },
    "govee_full_capability_set": {
        "value": ["powerSwitch", "brightness", "colorRgb", "colorTemperatureK",
                  "lightScene", "diyScene", "snapshot", "musicMode",
                  "segmentedBrightness", "segmentedColorRgb", "gradientToggle",
                  "dreamViewToggle", "baseLightToggle", "bottomLightToggle",
                  "pillarLightToggle", "rippleLightToggle", "sideLightToggle",
                  "presetScene"],
        "why": "Enumerated from the live Govee device list on 2026-09-04. All "
               "of these are now driveable via POST "
               "/devices/{id}/capability - nothing is hardcoded, the payload "
               "is built from each device's own published spec. "
               "GET /devices/{id}/capabilities lists what one device has.",
    },
    "snapshots_exist": {
        "value": "One Govee snapshot exists ('Christmas'), on 8 devices. "
                 "Snapshots are states saved from the Govee mobile app and "
                 "are applied like scenes.",
        "why": "dynamic_scene/snapshot options in the live device list. This "
               "is the route for reproducing any app-only look the API cannot "
               "construct: set it up in the app, save a snapshot, then apply "
               "the snapshot by name.",
    },
    "dreamview_ids": {
        "value": ["10148891", "10148892", "10148897"],
        "why": "All three DreamView groups share the name 'Scenic DreamView', "
               "so a name addresses only the first. The `dreamview` group "
               "holds ids instead.",
    },
    "ha_entity_map": {
        "value": {"light.h6022": "Table Lamp living room",
                  "light.h6022_2": "Table Lamp",
                  "light.h6046": "TV Light Bars",
                  "light.h607c": "Bedroom Lamp",
                  "light.h60b0": "Floor Lamp",
                  "light.h6159": "Bookcase light",
                  "light.h615c": "Kitchen Top Lights"},
        "why": "Resolved from HA's device registry via device_attr identifiers, "
               "not guessed. The two H6022 entries are easy to get backwards "
               "and the docs had them swapped until 2026-09-04.",
    },
    "tvs_report_unavailable": {
        "value": "media_player.bedroom_tv and media_player.living_room_tv are "
                 "Google Cast devices. When off they report 'unavailable', not "
                 "'off'. A trigger written {'from':'off','to':'on'} never fires.",
        "why": "Observed directly: both baselined at 'unavailable' while the "
               "TVs were off.",
    },
    "bathroom_bulbs_unconfirmed": {
        "value": False,
        "why": "The `bathroom_bulbs` group is a GUESS (Bathroom light 1,2,3). "
               "There are four 'Bathroom light' and two 'Kitchen light' "
               "devices and the Govee names do not all match the room the bulb "
               "is now in. The user said the bathroom bulbs were on 07:00-08:00 "
               "on 2026-09-04 but could not check which. GET /groups/observed "
               "clusters bulbs that come online together and should settle it.",
    },
    "offline_devices": {
        "value": ["Bathroom light 1", "Bathroom light 2", "Bathroom light 3",
                  "Bathroom light 4", "Kitchen light 1", "Couch light"],
        "why": "Six of nineteen devices are usually unreachable - they are on "
               "wall switches, so they report offline when the switch is off. "
               "Do not present them as failures; a theme apply reporting "
               "'13 of 19' is healthy.",
    },
    "lan_disabled_deliberately": {
        "value": "lightd's own LAN fast path is OFF on purpose.",
        "why": "Govee's LAN API serves one controller at a time. Home "
               "Assistant's govee_light_local integration owns these devices "
               "and reaches seven where lightd only ever managed four, at the "
               "same 20-80ms. Two controllers just means whoever asked last "
               "wins. Read device state from HA, not from lightd.",
    },
    "scene_before_brightness": {
        "value": "Always set a Govee scene BEFORE brightness, never after.",
        "why": "A scene carries its own brightness level, so setting "
               "brightness first has it silently overwritten. apply.py orders "
               "it correctly; a hand-written `sequence` action must too.",
    },
    "scene_readback_impossible": {
        "value": "Which scene a light is running cannot be read back, ever.",
        "why": "Govee never reports lightScene in device state. Track intent "
               "and describe it as intent. Snapshot-and-restore cannot "
               "preserve a scene.",
    },
    "http_200_means_accepted": {
        "value": "Govee returns HTTP 200 for offline devices that did nothing.",
        "why": "An accepted command proves the cloud took the request, not "
               "that the light obeyed. Use ?verify=true and read "
               "summary.confirmed / summary.unconfirmed.",
    },
    "day_cycle_pace_decision": {
        "value": "The day cycle runs every 3 hours (07,10,13,16,19,22) and not "
                 "overnight. Daytime bands are power_on:true at 100%. The "
                 "22:00 band is power_on:false.",
        "why": "It used to run hourly and switch everything on, which meant a "
               "lamp set from Google Home was overwritten within the hour. The "
               "user asked for 3-hour intervals, all lights on at 100% during "
               "the day. 22:00 does not switch things on because the night "
               "rules dim everything to 1% an hour later anyway.",
    },
    "overrides_are_the_point": {
        "value": "Manual changes hold a device for 3 hours; scheduled applies "
                 "skip held devices.",
        "why": "This is what makes a 3-hourly all-on cycle tolerable. A held "
               "light showing the 'wrong' theme is CORRECT behaviour - never "
               "clear a hold to make an apply look tidier.",
    },
    "no_internet_exposure": {
        "value": "Nothing in lightd reaches the internet except Govee's cloud "
                 "API for scenes. ntfy, push notifications and the /push and "
                 "/quiet endpoints were all removed.",
        "why": "The user explicitly stopped exposing this to the internet. If "
               "you find docs mentioning push approval, they are stale.",
    },
}

DROP = ["dreamview_api_limit"]      # superseded; it was wrong

NOTES = [
    ("Corrected the DreamView finding: dreamViewToggle is a real capability on "
     "two lamps. The earlier 'DreamView is unreachable' fact was wrong because "
     "the probe only looked at the DreamViewScenic groups.", ["correction"]),
    ("Every Govee capability is now driveable via POST "
     "/devices/{id}/capability, validated against each device's own published "
     "spec. Added expression conditions (/expr) so conditionals can be written "
     "as code from the main PC instead of needing a new declarative type each "
     "time.", ["session", "engine"]),
    ("Reworked the automation engine on 2026-09-04: added any_state and device "
     "triggers, the weather condition, dim_on_lights, {{trigger}} substitution, "
     "cron hour lists, device groups, and the manual-override hold system. Ten "
     "automations installed - see GET /today.", ["session", "engine"]),
    ("Added shared context (/context) and a grouped lever index (/levers) so "
     "the host and main-PC agents stop re-deriving the same findings.",
     ["session", "context"]),
]

QUESTIONS = [
    ("Which three bulbs are physically in the bathroom? The group currently "
     "holds Bathroom light 1, 2 and 3, but the Govee names do not all match "
     "the room. Check GET /groups/observed first - it may already have "
     "clustered them by wall switch.",
     "The 'Bathroom bulbs on -> candlelight 100%' and 'Bathroom bulbs on at "
     "night -> 1%' automations may be targeting the wrong lights."),
]


def main():
    for key in DROP:
        r = httpx.delete(f"{BASE}/context/facts/{key}", headers=H, timeout=20)
        if r.status_code == 200:
            print(f"200  DROPPED (was wrong)  {key}")

    for key, f in FACTS.items():
        r = httpx.post(f"{BASE}/context/facts/{key}", headers=H, json=f,
                       timeout=20)
        print(f"{r.status_code}  fact  {key}")

    existing = httpx.get(f"{BASE}/context", headers=H, timeout=20).json()
    seen = {n["text"][:60] for n in existing["recent_notes"]}
    for text, tags in NOTES:
        if text[:60] in seen:
            continue
        r = httpx.post(f"{BASE}/context/notes", headers=H,
                       json={"text": text, "tags": tags}, timeout=20)
        print(f"{r.status_code}  note")

    asked = {q["question"][:60] for q in existing["open_questions"]}
    for question, blocking in QUESTIONS:
        if question[:60] in asked:
            continue
        r = httpx.post(f"{BASE}/context/questions", headers=H,
                       json={"question": question, "blocking": blocking},
                       timeout=20)
        print(f"{r.status_code}  question")


if __name__ == "__main__":
    main()
