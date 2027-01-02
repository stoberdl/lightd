"""Last BLE attempt: listen on both notify characteristics, then set a colour
that is unmistakable to the eye.

Usage: python ble_final.py [addr] [r] [g] [b]
"""

import asyncio
import sys
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd.ble import CTL_UUID, packet  # noqa: E402

STATUS_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:B6:EF:7F"
RGB = tuple(int(x) for x in sys.argv[2:5]) if len(sys.argv) >= 5 else (255, 0, 255)


async def main():
    seen = []

    def on_notify(src):
        def cb(_, data: bytes):
            seen.append((src, bytes(data).hex()))
        return cb

    async with BleakClient(ADDR, timeout=25.0) as client:
        print(f"connected to {ADDR}")

        for uuid, label in ((CTL_UUID, "2b11"), (STATUS_UUID, "2b10")):
            try:
                await client.start_notify(uuid, on_notify(label))
                print(f"  subscribed to {label}")
            except Exception as e:
                print(f"  {label} notify failed: {type(e).__name__}")

        async def send(frame, label):
            await client.write_gatt_char(CTL_UUID, frame, response=False)
            print(f"  sent {label}")
            await asyncio.sleep(0.4)

        print()
        await send(packet(0x01, 0x01), "power ON")
        await send(packet(0x04, 255), "brightness 100%")
        await send(packet(0x05, 0x02, *RGB), f"colour {RGB}")

        # Poke for status on both query styles.
        for cmd in (0x01, 0x04, 0x05):
            f = bytearray(20)
            f[0], f[1] = 0xAA, cmd
            chk = 0
            for b in f[:19]:
                chk ^= b
            f[19] = chk
            await client.write_gatt_char(CTL_UUID, bytes(f), response=False)
            await asyncio.sleep(0.5)

        await asyncio.sleep(2)
        print(f"\nnotifications received: {len(seen)}")
        for src, hexdata in seen[:10]:
            print(f"   [{src}] {hexdata}")

    print(f"\nThe lamp should now be FULL BRIGHTNESS {RGB}.")
    print("BLE gives no acknowledgement, so this one needs your eyes.")


asyncio.run(main())
