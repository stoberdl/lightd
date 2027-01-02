"""Drive a Govee light purely over Bluetooth LE - no API key, no network.

Usage: python ble_test.py AA:BB:CC:B6:EF:7F
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.ble import CTL_UUID, GoveeBLE, packet  # noqa: E402

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:B6:EF:7F"

FALL_AMBER = (255, 96, 12)


async def main():
    print(f"connecting to {ADDR} over BLE ...")
    async with GoveeBLE(ADDR) as lamp:
        print("connected\n")

        notes = []
        try:
            await lamp._client.start_notify(
                CTL_UUID, lambda _, d: notes.append(d.hex())
            )
        except Exception as e:
            print(f"(notify unavailable: {e})")

        steps = [
            ("power on", lamp.power(True)),
            ("brightness 100%", lamp.brightness(100)),
            ("colour: pure RED", lamp.color(255, 0, 0)),
        ]
        for label, coro in steps:
            await coro
            print(f"  sent  {label}")
        await asyncio.sleep(2)

        await lamp.color(0, 255, 0)
        print("  sent  colour: pure GREEN")
        await asyncio.sleep(2)

        await lamp.color(0, 0, 255)
        print("  sent  colour: pure BLUE")
        await asyncio.sleep(2)

        await lamp.power(False)
        print("  sent  power OFF")
        await asyncio.sleep(2)

        await lamp.power(True)
        await lamp.color(*FALL_AMBER)
        await lamp.brightness(70)
        print(f"  sent  power ON + fall amber {FALL_AMBER} @ 70%")

        await asyncio.sleep(1)
        print(f"\nexample frame: {packet(0x05, 0x02, *FALL_AMBER).hex()}")
        if notes:
            print(f"device replied {len(notes)} notification(s), first: {notes[0]}")
        else:
            print("device sent no notifications")


asyncio.run(main())
