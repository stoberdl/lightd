"""Use Home Assistant as the fast path for power and brightness.

Applying a theme is two different jobs with two different costs. The *scene*
only exists in Govee's cloud API, so it always costs a round-trip. The
*brightness* does not - Home Assistant reaches the same lights over the local
network in ~25 ms, where the cloud takes ~900 ms.

So a theme apply sends scenes to the cloud and brightness to Home Assistant,
for the devices Home Assistant knows about. Everything else falls back to the
cloud exactly as before.

The join is exact rather than heuristic: HA's govee_light_local integration
registers each device under its Govee device id, the same string lightd uses,
so the mapping is looked up rather than guessed.
"""

import threading
import time
from pathlib import Path

import httpx

import os
ROOT = Path(__file__).resolve().parent.parent
TOKEN_FILE = (ROOT / "secrets" / "ha.token" if os.name == "nt"
              else Path.home() / ".config" / "lightd" / "ha.token")

# Home Assistant is a VM on this host with a DHCP lease, and the lease moves.
# It was hardcoded to .73; the lease became .71 and every HA call in the whole
# service failed with a connect timeout, which the breaker then read as "the
# network is gone" - so the dashboard reported the apartment as unreachable
# while HA sat there answering perfectly on a different address.
#
# The supervisor writes the real address here after it starts the VM, asking
# VMware for it directly (`vmrun getGuestIPAddress`) rather than scanning. That
# is always right and needs no router reservation. The constant below is only
# the fallback for a first run before the file exists.
HOST_FILE = ROOT / "data" / "ha.host"
_DEFAULT_BASE = "http://192.168.1.46"


def _read_base() -> str:
    try:
        host = HOST_FILE.read_text(encoding="utf-8-sig").lstrip("﻿").strip()
    except OSError:
        return _DEFAULT_BASE
    if not host:
        return _DEFAULT_BASE
    return host if host.startswith("http") else f"http://{host}"


BASE = _read_base()

MAP_TTL = 300.0          # re-read the entity map every 5 minutes

# Two numbers, because they answer two different questions. Home Assistant is
# one hop away on the LAN, so a connect that has not completed in two seconds
# is not a slow server - it is a machine that is not there. Once connected, a
# busy HA is allowed the full eight to answer.
TIMEOUT = httpx.Timeout(8.0, connect=2.0)

# How long to stop trying after the network has proved to be gone.
BREAKER_FOR = 20.0

_lock = threading.Lock()
_map: dict[str, str] = {}     # govee device id -> HA entity_id
_map_at = 0.0
_error: str | None = None
_down_until = 0.0


def configured() -> bool:
    return TOKEN_FILE.exists()


# ------------------------------------------------------------- the breaker
# Off the home network, every call here used to sit out its full timeout, and
# one request that touches HA a few times became half a minute of nothing.
# /today does exactly that, so the dashboard was unusable - and it reported
# "can't reach lightd", which was a lie: lightd was fine and answering, it was
# just blocked waiting on a VM that had gone.
#
# So the first transport failure is remembered and the next twenty seconds of
# calls fail instantly. Nothing is lost by that: a machine that did not answer
# a connect two seconds ago is not going to answer the next call either, and
# every caller here already has a "HA is unreachable" path because it needed
# one anyway. After twenty seconds one call is allowed through to look again,
# so coming back onto the network heals on its own.
#
# Only *transport* errors trip it. An HTTP 401 or 500 means HA is right there
# and talking, which is a different problem and not one waiting helps with.

def _down() -> bool:
    return time.time() < _down_until


def _trip(exc: Exception):
    global _down_until
    if isinstance(exc, httpx.TransportError):
        _down_until = time.time() + BREAKER_FOR


def _clear():
    global _down_until
    _down_until = 0.0


def _token() -> str:
    return TOKEN_FILE.read_text(encoding="utf-8").strip()


def _headers() -> dict:
    return {"Authorization": f"Bearer {_token()}",
            "Content-Type": "application/json"}


def _fetch_map() -> dict:
    """Ask HA which entity owns which Govee device id.

    The REST API does not expose the entity registry, but a template can read
    the device registry, which is where the Govee id lives.
    """
    tpl = ("{% for e in states.light %}"
           "{{ e.entity_id }}={{ device_attr(e.entity_id,'identifiers') }}|"
           "{% endfor %}")
    r = httpx.post(f"{BASE}/api/template", headers=_headers(),
                   json={"template": tpl}, timeout=TIMEOUT)
    r.raise_for_status()

    out = {}
    for chunk in r.text.split("|"):
        if "=" not in chunk:
            continue
        entity, ident = chunk.split("=", 1)
        # identifiers render as {('govee_light_local', '34:1C:...')}
        for part in ident.replace("'", "").strip("{}()").split(","):
            part = part.strip()
            if part.count(":") >= 5:          # looks like a Govee device id
                out[part] = entity.strip()
    return out


def _lost(entity_id: str) -> bool:
    """Home Assistant knows this light but cannot reach it."""
    e = _states.get(entity_id)
    return bool(e) and e.get("state") in ("unavailable", "unknown")


def entity_map(force: bool = False) -> dict:
    """Govee id -> entity, only for lights Home Assistant can drive right now."""
    known = known_map(force)
    seen = states() if known else {}
    return {k: v for k, v in known.items()
            if (seen.get(v) or {}).get("state") in ("on", "off")}


def known_map(force: bool = False) -> dict:
    """Every light Home Assistant has on file, reachable or not."""
    global _map, _map_at, _error
    if not configured():
        _error = "no HA token at secrets/ha.token"
        return {}
    with _lock:
        if force or time.time() - _map_at > MAP_TTL or not _map:
            if _down() and not force:
                return dict(_map)      # whatever we last knew, at no cost
            try:
                _map = _fetch_map()
                _map_at = time.time()
                _error = None
                _clear()
            except Exception as e:
                _error = f"{type(e).__name__}: {e}"
                _trip(e)
        return dict(_map)


def entity_for(device_id: str) -> str | None:
    return entity_map().get(device_id)


def _invalidate():
    """Drop the state cache. Call after anything that changes a device.

    Without this, a read taken straight after a command returns the state from
    before it - and with a 6s TTL that is a long time to be confidently wrong.
    A dashboard refreshing after a click would show the light snapping back to
    its old state, then correcting seconds later.
    """
    global _states_at
    _states_at = 0.0


def turn_on(entity_id: str, brightness_pct: int | None = None) -> bool:
    """Power on, optionally with brightness. False if HA could not be reached."""
    data: dict = {"entity_id": entity_id}
    if brightness_pct is not None:
        data["brightness_pct"] = max(1, min(100, int(brightness_pct)))
    if _down() or _lost(entity_id):
        return False       # the cloud path is the fallback; take it now
    try:
        r = httpx.post(f"{BASE}/api/services/light/turn_on",
                       headers=_headers(), json=data, timeout=TIMEOUT)
        r.raise_for_status()
        _invalidate()
        _clear()
        return True
    except Exception as e:
        _trip(e)
        return False


def call_light(entity_id: str, data: dict) -> bool:
    """light.turn_on with arbitrary attributes - colour, kelvin, transition.

    Kept separate from turn_on() so the common brightness path stays a single
    obvious call, while colour and colour temperature reach the same fast local
    route instead of falling through to the cloud.
    """
    if _down() or _lost(entity_id):
        return False
    try:
        r = httpx.post(f"{BASE}/api/services/light/turn_on",
                       headers=_headers(),
                       json={"entity_id": entity_id, **data}, timeout=TIMEOUT)
        r.raise_for_status()
        _invalidate()
        _clear()
        return True
    except Exception as e:
        _trip(e)
        return False


def turn_off(entity_id: str) -> bool:
    if _down() or _lost(entity_id):
        return False
    try:
        r = httpx.post(f"{BASE}/api/services/light/turn_off",
                       headers=_headers(), json={"entity_id": entity_id},
                       timeout=TIMEOUT)
        r.raise_for_status()
        _invalidate()
        _clear()
        return True
    except Exception as e:
        _trip(e)
        return False


# --------------------------------------------------------------- state reads
# Conditions and state triggers both ask "what is this entity doing right now",
# and a single automation tick can ask a dozen times. One /api/states call
# returns everything, so cache it briefly and answer from that rather than
# making one HTTP request per question.

# Longer than the automation poller's 5s interval, on purpose. That poller
# calls states(force=True) every tick, so it is the only thing that ever
# fetches - and every other reader (expression evaluation, /live, conditions)
# rides its result instead of triggering a fetch of its own.
#
# With a 2s TTL an interactive caller hit an expired cache every few requests
# and paid ~500ms for a round trip to the HA VM, which made live-evaluating an
# expression while typing stutter badly. Data is at most one poll old either
# way, so nothing became staler; the fetches just stopped being duplicated.
STATE_TTL = 6.0

_states: dict[str, dict] = {}
_states_at = 0.0
_states_error: str | None = None


def states(force: bool = False) -> dict[str, dict]:
    """Every entity HA knows, keyed by entity_id.

    Returns {} when HA is unreachable rather than raising - a condition that
    cannot be evaluated must fail closed at the caller, not crash the
    scheduler and take every other automation down with it.
    """
    global _states, _states_at, _states_error
    if not configured():
        _states_error = "no HA token at secrets/ha.token"
        return {}
    with _lock:
        if force or time.time() - _states_at > STATE_TTL:
            # The poller calls this with force=True every 5s, which is also how
            # the breaker gets its periodic look at whether HA is back.
            if _down() and not force:
                return {}
            try:
                r = httpx.get(f"{BASE}/api/states", headers=_headers(),
                              timeout=TIMEOUT)
                r.raise_for_status()
                _states = {e["entity_id"]: e for e in r.json()}
                _states_at = time.time()
                _states_error = None
                _clear()
            except Exception as e:
                _states_error = f"{type(e).__name__}: {e}"
                _trip(e)
        return dict(_states)


def state_of(entity_id: str) -> str | None:
    """The plain state string ('on', 'off', '21.5', 'playing'), or None."""
    e = states().get(entity_id)
    return e.get("state") if e else None


def attr_of(entity_id: str, attribute: str):
    e = states().get(entity_id)
    return (e.get("attributes") or {}).get(attribute) if e else None


# ------------------------------------------------------------ service calls
# An automation may drive any device Home Assistant exposes, but only through
# the domains below. The list is what makes "let it control the apartment"
# different from "let it call any service on the box": `homeassistant.restart`,
# `shell_command.*`, `hassio.*` and friends are not reachable from here at all,
# whoever asks and from wherever.

SERVICE_DOMAINS = {
    "light", "switch", "fan", "climate", "media_player", "cover",
    "humidifier", "vacuum", "lock", "scene", "input_boolean", "input_number",
    "select", "number", "button", "siren", "water_heater", "remote",
}


def call_service(domain: str, service: str, data: dict) -> dict:
    """Call one HA service. Raises ValueError for a domain outside the list."""
    global _states_at
    if domain not in SERVICE_DOMAINS:
        raise ValueError(
            f"domain {domain!r} is not one an automation may call; "
            f"allowed: {sorted(SERVICE_DOMAINS)}"
        )
    if not configured():
        raise RuntimeError("no HA token at secrets/ha.token")
    # Deliberately not short-circuited on the breaker: this is somebody asking
    # for a specific thing to happen, and "we did not try" is the wrong answer
    # to that. It gets the real attempt, and the real error if it fails.
    try:
        r = httpx.post(f"{BASE}/api/services/{domain}/{service}",
                       headers=_headers(), json=data, timeout=TIMEOUT)
        r.raise_for_status()
        _clear()
    except Exception as e:
        _trip(e)
        raise
    # The state cache is now stale by definition - drop it so the next read
    # sees what this call just did rather than what was true before it.
    _states_at = 0.0
    return {"ok": True, "domain": domain, "service": service}


def summary() -> dict:
    m = known_map()
    return {
        "configured": configured(),
        "reachable": _error is None and bool(m),
        "error": _error,
        "mapped_devices": len(m),
        "drivable_devices": len(entity_map()),
        "entities": len(states()),
        "state_error": _states_error,
        "service_domains": sorted(SERVICE_DOMAINS),
        "base": BASE,
        # So a client can tell "HA is down and we have stopped knocking" apart
        # from "HA answered and said no".
        "breaker_open": _down(),
        "breaker_seconds_left": round(max(0.0, _down_until - time.time()), 1),
    }
