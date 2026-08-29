"""Dump every theme: the scenes it uses, its fallback colour, and brightness."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import themes  # noqa: E402

rows = []
for t in themes.list_themes():
    doc = themes.load_theme(t["id"])
    res = themes.resolve(t["id"])
    fb = doc.get("fallback") or {}
    rows.append({
        "id": t["id"],
        "name": doc.get("name", t["id"]),
        "brightness": doc.get("brightness"),
        "match": doc.get("match", []),
        "overrides": doc.get("overrides", {}),
        "fallback_kelvin": fb.get("kelvin"),
        "fallback_color": fb.get("color"),
        "devices": len(res.steps),
        # which distinct scene names actually get used across the flat
        "scenes_used": sorted({s.why.replace("scene ", "").strip("'")
                               for s in res.steps if s.action == "scene"}),
    })

print(json.dumps(rows, indent=2, ensure_ascii=False))
