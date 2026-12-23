"""Second factor for privileged operations.

The problem this solves: the VM is not trusted. Several people have full tool
access there, so any check written inside the Discord bot can simply be edited
out. A user-id allowlist in the bot is a convenience, not a control.

So the privileged path requires something the VM never holds - a TOTP code from
an authenticator app on the owner's phone. Someone who rewrites the bot still
cannot produce one.

What this does NOT solve, and it matters: a hostile relay that sees a code the
owner typed could, within that code's lifetime, attach it to a different
request than the one the owner intended. Codes are therefore single-use and
narrow-windowed, every use is audited with the action it authorised, and
destructive operations stay reviewable. Treat it as raising the bar a long way,
not as end-to-end authorisation of a specific command - that would need the
owner to sign the command itself, which a chat relay cannot do.
"""

import base64
import json
import os
import time
from pathlib import Path
from threading import Lock

import pyotp

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
SECRET_FILE = (ROOT / "secrets" / "totp.key" if os.name == "nt"
               else Path.home() / ".config" / "lightd" / "totp.key")
USED_FILE = ROOT / "config" / "totp_used.json"

# A code is valid for its own 30s step plus one step either side, to tolerate
# clock drift between the phone and this host.
DRIFT_STEPS = 1
REMEMBER_SECONDS = 180


_lock = Lock()


def _dpapi_protect(data: bytes) -> bytes:
    import ctypes
    import ctypes.wintypes as wt

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    CRYPTPROTECT_LOCAL_MACHINE = 0x04
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(src), None, None, None, None,
        CRYPTPROTECT_LOCAL_MACHINE, ctypes.byref(out)
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def _dpapi_unprotect(blob: bytes) -> bytes:
    import ctypes
    import ctypes.wintypes as wt

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    buf = ctypes.create_string_buffer(blob, len(blob))
    src = Blob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def enrolled() -> bool:
    return SECRET_FILE.exists()


def enroll(account: str = "lightd", issuer: str = "Apartment Lights") -> dict:
    """Create a new TOTP secret. Replaces any existing one."""
    secret = pyotp.random_base32()
    SECRET_FILE.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        SECRET_FILE.write_bytes(_dpapi_protect(secret.encode()))
    else:
        SECRET_FILE.touch(mode=0o600)
        SECRET_FILE.write_text(secret)
    uri = pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=issuer)
    return {"secret": secret, "uri": uri}


def _secret() -> str:
    if not SECRET_FILE.exists():
        raise FileNotFoundError("no TOTP secret enrolled; run scripts/setup_totp.py")
    if os.name != "nt":
        return SECRET_FILE.read_text().strip()
    return _dpapi_unprotect(SECRET_FILE.read_bytes()).decode()


def _load_used() -> dict:
    if not USED_FILE.exists():
        return {}
    try:
        return json.loads(USED_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_used(used: dict):
    USED_FILE.parent.mkdir(parents=True, exist_ok=True)
    atomic.write_text(USED_FILE, json.dumps(used), encoding="utf-8")


def verify(code: str | None) -> tuple[bool, str]:
    """Check a code and burn it. Returns (ok, reason)."""
    if not enrolled():
        return False, ("no second factor is enrolled on the host; "
                       "run scripts/setup_totp.py there")
    if not code:
        return False, "this action needs an authenticator code (X-Auth-Code)"

    code = code.strip().replace(" ", "")
    if not (code.isdigit() and len(code) == 6):
        return False, "authenticator codes are six digits"

    totp = pyotp.TOTP(_secret())
    if not totp.verify(code, valid_window=DRIFT_STEPS):
        return False, "that code is wrong or has expired"

    # Single use: a code the owner typed must not be replayable by whatever
    # relayed it.
    now = time.time()
    with _lock:
        used = {k: v for k, v in _load_used().items() if now - v < REMEMBER_SECONDS}
        if code in used:
            _save_used(used)
            return False, "that code has already been used"
        used[code] = now
        _save_used(used)

    return True, "ok"
