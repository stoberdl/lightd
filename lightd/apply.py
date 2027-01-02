"""Execute a resolved theme across whichever transport each device needs.

Cloud work is synchronous and rate limited; BLE work is async and serialised,
because one Bluetooth radio cannot hold several GATT connections at once.
"""

import asyncio
import time
from concurrent.futures import ThreadPoolExecutor, wait

from fastapi.concurrency import run_in_threadpool

from . import ble as ble_mod
from . import cloudstate, ha, intent, lan, overrides, turns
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


# Lights are sent to side by side. Threads only wait here, so the count is cheap; the
# account limit in cloud.py is what paces them.
_pool = ThreadPoolExecutor(24, thread_name_prefix="lights")
_late = ThreadPoolExecutor(6, thread_name_prefix="lights-late")
ANSWER_WITHIN = 1.5                     # seconds; what is not done by then carries on by itself
IGNORES_CLOUD_COLOUR = {"H6159"}


def _ble_address(device_id: str) -> str:
    return ":".join(device_id.split(":")[-6:])


def _reading(g, s) -> dict | None:
    """What this light is doing right now. None when nobody can say."""
    st = lan.bus.read(s.device_id)
    if st:
        return {"online": True, "power": bool(st.get("onOff")), "lan": True}
    try:
        st = g.state(s.sku, s.device_id)
        cloudstate.put(s.device_id, st)
        return {"online": bool(st.get("online")), "power": st.get("powerSwitch") == 1, "lan": False}
    except Exception:
        return None


def _look(g, s, on_lan: bool, theme: str) -> str:
    """Send the scene or colour. Returns how it went out."""
    rgb = [int(x) for x in s.value] if s.action == "color" else None
    kelvin = int(s.value) if s.action == "kelvin" else None
    via = "cloud"
    if s.action == "scene":
        g.scene(s.sku, s.device_id, s.value)
        intent.note(s.device, "lightScene", label=s.label, theme=theme, transport="cloud")
        return via
    if on_lan and lan.bus.put(s.device_id, rgb=rgb, kelvin=kelvin):
        via = "lan"
    elif s.sku in IGNORES_CLOUD_COLOUR and _colour_by_ble(s, rgb or list(ble_mod.kelvin_rgb(kelvin))):
        via = "ble"
    elif rgb:
        g.control(s.sku, s.device_id, "devices.capabilities.color_setting", "colorRgb",
                  (rgb[0] << 16) | (rgb[1] << 8) | rgb[2])
    else:
        g.control(s.sku, s.device_id, "devices.capabilities.color_setting",
                  "colorTemperatureK", kelvin)
    intent.note(s.device, "colorRgb" if rgb else "colorTemperatureK", rgb=rgb, kelvin=kelvin,
                theme=theme, transport=via)
    return via


_main_loop: asyncio.AbstractEventLoop | None = None


def _colour_by_ble(s, rgb) -> bool:
    """H6159 off the local network: its colour only takes over Bluetooth."""
    address = _ble_address(s.device_id)
    if _main_loop is None or ble_mod.recently_failed(address):
        return False

    async def go():
        async with GoveeBLE(address) as light:
            await light.plain_rgb(*rgb)
        ble_mod.note_success(address)
    try:
        asyncio.run_coroutine_threadsafe(go(), _main_loop).result(25)
        return True
    except Exception:
        ble_mod.note_failure(address)
        return False


def _one(s, power_on: bool, theme: str, turn, entity, offline_later: bool) -> dict:
    began = time.monotonic()
    out = _tell(s, power_on, theme, turn, entity, offline_later)
    return {**out, "seconds": round(time.monotonic() - began, 2)}


def _tell(s, power_on: bool, theme: str, turn, entity, offline_later: bool) -> dict:
    """Everything one light needs, in order: power, look, level."""
    from . import tvs
    out = {"device": s.device, "ok": True, "did": s.action}
    want_off = s.action == "power" and s.value is False
    try:
        with turns.lane(s.device), Govee() as g:
            # A drag queues a command every half second; only the newest still matters.
            if turn is not None and not any(turns.owns(s.device, p, turn) for p in
                                            ("power", "level", *(("look",) if s.action != "power" else ()))):
                return {**out, "did": "newer command won"}
            now = _reading(g, s)
            # A scheduled apply restyles the room; it does not switch the room on.
            # Decided from a reading taken this moment, never a remembered one.
            if not power_on and not want_off and not (now and now["power"] and now["online"]):
                return {**out, "did": "left off", "skipped": True,
                        "why": "device is off and this apply does not switch things on"}
            if now and not now["online"] and offline_later:
                return {**out, "offline": True, "via": "cloud"}
            if s.action != "power" and turn is not None and tvs.holds(s.device):
                return {**out, "did": "left to the TV", "skipped": True, "why": "TV is on - DreamView"}
            on_lan = bool(now and now["lan"])
            overrides.record_command(s.device)
            if want_off:
                if turns.owns(s.device, "power", turn):
                    intent.clear(s.device)          # a dark light has no appearance
                    if on_lan and lan.bus.put(s.device_id, power=False):
                        return {**out, "did": "off", "via": "lan"}
                    if entity and ha.turn_off(entity):
                        return {**out, "did": "off", "via": "ha"}
                    g.power(s.sku, s.device_id, False)
                return {**out, "did": "off", "via": "cloud"}
            via = "lan" if on_lan else "cloud"
            if not (now and now["online"] and now["power"]) and turns.owns(s.device, "power", turn):
                if not (on_lan and lan.bus.put(s.device_id, power=True)) \
                        and not (entity and ha.turn_on(entity)):
                    g.power(s.sku, s.device_id, True)
            if s.action in ("scene", "color", "kelvin") and turns.owns(s.device, "look", turn):
                via = _look(g, s, on_lan, theme)
            # Level last: a scene carries its own, and would overwrite it. If someone
            # asked for another level meanwhile, that is the one to send.
            pct = turns.level(s.device, turn, s.brightness)
            if pct and turns.owns(s.device, "power", turn):
                if s.action == "scene" or not (on_lan and lan.bus.put(s.device_id, pct=int(pct))):
                    g.brightness(s.sku, s.device_id, int(pct))
            return {**out, "via": via}
    except Exception as e:
        return {"device": s.device, "ok": False, "error": f"{type(e).__name__}: {e}"}


def set_level(s, turn):
    with turns.lane(s.device), Govee() as g:
        pct = turns.level(s.device, turn, s.brightness)
        if pct:
            overrides.record_command(s.device)
            if not lan.bus.put(s.device_id, pct=int(pct)):
                g.brightness(s.sku, s.device_id, int(pct))


def _cloud_steps(steps, power_on: bool = True, theme: str = "", turn: int | None = None) -> list[dict]:
    """Send to every light at once. Returns when the reachable ones have been told."""
    from . import registry
    keep_on = registry.always_on()
    steps = [s for s in steps
             if not (s.device in keep_on and s.action == "power" and s.value is False)]
    entities = ha.entity_map()      # govee device id -> HA entity, may be empty
    jobs = {_pool.submit(_one, s, power_on, theme, turn, entities.get(s.device_id), True): s for s in steps}
    # One colour that has to go over Bluetooth must not hold up the answer for the rest.
    done, going = wait(jobs, timeout=ANSWER_WITHIN)
    results = [j.result() if j in done else
               {"device": s.device, "ok": True, "did": "still going", "via": "pending"} for j, s in jobs.items()]
    # Govee's "offline" is now and then wrong, so those lights get their commands too -
    # after the ones that are there, which they would otherwise slow down.
    for s, r in zip(jobs.values(), results):
        if r.get("offline") and s.action != "power":
            _late.submit(_one, s, power_on, theme, turn, entities.get(s.device_id), False)
    return results


async def _ble_steps(steps, power_on: bool = True, theme: str = "", turn: int | None = None) -> list[dict]:
    results = []
    # Strips that answered last time first: one that is gone costs the radio seconds.
    for s in sorted(steps, key=lambda s: ble_mod._streak.get(s.address, 0)):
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
            if not turns.owns(s.device, "look" if s.action != "power" else "power", turn):
                results.append({"device": s.device, "ok": True, "did": "newer command won"})
                continue
            if s.action == "power" and s.value is False:
                async with GoveeBLE(s.address) as light:
                    await light.power(False)
                ble_mod.note_asserted(s.address, {"power": False})
                results.append({"device": s.device, "ok": True, "did": "off"})
                continue
            if True:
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
                    pct = turns.level(s.device, turn, s.brightness)
                    if pct:
                        await light.brightness(int(pct))
            # Remember it, so a physical power cycle can be undone later.
            ble_mod.note_asserted(s.address, {
                "power": True,
                "brightness_pct": int(pct) if pct else None,
                "kelvin": int(s.value) if s.action == "kelvin" else None,
                "scene": s.label if s.action == "scene" else None,
                "rgb": (None if s.action == "scene" else list(s.value) if s.action == "color"
                        else list(ble_mod.kelvin_rgb(int(s.value))) if s.action == "kelvin"
                        else list(ble_mod.WARM_RGB)),
                "theme": theme,
            })
            ble_mod.note_success(s.address)
            results.append({"device": s.device, "ok": True, "did": s.action, "via": "ble"})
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


# Lights that were offline when a scheduled look went out: name -> (step, theme).
# They get it when they come back, e.g. when somebody flips the wall switch.
missed: dict[str, tuple] = {}
_tasks: set = set()


def settle_later(steps, theme: str, delay: float = 8.0, turn: int | None = None):
    """Check a finished apply in the background and repair what did not land."""
    t = asyncio.create_task(_settle(list(steps), theme, delay, turn))
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)


async def _settle(steps, theme: str, delay: float, turn: int | None = None):
    """Read each light back and resend only what is wrong.

    A wrong level gets a brightness command and nothing else, so the running
    scene is not restarted. Any newer command, or a TV taking its light, wins -
    for the part of the light it set, and only that part.
    """
    from . import auth, tvs
    todo, fixed, wrong, offline = {s.device: s for s in steps}, [], {}, []

    def check():
        wrong.clear()
        with Govee() as g:
            for name, s in list(todo.items()):
                if not turns.owns(name, "power", turn) and not turns.owns(name, "level", turn) \
                        or tvs.holds(name):
                    todo.pop(name)
                    continue
                try:
                    near = lan.bus.read(s.device_id)
                    if near:
                        st = {"online": True, "powerSwitch": int(near.get("onOff") or 0),
                              "brightness": near.get("brightness")}
                    else:
                        st = g.state(s.sku, s.device_id)
                        cloudstate.put(s.device_id, st)
                except Exception as e:
                    wrong[name] = f"{type(e).__name__}"
                    continue
                want_off = s.action == "power" and s.value is False
                pct = turns.level(name, turn, s.brightness)
                if not st.get("online"):
                    todo.pop(name)
                    if not want_off:
                        offline.append(name)
                        missed[name] = (s, theme)
                    continue
                on, br = st.get("powerSwitch") == 1, st.get("brightness")
                if want_off and not on:
                    todo.pop(name)
                elif want_off:
                    wrong[name] = "still on"
                elif not on:
                    wrong[name] = "still off"
                elif pct and br is not None and abs(br - int(pct)) > 3:
                    wrong[name] = f"at {br}%, wanted {int(pct)}%"
                else:
                    todo.pop(name)

    def repair():
        for name, why in list(wrong.items()):
            s = todo.get(name)
            if not s or not turns.owns(name, "power", turn) and not why.startswith("at "):
                continue
            if why.startswith("at "):
                # the lane is taken inside, and the newest level is what gets sent
                set_level(s, turn)
            else:
                _cloud_steps([s], True, theme, turn)
            fixed.append({"device": name, "was": why})

    try:
        for _ in range(3):
            await asyncio.sleep(delay)
            await run_in_threadpool(check)
            if not wrong:
                break
            await run_in_threadpool(repair)
        else:
            await asyncio.sleep(delay)
            await run_in_threadpool(check)
        auth.audit(event="apply_settled", theme=theme, checked=len(steps),
                   repaired=fixed, still_wrong=dict(wrong), offline=offline)
    except Exception as e:
        auth.audit(event="apply_settle_failed", error=f"{type(e).__name__}: {e}")


async def catch_up(device: str, brightness: int | None = None) -> bool:
    """This light just came back. Give it the look it missed, once."""
    row = missed.pop(device, None)
    if not row:
        return False
    s, theme = row
    if brightness is not None:
        s.brightness = brightness
    from . import auth
    out = await run_in_threadpool(_cloud_steps, [s], True, theme)
    auth.audit(event="catch_up", device=device, theme=theme, brightness=s.brightness,
               ok=all(r["ok"] for r in out))
    return True


async def level(pct: int, power_on: bool = True) -> dict:
    """Every real light to one brightness (0 = off), without touching its scene.

    Lights only: the fan's socket and the aroma diffuser are devices too, and the
    dashboard's slider used to switch both on. Each light is read first, so one that
    is unreachable is reported as that instead of as "changed", and one already lit
    gets a brightness command and nothing else.
    """
    from . import nightdim
    from .themes import Step
    global _main_loop
    _main_loop = asyncio.get_running_loop()
    started = time.monotonic()
    lights = [d for d in load_manifest()["devices"]
              if not d["virtual"] and d.get("type") == "devices.types.light"]
    turn = turns.claim({d["name"]: {"power": False} if not pct else
                        {"power": True, "level": pct} if power_on else {"level": pct} for d in lights})
    steps = []
    for d in lights:
        s = Step(d["name"], d["sku"], "ble" if "ble" in d["transports"] else "cloud",
                 "power", bool(pct), pct or None, "level")
        s.device_id, s.address = d["id"], d.get("address")
        steps.append(s)
        nightdim.leave(d["name"])           # a person chose this level just now
        if not pct:
            intent.clear(d["name"])
            missed.pop(d["name"], None)     # off is off, also for a light that comes back later
    near = asyncio.create_task(run_in_threadpool(
        _cloud_steps, [s for s in steps if s.transport != "ble"], power_on, f"all lights {pct}%", turn))
    strips = asyncio.create_task(_ble_level([s for s in steps if s.transport == "ble"], pct, power_on, turn))
    _tasks.add(strips)
    strips.add_done_callback(_tasks.discard)
    rows = await near
    await asyncio.wait({strips}, timeout=0.1)
    rows += strips.result() if strips.done() else [
        {"device": s.device, "ok": True, "via": "ble", "did": "still going"} for s in steps if s.transport == "ble"]
    out = {"ok": [], "left_off": [], "unreachable": [], "failed": []}
    for r in rows:
        out["failed" if not r["ok"] else "left_off" if r.get("did") == "left off" else
            "unreachable" if r.get("offline") else "ok"].append(
            r["device"] if r["ok"] else f'{r["device"]}: {r.get("error")}')
    done = {r["device"] for r in rows if r["ok"] and not r.get("offline") and r.get("did") != "left off"}
    check = [s for s in steps if s.transport != "ble" and s.device in done]
    if check:
        settle_later(check, f"all lights {pct}%", delay=5.0, turn=turn)
    _timed(f"all lights {pct}%", started, rows)
    return {**out, "level": pct, "summary": {k: len(v) for k, v in out.items()}}


def _timed(what: str, started: float, rows):
    from . import auth
    via = {}
    for r in rows:
        via[r.get("via") or "none"] = via.get(r.get("via") or "none", 0) + 1
    auth.audit(event="light_timing", what=what, seconds=round(time.monotonic() - started, 2), via=via,
               lights={r["device"]: r["seconds"] for r in rows if r.get("seconds") is not None and not r.get("offline")})


async def _ble_level(steps, pct: int, power_on: bool, turn) -> list[dict]:
    rows = []
    for s in steps:
        if ble_mod.recently_failed(s.address):
            rows.append({"device": s.device, "ok": True, "offline": True, "via": "ble"})
            continue
        try:
            async with GoveeBLE(s.address) as light:
                if not turns.owns(s.device, "level" if pct else "power", turn):
                    rows.append({"device": s.device, "ok": True, "via": "ble", "did": "newer command won"})
                    continue
                last = ble_mod.asserted(s.address) or {}
                on = None
                if not power_on or not last.get("power"):
                    reply = await light.query(ble_mod.CMD_POWER)
                    on = bool(reply[2]) if reply else None
                if pct and not power_on and not on:
                    rows.append({"device": s.device, "ok": True, "via": "ble", "did": "left off"})
                    continue
                overrides.record_command(s.device)
                if not pct:
                    await light.power(False)
                else:
                    if on is False or (on is None and not last.get("power")):
                        await light.on(tuple(last["rgb"]) if last.get("rgb") else None)
                    elif power_on:
                        await light.power(True)
                    await light.brightness(pct)
            ble_mod.note_success(s.address)
            ble_mod.note_asserted(s.address, {**last, "power": bool(pct),
                                  **({"brightness_pct": pct} if pct else {})})
            rows.append({"device": s.device, "ok": True, "via": "ble"})
        except Exception as e:
            ble_mod.note_failure(s.address)
            rows.append({"device": s.device, "ok": False, "via": "ble", "error": type(e).__name__})
    return rows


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

    global _main_loop
    _main_loop = asyncio.get_running_loop()
    began = time.monotonic()
    turn = turns.claim({
        s.device: {"power": False} if s.action == "power" and s.value is False else
                  {**({"power": True} if power_on else {}),
                   **({"look": s.label or str(s.value)} if s.action != "power" else {}),
                   **({"level": int(s.brightness)} if s.brightness else {})}
        for s in cloud + ble})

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
        r = await run_in_threadpool(_cloud_steps, cloud, power_on, res.theme, turn)
        return r, round(time.monotonic() - t0, 2)

    async def _timed_ble():
        t0 = time.monotonic()
        r = await _ble_steps(ble, power_on, res.theme, turn)
        return r, round(time.monotonic() - t0, 2)

    # Bluetooth may need many seconds for a strip that is not there. It carries on by
    # itself; the answer waits for it only briefly.
    strips = asyncio.create_task(_timed_ble())
    _tasks.add(strips)
    strips.add_done_callback(_tasks.discard)
    cloud_res, cloud_secs = await _timed_cloud()
    if verify:
        await strips
    else:
        await asyncio.wait({strips}, timeout=0.1)
    ble_res, ble_secs = strips.result() if strips.done() else (
        [{"device": s.device, "ok": True, "did": "still going", "via": "ble"} for s in ble], None)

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
            "offline": sum(1 for r in results if r.get("offline")),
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

    # What was "left off" on purpose is not a miss. A look replaced by a newer
    # one is not owed any more either.
    left = {r["device"] for r in cloud_res if r.get("skipped")}
    for s in cloud:
        missed.pop(s.device, None)
    if any(s.device not in left for s in cloud):
        settle_later([s for s in cloud if s.device not in left], res.theme, turn=turn)

    _timed(res.theme, began, results)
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
