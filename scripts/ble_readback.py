"""Prove BLE control by asking the lamp what state it is in, before and after.

Govee query frames start 0xAA instead of 0x33; the device answers on the notify
characteristic with a frame echoing the command id and its current value.
"""

import asyncio
import sys
from pathlib import Path

import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from bleak import BleakClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd.ble import CTL_UUID, packet  # noqa: E402

ADDR = sys.argv[1] if len(sys.argv) > 1 else "AA:BB:CC:B6:EF:7F"

CMD = {0x01: "power", 0x04: "brightness", 0x05: "colour"}


def query(cmd: int) -> bytes:
    frame = bytearray(20)
    frame[0] = 0xAA
    frame[1] = cmd
    checksum = 0
    for b in frame[:19]:
        checksum ^= b
    frame[19] = checksum
    return bytes(frame)


def describe(frame: bytes) -> str:
    if len(frame) < 4:
        return frame.hex()
    cmd = frame[1]
    name = CMD.get(cmd, f"cmd 0x{cmd:02x}")
    if cmd == 0x01:
        return f"{name} = {'ON' if frame[2] else 'OFF'}"
    if cmd == 0x04:
        return f"{name} = {frame[2]} (raw) ~ {round(frame[2] * 100 / 255)}%"
    if cmd == 0x05:
        return f"{name} mode={frame[2]} rgb=({frame[3]},{frame[4]},{frame[5]})"
    return f"{name}: {frame.hex()}"


async def read_state(client, label):
    got = {}

    def on_notify(_, data: bytes):
        if data and data[0] in (0xAA, 0x33):
            got[data[1]] = bytes(data)

    await client.start_notify(CTL_UUID, on_notify)
    for cmd in (0x01, 0x04, 0x05):
        await client.write_gatt_char(CTL_UUID, query(cmd), response=False)
        await asyncio.sleep(0.6)
    await asyncio.sleep(0.6)
    await client.stop_notify(CTL_UUID)

    print(f"--- {label} ---")
    if not got:
        print("   (no notifications received)")
    for cmd in sorted(got):
        print(f"   {describe(got[cmd])}      raw {got[cmd].hex()}")
    return got


async def send(client, frame):
    await client.write_gatt_char(CTL_UUID, frame, response=False)
    await asyncio.sleep(0.35)


async def main():
    async with BleakClient(ADDR, timeout=25.0) as client:
        print(f"connected to {ADDR}\n")
        before = await read_state(client, "BEFORE")

        target = (0, 128, 255)   # a colour nothing else would have set
        print(f"\nsending colour {target} over BLE ...\n")
        await send(client, packet(0x01, 0x01))
        await send(client, packet(0x04, round(80 * 255 / 100)))
        await send(client, packet(0x05, 0x02, *target))
        await asyncio.sleep(1.5)

        after = await read_state(client, "AFTER")

        print()
        c = after.get(0x05)
        if c and tuple(c[3:6]) == target:
            print(f"CONFIRMED: lamp reports rgb{tuple(c[3:6])} - exactly what BLE sent.")
        elif before.get(0x05) != after.get(0x05):
            print("state changed after the write, but not to the exact colour sent.")
        else:
            print("no observable change in reported state.")


asyncio.run(main())
