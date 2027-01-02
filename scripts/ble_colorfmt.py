"""Find the colour frame format this Govee model actually accepts.

The device echoes its state on the notify characteristic, so each candidate
frame can be written and then verified by querying - no guessing, no eyes.

Usage: python ble_colorfmt.py AA:BB:CC:C1:32:F9
"""

import asyncio
import sys
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd.ble import CTL_UUID  # noqa: E402

STATUS_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"
ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:C1:32:F9"

TARGET = (255, 0, 255)
R, G, B = TARGET

# Candidate payloads for command 0x05, most likely first.
CANDIDATES = {
    "0x02 plain rgb":            (0x02, R, G, B),
    "0x15 seg, mask 01":         (0x15, 0x01, R, G, B),
    "0x15 seg, full mask":       (0x15, 0x01, R, G, B, 0, 0, 0, 0, 0, 0, 0, 0, 0xFF, 0xFF),
    "0x0D rgb":                  (0x0D, R, G, B),
    "0x01 rgb":                  (0x01, R, G, B),
    "0x15 mask ff":              (0x15, 0xFF, R, G, B),
    "0x02 rgb + white pad":      (0x02, R, G, B, 0, 0xFF, 0xAE, 0x54),
}


def frame(cmd: int, payload) -> bytes:
    f = bytearray(20)
    f[0], f[1] = 0x33, cmd
    for i, b in enumerate(payload):
        f[2 + i] = b & 0xFF
    chk = 0
    for b in f[:19]:
        chk ^= b
    f[19] = chk
    return bytes(f)


def query(cmd: int) -> bytes:
    f = bytearray(20)
    f[0], f[1] = 0xAA, cmd
    chk = 0
    for b in f[:19]:
        chk ^= b
    f[19] = chk
    return bytes(f)


async def main():
    replies = []

    async with BleakClient(ADDR, timeout=25.0) as client:
        await client.start_notify(
            STATUS_UUID, lambda _, d: replies.append(bytes(d))
        )
        print(f"connected to {ADDR}\n")
        await client.write_gatt_char(CTL_UUID, frame(0x01, (0x01,)), response=False)
        await asyncio.sleep(0.5)

        for label, payload in CANDIDATES.items():
            replies.clear()
            await client.write_gatt_char(CTL_UUID, frame(0x05, payload), response=False)
            await asyncio.sleep(0.6)
            await client.write_gatt_char(CTL_UUID, query(0x05), response=False)
            await asyncio.sleep(0.9)

            state = next((r for r in replies if r[0] == 0xAA and r[1] == 0x05), None)
            if not state:
                print(f"  {label:<24} no reply")
                continue

            body = state[2:10].hex()
            # look for our target RGB anywhere in the reported body
            got = bytes(TARGET) in bytes(state)
            flag = "  <== MATCH" if got else ""
            print(f"  {label:<24} -> {body}{flag}")

        print("\nquerying final state ...")
        replies.clear()
        for c in (0x01, 0x04, 0x05):
            await client.write_gatt_char(CTL_UUID, query(c), response=False)
            await asyncio.sleep(0.6)
        for r in replies:
            if r[0] == 0xAA:
                print(f"   cmd 0x{r[1]:02x}: {r[2:10].hex()}")


asyncio.run(main())
