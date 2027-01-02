"""Connect to a Govee device over BLE and dump its GATT profile.

Usage: python ble_probe.py AA:BB:CC:B6:EF:7F
"""

import asyncio
import sys

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:B6:EF:7F"

# The characteristic Govee's BLE lights have historically used for control.
GOVEE_CTL = "00010203-0405-0607-0809-0a0b0c0d2b11"


async def main():
    print(f"connecting to {ADDR} ...")
    async with BleakClient(ADDR, timeout=25.0) as client:
        print(f"connected: {client.is_connected}\n")
        for svc in client.services:
            print(f"service {svc.uuid}  {svc.description}")
            for ch in svc.characteristics:
                print(f"   char {ch.uuid}  {','.join(ch.properties)}")
        print()
        hit = client.services.get_characteristic(GOVEE_CTL)
        print(f"Govee control characteristic present: {bool(hit)}")
        if hit:
            print(f"   properties: {hit.properties}")


asyncio.run(main())
