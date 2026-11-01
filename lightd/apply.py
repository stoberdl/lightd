"""Execute a resolved theme across whichever transport each device needs.

Cloud work is synchronous and rate limited; BLE work is async and serialised,
because one Bluetooth radio cannot hold several GATT connections at once.
"""

import asyncio
import time

from fastapi.concurrency import run_in_threadpool

from . import ble as ble_mod
from . import ha, intent, overrides
from .ble import GoveeBLE
from .cloud import Govee
from .registry import load as load_manifest
from .themes import Resolution


def _is_on(g, s, entities) -> bool | None:
    """Is this device powered on? None when it cannot be determined.

    Home Assistant answers instantly for the devices it knows. For the rest it
    costs one cloud read, which is why this is only called when the caller
    actually cares - a scheduled apply that must not switch anything on.
    """
    entity = entities.get(s.device_id)
    if entity:
        state = ha.state_of(entity)
        if state in ("on", "off"):
            return state == "on"
    try:
        st = g.state(s.sku, s.device_id)
        if not st.get("online"):
            return False
        return st.get("powerSwitch") == 1
    except Exception:
        return None


def _open_gates(steps) -> tuple[list[dict], bool]:
    """Switch on the sockets that feed lights, before anything else runs.

    Returns (results, anything_was_off). The flag is what decides whether the
    rest of the apply has to wait: a gate that was already on has nothing to
    boot, and making every apply pay a settle delay for a plug that never
    moved would slow down the common case for nothing.
    """
    results, woke = [], False
    with Govee() as g:
        for s in steps:
            overrides.record_command(s.device)
            try:
                was_on = None
                try:
                    st = g.state(s.sku, s.device_id)
                    was_on = bool(st.get("online")) and st.get("powerSwitch") == 1
                except Exception:
                    pass          # unknown: switch it on and assume it woke
                g.power(s.sku, s.device_id, True)
                if was_on is not True:
                    woke = True
                results.append({"device": s.device, "ok": True, "did": "gate on",
                                "was_on": was_on, "gate": True})
            except Exception as e:
                results.append({"device": s.device, "ok": False, "gate": True,
                                "error": f"{type(e).__name__}: {e}"})
    return results, woke


def _cloud_steps(steps, power_on: bool = True, theme: str = "") -> list[dict]:
    from . import registry
    keep_on = registry.always_on()
    steps = [s for s in steps
             if not (s.device in keep_on and s.action == "power" and s.value is False)]
    results = []
    entities = ha.entity_map()      # govee device id -> HA entity, may be empty
    with Govee() as g:
        for s in steps:
            entity = entities.get(s.device_id)

            # A scheduled apply restyles the room; it does not switch the room
            # on. Without this the 3am schedule lights up a dark apartment.
            if not power_on and not (s.action == "power" and s.value is False):
                on = _is_on(g, s, entities)
                if on is False:
                    results.append({"device": s.device, "ok": True,
                                    "did": "left off", "skipped": True,
                                    "why": "device is off and this apply does "
                                           "not switch things on"})
                    continue

            overrides.record_command(s.device)
            try:
                # A step can ask for the light to be OFF - kitchen and bathroom
                # overnight. Nothing else applies in that case.
                if s.action == "power" and s.value is False:
                    intent.clear(s.device)   # a dark light has no appearance
                    if entity and ha.turn_off(entity):
                        results.append({"device": s.device, "ok": True,
                                        "did": "off", "via": "ha"})
                        continue
                    g.power(s.sku, s.device_id, False)
                    results.append({"device": s.device, "ok": True, "did": "off"})
                    continue

                # Power on locally when Home Assistant knows this light
                # (~25 ms), otherwise through the cloud (~900 ms).
                via = "cloud"
                powered = ha.turn_on(entity) if entity else False
                if powered:
                    via = "ha"
                else:
                    g.power(s.sku, s.device_id, True)

                # Every appearance change here goes over the cloud, which Home
                # Assistant cannot observe - so record what it will look like.
                if s.action == "scene":
                    g.scene(s.sku, s.device_id, s.value)
                    intent.note(s.device, "lightScene", label=s.label,
                                theme=theme, transport="cloud")
                elif s.action == "color":
                    r, gr, b = s.value
                    g.control(s.sku, s.device_id,
                              "devices.capabilities.color_setting", "colorRgb",
                              (int(r) << 16) | (int(gr) << 8) | int(b))
                    intent.note(s.device, "colorRgb", rgb=list(s.value),
                                theme=theme, transport="cloud")
                elif s.action == "kelvin":
                    g.control(s.sku, s.device_id,
                              "devices.capabilities.color_setting",
                              "colorTemperatureK", int(s.value))
                    intent.note(s.device, "colorTemperatureK",
                                kelvin=int(s.value), theme=theme,
                                transport="cloud")

                # Brightness LAST, and never before the scene: a scene carries
                # its own level, so setting brightness first would just be
                # overwritten by the scene that follows.
                if s.brightness:
                    if not (powered and ha.turn_on(entity, int(s.brightness))):
                        g.brightness(s.sku, s.device_id, int(s.brightness))
                        via = "cloud"

                results.append({"device": s.device, "ok": True,
                                "did": s.action, "via": via})
            except Exception as e:
                results.append({"device": s.device, "ok": False,
                                "error": f"{type(e).__name__}: {e}"})
    return results


async def _ble_steps(steps, power_on: bool = True, theme: str = "") -> list[dict]:
    results = []
    for s in steps:
        overrides.record_command(s.device)
        # Bluetooth is serial and a dead device costs a full timeout, so do not
        # keep paying for one that failed moments ago.
        if ble_mod.recently_failed(s.address):
            results.append({
                "device": s.device, "ok": False,
                "error": "skipped: unreachable over Bluetooth recently",
                "skipped": True,
            })
            continue
        try:
            if s.action == "power" and s.value is False:
                async with ble_mod.radio:
                    async with GoveeBLE(s.address) as light:
                        await light.power(False)
                ble_mod.note_asserted(s.address, {"power": False})
                results.append({"device": s.device, "ok": True, "did": "off"})
                continue
            # One radio, shared with the re-assert watcher.
            async with ble_mod.radio:
                async with GoveeBLE(s.address) as light:
                    # Colour first, so power-on never lands in a dark mode.
                    if s.action == "scene" and isinstance(s.value, dict) \
                            and "ble_code" in s.value:
                        await light.scene(s.value)
                    elif s.action == "color":
                        await light.power(True)
                        await light.rgb(*[int(x) for x in s.value])
                    elif s.action == "kelvin":
                        await light.power(True)
                        await light.kelvin(int(s.value))
                    else:
                        await light.on()
                    if s.brightness:
                        await light.brightness(int(s.brightness))
                    state = await light.state()
            # Remember it, so a physical power cycle can be undone later.
            ble_mod.note_asserted(s.address, {
                "power": True,
                "brightness_pct": int(s.brightness) if s.brightness else None,
                "kelvin": int(s.value) if s.action == "kelvin" else None,
                "scene": s.label if s.action == "scene" else None,
                "rgb": (None if s.action == "scene" else list(s.value) if s.action == "color"
                        else list(ble_mod.kelvin_rgb(int(s.value))) if s.action == "kelvin"
                        else list(ble_mod.WARM_RGB)),
                "theme": theme,
            })
            ble_mod.note_success(s.address)
            results.append({"device": s.device, "ok": True, "did": s.action,
                            "state": state})
        except Exception as e:
            ble_mod.note_failure(s.address)
            results.append({"device": s.device, "ok": False,
                            "error": f"{type(e).__name__}: {e}"})
    return results


def _verify_cloud(steps) -> list[dict]:
    """Read state back for cloud devices after applying.

    Govee returns HTTP 200 for a device that is offline and did nothing, so an
    accepted command proves only that the cloud took the request. Note that
    lightScene is never reported, so a scene cannot be confirmed - the most
    that can be checked is that the device is online and powered on.
    """
    out = []
    with Govee() as g:
        for s in steps:
            try:
                st = g.state(s.sku, s.device_id)
                online = st.get("online")
                power = st.get("powerSwitch")
                # a step that asked for OFF is confirmed by the light being off
                want_off = s.action == "power" and s.value is False
                ok = bool(online) and (power == 0 if want_off else power == 1)
                out.append({
                    "device": s.device,
                    "online": online,
                    "power_on": power == 1,
                    "wanted": "off" if want_off else "on",
                    "brightness": st.get("brightness"),
                    "confirmed": ok,
                })
            except Exception as e:
                out.append({"device": s.device, "confirmed": False,
                            "error": f"{type(e).__name__}: {e}"})
    return out


async def run(res: Resolution, verify: bool = False, power_on: bool = True,
              respect_holds: bool = True) -> dict:
    """Apply a resolution. Cloud and BLE run concurrently; within BLE, serially.

    With verify=True, cloud devices are read back afterwards so the caller
    learns which lights actually changed rather than which commands were
    accepted. It costs one extra API call per device, so it is off by default.

    power_on=False restyles only what is already lit and never switches a dark
    device on - what a scheduled apply should do.

    respect_holds=False overrides the manual-override system. Reserve it for
    something a person asked for explicitly and is watching happen; a schedule
    should never set it, or the holds mean nothing.
    """
    manifest = {d["name"]: d for d in load_manifest()["devices"]}
    cloud, ble, gates = [], [], []
    skipped_held = []
    for s in res.steps:
        dev = manifest.get(s.device)
        if not dev:
            continue
        from . import tvs
        if tvs.holds(s.device):
            skipped_held.append({"device": s.device, "why": "TV is on - DreamView"})
            continue
        if respect_holds and overrides.held(s.device):
            skipped_held.append({
                "device": s.device,
                **{k: v for k, v in overrides.active().get(s.device, {}).items()
                   if k in ("why", "minutes_left")},
            })
            continue
        s.device_id = dev["id"]
        s.address = dev.get("address")
        if getattr(s, "gate", False) and power_on:
            gates.append(s)
        else:
            (ble if s.transport == "ble" else cloud).append(s)

    # Gates first, and alone. Half the lights here are Bluetooth strips and
    # bulbs on a Govee socket: while that socket is off the light does not
    # answer the cloud, does not answer Bluetooth, and a scene sent to it is
    # accepted with HTTP 200 and thrown away. Running the sockets in the same
    # concurrent pass as the lights meant the ordering was down to luck, and
    # mostly lost - which is why so much of the apartment "stayed on the old
    # theme" after an apply.
    #
    # power_on=False skips this entirely: a scheduled restyle must not switch
    # the room on, and opening a gate is switching the room on.
    gate_res = []
    if gates:
        gate_res, woke = await run_in_threadpool(_open_gates, gates)
        if woke:
            # Only when something actually came up from cold. Govee's bulbs do
            # not accept commands for the first couple of seconds after mains
            # power returns; without this pause they are addressed mid-boot and
            # silently ignore everything.
            from .registry import gate_config
            await asyncio.sleep(float(gate_config().get("settle_seconds", 3.0)))

    # Time each transport separately. They run concurrently, so the slowest
    # one is the whole apply - without this it is impossible to tell whether a
    # slow apply is the cloud, Bluetooth, or one unreachable device holding
    # everything up on a connection timeout.
    async def _timed_cloud():
        t0 = time.monotonic()
        r = await run_in_threadpool(_cloud_steps, cloud, power_on, res.theme)
        return r, round(time.monotonic() - t0, 2)

    async def _timed_ble():
        t0 = time.monotonic()
        r = await _ble_steps(ble, power_on, res.theme)
        return r, round(time.monotonic() - t0, 2)

    (cloud_res, cloud_secs), (ble_res, ble_secs) = await asyncio.gather(
        _timed_cloud(), _timed_ble()
    )

    results = gate_res + cloud_res + ble_res
    failed = [r for r in results if not r["ok"]]
    out = {
        "theme": res.theme,
        "applied": [r["device"] for r in results if r["ok"]],
        "failed": failed,
        "unreachable": res.unreachable,
        "excluded": res.excluded,
        "held": skipped_held,
        "power_on": power_on,
        "summary": {
            "ok": len(results) - len(failed),
            "failed": len(failed),
            "skipped": len(res.unreachable) + len(res.excluded),
            "held": len(skipped_held),
            "left_off": sum(1 for r in results if r.get("did") == "left off"),
        },
        "timing": {
            "cloud_seconds": cloud_secs,
            "bluetooth_seconds": ble_secs,
            "cloud_devices": len(cloud),
            "bluetooth_devices": len(ble),
            "gates_opened": len(gates),
            "via_ha": sum(1 for r in cloud_res if r.get("via") == "ha"),
        },
    }

    if not verify:
        out["note"] = ("accepted by Govee, not confirmed delivered - offline "
                       "devices also return success. Pass verify=true to read "
                       "state back.")
        return out

    # Give the devices a moment to settle before asking what they did.
    await asyncio.sleep(4)
    checks = await run_in_threadpool(_verify_cloud, gates + cloud)
    for r in ble_res:                      # BLE already reports its own state
        checks.append({"device": r["device"], "online": r["ok"],
                       "power_on": r["ok"], "confirmed": r["ok"],
                       "state": r.get("state")})

    confirmed = [c["device"] for c in checks if c.get("confirmed")]
    unconfirmed = [c for c in checks if not c.get("confirmed")]
    out["verification"] = {
        "confirmed": confirmed,
        "unconfirmed": unconfirmed,
        "note": "confirmed means the device reports online and powered on. "
                "Govee never reports lightScene, so which scene is running "
                "cannot be verified by any means.",
    }
    out["summary"]["confirmed"] = len(confirmed)
    out["summary"]["unconfirmed"] = len(unconfirmed)
    return out
