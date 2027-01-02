"""Brute-force the colour frame format, verified by the device's own readback.

Brightness writes are already proven on this device, so the transport is fine -
only the command 0x05 payload layout is unknown. Try the plausible layouts and
watch for the target RGB appearing in the reported state.

Usage: python ble_colorsweep.py AA:BB:CC:C1:32:F9
"""

import asyncio
import sys

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

CTL = "00010203-0405-0607-0809-0a0b0c0d2b11"
STATUS = "00010203-0405-0607-0809-0a0b0c0d2b10"
ALT_CTL = "02f00000-0000-0000-0000-00000000ff01"

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"
R, G, B = 0x00, 0xFF, 0x00      # pure green: absent from the current state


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


def variants():
    for sub in (0x02, 0x15, 0x0D, 0x01, 0x0A, 0x16, 0x1A):
        yield f"05 {sub:02x} rgb", (sub, R, G, B)
        yield f"05 {sub:02x} 01 rgb", (sub, 0x01, R, G, B)
        yield f"05 {sub:02x} ff rgb", (sub, 0xFF, R, G, B)
    # segment mask trailing the colour, both mask widths
    yield "05 15 01 rgb +mask", (0x15, 0x01, R, G, B, 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0xFF)
    yield "05 15 rgb +mask", (0x15, R, G, B, 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0xFF)


async def read_color(client, replies):
    replies.clear()
    await client.write_gatt_char(CTL, build(0xAA, 0x05), response=False)
    await asyncio.sleep(0.8)
    return next((r for r in replies if r[0] == 0xAA and r[1] == 0x05), None)


async def main():
    replies = []
    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(STATUS, lambda _, d: replies.append(bytes(d)))
        print(f"connected to {ADDR}")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.5)

        base = await read_color(client, replies)
        print(f"baseline colour state: {base[2:10].hex() if base else 'none'}\n")

        found = []
        for label, payload in variants():
            await client.write_gatt_char(CTL, build(0x33, 0x05, *payload), response=False)
            await asyncio.sleep(0.6)
            st = await read_color(client, replies)
            body = st[2:10].hex() if st else "----"
            changed = st and base and st[2:10] != base[2:10]
            hit = st and bytes((R, G, B)) in bytes(st)
            mark = "  <== RGB MATCH" if hit else ("  <== changed" if changed else "")
            print(f"  {label:<22} {body}{mark}")
            if hit or changed:
                found.append(label)

        print("\ntrying the alternate write characteristic (ff01) ...")
        try:
            await client.write_gatt_char(
                ALT_CTL, build(0x33, 0x05, 0x02, R, G, B), response=False
            )
            await asyncio.sleep(0.8)
            st = await read_color(client, replies)
            print(f"  ff01 05 02 rgb        {st[2:10].hex() if st else '----'}")
        except Exception as e:
            print(f"  ff01 write failed: {type(e).__name__}: {e}")

        print("\n" + (f"candidates: {', '.join(found)}" if found
                      else "no colour format moved the reported state"))


asyncio.run(main())
