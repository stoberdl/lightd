"""Put the H6099 TV backlight into its own video mode (DreamView), over Bluetooth.

Govee's cloud cannot do this. This talks to the light itself and reads
the mode back, so "ok" means the light says it is in video mode.

The H6099 ignores plain BLE frames; it wants Govee's v1 handshake (e7 01/02)
and AES-ECB + RC4 frames. Cipher after Brady Woods' govee-ble-local (MIT), via
lasswellt/govee-homeassistant, which is also where the sync frame comes from.
"""

import asyncio
import os

from bleak import BleakClient, BleakScanner
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from . import ble

_PSK = b"MakingLifeSmarte"      # Govee's fixed protocol key, the same in every light

# byte 3: 00 movie / 01 game. byte 4: 08 part (each side follows its edge) / 09 all.
VIDEO = {
    "part_movie": bytes([0x33, 0x05, 0x00, 0x00, 0x08, 0x64, 0x00, 0x02]),
    "part_game": bytes([0x33, 0x05, 0x00, 0x01, 0x08, 0x64, 0x00, 0x02]),
}


def _frame(b: bytes) -> bytes:
    b = b.ljust(19, b"\0")
    return b + bytes([ble._xor(b)])


class _Cipher:
    def __init__(self, key: bytes):
        self._aes = Cipher(algorithms.AES(key), modes.ECB())
        s, j = list(range(256)), 0
        for i in range(256):
            j = (j + s[i] + key[i % 16]) & 0xFF
            s[i], s[j] = s[j], s[i]
        self._ksa = s

    def _tail(self, data):
        s, out, i, j = list(self._ksa), bytearray(), 0, 0
        for b in data:
            i = (i + 1) & 0xFF
            j = (j + s[i]) & 0xFF
            s[i], s[j] = s[j], s[i]
            out.append(b ^ s[(s[i] + s[j]) & 0xFF])
        return bytes(out)

    def wrap(self, f):
        e = self._aes.encryptor()
        return e.update(f[:16]) + e.finalize() + self._tail(f[16:])

    def unwrap(self, p):
        d = self._aes.decryptor()
        return d.update(p[:16]) + d.finalize() + self._tail(p[16:])


class Session:
    """An encrypted connection to one light."""

    def __init__(self, address: str):
        self.address = address
        self._cipher = _Cipher(_PSK)
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self):
        dev = await BleakScanner.find_device_by_address(self.address, timeout=15)
        if dev is None:
            raise RuntimeError(f"{self.address} not found over Bluetooth")
        self._client = BleakClient(dev, timeout=20)
        await self._client.connect()
        try:
            await self._client.start_notify(
                ble.STATUS_UUID, lambda _, d: self._inbox.put_nowait(bytes(d)))
            key = (await self.ask(b"\xe7\x01" + os.urandom(17), b"\xe7\x01"))[2:18]
            await self.ask(b"\xe7\x02" + os.urandom(17), b"\xe7\x02")
            self._cipher = _Cipher(key)
        except BaseException:
            await self._client.disconnect()
            raise
        return self

    async def __aexit__(self, *exc):
        await self._client.disconnect()

    async def ask(self, body: bytes, prefix: bytes, timeout: float = 5.0) -> bytes:
        while not self._inbox.empty():
            self._inbox.get_nowait()
        await self._client.write_gatt_char(
            ble.CTL_UUID, self._cipher.wrap(_frame(body)), response=False)
        async with asyncio.timeout(timeout):
            while True:
                raw = await self._inbox.get()
                if len(raw) != 20:
                    continue
                f = self._cipher.unwrap(raw)
                if _frame(f[:19]) == f and f.startswith(prefix):
                    return f

    async def query(self, *q: int) -> bytes:
        return await self.ask(bytes([0xAA, *q]), bytes([0xAA, q[0]]))

    async def set(self, body: bytes):
        ack = await self.ask(body, body[:2])
        if ack[2] != 0:
            raise RuntimeError(f"light refused {body.hex()}")


async def read(address: str) -> dict:
    async with ble.radio, Session(address) as s:
        mode = await s.query(0x05, 0x01)
        return {"power": bool((await s.query(0x01))[2]), "video": mode[2] == 0,
                "mode": mode.hex()}


async def video_on(address: str, style: str = "part_movie", attempts: int = 3) -> dict:
    """Power on, enter video mode, and confirm it by reading the mode back."""
    err = None
    for n in range(attempts):
        try:
            async with ble.radio, Session(address) as s:
                await s.set(b"\x33\x01\x01")
                await s.set(VIDEO[style])
                await asyncio.sleep(1)
                mode = await s.query(0x05, 0x01)
                if mode[2] == 0:
                    return {"ok": True, "mode": mode.hex(), "attempts": n + 1}
                err = f"still in mode {mode.hex()}"
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
        await asyncio.sleep(2)
    return {"ok": False, "error": err, "attempts": attempts}
