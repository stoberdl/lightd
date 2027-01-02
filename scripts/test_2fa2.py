"""Retest the second factor correctly.

The previous attempt approved from localhost, where no code is required, so the
code was never spent and the "reuse" was really a first use. This one uses an
endpoint that always demands a code, twice, with the same code.
"""

import sys
import time
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
import httpx
import pyotp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import twofactor  # noqa: E402

BASE = "http://127.0.0.1:8787"
TOKEN = sys.argv[1]
H = {"Authorization": f"Bearer {TOKEN}", "X-Actor": "discord:me"}
totp = pyotp.TOTP(twofactor._secret())


def call(method, path, code=None, **kw):
    headers = dict(H)
    if code:
        headers["X-Auth-Code"] = code
    r = httpx.request(method, BASE + path, headers=headers, timeout=60, **kw)
    try:
        return r.status_code, r.json()
    except Exception:
        return r.status_code, r.text


def fresh_code():
    time.sleep(31 - (int(time.time()) % 30))
    return totp.now()


print("=== create a target automation (no code -> pending) ===")
st, body = call("POST", "/automations", json={
    "name": "2fa target",
    "trigger": {"type": "cron", "hour": 4, "minute": 45},
    "action": {"type": "theme", "theme": "cozy"},
})
auto_id = body["created"]["id"]
print(f"  {st}  status={body['status']}  id={auto_id}")

code = fresh_code()

print("\n=== enable WITH the code -> allowed, code is spent ===")
st, body = call("POST", f"/automations/{auto_id}/enabled?enabled=false", code=code)
print(f"  {st}  enabled={body.get('enabled') if isinstance(body, dict) else body}")

print("\n=== enable again with the SAME code -> must be refused ===")
st, body = call("POST", f"/automations/{auto_id}/enabled?enabled=true", code=code)
detail = body.get("detail", body) if isinstance(body, dict) else body
msg = detail.get("error") if isinstance(detail, dict) else detail
print(f"  {st}  {msg}")

print("\n=== create WITH a fresh code -> approved immediately ===")
st, body = call("POST", "/automations", code=fresh_code(), json={
    "name": "armed by owner",
    "trigger": {"type": "cron", "hour": 4, "minute": 50},
    "action": {"type": "theme", "theme": "cozy"},
})
armed_id = body["created"]["id"]
print(f"  {st}  status={body['status']}")

print("\n=== clean up ===")
for aid in (auto_id, armed_id):
    st, _ = call("DELETE", f"/automations/{aid}", code=fresh_code())
    print(f"  deleted {aid}: {st}")
