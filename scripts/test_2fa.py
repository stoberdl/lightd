"""Exercise the second-factor gate with real codes from the enrolled secret."""

import json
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
AUTO_ID = sys.argv[2]

secret = twofactor._secret()
totp = pyotp.TOTP(secret)
H = {"Authorization": f"Bearer {TOKEN}", "X-Actor": "discord:me"}


def call(method, path, code=None, **kw):
    headers = dict(H)
    if code:
        headers["X-Auth-Code"] = code
    r = httpx.request(method, BASE + path, headers=headers, timeout=60, **kw)
    return r.status_code, (r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text)


print("=== approve WITH a valid code ===")
code = totp.now()
st, body = call("POST", f"/automations/{AUTO_ID}/approve", code=code)
print(f"  {st}  status={body.get('status') if isinstance(body, dict) else body}")

print("\n=== reuse the SAME code -> must be refused (single use) ===")
st, body = call("POST", f"/automations/{AUTO_ID}/enabled?enabled=false", code=code)
detail = body.get("detail", body) if isinstance(body, dict) else body
print(f"  {st}  {detail.get('error') if isinstance(detail, dict) else detail}")

print("\n=== a wrong code -> refused ===")
st, body = call("PATCH", f"/automations/{AUTO_ID}", code="000000",
                json={"name": "hacked"})
detail = body.get("detail", body) if isinstance(body, dict) else body
print(f"  {st}  {detail.get('error') if isinstance(detail, dict) else detail}")

print("\n=== PATCH with a fresh code -> allowed ===")
# wait for the next 30s step so the code is genuinely new
time.sleep(31 - (int(time.time()) % 30))
st, body = call("PATCH", f"/automations/{AUTO_ID}", code=totp.now(),
                json={"name": "Renamed by owner"})
print(f"  {st}  name={body.get('name') if isinstance(body, dict) else body}")

print("\n=== DELETE with a fresh code -> allowed ===")
time.sleep(31 - (int(time.time()) % 30))
st, body = call("DELETE", f"/automations/{AUTO_ID}", code=totp.now())
print(f"  {st}  {json.dumps(body) if isinstance(body, dict) else body}")
