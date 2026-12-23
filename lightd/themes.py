"""Themes: set the whole apartment to one look, without hand-listing devices.

The problem a theme has to solve is that scene libraries are per-model and
wildly uneven - 240 scenes on the H6099, 63 on a bathroom bulb, and only seven
devices ship a literal "Fall". Hand-writing a device->scene table works but
rots the moment a light is added, replaced or renamed.

So a theme declares *intent* as a ranked preference list, and the resolver
picks the best thing each device can actually do:

    1. the first scene in `match` that this device owns
    2. an explicit per-device override, if given
    3. the fallback colour or colour temperature
    4. nothing - the device is reported as unreachable by this theme

Resolution is pure and side-effect free, so a theme can be previewed in full
before a single light changes.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import registry

ROOT = Path(__file__).resolve().parent.parent
THEME_DIR = ROOT / "themes"
DATA = ROOT / "data"


def _norm(s: str) -> str:
    """Govee scene names carry U+00A0 non-breaking spaces."""
    return s.replace("\xa0", " ").strip().lower()


@dataclass
class Step:
    device: str
    sku: str
    transport: str
    action: str                 # scene | color | kelvin | power
    value: object
    brightness: int | None = None
    why: str = ""
    # The scene's human name. Once resolved, `value` is an opaque
    # {id, paramId} pair, and Govee never reports which scene is running - so
    # this is the only description of the light's appearance that survives the
    # command going out.
    label: str = ""
    # True for a socket that feeds lights. These run *before* everything else -
    # see apply.run(). Nothing downstream of a closed gate can be addressed at
    # all, so ordering here is not an optimisation, it is the difference
    # between the light changing and the command vanishing.
    gate: bool = False


@dataclass
class Resolution:
    theme: str
    steps: list[Step] = field(default_factory=list)
    unreachable: list[dict] = field(default_factory=list)
    excluded: list[dict] = field(default_factory=list)

    def as_dict(self):
        return {
            "theme": self.theme,
            "steps": [vars(s) for s in self.steps],
            "unreachable": self.unreachable,
            "excluded": self.excluded,
            "summary": {
                "will_change": len(self.steps),
                "unreachable": len(self.unreachable),
                "excluded": len(self.excluded),
            },
        }


def load_catalogues():
    from .cloud import with_ble_scenes
    scenes = json.loads((DATA / "scenes.json").read_text(encoding="utf-8"))
    diy = json.loads((DATA / "diy_scenes.json").read_text(encoding="utf-8"))
    return with_ble_scenes(scenes), diy


def scene_lookup(scenes, diy, device_name: str, wanted: str):
    """Find a scene by display name on one device. Built-ins win over DIY."""
    target = _norm(wanted)
    for catalogue in (scenes, diy):
        for s in catalogue.get(device_name, {}).get("scenes", []):
            if _norm(s["name"]) == target:
                return s
    return None


def list_themes() -> list[dict]:
    out = []
    for f in sorted(THEME_DIR.glob("*.yaml")):
        try:
            doc = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            continue            # one unreadable file must not empty the whole list
        out.append({
            "id": f.stem,
            "name": doc.get("name", f.stem),
            "description": (doc.get("description") or "").strip(),
            "match": doc.get("match", []),
            "has_fallback": bool(doc.get("fallback")),
        })
    return out


def load_theme(theme_id: str) -> dict:
    path = THEME_DIR / f"{theme_id}.yaml"
    if not path.exists():
        raise FileNotFoundError(f"no theme named {theme_id!r}")
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def save_theme(theme_id: str, doc: dict):
    THEME_DIR.mkdir(parents=True, exist_ok=True)
    path = THEME_DIR / f"{theme_id}.yaml"
    part = path.with_suffix(".part")
    part.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    part.replace(path)          # never a half-written theme


def set_override(theme_id: str, device: str, scene: str | None) -> dict:
    """Pin one device to one scene inside a theme, or (scene=None) unpin it.

    Edits the overrides block as text so the comments in the hand-written
    theme files survive - save_theme would re-dump the whole file and drop
    every note explaining why a list is in the order it is. Falls back to a
    full re-dump only when the block is in a shape the line edit cannot read
    (inline flow style, a per-device dict with its own brightness).
    """
    import re
    path = THEME_DIR / f"{theme_id}.yaml"
    doc = load_theme(theme_id)
    want = dict(doc.get("overrides") or {})
    if scene is None:
        want.pop(device, None)
    else:
        want[device] = scene

    def entry(k, v):
        return "  " + yaml.safe_dump({k: v}, allow_unicode=True,
                                     default_flow_style=False, width=1000).strip()

    raw = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"             # most theme files are CRLF
    lines = raw.splitlines()
    head = next((i for i, l in enumerate(lines) if re.match(r"^overrides:", l)), None)
    ok = True
    if head is not None and not re.match(r"^overrides:\s*(#.*)?$", lines[head]):
        ok = False                                      # inline value
    if ok and head is not None:
        end = head + 1
        while end < len(lines) and (not lines[end].strip() or lines[end][:1] in " \t"):
            end += 1
        while end > head + 1 and not lines[end - 1].strip():
            end -= 1                                    # leave trailing blank lines outside
        hit = None
        for i in range(head + 1, end):
            t = lines[i].strip()
            if not t or t.startswith("#"):
                continue
            try:
                kv = yaml.safe_load(t)
            except Exception:
                ok = False
                break
            if isinstance(kv, dict) and device in kv:
                if not isinstance(kv[device], (str, type(None))):
                    ok = False
                hit = i
        if ok:
            if hit is not None and scene is None:
                del lines[hit]
            elif hit is not None:
                lines[hit] = entry(device, scene)
            elif scene is not None:
                lines.insert(end, entry(device, scene))
            if not want:                                # nothing left pinned: drop the key
                del lines[head]
                if 0 < head < len(lines) and not lines[head].strip() and not lines[head - 1].strip():
                    del lines[head]                     # and the blank line it leaves doubled
    elif ok and scene is not None:
        at = next((i for i, l in enumerate(lines) if re.match(r"^(fallback|exclude):", l)), len(lines))
        lines[at:at] = ["overrides:", entry(device, scene), ""]
    text = nl.join(lines) + nl
    try:
        got = yaml.safe_load(text) or {}
    except Exception:
        got = None
    if not ok or got is None or dict(got.get("overrides") or {}) != want:
        doc = {**doc, "overrides": want} if want else {k: v for k, v in doc.items() if k != "overrides"}
        save_theme(theme_id, doc)
    else:
        path.write_bytes(text.encode("utf-8"))
    return want


def _solid_only() -> set:
    """Devices that must never run a scene (they flash); see config/solid_only.json."""
    import json
    try:
        return set(json.loads((THEME_DIR.parent / "config" / "solid_only.json").read_text())["devices"])
    except Exception:
        return set()


def resolve(theme_id: str, brightness_override: int | None = None,
            off: list[str] | None = None) -> Resolution:
    """Work out exactly what this theme would do, without doing any of it.

    brightness_override replaces the theme's own level, which is how the
    time-of-day cycle makes the same theme suit 2pm and 2am.
    """
    doc = load_theme(theme_id)
    if brightness_override is not None:
        doc = {**doc, "brightness": int(brightness_override), "overrides": {
            # keep per-device scene pins, drop their per-device brightness
            k: (v if isinstance(v, str) else {**v, "brightness": int(brightness_override)})
            for k, v in (doc.get("overrides") or {}).items()
        }}
    scenes, diy = load_catalogues()
    manifest = registry.load()

    match = [m for m in doc.get("match", [])]
    overrides = doc.get("overrides", {}) or {}
    fallback = doc.get("fallback", {}) or {}
    exclude = doc.get("exclude", {}) or {}
    brightness = doc.get("brightness")

    res = Resolution(theme=doc.get("name", theme_id))

    off_set = {o.strip().lower() for o in (off or [])}

    # A socket that runs something which is not a light has no business being
    # switched on by a lighting theme. Step 4 below turns on anything whose only
    # capability is powerSwitch, which was quietly starting the living room fan
    # every time a theme was applied. Kept here rather than in twenty-one theme
    # files, so adding a theme cannot forget it.
    _, not_lights = registry.gates()

    for dev in manifest["devices"]:
        name = dev["name"]

        if dev["virtual"]:
            res.excluded.append({"device": name, "why": "virtual group alias"})
            continue
        if name in exclude:
            res.excluded.append({"device": name, "why": exclude[name]})
            continue
        if name in not_lights:
            res.excluded.append({"device": name,
                                 "why": "a socket that does not feed a light"})
            continue

        # Powered down for this band rather than themed.
        if name.lower() in off_set:
            transport = "ble" if "ble" in dev["transports"] else "cloud"
            res.steps.append(Step(name, dev["sku"], transport, "power", False,
                                  None, "off for this part of the day"))
            continue

        caps = set(dev["capabilities"])
        transport = "ble" if "ble" in dev["transports"] else "cloud"
        bright = overrides.get(name, {}).get("brightness", brightness) \
            if isinstance(overrides.get(name), dict) else brightness

        # 0. solid-only lights (config/solid_only.json) skip scenes entirely and get the fallback colour
        solid = name in _solid_only()

        # 1. explicit override for this device
        ov = None if solid else overrides.get(name)
        # 1b. override that pins a plain colour: {color: [r,g,b], brightness: n}
        if isinstance(ov, dict) and ov.get("color") and "colorRgb" in caps:
            res.steps.append(Step(name, dev["sku"], transport, "color",
                                  list(ov["color"]), bright, "override -> colour"))
            continue
        if isinstance(ov, str):
            s = scene_lookup(scenes, diy, name, ov)
            if s:
                res.steps.append(Step(name, dev["sku"], transport, "scene",
                                      s["value"], bright, f"override -> {ov}",
                                      label=ov))
                continue
            # A pin to a scene this light does not own (renamed, or a new bulb) is
            # ignored, not obeyed by leaving the light out of the theme.

        # 2. first scene in the ranked list this device actually owns
        if "lightScene" in caps and not solid:
            hit = next(
                ((w, s) for w in match
                 if (s := scene_lookup(scenes, diy, name, w))), None
            )
            if hit:
                wanted, s = hit
                res.steps.append(Step(name, dev["sku"], transport, "scene",
                                      s["value"], bright, f"scene {wanted!r}",
                                      label=wanted))
                continue

        # 3. fallback colour, then colour temperature
        if "colorRgb" in caps and fallback.get("color"):
            res.steps.append(Step(name, dev["sku"], transport, "color",
                                  list(fallback["color"]), bright,
                                  "no matching scene; fallback colour"))
            continue
        if "colorTemperatureK" in caps and fallback.get("kelvin"):
            res.steps.append(Step(name, dev["sku"], transport, "kelvin",
                                  int(fallback["kelvin"]), bright,
                                  "no matching scene; fallback white"))
            continue

        # 4. switch-only devices can at least be turned on
        if caps == {"powerSwitch"} or "powerSwitch" in caps and not caps - {"powerSwitch"}:
            gate = dev.get("type") == registry.SOCKET_TYPE
            res.steps.append(Step(name, dev["sku"], transport, "power", True,
                                  None,
                                  "gate: feeds lights that are absent until it "
                                  "is on" if gate else "switch only",
                                  gate=gate))
            continue

        res.unreachable.append({"device": name,
                                "why": "no scene, colour or white this theme can set"})

    return res


def validate(theme_id: str) -> list[str]:
    """Problems worth refusing to run for. An empty list means it is safe."""
    doc = load_theme(theme_id)
    problems = []
    if not doc.get("match") and not doc.get("overrides"):
        problems.append("theme sets nothing: needs 'match' or 'overrides'")
    if not doc.get("fallback"):
        problems.append("no 'fallback' - devices without a matching scene "
                        "will be left untouched")
    scenes, diy = load_catalogues()
    known = {_norm(s["name"]) for cat in (scenes, diy)
             for info in cat.values() for s in info["scenes"]}
    for w in doc.get("match", []):
        if _norm(w) not in known:
            problems.append(f"no device anywhere has a scene named {w!r}")
    return problems


def suggest(keyword: str, top: int = 12) -> dict:
    """Rank scene names by how many devices can actually use them.

    This is what makes a theme easy to write: give it a mood, get back the
    names that cover the most of the apartment.
    """
    scenes, diy = load_catalogues()
    coverage: dict[str, set] = {}
    for catalogue in (scenes, diy):
        for dev, info in catalogue.items():
            for s in info["scenes"]:
                clean = s["name"].replace("\xa0", " ").strip()
                if _norm(keyword) in _norm(clean):
                    coverage.setdefault(clean, set()).add(dev)

    ranked = sorted(coverage.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    scene_capable = [
        d["name"] for d in registry.load()["devices"]
        if not d["virtual"] and "lightScene" in d["capabilities"]
    ]
    return {
        "keyword": keyword,
        "scene_capable_devices": len(scene_capable),
        "candidates": [
            {"name": n, "devices": len(d), "on": sorted(d)} for n, d in ranked[:top]
        ],
    }


def build_from_keyword(theme_id: str, keyword: str, name: str | None = None,
                       fallback: dict | None = None, brightness: int = 70) -> dict:
    """Generate a theme that covers as many devices as possible for a mood."""
    s = suggest(keyword, top=40)
    capable = s["scene_capable_devices"]

    match, covered = [], set()
    for cand in s["candidates"]:
        new = set(cand["on"]) - covered
        if not new:
            continue
        match.append(cand["name"])
        covered |= new
        if len(covered) >= capable:
            break

    doc = {
        "name": name or keyword.title(),
        "description": f"Auto-generated from the keyword {keyword!r}. "
                       f"Covers {len(covered)}/{capable} scene-capable devices.",
        "brightness": brightness,
        "match": match,
        "fallback": fallback or {"kelvin": 2700},
        "exclude": {
            "Aroma Diffuser Pro": "not a light; runs dry if switched on without water",
            "Scenic DreamView": "would hijack the lights and override every scene",
        },
    }
    save_theme(theme_id, doc)
    return doc
