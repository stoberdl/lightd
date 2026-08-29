"""Mint a one-time enrollment code for a new client.

    python enroll_code.py vm-claude read control theme:apply

Give the VM the code, not the token. The code is short enough to type, works
once, and expires in 30 minutes whether or not it is used - so it is safe to
say out loud in a way a 43-character bearer token is not.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import auth  # noqa: E402


def main(argv):
    label = argv[0] if argv else "vm-claude"
    scopes = argv[1:] or ["read", "control", "theme:apply"]
    code, expires = auth.mint_enrollment(label, scopes)

    print(f"\n  enrollment code:   {code}")
    print(f"  for:               {label}")
    print(f"  grants:            {', '.join(scopes)}")
    print(f"  expires:           {expires}  (30 minutes)")
    print("\n  One use only. Redeemed from the VM with:")
    print("    curl -s -X POST http://192.168.1.86:8787/enroll \\")
    print('         -H "Content-Type: application/json" \\')
    print(f'         -d \'{{"code":"{code}","client":"vm-claude"}}\'\n')
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
