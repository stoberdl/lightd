"""Map which byte of the sent frame lands where in the reported state.

Send values that cannot be confused with each other, then dump the whole reply.

Usage: python ble_bytemap.py AA:BB:CC:C1:32:F9
"""

import asyncio
import sys

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

CTL = "00010203-0405-0607-0809-0a0b0c0d2b11"
STATUS = "00010203-0405-0607-0809-0a0b0c0d2b10"
ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"


def build(head, cmd, *payload):
    f = bytearray(20)
    f[0], f[1] = head, cmd
    for i, b in enumerate(payload):
        f[2 + i] = b & 0xFF
    chk = 0
    for b in f[:19]:
        chk ^= b
    f[19] = chk
    return bytes(f)


PROBES = [
    ("0A 11 22 33",       (0x0A, 0x11, 0x22, 0x33)),
    ("0A 00 00 FF",       (0x0A, 0x00, 0x00, 0xFF)),
    ("0A 00 00 FF pad0",  (0x0A, 0x00, 0x00, 0xFF, 0x00)),
    ("0A FF FF FF",       (0x0A, 0xFF, 0xFF, 0xFF)),
    ("0A 11 22 33 44 55", (0x0A, 0x11, 0x22, 0x33, 0x44, 0x55)),
    ("0D 11 22 33",       (0x0D, 0x11, 0x22, 0x33)),
    ("0A 01 11 22 33",    (0x0A, 0x01, 0x11, 0x22, 0x33)),
]


async def main():
    replies = []
    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(STATUS, lambda _, d: replies.append(bytes(d)))
        print(f"connected to {ADDR}\n")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.5)

        for label, payload in PROBES:
            sent = build(0x33, 0x05, *payload)
            await client.write_gatt_char(CTL, sent, response=False)
            await asyncio.sleep(0.8)
            replies.clear()
            await client.write_gatt_char(CTL, build(0xAA, 0x05), response=False)
            await asyncio.sleep(0.9)
            st = next((x for x in replies if x[0] == 0xAA and x[1] == 0x05), None)
            print(f"  sent 33 05 {label:<18} -> {st.hex() if st else 'no reply'}")


asyncio.run(main())
