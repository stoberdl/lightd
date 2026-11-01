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
import re
import subprocess
from pathlib import Path

import httpx

DATA = Path(__file__).resolve().parent.parent / "data"
CONFIG = DATA / "tvs.json"
TIMEOUT = httpx.Timeout(2.0, connect=1.0)


def _load() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}


def _arp_ip(mac: str) -> str | None:
    want = mac.lower().replace(":", "-")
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


# Last power seen per TV entity, kept by states() for the sync callers below.
_last: dict[str, str] = {}


def holds(device: str) -> bool:
    """True while a TV that lists this device under "holds" is on."""
    for entity, tv in _load().items():
        if entity.startswith("_") or not isinstance(tv, dict):
            continue
        if device in (tv.get("holds") or []) and _last.get(entity) == "on":
            return True
    return False


async def states() -> dict[str, dict]:
    """{entity: {"state": "on"|"off"}} for every configured TV."""
    cfg = _load()
    out: dict[str, dict] = {}
    changed = False
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        for entity, tv in cfg.items():
            if entity.startswith("_") or tv.get("kind") != "sony":
                continue
            power = await _sony_power(client, tv["host"])
            if power is None and tv.get("mac"):
                ip = _arp_ip(tv["mac"])
                if ip and ip != tv["host"]:
                    tv["host"], changed = ip, True
                    power = await _sony_power(client, ip)
            # Fully powered down (or off the network) reads as off.
            out[entity] = {"state": power or "off"}
            _last[entity] = out[entity]["state"]
    if changed:
        CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return out
