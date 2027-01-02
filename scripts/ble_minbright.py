"""Find the lowest brightness the BLE strips will actually hold.

lightd scales 0-100 to the 0-255 the firmware uses, so 1% becomes raw 3. The
question is whether the device honours it or floors it to something higher -
the H6159 already does that on the cloud side (6 comes back as 19).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.ble import GoveeBLE  # noqa: E402

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"


async def main():
    async with GoveeBLE(ADDR) as light:
        print(f"connected to {ADDR}\n")
        await light.power(True)
        await asyncio.sleep(0.5)

        for pct in (1, 2, 3, 5, 10):
            await light.brightness(pct)
            await asyncio.sleep(0.9)
            st = await light.state()
            got = st.get("brightness_pct")
            raw = round(pct * 255 / 100)
            print(f"  sent {pct:>3}% (raw {raw:>3})  ->  reports {got}%"
                  f"{'   held' if got is not None and abs(got - pct) <= 1 else '   FLOORED'}")
            await asyncio.sleep(0.4)

        print("\nleaving it at 1%")
        await light.brightness(1)
        await asyncio.sleep(0.8)
        print("  final:", await light.state())


asyncio.run(main())
