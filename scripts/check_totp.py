"""Check a code from the authenticator app without spending it on a real action.

    python check_totp.py 123456

Note this DOES consume the code - single use is the point - so the app will
show a different one next time.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import twofactor  # noqa: E402

code = sys.argv[1] if len(sys.argv) > 1 else ""
ok, why = twofactor.verify(code)
print(("  accepted" if ok else f"  rejected - {why}"))
raise SystemExit(0 if ok else 1)
