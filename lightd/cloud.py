"""Govee Platform API client with the rate limiting the API actually requires.

Limits published by Govee: 12 control requests/second per account, 2/second per
device. Exceeding either returns HTTP 429, so both are enforced here rather than
discovered in production.
"""

import json
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import httpx

from .secrets import govee_api_key

BASE = "https://openapi.api.govee.com/router/api/v1"
DATA = Path(__file__).resolve().parent.parent / "data"

CONTROL_PER_SECOND = 10     # documented 12
READ_PER_SECOND = 15
DEVICE_PER_SECOND = 2       # documented 2

_lock = threading.Lock()
_sent: dict[str, deque] = {}
_shared: httpx.Client | None = None


def _take(now: float, limits) -> float:
    """Reserve a place in every (key, count) window. Returns when to send."""
    with _lock:
        at = now
        for key, count in limits:
            row = _sent.setdefault(key, deque(maxlen=count))
            if len(row) == count:
                at = max(at, row[0] + 1.02)
        for key, _ in limits:
            _sent[key].append(at)
        return at


def _client() -> httpx.Client:
    global _shared
    with _lock:
        if _shared is None:
            _shared = httpx.Client(
                headers={"Govee-API-Key": govee_api_key(), "Content-Type": "application/json"},
                timeout=httpx.Timeout(10, connect=4),
                limits=httpx.Limits(max_connections=24, max_keepalive_connections=12, keepalive_expiry=50),
            )
        return _shared


class Govee:
    def __init__(self):
        self._client = _client()

    def close(self):
        pass                        # the connections are shared, and kept

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _wait(self, device: str, path: str):
        now = time.monotonic()
        limits = ([("read", READ_PER_SECOND)] if path.endswith("/state") else
                  [("control", CONTROL_PER_SECOND), (device, DEVICE_PER_SECOND)])
        due = _take(now, limits)
        if due > now:
            time.sleep(due - now)

    def _post(self, path: str, payload: dict, device: str, attempts: int = 3):
        body = {"requestId": str(uuid.uuid4()), "payload": payload}
        for attempt in range(attempts):
            self._wait(device, path)
            try:
                r = self._client.post(f"{BASE}{path}", json=body)
            except httpx.TransportError:
                if attempt:
                    raise
                continue            # a kept connection the far end had closed; every command is safe to repeat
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


_catalog: tuple = (None, None)


def load_catalog():
    """Parsed once, and again only when a file changes: it was re-read for every command."""
    global _catalog
    stamp = tuple((DATA / f).stat().st_mtime_ns if (DATA / f).exists() else 0
                  for f in ("devices.json", "scenes.json", "ble_scenes.json"))
    if _catalog[0] != stamp:
        _catalog = (stamp, _read_catalog())
    return _catalog[1]


def _read_catalog():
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
