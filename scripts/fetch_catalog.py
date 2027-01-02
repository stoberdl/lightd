"""Phase 0 deliverable: pull the authoritative device, scene and DIY-scene catalogue.

Writes data/devices.json, data/scenes.json and data/diy_scenes.json with correct
UTF-8, which the PowerShell probe could not do.
"""

import json
import sys
import time
import uuid
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd.secrets import govee_api_key  # noqa: E402

BASE = "https://openapi.api.govee.com/router/api/v1"
DATA = Path(__file__).resolve().parent.parent / "data"

# The account limit is 30 requests/minute for queries. Stay well under it.
QUERY_DELAY = 0.5


def post(client, path, sku, device):
    body = {"requestId": str(uuid.uuid4()), "payload": {"sku": sku, "device": device}}
    r = client.post(f"{BASE}{path}", json=body, timeout=30)
    r.raise_for_status()
    return r.json()


def options_of(payload):
    """Scene endpoints nest the usable list under capabilities[].parameters.options."""
    out = []
    for cap in payload.get("payload", {}).get("capabilities", []):
        out.extend(cap.get("parameters", {}).get("options", []))
    return out


def main():
    DATA.mkdir(parents=True, exist_ok=True)
    headers = {"Govee-API-Key": govee_api_key(), "Content-Type": "application/json"}

    with httpx.Client(headers=headers) as client:
        r = client.get(f"{BASE}/user/devices", timeout=30)
        r.raise_for_status()
        devices = r.json()["data"]
        try:                                # lights we call something else than the Govee app does
            ours = json.loads((DATA.parent / "config" / "names.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ours = {}
        for d in devices:
            d["deviceName"] = ours.get(d["device"], d["deviceName"])
        (DATA / "devices.json").write_text(
            json.dumps(devices, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        print(f"devices: {len(devices)}")

        scenes, diy = {}, {}
        for d in devices:
            instances = {c["instance"] for c in d.get("capabilities", [])}
            name, sku, dev = d["deviceName"], d["sku"], d["device"]

            if "lightScene" in instances:
                opts = options_of(post(client, "/device/scenes", sku, dev))
                scenes[name] = {"sku": sku, "device": dev, "scenes": opts}
                print(f"  {name:<24} {sku:<7} {len(opts):>4} scenes")
                time.sleep(QUERY_DELAY)

            if "diyScene" in instances:
                try:
                    opts = options_of(post(client, "/device/diy-scenes", sku, dev))
                except httpx.HTTPStatusError as e:
                    print(f"  {name:<24} {sku:<7} diy-scenes HTTP {e.response.status_code}")
                    opts = []
                if opts:
                    diy[name] = {"sku": sku, "device": dev, "scenes": opts}
                    print(f"  {name:<24} {sku:<7} {len(opts):>4} DIY scenes")
                time.sleep(QUERY_DELAY)

    for fname, payload in (("scenes.json", scenes), ("diy_scenes.json", diy)):
        (DATA / fname).write_text(
            json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
        )

    total = sum(len(v["scenes"]) for v in scenes.values())
    print(f"\nwrote devices.json, scenes.json ({total} options), diy_scenes.json")


if __name__ == "__main__":
    main()
