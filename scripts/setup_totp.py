"""Enrol the second factor that gates privileged operations.

Run this ON THE HOST. It prints a QR code for your authenticator app and a
manual key as a fallback. The secret never leaves this machine, and is stored
DPAPI-encrypted like the Govee key.

    python setup_totp.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd import twofactor  # noqa: E402


def main():
    if twofactor.enrolled():
        print("\n  A second factor is already enrolled.")
        answer = input("  Replace it? Existing codes stop working. [y/N] ")
        if answer.strip().lower() not in ("y", "yes"):
            print("  unchanged\n")
            return 0

    info = twofactor.enroll()

    try:
        import qrcode
        qr = qrcode.QRCode(border=1)
        qr.add_data(info["uri"])
        qr.make(fit=True)
        print()
        qr.print_ascii(invert=True)
    except Exception as e:
        print(f"\n  (could not draw a QR code: {e})")

    print("\n  Scan the code above with your authenticator app,")
    print("  or enter this key by hand:\n")
    print(f"      {info['secret']}\n")
    print("  This gates automation changes. Anyone who rewrites the Discord")
    print("  bot still cannot produce a code, because the secret is here and")
    print("  on your phone - never on the VM.\n")
    print("  Verify it worked before relying on it:\n")
    print("      python scripts/check_totp.py 123456\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
