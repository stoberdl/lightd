"""The full 24-hour schedule, with the scenes each hour actually sets.

Because the theme is derived from the hour rather than a running counter, this
is exactly what will run every day - not a sample.
"""

import json
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import daycycle, themes  # noqa: E402

# resolve each theme once; 24 hours only use a handful of distinct themes
cache: dict[str, dict] = {}


def theme_detail(theme_id: str) -> dict:
    if theme_id in cache:
        return cache[theme_id]
    doc = themes.load_theme(theme_id)
    res = themes.resolve(theme_id)
    scenes = Counter()
    fallbacks = Counter()
    for s in res.steps:
        if s.action == "scene":
            scenes[s.why.replace("scene ", "").strip("'")] += 1
        elif s.action == "power":
            fallbacks["switched on only"] += 1
        else:
            fallbacks[f"{s.action} fallback"] += 1
    fb = doc.get("fallback") or {}
    cache[theme_id] = {
        "name": doc.get("name", theme_id),
        "kelvin": fb.get("kelvin"),
        "scenes": [{"scene": k, "devices": v} for k, v in scenes.most_common()],
        "other": [{"how": k, "devices": v} for k, v in fallbacks.most_common()],
        "devices": len(res.steps),
    }
    return cache[theme_id]


rows = []
for row in daycycle.schedule():
    d = theme_detail(row["theme"])
    off = row.get("off") or []
    # scene counts are computed without the band's off-list, so subtract those
    scenes = [s for s in d["scenes"]]
    rows.append({
        "hour": row["hour"],
        "band": row["band"],
        "brightness": row["brightness"],
        "theme_id": row["theme"],
        "theme": d["name"],
        "kelvin": d["kelvin"],
        "scenes": scenes,
        "other": d["other"],
        "off": off,
        "off_count": len(off),
    })

print(json.dumps(rows, indent=2, ensure_ascii=False))
