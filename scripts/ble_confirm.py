"""Confirm the discovered colour format by cycling colours and reading each back.

Usage: python ble_confirm.py AA:BB:CC:C1:32:F9
"""

import asyncio
import sys

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

CTL = "00010203-0405-0607-0809-0a0b0c0d2b11"
STATUS = "00010203-0405-0607-0809-0a0b0c0d2b10"
ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"

MODE_RGB = 0x0A   # discovered empirically for this model

COLOURS = [
    ("red",         (255, 0, 0)),
    ("green",       (0, 255, 0)),
    ("blue",        (0, 0, 255)),
    ("magenta",     (255, 0, 255)),
    ("fall amber",  (255, 96, 12)),
]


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


async def main():
    replies = []
    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(STATUS, lambda _, d: replies.append(bytes(d)))
        print(f"connected to {ADDR}\n")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.5)
        await client.write_gatt_char(CTL, build(0x33, 0x04, 0xFF), response=False)
        await asyncio.sleep(0.5)

        ok = 0
        for name, (r, g, b) in COLOURS:
            await client.write_gatt_char(
                CTL, build(0x33, 0x05, MODE_RGB, r, g, b), response=False
            )
            await asyncio.sleep(0.8)
            replies.clear()
            await client.write_gatt_char(CTL, build(0xAA, 0x05), response=False)
            await asyncio.sleep(0.9)

            st = next((x for x in replies if x[0] == 0xAA and x[1] == 0x05), None)
            got = tuple(st[3:6]) if st else None
            match = got == (r, g, b)
            ok += match
            print(f"  {name:<12} sent {(r,g,b)}  reported {got}"
                  f"{'   MATCH' if match else '   differs'}")
            await asyncio.sleep(1.2)

        print(f"\n{ok}/{len(COLOURS)} colours confirmed by device readback")
        if ok == len(COLOURS):
            print(f"colour format for this model: 33 05 {MODE_RGB:02X} <R> <G> <B>")
            print("leaving it on fall amber.")


asyncio.run(main())
