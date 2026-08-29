"""Mint, list or revoke API tokens.

    python mint_token.py list
    python mint_token.py mint vm-discord-bot read control theme:apply
    python mint_token.py revoke vm-discord-bot

The plaintext token is printed once and never stored - only its SHA-256 digest
is written to disk. If you lose it, mint a new one.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import auth  # noqa: E402


def main(argv):
    if not argv or argv[0] == "list":
        tokens = auth.load_tokens()
        if not tokens:
            print("no tokens minted yet")
            return 0
        for t in tokens:
            print(f"  {t['name']:<20} {','.join(t['scopes']):<38} {t['created']}")
        return 0

    cmd = argv[0]
    if cmd == "revoke":
        name = argv[1]
        print(f"revoked {name}" if auth.revoke(name) else f"no token named {name}")
        return 0

    if cmd == "mint":
        name, scopes = argv[1], argv[2:]
        if not scopes:
            print(f"give at least one scope: {' '.join(auth.SCOPES)}")
            return 1
        plain = auth.mint(name, scopes)
        print(f"\ntoken for {name!r}  scopes: {', '.join(scopes)}\n")
        print(f"    {plain}\n")
        print("Copy it now - it is not stored and cannot be shown again.")
        print("Use it as:  Authorization: Bearer <token>")
        return 0

    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
