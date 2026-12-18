"""Drive any capability any device exposes, over whichever transport is best.

The old command path understood five verbs - power, brightness, color, kelvin,
scene - because those were the ones anybody had needed. Govee exposes rather
more than five, and the gap was not obvious from the outside: `dreamViewToggle`
sat in the capability list of two lamps the whole time while the docs here
claimed DreamView was unreachable through the API.

So nothing is hardcoded any more. A command names a capability instance, and
this module looks it up in that device's own spec, validates the value against
the options or range Govee published for it, and builds the payload from the
declared dataType. A capability that appears on a new device works
immediately, with no code change.

Routing is by cost, not by preference:

    ha      ~25 ms   power, brightness, colour, kelvin - when HA has the
                     device, which means local network rather than cloud
    ble     ~2 s     the two strips the cloud cannot see at all
    cloud   ~900 ms  everything else, and anything HA cannot express:
                     scenes, DIY, snapshots, segments, music, every toggle

The fast path is only ever taken when it can do the whole job. A partial
local application followed by a cloud call for the rest would be slower than
the cloud call alone, and would leave the light visibly half-changed.
"""

from . import ha, overrides, registry

# Capability instances Home Assistant can drive directly. Everything else has
# to go to Govee's cloud, because HA's govee_light_local speaks the LAN
# protocol, which has no concept of scenes, segments or device-specific modes.
HA_CAPABLE = {"powerSwitch", "brightness", "colorRgb", "colorTemperatureK"}


class CapabilityError(ValueError):
    """The request does not match what this device published."""


def spec_for(dev: dict, instance: str) -> dict:
    spec = (dev.get("capability_spec") or {}).get(instance)
    if not spec:
        available = sorted((dev.get("capability_spec") or {}))
        raise CapabilityError(
            f"{dev['name']!r} has no capability {instance!r}. "
            f"It exposes: {available}"
        )
    return spec


def describe(dev: dict) -> dict:
    """Everything this device can be told to do, in the shape a caller sends."""
    out = {}
    for instance, spec in (dev.get("capability_spec") or {}).items():
        entry = {
            "instance": instance,
            "type": spec["type"].replace("devices.capabilities.", ""),
            "dataType": spec.get("dataType"),
            "fast_path": instance in HA_CAPABLE,
        }
        if spec.get("range"):
            entry["range"] = spec["range"]
        if spec.get("options"):
            entry["options"] = [o["name"] for o in spec["options"]]
        if spec.get("fields"):
            entry["fields"] = {
                f["name"]: {
                    "dataType": f["dataType"],
                    "required": f["required"],
                    **({"range": f["range"]} if f.get("range") else {}),
                    **({"options": [o["name"] for o in f["options"]]}
                       if f.get("options") else {}),
                }
                for f in spec["fields"]
            }
        out[instance] = entry
    return out


def coerce(dev: dict, instance: str, value):
    """Turn a friendly value into the payload Govee expects.

    Accepts what a person or an agent would naturally write - `true`, `"on"`,
    `[255, 0, 0]`, `"Candlelight"` - and converts using the device's own
    published spec rather than a table maintained here.
    """
    spec = spec_for(dev, instance)
    dtype = spec.get("dataType")
    options = spec.get("options") or []

    if dtype == "ENUM" and options:
        # Booleans are the natural way to write a toggle, and every Govee
        # toggle enumerates exactly on/off.
        if isinstance(value, bool):
            value = "on" if value else "off"
        for o in options:
            if str(o["name"]).lower() == str(value).lower():
                return o["value"]
            if o["value"] == value:
                return o["value"]
        raise CapabilityError(
            f"{instance} accepts {[o['name'] for o in options]}, got {value!r}"
        )

    if dtype == "ENUM":
        # Scene-like: options are fetched separately and are too large to
        # inline, so pass the value through and let the caller resolve names.
        return value

    if dtype == "INTEGER":
        # RGB is the one place a list is friendlier than the packed integer
        # Govee wants, so accept both.
        if isinstance(value, (list, tuple)) and len(value) == 3:
            r, g, b = (int(c) for c in value)
            value = (r << 16) | (g << 8) | b
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise CapabilityError(f"{instance} needs an integer, got {value!r}")
        rng = spec.get("range")
        if rng and not (rng["min"] <= value <= rng["max"]):
            raise CapabilityError(
                f"{instance} must be {rng['min']}-{rng['max']}, got {value}"
            )
        return value

    if dtype == "STRUCT":
        if not isinstance(value, dict):
            names = [f["name"] for f in spec["fields"]]
            raise CapabilityError(f"{instance} needs an object with {names}")
        out = {}
        for f in spec["fields"]:
            name = f["name"]
            if name not in value:
                if f.get("required"):
                    raise CapabilityError(f"{instance} requires field {name!r}")
                continue
            v = value[name]
            if f.get("options"):
                matched = next(
                    (o["value"] for o in f["options"]
                     if str(o["name"]).lower() == str(v).lower()
                     or o["value"] == v),
                    None,
                )
                if matched is None:
                    raise CapabilityError(
                        f"{instance}.{name} accepts "
                        f"{[o['name'] for o in f['options']]}, got {v!r}"
                    )
                v = matched
            elif f.get("dataType") == "INTEGER":
                if isinstance(v, (list, tuple)) and len(v) == 3:
                    r, g, b = (int(c) for c in v)
                    v = (r << 16) | (g << 8) | b
                v = int(v)
                rng = f.get("range")
                if rng and not (rng["min"] <= v <= rng["max"]):
                    raise CapabilityError(
                        f"{instance}.{name} must be "
                        f"{rng['min']}-{rng['max']}, got {v}"
                    )
            out[name] = v
        return out

    return value


def route(dev: dict, instance: str) -> str:
    """Which transport should carry this. Cheapest that can do the whole job."""
    if "ble" in dev["transports"]:
        return "ble"
    if instance in HA_CAPABLE and ha.entity_for(dev["id"]):
        return "ha"
    return "cloud"


def via_ha(dev: dict, instance: str, value) -> bool:
    """Apply through Home Assistant. False means it could not, so fall back."""
    entity = ha.entity_for(dev["id"])
    if not entity:
        return False
    try:
        if ha.state_of(entity) in ("unavailable", "unknown"):
            return False
    except Exception:
        pass
    if instance == "powerSwitch":
        return ha.turn_on(entity) if value == 1 else ha.turn_off(entity)
    if instance == "brightness":
        return ha.turn_on(entity, int(value))
    if instance == "colorTemperatureK":
        return ha.call_light(entity, {"color_temp_kelvin": int(value)})
    if instance == "colorRgb":
        v = int(value)
        return ha.call_light(
            entity, {"rgb_color": [(v >> 16) & 255, (v >> 8) & 255, v & 255]}
        )
    return False


def apply_cloud(g, dev: dict, instance: str, value):
    spec = spec_for(dev, instance)
    return g.control(dev["sku"], dev["id"], spec["type"], instance, value)


def plan(dev: dict, instance: str, raw_value) -> dict:
    """Validate and decide, without doing anything. Useful for previews."""
    value = coerce(dev, instance, raw_value)
    return {
        "device": dev["name"],
        "instance": instance,
        "value": value,
        "transport": route(dev, instance),
    }


def record(dev: dict):
    """Tell the override watcher this change is ours, not a person's."""
    overrides.record_command(dev["name"])


def find(ref: str) -> dict | None:
    for d in registry.load()["devices"]:
        if d["id"] == ref or d["name"].lower() == ref.lower():
            return d
    return None
