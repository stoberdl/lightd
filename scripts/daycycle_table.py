"""Join the day cycle to its themes, with an approximate colour for each.

Govee never exposes the RGB a built-in scene produces, so the only numeric
colour a theme actually carries is its fallback colour temperature. That is
what gets rendered here - the scene names are listed alongside it.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd import daycycle, themes  # noqa: E402


def kelvin_to_rgb(k: int) -> str:
    """See the code below."""
    t = k / 100.0
    if t <= 66:
        r = 255
        g = 99.4708025861 * (t ** 0) * (__import__("math").log(t) if t > 0 else 0) - 161.1195681661
        g = 99.4708025861 * __import__("math").log(t) - 161.1195681661
        b = 0 if t <= 19 else 138.5177312231 * __import__("math").log(t - 10) - 305.0447927307
    else:
        r = 329.698727446 * ((t - 60) ** -0.1332047592)
        g = 288.1221695283 * ((t - 60) ** -0.0755148492)
        b = 255
    clamp = lambda v: max(0, min(255, int(round(v))))
    return "#{:02X}{:02X}{:02X}".format(clamp(r), clamp(g), clamp(b))


theme_info = {}
for t in themes.list_themes():
    doc = themes.load_theme(t["id"])
    res = themes.resolve(t["id"])
    fb = doc.get("fallback") or {}
    kelvin = fb.get("kelvin")
    theme_info[t["id"]] = {
        "name": doc.get("name", t["id"]),
        "kelvin": kelvin,
        "hex": kelvin_to_rgb(kelvin) if kelvin else None,
        "color": fb.get("color"),
        "own_brightness": doc.get("brightness"),
        "scenes": sorted({s.why.replace("scene ", "").strip("'")
                          for s in res.steps if s.action == "scene"}),
        "devices": len(res.steps),
    }

bands = []
for b in daycycle.load_bands():
    bands.append({
        "name": b["name"],
        "from": b["from"],
        "brightness": b["brightness"],
        "themes": [{"id": tid, **theme_info[tid]} for tid in b["themes"]],
    })

print(json.dumps({"bands": bands, "themes": theme_info}, indent=2, ensure_ascii=False))
