"""Open a short bootstrap window so the VM can collect a token with one URL.

    python open_bootstrap.py            # 10 minutes, read+control+theme:apply
    python open_bootstrap.py 5          # 5 minutes
    python open_bootstrap.py 10 read    # read-only

Then, in the VM:

    curl 192.168.1.86:8787/go

That returns the token and the full briefing, and shuts the window behind it.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import auth  # noqa: E402


def main(argv):
    # anything looking like discord:<id> binds the token to that actor
    actor = next((a for a in argv if a.startswith("discord:")), None)
    rest = [a for a in argv if a != actor]
    minutes = int(rest[0]) if rest and rest[0].isdigit() else 10
    scopes = [a for a in rest if not a.isdigit()] or \
        ["read", "control", "theme:apply"]

    auth.arm_bootstrap("vm-claude", scopes, minutes, actor)
    if actor:
        print(f"\n  token will be BOUND to {actor}")
        print("  requests without that exact X-Actor are refused")

    print(f"\n  bootstrap open for {minutes} minutes")
    print(f"  grants: {', '.join(scopes)}")
    print("\n  In the VM, run:\n")
    print("      curl 192.168.1.86:8787/go\n")
    print("  One use. It shuts as soon as it is fetched, or when the window")
    print("  expires, whichever comes first.\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
