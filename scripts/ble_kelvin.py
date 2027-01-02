"""Test whether mode 0x0A is colour temperature (a uint16 Kelvin value),
then leave the light in a sensible state.

Usage: python ble_kelvin.py AA:BB:CC:C1:32:F9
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


async def query(client, replies, cmd):
    replies.clear()
    await client.write_gatt_char(CTL, build(0xAA, cmd), response=False)
    await asyncio.sleep(0.9)
    return next((x for x in replies if x[0] == 0xAA and x[1] == cmd), None)


async def main():
    replies = []
    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(STATUS, lambda _, d: replies.append(bytes(d)))
        print(f"connected to {ADDR}\n")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.5)

        print("if 0x0A is Kelvin, the two bytes should echo the value big-endian:")
        for kelvin in (2700, 4000, 6500):
            hi, lo = (kelvin >> 8) & 0xFF, kelvin & 0xFF
            await client.write_gatt_char(
                CTL, build(0x33, 0x05, 0x0A, hi, lo), response=False
            )
            await asyncio.sleep(0.8)
            st = await query(client, replies, 0x05)
            if st:
                echoed = (st[3] << 8) | st[4]
                print(f"  sent {kelvin}K (0x{hi:02x}{lo:02x})  ->  "
                      f"reported 0x{st[3]:02x}{st[4]:02x} = {echoed}"
                      f"{'   MATCH' if echoed == kelvin else ''}")
            await asyncio.sleep(0.8)

        print("\nleaving the light on at a warm setting ...")
        await client.write_gatt_char(CTL, build(0x33, 0x01, 0x01), response=False)
        await asyncio.sleep(0.4)
        await client.write_gatt_char(CTL, build(0x33, 0x04, 0xB0), response=False)
        await asyncio.sleep(0.4)

        for cmd, name in ((0x01, "power"), (0x04, "brightness"), (0x05, "colour")):
            st = await query(client, replies, cmd)
            print(f"  {name:<11} {st[2:8].hex() if st else 'no reply'}")


asyncio.run(main())
