"""Apply a theme: power everything on, then set each device's scene.

Usage: python apply_theme.py fall
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd.cloud import Govee, find_scene, load_catalog  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OK, FAIL, SKIP = "  ok  ", " FAIL ", " skip "


def main(theme_name: str):
    theme = yaml.safe_load((ROOT / "themes" / f"{theme_name}.yaml").read_text(encoding="utf-8"))
    devices, scenes = load_catalog()
    by_name = {d["deviceName"]: d for d in devices}

    wanted = dict(theme.get("scenes", {}))
    switches = list(theme.get("power_on", []))

    # Validate before touching a single light: a typo should fail here, not halfway.
    problems = []
    for name, scene_name in wanted.items():
        if name not in by_name:
            problems.append(f"unknown device: {name!r}")
        elif not find_scene(scenes, name, scene_name):
            problems.append(f"{name!r} has no scene named {scene_name!r}")
    for name in switches:
        if name not in by_name:
            problems.append(f"unknown device: {name!r}")
    if problems:
        print("theme validation failed:")
        for p in problems:
            print("   -", p)
        return 1

    print(f"=== {theme['name']}: powering on {len(wanted) + len(switches)} devices ===")
    results = {}
    with Govee() as g:
        for name in list(wanted) + switches:
            d = by_name[name]
            try:
                g.power(d["sku"], d["device"], True)
                print(f"{OK} {name:<24} {d['sku']:<7} on")
                results[name] = True
            except Exception as e:
                print(f"{FAIL} {name:<24} {d['sku']:<7} {type(e).__name__}: {e}")
                results[name] = False

        print(f"\n=== applying scenes ===")
        for name, scene_name in wanted.items():
            d = by_name[name]
            s = find_scene(scenes, name, scene_name)
            try:
                g.scene(d["sku"], d["device"], s["value"])
                shown = scene_name.replace("\xa0", " ")
                print(f"{OK} {name:<24} {d['sku']:<7} -> {shown}")
            except Exception as e:
                print(f"{FAIL} {name:<24} {d['sku']:<7} {type(e).__name__}: {e}")
                results[name] = False

    bad = [n for n, v in results.items() if not v]
    print(f"\n{len(results) - len(bad)}/{len(results)} devices applied cleanly")
    if bad:
        print("needs attention: " + ", ".join(bad))
    for name, why in (theme.get("exclude") or {}).items():
        print(f"{SKIP} {name:<24} {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else "fall"))
