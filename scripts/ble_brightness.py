"""Decisive test: does this device accept writes at all?

Step brightness through distinctive values and read each one back. If the
reported value tracks what we sent, BLE control is working and only the colour
frame format is wrong.

Usage: python ble_brightness.py AA:BB:CC:C1:32:F9
"""

import asyncio
import sys

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

CTL = "00010203-0405-0607-0809-0a0b0c0d2b11"
STATUS = "00010203-0405-0607-0809-0a0b0c0d2b10"
ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"


def build(head: int, cmd: int, *payload: int) -> bytes:
    f = bytearray(20)
    f[0], f[1] = head, cmd
    for i, b in enumerate(payload):
        f[2 + i] = b & 0xFF
    chk = 0
    for b in f[:19]:
        chk ^= b
    f[19] = chk
    return bytes(f)


async def main():
    replies = []
    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(STATUS, lambda _, d: replies.append(bytes(d)))
        print(f"connected to {ADDR}\n")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.6)

        hits = 0
        for level in (0x20, 0x80, 0xC0, 0x40, 0xFF):
            replies.clear()
            await client.write_gatt_char(CTL, build(0x33, 0x04, level), response=False)
            await asyncio.sleep(0.7)
            await client.write_gatt_char(CTL, build(0xAA, 0x04), response=False)
            await asyncio.sleep(0.9)

            st = next((r for r in replies if r[0] == 0xAA and r[1] == 0x04), None)
            got = st[2] if st else None
            ok = got == level
            hits += ok
            print(f"  sent 0x{level:02x} ({round(level*100/255):>3}%)  "
                  f"reported 0x{got:02x}" if got is not None else
                  f"  sent 0x{level:02x}  no reply", end="")
            print("   MATCH" if ok else "   (differs)")

        print(f"\n{hits}/5 brightness writes confirmed by readback")
        if hits >= 4:
            print("BLE control is WORKING on this device.")
        elif hits:
            print("partial - device accepts some writes.")
        else:
            print("device echoes state but ignores writes (likely needs auth).")


asyncio.run(main())
