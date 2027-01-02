"""Find Govee devices that exist over BLE but are NOT in the cloud inventory.

Those are the Bluetooth-only lights: invisible to the Platform API, so the only
ways to reach them are direct BLE or Govee's own app-side gateway.
"""

import asyncio
import json
import re
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakScanner

DATA = Path(__file__).resolve().parent.parent / "data"

# Govee has shipped several advertising-name prefixes over the years.
GOVEE_NAME = re.compile(r"^(gvh|govee|ihoment|minger|gbk|goveelife)", re.I)
# Manufacturer IDs seen on Govee advertisements in this apartment.
GOVEE_MFG = {34818, 34819, 34882, 34883, 34820, 34881}
SKU = re.compile(r"(H[0-9A-Za-z]{4})")


def cloud_index():
    """Map the trailing BLE MAC of each cloud device id -> device name."""
    devices = json.loads((DATA / "devices.json").read_text(encoding="utf-8"))
    idx = {}
    for d in devices:
        parts = d["device"].split(":")
        if len(parts) == 8:
            # cloud id = 2 prefix bytes + the 6-byte BLE MAC
            idx[":".join(parts[2:]).upper()] = (d["deviceName"], d["sku"])
    return idx


def near(mac: str, idx: dict):
    """Match a BLE MAC to a cloud device, allowing the last byte to differ by
    a small offset - Govee's BLE and Wi-Fi MACs are usually neighbours."""
    mac = mac.upper()
    if mac in idx:
        return idx[mac], 0
    head, tail = mac.rsplit(":", 1)
    for delta in (1, 2, 3, -1, -2, -3):
        probe = f"{head}:{(int(tail, 16) + delta) & 0xFF:02X}"
        if probe in idx:
            return idx[probe], delta
    return None, None


async def main():
    print("scanning 30s ...\n")
    found = await BleakScanner.discover(timeout=30.0, return_adv=True)
    idx = cloud_index()

    rows = []
    for addr, (dev, adv) in found.items():
        name = adv.local_name or dev.name or ""
        mfg = set(adv.manufacturer_data.keys())
        if not (GOVEE_NAME.match(name) or (mfg & GOVEE_MFG)):
            continue
        match, delta = near(addr, idx)
        sku = SKU.search(name)
        rows.append((addr, name, adv.rssi, sku.group(1) if sku else "?", match, delta))

    matched = [r for r in rows if r[4]]
    orphan = [r for r in rows if not r[4]]

    print(f"=== IN CLOUD INVENTORY ({len(matched)}) ===")
    for addr, name, rssi, sku, match, delta in sorted(matched, key=lambda r: -r[2]):
        off = "" if delta == 0 else f" (mac{delta:+d})"
        print(f"  {addr}  {rssi:>4} dBm  {name:<26} -> {match[0]}{off}")

    print(f"\n=== BLUETOOTH-ONLY, NOT IN CLOUD ({len(orphan)}) ===")
    if not orphan:
        print("  none - every Govee device on air is also in the cloud inventory")
    for addr, name, rssi, sku, _, _ in sorted(orphan, key=lambda r: -r[2]):
        print(f"  {addr}  {rssi:>4} dBm  {name or '(unnamed)':<26} sku={sku}")

    print(f"\ncloud inventory has {len(idx)} addressable devices; "
          f"{len(rows)} Govee radios heard")


asyncio.run(main())
