"""Set a colour over BLE, then read the state back through the cloud API.

If the cloud reports the colour we sent over Bluetooth, the BLE path is
confirmed end to end by an independent channel.
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.ble import GoveeBLE  # noqa: E402
from lightd.cloud import Govee  # noqa: E402

BLE_ADDR = "AA:BB:CC:B6:EF:7F"
SKU, DEVICE = "H6022", "AA:BB:CC:0B:F0:71:00:01"   # "Table Lamp"

TEST = (255, 96, 12)   # fall amber, distinctive enough to be unambiguous


async def main():
    packed = (TEST[0] << 16) | (TEST[1] << 8) | TEST[2]

    with Govee() as g:
        before = g.state(SKU, DEVICE)
    print(f"cloud BEFORE   power={before.get('powerSwitch')} "
          f"colorRgb={before.get('colorRgb')} brightness={before.get('brightness')}")

    print(f"\nBLE -> connecting {BLE_ADDR}")
    async with GoveeBLE(BLE_ADDR) as lamp:
        await lamp.power(True)
        await lamp.brightness(70)
        await lamp.color(*TEST)
        print(f"BLE -> sent power on, brightness 70%, colour {TEST} = {packed}")

    print("\nwaiting 6s for the cloud to catch up ...")
    await asyncio.sleep(6)

    with Govee() as g:
        after = g.state(SKU, DEVICE)
    print(f"cloud AFTER    power={after.get('powerSwitch')} "
          f"colorRgb={after.get('colorRgb')} brightness={after.get('brightness')}")

    print()
    if after.get("colorRgb") == packed:
        print(f"CONFIRMED: cloud reports {packed}, exactly what BLE sent.")
    else:
        print(f"colour sent over BLE = {packed}, cloud reports {after.get('colorRgb')}")
        print("(the light may still have obeyed - Govee's cloud state can lag "
              "or ignore locally driven changes)")


asyncio.run(main())
