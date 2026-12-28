"""Nobody home: lights off when the owner's phone leaves, the day's theme when it is back.

The phone counts as here if it answers a ping on the home Wi-Fi or a Bluetooth knock
(a plain L2CAP connect to its service directory: no pairing, no root). An iPhone's Wi-Fi
naps, so only GONE_AFTER with no answer from either counts as gone. One answer is enough
to be back. With no phone configured, or when this laptop is not on the home network or
its Bluetooth is off, nothing is decided and nothing changes.

Acts only on leaving and on coming back, so a light switched by hand in between stays.
Never touched: the two bedroom lights (config/bedroom_only.json) and a TV's lights while
that TV is on. Settings: config/away.json.
"""
import asyncio
import json
import re
import socket
import subprocess
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import atomic

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "config" / "away.json"
STATE = ROOT / "data" / "away_state.json"
GROUP = "all_lights_temp"
TICK = 30
GONE_AFTER = 600
AGAIN_AFTER = 45           # the cloud says yes to lights that did not hear it
DOG_MAX_HOURS = 16         # still gone after this: a trip, and the dog came along
DOG_HOURS = (7, 23)

_state = None              # {"home": True|False|None, "seen": epoch, "left": epoch, "dog": bool}
_since = None              # when this run could first look; a restart must not count as absence
_job = None


def config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except Exception:
        return {}


def state() -> dict:
    global _state
    if _state is None:
        try:
            _state = json.loads(STATE.read_text(encoding="utf-8"))
        except Exception:
            _state = {"home": None, "seen": 0, "left": None, "dog": False}
    return _state


def _save():
    atomic.write_text(STATE, json.dumps(state(), indent=2), encoding="utf-8")


def active() -> bool:
    """True while nobody is home."""
    return bool(config().get("enabled")) and state().get("home") is False


# ---------------------------------------------------------------- looking for the phone

def can_look(cfg: dict) -> bool:
    """This laptop is on the home network and its Bluetooth is on."""
    try:
        addr = subprocess.run(["ip", "-4", "-br", "addr"], capture_output=True, text=True, timeout=5).stdout
        if f" {cfg.get('laptop_ip', '192.168.1.69')}/" not in addr:
            return False
        bt = subprocess.run(["bluetoothctl", "show"], capture_output=True, text=True, timeout=5).stdout
        return "Powered: yes" in bt
    except Exception:
        return False


def wifi_ip(mac: str | None) -> str | None:
    from .tvs import _proc_arp
    want = re.sub(r"[^0-9a-f]", "", (mac or "").lower())
    return next((ip for ip, m in _proc_arp() if want and re.sub(r"[^0-9a-f]", "", m.lower()) == want), None)


def on_wifi(cfg: dict) -> bool:
    ip = wifi_ip(cfg.get("wifi_mac"))
    if not ip and cfg.get("wifi_mac"):
        from .presence import _nudge        # it may just have joined: have the kernel look everyone up
        _nudge()
        time.sleep(1)
        ip = wifi_ip(cfg["wifi_mac"])
    return bool(ip) and subprocess.run(["ping", "-n", "-c", "2", "-W", "1", ip],
                                       capture_output=True, timeout=8).returncode == 0


def on_bluetooth(cfg: dict) -> bool:
    mac = cfg.get("bluetooth")
    if not mac:
        return False
    s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
    s.settimeout(8)
    try:
        s.connect((mac, 1))
        return True
    except ConnectionRefusedError:
        return True             # it answered, just not with a yes
    except OSError:
        return False
    finally:
        s.close()


def look(cfg: dict) -> bool | None:
    """True: the phone answered. False: it did not. None: could not look."""
    if not can_look(cfg):
        return None
    for how in (on_wifi, on_bluetooth):
        try:
            if how(cfg):
                return True
        except Exception:
            pass
    return False


# ---------------------------------------------------------------- deciding

def step(seen: bool | None, now: float) -> str | None:
    """Take one look into account. Returns "left", "back" or None."""
    global _since
    st = state()
    if seen is None:
        _since = None
        return None
    if _since is None:
        _since = now
    if seen:
        st["seen"] = now
        was, st["home"] = st["home"], True
        return "back" if was is False else None
    if st["home"] and now - max(st["seen"], _since) >= GONE_AFTER:
        st["home"], st["left"] = False, now
        return "left"
    return None


def workday(now: datetime) -> bool:
    return now.weekday() < 5


async def tick(runner, tzname: str):
    cfg = config()
    if not cfg.get("enabled") or not (cfg.get("bluetooth") or cfg.get("wifi_mac")):
        return
    seen = await asyncio.to_thread(look, cfg)
    before = state().get("home")
    what = step(seen, time.time())
    if what or before != state()["home"] or seen:
        _save()
    now = datetime.now(ZoneInfo(tzname))
    if what:
        _start(leave(runner, now, cfg) if what == "left" else come_back(runner, now, tzname))
    elif active() and state().get("dog") and time.time() - state()["left"] > DOG_MAX_HOURS * 3600:
        state()["dog"] = False
        _save()
        await runner(_power(dog_lamp(cfg), False))


def _start(work):
    """One job at a time: coming back cancels a leaving that is still switching lights off."""
    global _job
    if _job and not _job.done():
        _job.cancel()
    _job = asyncio.create_task(work)


# ---------------------------------------------------------------- acting

def dog_lamp(cfg: dict) -> str:
    return (cfg.get("dog") or {}).get("lamp", "Table Lamp living room")


def _power(device: str, on: bool) -> dict:
    return {"type": "command", "device": device, "action": "power", "value": on}


def _bedroom() -> list:
    from .automations import _bedroom_skip
    return _bedroom_skip(None)


async def leave(runner, now: datetime, cfg: dict):
    from . import auth, groups, tvs
    try:
        dog = cfg.get("dog") or {}
        lamp = dog_lamp(cfg) if dog.get("workdays", True) and workday(now) \
            and DOG_HOURS[0] <= now.hour < DOG_HOURS[1] else None
        state()["dog"] = bool(lamp)
        _save()
        keep = set(_bedroom()) | {lamp}
        for turn in (1, 2):
            names = [n for n in groups.expand(GROUP) if n not in keep and not tvs.holds(n)]
            steps = [_power(n, False) for n in names]
            if lamp:
                steps = [_power(lamp, True),
                         {"type": "command", "device": lamp, "action": "kelvin", "value": int(dog.get("kelvin", 2700))},
                         {"type": "command", "device": lamp, "action": "brightness", "value": int(dog.get("brightness", 25))}] + steps
            result = await runner({"type": "sequence", "steps": steps})
            auth.audit(event="away_left", turn=turn, dog_lamp=lamp, off=names, summary=result.get("summary"))
            if turn == 1:
                await asyncio.sleep(AGAIN_AFTER)
    except Exception as e:
        auth.audit(event="away_failed", what="left", error=f"{type(e).__name__}: {e}")


async def come_back(runner, now: datetime, tzname: str):
    from . import auth, daycycle, flags, nightdim
    try:
        dog, state()["dog"] = state().get("dog"), False
        _save()
        tv = bool(flags.get("living_tv") or flags.get("bedroom_tv"))
        if workday(now) and 9 <= now.hour < 16 and not tv:
            # The workday rule: lights off from 9 to 4 unless a TV is on.
            result = await runner(_power(dog_lamp(config()), False)) if dog else {}
            auth.audit(event="away_back", lights="off, workday", summary=result.get("summary"))
            return
        choice = daycycle.pick(now=now, tzname=tzname)
        level = 40 if workday(now) and 9 <= now.hour < 16 else nightdim.level(now, choice["brightness"])
        result = await runner({"type": "theme", "theme": choice["theme"], "brightness": level,
                               "power_on": True, "off": choice.get("off"), "skip": _bedroom()})
        auth.audit(event="away_back", theme=choice["theme"], brightness=level, summary=result.get("summary"))
    except Exception as e:
        auth.audit(event="away_failed", what="back", error=f"{type(e).__name__}: {e}")
