"""Confirm everything survives without further help from this session."""

import datetime
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import auth  # noqa: E402

print("enrollment codes:")
for c in auth._load_enroll():
    left = (c["expires"] - time.time()) / 3600
    when = datetime.datetime.fromtimestamp(c["expires"])
    used = c["used_at"] or "unused"
    print(f"  {c['label']:<10} {used:<22} expires {when:%Y-%m-%d %H:%M} "
          f"({left:.1f}h left)  scopes={','.join(c['scopes'])}")

print("\ntokens:")
for t in auth.load_tokens():
    bound = t.get("bound_actor") or "-"
    print(f"  {t['name']:<12} {','.join(t['scopes']):<42} bound={bound}")
