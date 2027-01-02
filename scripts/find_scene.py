"""Search every device's scene catalogue for a theme keyword.

Usage: python find_scene.py fall autumn maple harvest
"""

import json
import sys
from pathlib import Path
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)

DATA = Path(__file__).resolve().parent.parent / "data"

TERMS = [t.lower() for t in sys.argv[1:]] or ["fall"]

scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))

for label, catalogue in (("BUILT-IN", scenes), ("DIY", diy)):
    print(f"=== {label} ===")
    for dev, info in catalogue.items():
        hits = [
            s for s in info["scenes"]
            # normalise the non-breaking spaces Govee uses in scene names
            if any(t in s["name"].replace("\xa0", " ").lower() for t in TERMS)
        ]
        if hits:
            print(f"  {dev:<24} {info['sku']:<7} " + ", ".join(
                f"{h['name'].replace(chr(160), ' ')}" for h in hits
            ))
    print()
