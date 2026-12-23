"""TV power, asked of the TV itself.

So the DreamView automation, which waited for
the TV to come on, never fired once in six weeks.

The Sony answers getPowerStatus on its REST API with no authentication:
"active" when on, "standby" when off. Each TV in data/tvs.json becomes a
pseudo-entity (e.g. tv.living_room) with state "on" / "off", merged into the
state map the automation poller reads - so an ordinary state trigger works:

    {"type": "state", "entity": "tv.living_room", "from": "off", "to": "on"}

The address is DHCP. When the configured host stops answering, the TV is
looked up again by MAC in the ARP table, and the file is updated.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import httpx

from . import atomic

DATA = Path(__file__).resolve().parent.parent / "data"
CONFIG = DATA / "tvs.json"
TIMEOUT = httpx.Timeout(2.0, connect=1.0)


def _load() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _proc_arp() -> list[tuple[str, str]]:
    """Linux neighbour table as (ip, mac-with-dashes), complete entries only."""
    rows = []
    with open("/proc/net/arp") as f:
        for line in f.readlines()[1:]:
            c = line.split()
            if len(c) >= 4 and c[2] != "0x0" and c[3] != "00:00:00:00:00:00":
                rows.append((c[0], c[3].lower().replace(":", "-")))
    return rows


def _arp_ip(mac: str) -> str | None:
    want = mac.lower().replace(":", "-")
    if os.name != "nt":
        try:
            return next((ip for ip, m in _proc_arp() if m == want), None)
        except OSError:
            return None
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return None
    for line in out.splitlines():
        m = re.match(r"\s*(\d+\.\d+\.\d+\.\d+)\s+([0-9a-f-]{17})", line.lower())
        if m and m.group(2) == want:
            return m.group(1)
    return None


async def _sony_power(client: httpx.AsyncClient, host: str) -> str | None:
    """'on', 'off', or None when nothing answered at that address."""
    try:
        r = await client.post(f"http://{host}/sony/system", json={
            "method": "getPowerStatus", "id": 1, "params": [], "version": "1.0"})
        status = r.json()["result"][0]["status"]
    except Exception:
        return None
    return "on" if status == "active" else "off"


_last_scan: dict[str, float] = {}
SCAN_EVERY = 60


def _arp_ips() -> list[str]:
    if os.name != "nt":
        try:
            return [ip for ip, _ in _proc_arp()]
        except OSError:
            return []
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True, timeout=5,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
    except Exception:
        return []
    return [m.group(1) for line in out.splitlines()
            if (m := re.match(r"\s*(\d+\.\d+\.\d+\.\d+)\s+[0-9a-f-]{17}\s+dynamic", line.lower()))]


async def _is_cast(client: httpx.AsyncClient, ip: str, name: str) -> bool:
    try:
        r = await client.get(f"http://{ip}:8008/setup/eureka_info?params=name")
        return r.json().get("name") == name
    except Exception:
        return False


async def _find_by_cast_name(client: httpx.AsyncClient, entity: str, name: str) -> str | None:
    import asyncio
    import time
    if time.time() - _last_scan.get(entity, 0) < SCAN_EVERY:
        return None
    _last_scan[entity] = time.time()

    async def ask(ip):
        try:
            r = await client.get(f"http://{ip}:8008/setup/eureka_info?params=name")
            return ip if r.json().get("name") == name else None
        except Exception:
            return None
    found = await asyncio.gather(*(ask(ip) for ip in _arp_ips()))
    return next((ip for ip in found if ip), None)


# Last power seen per TV entity, kept by states() for the sync callers below.
_last: dict[str, str] = {}


# Debounced power per TV, kept by tvwatch.tick(). Holds follow this rather than
# the raw reading, so a few seconds of Cast "off" between titles does not hand
# the backlight to a theme that happens to fire in that gap.
_settled: dict[str, str] = {}


def holds(device: str) -> bool:
    """True while a TV that lists this device under "holds" is on."""
    for entity, tv in _load().items():
        if entity.startswith("_") or not isinstance(tv, dict):
            continue
        power = _settled.get(entity) or _last.get(entity)
        if device in (tv.get("holds") or []) and power == "on":
            return True
    return False


CAST_ON = {"on", "playing", "paused", "buffering", "idle"}


async def states(ha_states: dict | None = None) -> dict[str, dict]:
    """{entity: {"state": "on"|"off"}} for every configured TV."""
    cfg = _load()
    out: dict[str, dict] = {}
    changed = False
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for entity, tv in cfg.items():
            if entity.startswith("_") or not isinstance(tv, dict):
                continue
            if tv.get("kind") == "cast":
                ip = tv.get("host")
                ok = bool(ip) and await _is_cast(client, ip, tv["cast_name"])
                if not ok:
                    found = await _find_by_cast_name(client, entity, tv["cast_name"])
                    if found:
                        ok = True
                        if found != ip:
                            tv["host"], changed = found, True
                cast = (ha_states or {}).get(tv.get("cast") or "", {}).get("state")
                out[entity] = {"state": "on" if ok or cast in CAST_ON else "off"}
                _last[entity] = out[entity]["state"]
                continue
            if tv.get("kind") != "sony":
                continue
            power = await _sony_power(client, tv["host"])
            if power is None and tv.get("mac"):
                ip = _arp_ip(tv["mac"])
                if ip and ip != tv["host"]:
                    tv["host"], changed = ip, True
                    power = await _sony_power(client, ip)
            if power == "off" and tv.get("cast_name") \
                    and not await _is_cast(client, tv["host"], tv["cast_name"]):
                power = None    # something else answering at the old address
            if power is None and tv.get("cast_name"):
                ip = await _find_by_cast_name(client, entity, tv["cast_name"])
                if ip and ip != tv["host"]:
                    tv["host"], changed = ip, True
                    power = await _sony_power(client, ip)
            cast = (ha_states or {}).get(tv.get("cast") or "", {}).get("state")
            if cast in CAST_ON:
                power = "on"
            # Fully powered down (or off the network) reads as off.
            out[entity] = {"state": power or "off"}
            _last[entity] = out[entity]["state"]
    if changed:
        atomic.write_text(CONFIG, json.dumps(cfg, indent=2), encoding="utf-8")
    return out
