"""Check how much of the apartment a mood keyword can actually cover.

Only worth building a theme from a keyword that reaches most scene-capable
devices; anything less leans on the fallback and looks inconsistent.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import themes  # noqa: E402

WORDS = sys.argv[1:] or [
    "fall", "christmas", "halloween", "ocean", "forest", "sunset", "sunrise",
    "fire", "aurora", "rainbow", "party", "candlelight", "snow", "starry",
    "romantic", "reading", "movie", "relax", "meditation", "night light",
    "dance", "thunderstorm", "cherry", "desert", "warm", "dusk", "sky",
]

rows = []
for w in WORDS:
    s = themes.suggest(w, top=40)
    capable = s["scene_capable_devices"]
    covered, picks = set(), []
    for c in s["candidates"]:
        new = set(c["on"]) - covered
        if not new:
            continue
        picks.append(c["name"])
        covered |= new
        if len(covered) >= capable:
            break
    rows.append((len(covered), capable, w, picks[:3]))

rows.sort(reverse=True)
print(f"{'coverage':<10} {'keyword':<16} scenes used")
print("-" * 74)
for got, capable, w, picks in rows:
    flag = "  <-- full" if got == capable else ""
    print(f"{got:>3}/{capable:<6} {w:<16} {', '.join(picks)}{flag}")
