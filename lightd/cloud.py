"""Govee Platform API client with the rate limiting the API actually requires.

Limits published by Govee: 12 control requests/second per account, 2/second per
device. Exceeding either returns HTTP 429, so both are enforced here rather than
discovered in production.
"""

import json
import time
import uuid
from pathlib import Path

import httpx

from .secrets import govee_api_key

BASE = "https://openapi.api.govee.com/router/api/v1"
DATA = Path(__file__).resolve().parent.parent / "data"

ACCOUNT_MIN_GAP = 1 / 8.0   # 8/s, comfortably under the documented 12/s
DEVICE_MIN_GAP = 0.6        # 0.6s, comfortably under the documented 2/s


class Govee:
    def __init__(self):
        self._client = httpx.Client(
            headers={
                "Govee-API-Key": govee_api_key(),
                "Content-Type": "application/json",
            },
            timeout=30,
        )
        self._last_account = 0.0
        self._last_device: dict[str, float] = {}

    def close(self):
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _wait(self, device: str):
        now = time.monotonic()
        due = max(
            self._last_account + ACCOUNT_MIN_GAP,
            self._last_device.get(device, 0.0) + DEVICE_MIN_GAP,
        )
        if due > now:
            time.sleep(due - now)
        stamp = time.monotonic()
        self._last_account = stamp
        self._last_device[device] = stamp

    def _post(self, path: str, payload: dict, device: str, attempts: int = 3):
        body = {"requestId": str(uuid.uuid4()), "payload": payload}
        for attempt in range(attempts):
            self._wait(device)
            r = self._client.post(f"{BASE}{path}", json=body)
            if r.status_code == 429:
                # Back off and retry; the limiter above should make this rare.
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"rate limited after {attempts} attempts: {device}")

    def control(self, sku: str, device: str, cap_type: str, instance: str, value):
        return self._post(
            "/device/control",
            {
                "sku": sku,
                "device": device,
                "capability": {"type": cap_type, "instance": instance, "value": value},
            },
            device,
        )

    def state(self, sku: str, device: str) -> dict:
        payload = self._post("/device/state", {"sku": sku, "device": device}, device)
        return {
            c["instance"]: c.get("state", {}).get("value")
            for c in payload.get("payload", {}).get("capabilities", [])
        }

    # -- convenience wrappers -------------------------------------------------

    def power(self, sku, device, on: bool):
        return self.control(
            sku, device, "devices.capabilities.on_off", "powerSwitch", 1 if on else 0
        )

    def brightness(self, sku, device, pct: int):
        return self.control(
            sku, device, "devices.capabilities.range", "brightness", pct
        )

    def scene(self, sku, device, value: dict):
        """value is the {"id": ..., "paramId": ...} pair from the scene catalogue."""
        return self.control(
            sku, device, "devices.capabilities.dynamic_scene", "lightScene", value
        )


def load_catalog():
    devices = json.loads((DATA / "devices.json").read_text(encoding="utf-8"))
    scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
    return devices, with_ble_scenes(scenes)

def with_ble_scenes(scenes: dict) -> dict:
    """The cloud catalogue plus the Bluetooth strips' own scene library.

    The cloud cannot see the BLE strips, so they never appear in scenes.json;
    their scenes live in data/ble_scenes.json and are merged in wherever the
    catalogue is read, so themes and name lookups treat them like any other
    device. A BLE scene's value is {"ble_code", "param"}, not {"id","paramId"}.
    """
    try:
        extra = json.loads((DATA / "ble_scenes.json").read_text(encoding="utf-8"))
    except Exception:
        return scenes
    out = dict(scenes)
    for k, v in extra.items():
        if not k.startswith("_"):
            out[k] = v
    return out


def find_scene(scenes: dict, device_name: str, wanted: str):
    """Look a scene up by display name, tolerating Govee's non-breaking spaces."""
    target = wanted.replace("\xa0", " ").strip().lower()
    for s in scenes.get(device_name, {}).get("scenes", []):
        if s["name"].replace("\xa0", " ").strip().lower() == target:
            return s
    return None
