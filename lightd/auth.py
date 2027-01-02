"""Token authentication, scopes and audit logging.

Tokens are 32 random bytes from a CSPRNG, stored only as SHA-256 digests. The
plaintext is shown once when minted and never written down, so the token file
is worthless to anyone who copies it.

SHA-256 rather than a password hash is correct here: these are full-entropy
random tokens, not user-chosen passwords, so there is nothing to brute force
and no need for a deliberately slow KDF.
"""

import hashlib
import json
import secrets
import time
from datetime import datetime, timezone  # noqa: F401
from pathlib import Path
from threading import Lock

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
TOKEN_FILE = ROOT / "config" / "tokens.json"
AUDIT_LOG = ROOT / "logs" / "audit.jsonl"

SCOPES = ("read", "control", "theme:apply", "automation:write")

# Per-token sliding window, so a runaway agent annoys the lights, not the API.
RATE_WINDOW = 60.0
RATE_MAX = 120
READ_MAX = 600     # counted apart: the page's polling used to eat the taps' share (143 refusals, Dec 2026)

_lock = Lock()
_hits: dict[str, list[float]] = {}


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def load_tokens() -> list[dict]:
    if not TOKEN_FILE.exists():
        return []
    return json.loads(TOKEN_FILE.read_text(encoding="utf-8")).get("tokens", [])


def save_tokens(tokens: list[dict]):
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(TOKEN_FILE, 
        json.dumps({"tokens": tokens}, indent=2), encoding="utf-8"
    )


def mint(name: str, scopes: list[str], bound_actor: str | None = None) -> str:
    """Create a token. Returns the plaintext - the only time it ever exists.

    bound_actor, when set, makes the token refuse any request whose X-Actor
    header does not match it exactly. That can only ever narrow what the token
    already permits, never widen it, and it fails closed when the header is
    absent.

    Note this replaces any existing token of the same name, which silently
    invalidates the old one. That is deliberate rotation, but callers should
    know it happens.
    """
    bad = set(scopes) - set(SCOPES)
    if bad:
        raise ValueError(f"unknown scopes: {sorted(bad)}")
    plain = secrets.token_urlsafe(32)
    tokens = load_tokens()
    replaced = any(t["name"] == name for t in tokens)
    tokens = [t for t in tokens if t["name"] != name]
    entry = {
        "name": name,
        "hash": digest(plain),
        "scopes": scopes,
        "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    if bound_actor:
        entry["bound_actor"] = bound_actor
    tokens.append(entry)
    save_tokens(tokens)
    if replaced:
        audit(event="token_rotated", name=name,
              note="previous token of this name is now invalid")
    return plain


def revoke(name: str) -> bool:
    tokens = load_tokens()
    remaining = [t for t in tokens if t["name"] != name]
    if len(remaining) == len(tokens):
        return False
    save_tokens(remaining)
    return True


def identify(presented: str) -> dict | None:
    """Constant-time lookup of a presented token. None if it matches nothing."""
    want = digest(presented)
    found = None
    for t in load_tokens():
        # compare every entry so timing does not leak which one matched
        if secrets.compare_digest(t["hash"], want):
            found = t
    return found


def rate_ok(name: str, reading: bool = False) -> bool:
    name, most = (name + " reads", READ_MAX) if reading else (name, RATE_MAX)
    now = time.monotonic()
    with _lock:
        hits = [h for h in _hits.get(name, []) if now - h < RATE_WINDOW]
        if len(hits) >= most:
            _hits[name] = hits
            return False
        hits.append(now)
        _hits[name] = hits
        return True


# ------------------------------------------------------------- enrollment
# Handing a token to the VM means either pasting a 43-character secret by hand
# or publishing it somewhere the VM can read - and anything readable without
# authentication is readable by everyone with access to that VM. A one-time
# code avoids both: it is short enough to type, dies after one use, and
# expires on its own if it is never redeemed.

ENROLL_FILE = ROOT / "config" / "enroll.json"
ENROLL_TTL_MINUTES = 30
_enroll_attempts: list[float] = []
ENROLL_MAX_ATTEMPTS = 10        # per hour, across all codes


def _load_enroll() -> list[dict]:
    if not ENROLL_FILE.exists():
        return []
    return json.loads(ENROLL_FILE.read_text(encoding="utf-8")).get("codes", [])


def _save_enroll(codes: list[dict]):
    ENROLL_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(ENROLL_FILE, json.dumps({"codes": codes}, indent=2), encoding="utf-8")


def _code_text() -> str:
    """Short, unambiguous, typeable: no 0/O or 1/I/L."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    part = lambda: "".join(secrets.choice(alphabet) for _ in range(4))
    return f"{part()}-{part()}"


def mint_enrollment(label: str, scopes: list[str],
                    ttl_minutes: int = ENROLL_TTL_MINUTES) -> tuple[str, str]:
    bad = set(scopes) - set(SCOPES)
    if bad:
        raise ValueError(f"unknown scopes: {sorted(bad)}")
    code = _code_text()
    expires = time.time() + ttl_minutes * 60
    codes = [c for c in _load_enroll() if c.get("used_at") is None
             and c.get("expires", 0) > time.time()]
    codes.append({
        "hash": digest(code),
        "label": label,
        "scopes": scopes,
        "expires": expires,
        "used_at": None,
    })
    _save_enroll(codes)
    return code, datetime.fromtimestamp(expires, timezone.utc).isoformat(timespec="seconds")


def redeem(code: str, client_name: str) -> dict:
    """Exchange a one-time code for a real token. Raises ValueError if invalid."""
    now = time.time()
    with _lock:
        recent = [t for t in _enroll_attempts if now - t < 3600]
        _enroll_attempts[:] = recent
        if len(recent) >= ENROLL_MAX_ATTEMPTS:
            raise ValueError("too many enrollment attempts; try again later")
        _enroll_attempts.append(now)

    codes = _load_enroll()
    want = digest(code.strip().upper())
    match = None
    for c in codes:
        if secrets.compare_digest(c["hash"], want):
            match = c
    if not match:
        audit(event="enroll_bad_code", client=client_name)
        raise ValueError("unknown or already-used code")
    if match["used_at"] is not None:
        raise ValueError("that code has already been used")
    if match["expires"] < now:
        raise ValueError("that code has expired")

    match["used_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _save_enroll(codes)

    token = mint(client_name or match["label"], match["scopes"])
    audit(event="enroll_redeemed", client=client_name, label=match["label"],
          scopes=match["scopes"])
    return {"token": token, "scopes": match["scopes"], "name": client_name}


# --------------------------------------------------------------- bootstrap
# There is no clipboard between the host and the VM, so even a short code is
# awkward to carry across. `/go` closes that gap: the host opens a brief
# window, the VM fetches one short URL, and the window shuts behind it.
#
# What keeps this safe is not a secret but three limits at once - it only
# answers on the NAT subnet, only while explicitly armed, and only once.

BOOTSTRAP_FILE = ROOT / "config" / "bootstrap.json"


def arm_bootstrap(label: str, scopes: list[str], minutes: int = 10,
                  bound_actor: str | None = None) -> dict:
    bad = set(scopes) - set(SCOPES)
    if bad:
        raise ValueError(f"unknown scopes: {sorted(bad)}")
    state = {
        "label": label,
        "scopes": scopes,
        "bound_actor": bound_actor,
        "expires": time.time() + minutes * 60,
        "used_at": None,
    }
    BOOTSTRAP_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(BOOTSTRAP_FILE, json.dumps(state, indent=2), encoding="utf-8")
    audit(event="bootstrap_armed", label=label, scopes=scopes, minutes=minutes)
    return state


def disarm_bootstrap():
    if BOOTSTRAP_FILE.exists():
        BOOTSTRAP_FILE.unlink()


def bootstrap_state() -> dict | None:
    if not BOOTSTRAP_FILE.exists():
        return None
    return json.loads(BOOTSTRAP_FILE.read_text(encoding="utf-8"))


def claim_bootstrap(client_name: str) -> dict:
    """Redeem the open window. Raises ValueError when it is shut."""
    state = bootstrap_state()
    if not state:
        raise ValueError("bootstrap is not open; ask the host to arm it")
    if state.get("used_at"):
        raise ValueError("that bootstrap window has already been used")
    if state["expires"] < time.time():
        disarm_bootstrap()
        raise ValueError("that bootstrap window has expired")

    name = client_name or state["label"]
    token = mint(name, state["scopes"], state.get("bound_actor"))
    disarm_bootstrap()          # one use, then it is gone
    audit(event="bootstrap_claimed", client=client_name,
          scopes=state["scopes"], bound_actor=state.get("bound_actor"))
    return {"token": token, "scopes": state["scopes"], "name": name,
            "bound_actor": state.get("bound_actor")}


def audit(**fields):
    """Append-only record of every mutating call."""
    AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **fields}
    with _lock, AUDIT_LOG.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
