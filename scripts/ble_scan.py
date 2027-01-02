"""Scan for Govee devices advertising over Bluetooth LE.

Govee devices advertise under a few name prefixes depending on vintage:
GVH..., Govee_H..., ihoment_H..., Minger_H...
"""

import asyncio
import re

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakScanner

GOVEE = re.compile(r"^(gvh|govee|ihoment|minger)", re.I)
SKU = re.compile(r"(H[0-9A-F]{4})", re.I)


async def main():
    print("scanning 15s ...\n")
    found = await BleakScanner.discover(timeout=15.0, return_adv=True)

    govee, other = [], []
    for addr, (dev, adv) in found.items():
        name = adv.local_name or dev.name or ""
        row = (addr, name, adv.rssi, list(adv.manufacturer_data.keys()))
        (govee if GOVEE.match(name) else other).append(row)

    print(f"=== GOVEE ({len(govee)}) ===")
    for addr, name, rssi, mfg in sorted(govee, key=lambda r: -r[2]):
        m = SKU.search(name)
        print(f"  {addr}  {rssi:>4} dBm  {name:<28} sku={m.group(1) if m else '?':<6} mfg={mfg}")

    print(f"\n=== other BLE devices seen ({len(other)}) ===")
    for addr, name, rssi, mfg in sorted(other, key=lambda r: -r[2])[:15]:
        print(f"  {addr}  {rssi:>4} dBm  {name or '(no name)':<28} mfg={mfg}")


asyncio.run(main())
