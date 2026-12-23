"""Notice a wall-switched bulb coming back within seconds, without the cloud.

The bathroom bulbs lose power at the wall. Govee's cloud is asked about them every
two minutes, so a light switched on at 3am stayed bright for up to that long. Each
bulb is also on this network: when it gets power it answers a ping a few seconds
later. This pings the ones a rule is waiting for and, on a return, has the cloud
asked straight away. It only ever decides *when* to look, never what is true.
"""
import asyncio
import socket

_ip: dict[str, str] = {}         # govee id -> address
_up: dict[str, bool] = {}
_missed: dict[str, int] = {}
_next_search = 0.0
SEARCH_EVERY = 900
GONE_AFTER = 3                   # unanswered pings in a row; Wi-Fi drops the odd one


def _mac(device_id: str) -> str:
    return "-".join(device_id.lower().split(":")[-6:])


def _learn(ids):
    from .tvs import _proc_arp
    here = {mac: ip for ip, mac in _proc_arp()}
    for i in ids:
        if (ip := here.get(_mac(i))):
            _ip[i] = ip


def _nudge(subnet="192.168.0"):
    """One stray packet to every address, so the kernel looks each one up."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for n in range(1, 255):
            try:
                s.sendto(b"", (f"{subnet}.{n}", 9))
            except OSError:
                pass


async def _answers(ip: str) -> bool:
    p = await asyncio.create_subprocess_exec(
        "ping", "-n", "-c", "1", "-W", "1", ip,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
    return await p.wait() == 0


async def returned(ids: list[str]) -> list[str]:
    """Which of these have just started answering again."""
    global _next_search
    loop = asyncio.get_running_loop()
    _learn(ids)
    if any(i not in _ip for i in ids) and loop.time() >= _next_search:
        _next_search = loop.time() + SEARCH_EVERY
        await asyncio.to_thread(_nudge)
    known = [i for i in ids if i in _ip]
    out = []
    for i, ok in zip(known, await asyncio.gather(*(_answers(_ip[i]) for i in known))):
        if ok:
            _missed[i] = 0
            if _up.get(i) is False:
                out.append(i)
            _up[i] = True
        else:
            _missed[i] = _missed.get(i, 0) + 1
            if _missed[i] >= GONE_AFTER:
                _up[i] = False
    return out
