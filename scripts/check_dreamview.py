"""Passes only if the living room TV is on and its backlight itself says it is in video mode (DreamView).

Govee's "ok" is never used. Takes the light's own answer from lightd's log if it is under 5 minutes old,
otherwise asks the light over Bluetooth. Reads only, changes nothing.
"""
import asyncio
import datetime as dt
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd import dreamble, tvs  # noqa: E402

TV = "tv.living_room"


def logged():
    """The backlight's last answer since the TV last came on, if it is fresh."""
    with open(ROOT / "logs" / "audit.jsonl", "rb") as f:
        f.seek(0, 2); f.seek(max(0, f.tell() - 2_000_000))
        rows = f.read().decode("utf-8", "replace").splitlines()
    for line in reversed(rows):
        if '"tv_video_' not in line or TV not in line:
            continue
        r = json.loads(line)
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(r["ts"])).total_seconds()
        return r if r["event"] == "tv_video_check" and "video" in r and age < 300 else None
    return None


async def main():
    state = (await tvs.states()).get(TV, {}).get("state")
    if state != "on":
        print(f"DREAMVIEW FAIL: the living room TV is {state or 'not answering'}, so DreamView can't be checked")
        return 1
    r = logged()
    how = "from the light's answer in the last 5 minutes"
    if not r:
        how = "asked the light just now"
        try:
            r = await dreamble.read(json.loads((ROOT / "data" / "tvs.json").read_text())[TV]["dreamview"]["ble"])
        except Exception as e:
            print(f"DREAMVIEW FAIL: the TV is on but its backlight didn't answer ({type(e).__name__}: {e})")
            return 1
    good = bool(r.get("power") and r.get("video"))
    print(f"DREAMVIEW {'PASS' if good else 'FAIL'}: TV on, backlight {'on' if r.get('power') else 'off'}, "
          f"{'video' if r.get('video') else 'NOT video'} mode ({how})")
    return 0 if good else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
