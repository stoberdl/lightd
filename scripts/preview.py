"""Preview what a theme would do, without touching a light.

Usage: python preview.py fall
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import themes  # noqa: E402

theme_id = sys.argv[1] if len(sys.argv) > 1 else "fall"

problems = themes.validate(theme_id)
print(f"validate {theme_id}: " + ("OK" if not problems else ""))
for p in problems:
    print("   -", p)

d = themes.resolve(theme_id).as_dict()
print(f"\n{d['theme']}  ->  {d['summary']}\n")
for s in d["steps"]:
    val = s["value"]
    shown = val if not isinstance(val, dict) else f"id={val.get('id')}"
    print(f"  {s['device']:<24} {s['transport']:<6} {s['action']:<8} "
          f"{str(shown):<14} {s['why']}")
for u in d["unreachable"]:
    print(f"  UNREACHABLE {u['device']:<20} {u['why']}")
for e in d["excluded"]:
    print(f"  skip        {e['device']:<20} {e['why']}")
