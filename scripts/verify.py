"""Read back real device state after a theme apply.

A 200 from /device/control means Govee accepted the command, not that the light
obeyed it - Bluetooth-only devices in particular can accept and do nothing.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.cloud import Govee, load_catalog  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def main(theme_name: str):
    theme = yaml.safe_load((ROOT / "themes" / f"{theme_name}.yaml").read_text(encoding="utf-8"))
    devices, _ = load_catalog()
    by_name = {d["deviceName"]: d for d in devices}
    names = list(theme.get("scenes", {})) + list(theme.get("power_on", []))

    print(f"{'device':<24} {'sku':<7} {'online':<7} {'power':<6} {'bright':<7} scene id")
    print("-" * 72)
    off, offline = [], []
    with Govee() as g:
        for name in names:
            d = by_name[name]
            try:
                st = g.state(d["sku"], d["device"])
            except Exception as e:
                print(f"{name:<24} {d['sku']:<7} ERROR {type(e).__name__}: {e}")
                continue
            online = st.get("online")
            power = st.get("powerSwitch")
            bright = st.get("brightness")
            scene = st.get("lightScene")
            sid = scene.get("id") if isinstance(scene, dict) else (scene if scene != "" else "-")
            print(
                f"{name:<24} {d['sku']:<7} {str(online):<7} {str(power):<6} "
                f"{str(bright):<7} {sid}"
            )
            if online is False:
                offline.append(name)
            elif power == 0:
                off.append(name)

    print()
    if offline:
        print("OFFLINE: " + ", ".join(offline))
    if off:
        print("REPORTED OFF despite an accepted on command: " + ", ".join(off))
    if not offline and not off:
        print("all devices online and powered on")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "fall")
