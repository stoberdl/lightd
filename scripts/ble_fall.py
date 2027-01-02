"""Apply the Fall look to the Bluetooth-only lights the cloud API cannot see.

These devices have no scene support over BLE, so Fall becomes warm 2700K at a
moderate level - the closest this transport can get.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.ble import GoveeBLE  # noqa: E402

# Discovered by ble_census.py: present over BLE, absent from the cloud inventory.
BLE_ONLY = [
    ("Govee_H617A_0001", "AA:BB:CC:C1:32:F9"),
    ("Govee_H617A_0002", "AA:BB:CC:BF:CB:FA"),
]

FALL_KELVIN = 2700
FALL_BRIGHTNESS = 70


async def apply(name, addr):
    try:
        async with GoveeBLE(addr) as light:
            await light.power(True)
            await light.brightness(FALL_BRIGHTNESS)
            await light.kelvin(FALL_KELVIN)
            await asyncio.sleep(0.5)
            st = await light.state()
            ok = st.get("kelvin") == FALL_KELVIN
            print(f"  {'ok  ' if ok else 'sent'} {name:<20} {addr}  {st}")
            return ok
    except Exception as e:
        print(f"  FAIL {name:<20} {addr}  {type(e).__name__}: {e}")
        return False


async def main():
    print(f"Fall over Bluetooth: {FALL_KELVIN}K @ {FALL_BRIGHTNESS}%\n")
    results = [await apply(n, a) for n, a in BLE_ONLY]
    print(f"\n{sum(results)}/{len(results)} confirmed by device readback")


asyncio.run(main())
