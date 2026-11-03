"""Read the Govee API key from a DPAPI-protected file.

The key is encrypted with CryptProtectData scoped to the current user on this
machine, so the file on disk is useless if it is copied elsewhere.
"""

import base64
import ctypes
import ctypes.wintypes as wt
import os
from pathlib import Path

KEY_FILE = Path(__file__).resolve().parent.parent / "secrets" / "govee.key"


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    @classmethod
    def of(cls, data: bytes) -> "_Blob":
        buf = ctypes.create_string_buffer(data, len(data))
        return cls(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    def value(self) -> bytes:
        return ctypes.string_at(self.pbData, self.cbData)


if os.name == "nt":
    _crypt32 = ctypes.windll.crypt32
    _kernel32 = ctypes.windll.kernel32


def _unprotect(blob: bytes) -> bytes:
    src, out = _Blob.of(blob), _Blob()
    if not _crypt32.CryptUnprotectData(
        ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)
    ):
        raise OSError(f"CryptUnprotectData failed: {ctypes.GetLastError()}")
    try:
        return out.value()
    finally:
        _kernel32.LocalFree(out.pbData)


def govee_api_key() -> str:
    if os.name != "nt":
        return (Path.home() / ".config" / "lightd" / "govee.key").read_text().strip()
    if not KEY_FILE.exists():
        raise FileNotFoundError(f"missing key file: {KEY_FILE}")
    return _unprotect(base64.b64decode(KEY_FILE.read_text().strip())).decode("utf-8")
