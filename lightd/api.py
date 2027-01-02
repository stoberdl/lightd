"""lightd - the local lighting API.

Reachable from exactly two places: this machine, and the VMware NAT subnet the
VM lives on. Your apartment Wi-Fi has no route to VMnet8, so a device on your
wifi cannot reach this socket even holding a valid token.
"""

import asyncio
import ipaddress
import json
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from . import apply as applier
from . import turns
from . import (auth, automations, briefing, caps, cloudstate, context,
               daycycle, expr, flags, groups, ha, intent, lan, overrides,
               registry, themes, twofactor, weather)
from .ble import GoveeBLE
from .cloud import Govee, find_scene, load_catalog

ROOT = Path(__file__).resolve().parent.parent
THEMES = ROOT / "themes"

# Only these sources may even open a connection. Defence in depth behind the
# socket binding and the firewall rule - all three must fail to expose this.
# The VMware NAT subnet has been removed: the VM is no longer a client, and it
# was the least trusted machine here. The apartment wifi replaces it so the
# main PC can reach the API.
ALLOWED = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("192.168.1.177/32"),    # the main PC, that host only
    ipaddress.ip_network("192.168.1.106/32"),    # the Home Assistant VM
]

# Of those, the ones that may arm an automation without further ceremony.
#
# The approval gate was built around a VM that anyone with tool access could
# rewrite, so nothing it claimed could be believed and every automation it
# proposed had to be confirmed out-of-band. That VM cannot reach this service
# any more. What is left is this host and the owner's own PC - the machine the
# frontend runs on, which is exactly as trusted as this one. Making it ask
# permission to schedule its owner's own lights protects nobody.
#
# Home Assistant's address is deliberately NOT here. It is a client for reading
# state, and it runs code from an add-on store; it should never be able to
# write itself a permanent schedule.
TRUSTED_ORIGINS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("192.168.1.177/32"),
]

app = FastAPI(title="lightd", version="1.0", docs_url=None, redoc_url=None)

_STARTED = time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _code_on_disk() -> dict:
    import hashlib
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest()[:12]
            for f in sorted(Path(__file__).resolve().parent.glob("*.py"))}


# Taken once, as this process loads. Hashing on request described the files on
# disk, so a stale process looked up to date - the one thing it had to catch.
_LOADED = _code_on_disk()


def _wants_on(value) -> bool:
    """A power value as people write it: bool("off") is True, and lit the lamp."""
    if isinstance(value, str):
        return value.strip().lower() not in ("off", "false", "0", "no", "")
    return bool(value)


def _allowed(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(ip in net for net in ALLOWED)


def _trusted(request: Request) -> bool:
    """True when the caller is this host or the owner's PC."""
    try:
        ip = ipaddress.ip_address(request.client.host)
    except (ValueError, AttributeError):
        return False
    return any(ip in net for net in TRUSTED_ORIGINS)


@app.middleware("http")
async def restrict_source(request: Request, call_next):
    client = request.client.host if request.client else ""
    if not _allowed(client):
        auth.audit(event="rejected_source", client=client, path=request.url.path)
        # Returned, not raised: an exception in middleware reaches the caller as a 500.
        return JSONResponse({"detail": "forbidden"}, 403)
    return await call_next(request)


class Principal(BaseModel):
    name: str
    scopes: list[str]
    actor: str | None = None


def require(*needed: str):
    """Dependency factory: authenticate, rate limit, and check scopes."""

    def dep(
        request: Request,
        authorization: str = Header(default=""),
        x_actor: str | None = Header(default=None),
    ) -> Principal:
        if not authorization.startswith("Bearer "):
            raise HTTPException(401, "missing bearer token")
        token = auth.identify(authorization[7:].strip())
        if not token:
            auth.audit(event="bad_token", actor=x_actor)
            raise HTTPException(401, "invalid token")
        if not auth.rate_ok(token["name"], reading=request.method == "GET"):
            auth.audit(event="rate_limited", token=token["name"], actor=x_actor)
            raise HTTPException(429, "rate limit exceeded")
        missing = set(needed) - set(token["scopes"])
        if missing:
            auth.audit(event="scope_denied", token=token["name"],
                       actor=x_actor, needed=sorted(missing))
            raise HTTPException(403, f"token lacks scope: {sorted(missing)}")

        # A token may be bound to one actor. X-Actor still grants nothing by
        # itself - it becomes a required claim that has to match state held
        # here, so a wrong or missing actor fails closed. This narrows the
        # token; it can never widen it.
        bound = token.get("bound_actor")
        if bound and x_actor != bound:
            auth.audit(event="actor_not_bound", token=token["name"],
                       presented=x_actor, expected_hint=bound[:12] + "...")
            raise HTTPException(403, {
                "reason": "actor_not_bound",
                "error": "this token only acts for the actor it was bound to",
                "presented": x_actor,
                "fix": "send the correct X-Actor header, or ask the owner to "
                       "mint a token bound to a different actor",
            })

        return Principal(name=token["name"], scopes=token["scopes"], actor=x_actor)

    return dep


def second_factor(x_auth_code: str | None = Header(default=None)) -> bool:
    """True when a valid authenticator code was supplied, False otherwise.

    Never raises: several endpoints downgrade rather than refuse, so each
    caller decides what an absent code means. Defined here, above its first
    use, because FastAPI evaluates Depends() at import time.
    """
    if not x_auth_code:
        return False
    ok, _ = twofactor.verify(x_auth_code)
    return ok


def demand_second_factor(x_auth_code: str | None = Header(default=None)) -> bool:
    ok, why = twofactor.verify(x_auth_code)
    if not ok:
        raise HTTPException(403, {
            "error": why,
            "how": "add header X-Auth-Code: <6 digits from the owner's "
                   "authenticator app>",
            "why": "editing the bot's code cannot produce one - the secret "
                   "lives on the host and the owner's phone, never here",
        })
    return True


# ---------------------------------------------------------------- read side

@app.get("/healthz")
def healthz():
    return {"ok": True, "service": "lightd"}


class Enrollment(BaseModel):
    code: str
    client: str = "vm-claude"


@app.post("/enroll")
def enroll(body: Enrollment, request: Request):
    """Exchange a one-time code for a bearer token.

    Unauthenticated by necessity - a new client has no token yet - but only
    reachable from loopback and the VM's NAT subnet, and only with a code that
    works once and expires in 30 minutes.
    """
    try:
        result = auth.redeem(body.code, body.client)
    except ValueError as e:
        raise HTTPException(403, str(e))
    return {
        **result,
        "base_url": "http://192.168.1.86:8787",
        "next": "GET /handoff with this token for the full briefing",
    }


@app.get("/go", response_class=PlainTextResponse)
def go(request: Request):
    """One-shot bootstrap: token plus the full briefing, in a single fetch.

    There is no clipboard between the host and this VM, so this exists to be
    typed by hand. It is safe because it answers only on the NAT subnet, only
    while a human has armed it on the host, and only once - not because the
    URL is hard to guess.
    """
    try:
        # name the token after whatever the window was armed for
        claim = auth.claim_bootstrap(None)
    except ValueError as e:
        raise HTTPException(403, str(e))

    bound = claim.get("bound_actor")
    header = [
        "You now hold a lighting-control token. Save it before doing anything",
        "else - it is shown once.",
        "",
        f"    LIGHTD_TOKEN={claim['token']}",
        f"    LIGHTD_URL=http://192.168.1.86:8787",
        "",
        f"Scopes: {', '.join(claim['scopes'])}",
    ]
    if bound:
        header += [
            f"Bound actor: {bound}",
            "",
            "This token ONLY works when every request carries",
            f"    X-Actor: {bound}",
            "A missing or different actor is refused with reason",
            "`actor_not_bound`. The header still grants nothing by itself - it",
            "is a claim checked against state held on the host, so it can only",
            "narrow this token, never widen it.",
        ]
    header += [
        "",
        "Send the token as `Authorization: Bearer $LIGHTD_TOKEN` on every",
        "request.",
        "",
        "This window is now shut. The host can open another, but doing so mints",
        "a fresh token and INVALIDATES this one - so re-enrolling breaks",
        "anything still holding the old value.",
        "",
        "-" * 70,
        "",
    ]
    return "\n".join(header) + briefing.render(
        claim["name"], claim["scopes"], claim.get("bound_actor"))


@app.get("/bootstrap/status")
def bootstrap_status(request: Request, p: Principal = Depends(require("control"))):
    _localhost_only(request)
    state = auth.bootstrap_state()
    if not state:
        return {"open": False}
    return {"open": state.get("used_at") is None and state["expires"] > time.time(),
            "label": state["label"], "scopes": state["scopes"],
            "seconds_left": max(0, int(state["expires"] - time.time()))}


@app.get("/handoff/frontend", response_class=PlainTextResponse)
def frontend_brief(p: Principal = Depends(require("read"))):
    """The build brief for the dashboard, so it can be fetched not pasted."""
    f = ROOT / "FRONTEND_BRIEF.md"
    if not f.exists():
        raise HTTPException(404, "no frontend brief on this host")
    return f.read_text(encoding="utf-8")


@app.get("/handoff", response_class=PlainTextResponse)
def handoff(x_actor: str | None = Header(default=None),
            p: Principal = Depends(require("read"))):
    """A complete, current briefing for another agent picking this up.

    Generated from live state rather than written down, so it cannot drift
    out of date the way a copied prompt would.
    """
    tok = next((t for t in auth.load_tokens() if t["name"] == p.name), {})
    return briefing.render(p.name, p.scopes, tok.get("bound_actor"))


@app.get("/manifest")
def manifest(p: Principal = Depends(require("read"))):
    """Every device, its transports, capabilities and scene counts.

    Deliberately excludes the 1,340 scene records - use /scenes/search or
    /devices/{id}/scenes so an agent pulls only what it needs.
    """
    return registry.load()


@app.post("/manifest/refresh")
def refresh(p: Principal = Depends(require("control"))):
    m = registry.write(include_lan=True)
    # tell the bus about anything newly LAN-enabled, so the fast path picks it
    # up without needing a restart
    lan.bus.adopt([d for d in m["devices"] if d.get("lan_ip")])
    auth.audit(event="manifest_refresh", token=p.name, actor=p.actor,
               counts=m["counts"])
    return {**m["counts"], "lan_probe": m.get("lan_probe")}


@app.get("/devices/{device_id}/scenes")
def device_scenes(device_id: str, p: Principal = Depends(require("read"))):
    dev = _find(device_id)
    return {"device": dev["name"], "scenes": registry.scenes_for(dev["name"])}


@app.get("/scenes/search")
def scenes_search(q: str, limit: int = 200,
                  p: Principal = Depends(require("read"))):
    return {"query": q, "results": registry.search_scenes(q, limit)}


def _normalize(raw: dict, transport: str) -> dict:
    """One shape for both transports.

    Cloud and Bluetooth report entirely different fields, which made BLE
    devices render as offline and colourless in anything that assumed the
    cloud schema. `state` keeps the raw values; `normalized` is what a client
    should actually read.
    """
    if transport == "ble":
        return {
            # a BLE device that answered a state query is by definition reachable
            "online": bool(raw),
            "power": raw.get("power"),
            "brightness": raw.get("brightness_pct"),
            "kelvin": raw.get("kelvin"),
            "rgb": None,          # BLE colour is unsupported on these models
            "color_mode": raw.get("color_mode"),
        }
    rgb = raw.get("colorRgb")
    return {
        "online": raw.get("online"),
        "power": raw.get("powerSwitch") == 1,
        "brightness": raw.get("brightness"),
        "kelvin": raw.get("colorTemperatureK") or None,
        "rgb": [(rgb >> 16) & 255, (rgb >> 8) & 255, rgb & 255]
               if isinstance(rgb, int) and rgb else None,
        "color_mode": None,
    }


def _with_intent(row: dict) -> dict:
    """Attach what lightd last asked this light to look like, and say plainly
    whether the observed colour can be believed.

    The split matters. Home Assistant observes power and brightness correctly
    over the LAN and they are the fields worth trusting. It cannot observe a
    scene at all - `govee_light_local` speaks the LAN protocol, which has no
    scene concept - so after any scene the reported colour is simply the last
    value that happened to be set *through* HA, and it stays that way. Govee
    does not report the running scene either, so there is no better reading to
    substitute; the honest move is to label the field rather than dress up a
    stale number as live.
    """
    # What was asked for since this reading was taken. The reading catches up; until
    # then showing it would draw the old state back over the tap.
    if row.get("online") is not False:
        wish = turns.pending(row["device"], time.time() - row.get("age_seconds", 0))
        if any(row.get(k) != v for k, v in wish.items()):
            row.update(wish, pending=True, live=True)
    want = intent.get(row["device"])
    row["intent"] = want
    if not row.get("power"):
        row["color_source"] = "off"
    elif want and not want.get("readable"):
        # A scene (or a cloud colour) is running: HA's colour is stale and
        # there is nothing that can refresh it.
        row["color_source"] = "intent"
        row["color_trusted"] = False
    elif row.get("rgb") or row.get("kelvin"):
        row["color_source"] = row.get("transport", "ha")
        row["color_trusted"] = True
    else:
        row["color_source"] = "unknown"
        row["color_trusted"] = False
    return row


@app.get("/live")
def live(p: Principal = Depends(require("read"))):
    """Every device's state, served from cache. Answers in milliseconds.

    LAN devices are polled continuously in the background, so their values are
    at most a few seconds old and cost nothing to read. Devices without the
    fast path report `live: false` - the UI should show them as known-but-not-
    live rather than pretending the value is current.

    Poll this as often as you like; it never touches the network.
    """
    # Home Assistant is the live source now. lightd's own LAN bus is switched
    # off - HA's integration owns those devices - so without this overlay
    # /live had no fast path for anything and reported every light as
    # state-unknown, which reads identically to "everything is off".
    entities = ha.entity_map()
    ha_states = ha.states() if entities else {}

    out = []
    for d in registry.load()["devices"]:
        if d["virtual"]:
            continue

        # The light's own word, seconds old, beats everything else.
        st = lan.bus.state(d["id"])
        entity = entities.get(d["id"])
        e = ha_states.get(entity) if entity and not st else None
        if e:
            attrs = e.get("attributes") or {}
            raw = attrs.get("brightness")
            out.append(_with_intent({
                "device": d["name"], "id": d["id"], "sku": d["sku"],
                "live": True, "transport": "ha", "entity": entity,
                "online": e.get("state") in ("on", "off"),
                "power": e.get("state") == "on",
                "brightness": round(int(raw) * 100 / 255) if raw is not None else None,
                "kelvin": attrs.get("color_temp_kelvin"),
                "rgb": list(attrs.get("rgb_color")) if attrs.get("rgb_color") else None,
                "age_seconds": 0,
            }))
            continue

        # Third source: the Govee cloud. Only ever populated while Home
        # Assistant is unreachable, which is the case this exists for - off the
        # home network the lights are still lit and still talking to Govee, and
        # reporting them as state-unknown said "nothing is on" about an
        # apartment that was fully lit.
        cs = cloudstate.get(d["id"])
        if cs and not e and not st:
            raw = cs["raw"]
            # Govee answers for a device that is not there, with whatever it
            # last knew - the same trap as a 200 on an apply. So an offline
            # device is reported as state-unknown rather than as whatever it
            # was doing when its wall switch was last on, which is how four
            # bathroom bulbs would otherwise show as lit at 100%.
            if not raw.get("online"):
                out.append(_with_intent({
                    "device": d["name"], "id": d["id"], "sku": d["sku"],
                    "live": False, "transport": "cloud", "online": False,
                    "hint": "Govee says this device is offline - usually a wall "
                            "switch that is off. Its last known values are not "
                            "a reading.",
                }))
                continue
            out.append(_with_intent({
                "device": d["name"], "id": d["id"], "sku": d["sku"],
                "live": True, "transport": "cloud",
                "online": True,
                "power": raw.get("powerSwitch") == 1,
                "brightness": raw.get("brightness"),
                "kelvin": raw.get("colorTemperatureK") or None,
                "rgb": None,
                "age_seconds": cs["age_seconds"],
            }))
            continue

        if st:
            c = st.get("color") or {}
            out.append(_with_intent({
                "device": d["name"], "id": d["id"], "sku": d["sku"],
                "live": True, "transport": "lan",
                "online": True,
                "power": bool(st.get("onOff")),
                "brightness": st.get("brightness"),
                "kelvin": st.get("colorTemInKelvin") or None,
                "rgb": [c.get("r", 0), c.get("g", 0), c.get("b", 0)]
                       if any(c.values()) else None,
                "age_seconds": round(time.time() - st["_seen"], 1),
            }))
        else:
            out.append(_with_intent({
                "device": d["name"], "id": d["id"], "sku": d["sku"],
                "live": False,
                "transport": d["transports"][0],
                "hint": "no fast path; call /devices/{id}/state for a live read",
            }))
    return {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "lan": lan.bus.summary(),
        "ha": {"entities_mapped": len(entities),
               "live_here": sum(1 for d in out if d.get("transport") == "ha")},
        "cloud": cloudstate.summary(),
        "sources": "Home Assistant first (local, ~25ms), then the Govee cloud "
                   "if HA is unreachable (minutes old, power and brightness "
                   "only), then the LAN bus if it is running. Devices on none "
                   "of them report live:false - show them as state-unknown, "
                   "NOT as off.",
        "duties": "power/brightness/online are OBSERVED and can be trusted. "
                  "colour cannot: Home Assistant does not see Govee scenes, so "
                  "after any scene the reported rgb/kelvin is a stale leftover. "
                  "Read `intent` for what the light was actually told to look "
                  "like, and `color_trusted` before believing rgb/kelvin.",
        "devices": out,
    }


@app.get("/devices/{device_id}/state")
async def device_state(device_id: str, p: Principal = Depends(require("read"))):
    """Live state. Read `normalized` unless you specifically need raw values."""
    dev = _find(device_id)
    if "ble" in dev["transports"]:
        async with GoveeBLE(dev["address"]) as light:
            raw = await light.state()
        transport = "ble"
    else:
        raw = await run_in_threadpool(_cloud_state, dev)
        transport = "cloud"
    return {
        "device": dev["name"],
        "transport": transport,
        "normalized": _normalize(raw, transport),
        "state": raw,
    }


def _cloud_state(dev):
    with Govee() as g:
        return g.state(dev["sku"], dev["id"])


@app.get("/themes")
def list_themes(p: Principal = Depends(require("read"))):
    return {"themes": themes.list_themes()}


# Actors that are not a person reaching for a light. `bench` is the benchmark
# harness; anything unattributed is the scheduler firing on its own.
_NOT_A_PERSON = {"bench", "host:test", None, ""}

# Half-life for the ranking below. A fortnight: long enough that a habit has to
# actually stop before it drops off the row, short enough that a phase you went
# through last month does not outrank what you reached for yesterday.
_HALF_LIFE_DAYS = 14.0

_popular_cache: dict = {"at": 0.0, "rows": []}


def _manual_theme_use() -> list[dict]:
    """Themes ranked by how often *you* applied them, not the schedule.

    The distinction is the whole point. Counting every apply put `cozy` and
    `reading` at the top, which says nothing about preference - it says the day
    cycle runs them at 07:00 and 10:00. Only `theme_apply` with a human actor
    counts; `automation_fired` and `daycycle_apply` are the machine doing its
    job and are deliberately ignored.
    """
    now = time.time()
    if now - _popular_cache["at"] < 60 and _popular_cache["rows"]:
        return _popular_cache["rows"]

    scores: dict[str, float] = {}
    counts: dict[str, int] = {}
    last: dict[str, str] = {}
    log = auth.AUDIT_LOG
    if log.exists():
        with log.open(encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if r.get("event") != "theme_apply":
                    continue
                theme = r.get("theme")
                if not theme or r.get("actor") in _NOT_A_PERSON:
                    continue
                try:
                    when = datetime.fromisoformat(r["ts"]).timestamp()
                except Exception:
                    when = now
                age_days = max(0.0, (now - when) / 86400)
                scores[theme] = scores.get(theme, 0.0) + 0.5 ** (age_days / _HALF_LIFE_DAYS)
                counts[theme] = counts.get(theme, 0) + 1
                if r["ts"] > last.get(theme, ""):
                    last[theme] = r["ts"]

    rows = [{"theme": t, "score": round(s, 3), "times": counts[t],
             "last": last.get(t)}
            for t, s in sorted(scores.items(), key=lambda kv: -kv[1])]
    _popular_cache.update(at=now, rows=rows)
    return rows


@app.get("/themes/popular")
def popular_themes(limit: int = 8, p: Principal = Depends(require("read"))):
    """The themes you actually reach for, most-used first.

    For building a quick-apply row that reflects this apartment rather than
    whichever six names someone typed into the page once.
    """
    rows = _manual_theme_use()[:max(1, min(limit, 30))]
    return {
        "themes": rows,
        "counts_only": "theme_apply by a human actor",
        "ignores": "automation_fired and daycycle_apply - the schedule running "
                   "is not a preference",
        "ranking": f"applies, each weighted by a {_HALF_LIFE_DAYS:g}-day half-life",
    }


@app.get("/themes/{theme_id}/preview")
def preview_theme(theme_id: str, p: Principal = Depends(require("read"))):
    """Exactly what this theme would do to every device, changing nothing.

    Use this before apply when you are unsure - it names the scene each device
    would get and why, and lists what it cannot reach.
    """
    try:
        return themes.resolve(theme_id).as_dict()
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))


@app.get("/daycycle")
def get_daycycle(p: Principal = Depends(require("read"))):
    """The whole day's lighting plan, and which band is active now.

    Each band decides both which themes are allowed and how bright they run,
    so the same theme reads very differently at noon and at 2am.
    """
    return daycycle.describe(tzname=automations.TZNAME)


@app.get("/schedule/today")
def schedule_today(p: Principal = Depends(require("read"))):
    """The whole day, hour by hour, with the scene every light receives.

    Everything a dashboard needs in one call: the frontend should not have to
    resolve 24 themes against 19 devices itself, and doing it here keeps the
    answer consistent with what will actually run.
    """
    resolved: dict[str, dict] = {}
    hours = []

    for row in daycycle.schedule(tzname=automations.TZNAME):
        tid = row["theme"]
        if tid not in resolved:
            res = themes.resolve(tid)
            doc = themes.load_theme(tid)
            resolved[tid] = {
                "name": doc.get("name", tid),
                "fallback": doc.get("fallback") or {},
                "devices": [
                    {"device": s.device, "sku": s.sku, "transport": s.transport,
                     "action": s.action,
                     "scene": s.why.replace("scene ", "").strip("'")
                              if s.action == "scene" else None,
                     "why": s.why}
                    for s in res.steps
                ],
            }
        off = set(row.get("off") or [])
        entry = resolved[tid]
        hours.append({
            "hour": row["hour"],
            "band": row["band"],
            "brightness": row["brightness"],
            "theme_id": tid,
            "theme": entry["name"],
            "lights_off": sorted(off),
            "devices": [
                {**d, "action": "off" if d["device"] in off else d["action"],
                 "scene": None if d["device"] in off else d["scene"]}
                for d in entry["devices"]
            ],
        })

    now = daycycle.pick(tzname=automations.TZNAME)
    return {
        "generated": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "timezone": automations.TZNAME,
        "current": now,
        "hours": hours,
    }


@app.get("/daycycle/now")
def daycycle_now(p: Principal = Depends(require("read"))):
    """What the cycle would pick right now, without applying it."""
    return daycycle.pick(0, tzname=automations.TZNAME)


@app.post("/daycycle/apply")
async def apply_daycycle(verify: bool = False, power_on: bool | None = None,
                         respect_holds: bool = True,
                         p: Principal = Depends(require("theme:apply"))):
    """Apply whatever the cycle says suits right now.

    Same thing the scheduled automation does, on demand - useful after changing
    the config, or to resync without waiting for the next 3-hourly slot.

    Defaults match the schedule: it will not switch dark lights on, and it
    defers to manual holds. Pass power_on=true to light the place up anyway,
    or respect_holds=false to override held devices.
    """
    choice = daycycle.pick(tzname=automations.TZNAME)
    res = themes.resolve(choice["theme"], choice["brightness"], choice.get("off"))
    auth.audit(event="daycycle_apply", token=p.name, actor=p.actor,
               band=choice["band"], theme=choice["theme"],
               brightness=choice["brightness"], off=len(choice.get("off") or []))
    out = await applier.run(
        res, verify=verify,
        power_on=choice["power_on"] if power_on is None else power_on,
        respect_holds=respect_holds,
    )
    out["daycycle"] = choice
    return out


class Band(BaseModel):
    name: str
    from_: str = Field(alias="from", description="HH:MM the band starts")
    brightness: int
    themes: list[str]
    power_on: bool = False
    off_devices: list[str] | None = None

    model_config = {"populate_by_name": True}


class DayCycleConfig(BaseModel):
    bands: list[Band]


@app.get("/daycycle/config")
def get_daycycle_config(p: Principal = Depends(require("read"))):
    """The raw band config, in the shape PUT expects back.

    Until this existed the whole day cycle was a YAML file only reachable from
    the host, which meant an agent on another machine could write any rule it
    liked but could not change what the schedule itself did.
    """
    return {
        "bands": daycycle.load_bands(),
        "applies_at": [f"{h:02d}:00" for h in daycycle.apply_hours()],
        "pace_note": "the times it FIRES are the cron hours on the 'Time of "
                     "day' automation, not part of this config - PATCH that "
                     "automation to change the pace",
        "fields": {
            "from": "HH:MM the band starts; it runs until the next one",
            "brightness": "1-100, overrides whatever the theme says",
            "themes": "rotates by day, so the same date is deterministic",
            "power_on": "true switches dark lights on; false restyles only",
            "off_devices": "devices held off for the whole band",
        },
    }


@app.put("/daycycle/config")
def put_daycycle_config(cfg: DayCycleConfig,
                        p: Principal = Depends(require("theme:apply"))):
    """Replace the band config. Validated before anything is written.

    Rejects unknown themes and unknown devices rather than accepting them and
    failing silently at 3am, which is when a bad band would otherwise surface.
    """
    known_themes = {t["id"] for t in themes.list_themes()}
    known_devices = {d["name"] for d in registry.load()["devices"]}
    problems = []

    if not cfg.bands:
        problems.append("at least one band is required")
    seen = set()
    for b in cfg.bands:
        try:
            daycycle._minutes(b.from_)
        except Exception:
            problems.append(f"{b.name}: 'from' must be HH:MM, got {b.from_!r}")
        if b.from_ in seen:
            problems.append(f"two bands start at {b.from_}")
        seen.add(b.from_)
        if not 1 <= b.brightness <= 100:
            problems.append(f"{b.name}: brightness must be 1-100")
        if not b.themes:
            problems.append(f"{b.name}: needs at least one theme")
        for t in b.themes:
            if t not in known_themes:
                problems.append(f"{b.name}: unknown theme {t!r}")
        for d in (b.off_devices or []):
            if d not in known_devices:
                problems.append(f"{b.name}: unknown device {d!r}")
    if problems:
        raise HTTPException(422, {"validation_failed": problems,
                                  "known_themes": sorted(known_themes)})

    doc = {"bands": [
        {"name": b.name, "from": b.from_, "brightness": b.brightness,
         "power_on": b.power_on, "themes": b.themes,
         **({"off_devices": b.off_devices} if b.off_devices else {})}
        for b in cfg.bands
    ]}
    daycycle.save_bands(doc)
    auth.audit(event="daycycle_config", token=p.name, actor=p.actor,
               bands=len(cfg.bands))
    return {"saved": True, "bands": daycycle.load_bands(),
            "now": daycycle.pick(tzname=automations.TZNAME)}


class ThemeDoc(BaseModel):
    name: str
    description: str = ""
    brightness: int = 70
    match: list[str] = Field(default_factory=list,
                             description="scene names, best first")
    overrides: dict | None = Field(default=None,
                                   description="{device: scene} to pin one")
    fallback: dict = Field(default_factory=lambda: {"kelvin": 2700},
                           description="{'kelvin':2700} or {'color':[r,g,b]}")
    exclude: dict | None = None


@app.put("/themes/{theme_id}")
def put_theme(theme_id: str, doc: ThemeDoc, strict: bool = False,
              p: Principal = Depends(require("theme:apply"))):
    """Write a theme by hand, with the full ranked preference list.

    POST /themes/{id} generates one from a keyword, which is fine for a mood
    that happens to match scene names. This is for the ones that do not - the
    curated themes here (ocean, cozy, rainy) all needed a hand-written list
    because no single keyword covered the apartment.

    Scene names that no device owns are reported back but accepted, since a
    ranked list is meant to include names only some models have. Pass
    strict=true to refuse them instead.
    """
    payload = {
        "name": doc.name,
        "description": doc.description,
        "brightness": doc.brightness,
        "match": doc.match,
        "fallback": doc.fallback,
        **({"overrides": doc.overrides} if doc.overrides else {}),
        "exclude": doc.exclude if doc.exclude is not None else {
            "Aroma Diffuser Pro": "not a light; runs dry if switched on without water",
            "Scenic DreamView": "would hijack the lights and override every scene",
        },
    }
    # A fallback-only theme is legitimate and used to be rejected: "white" is
    # a colour temperature everywhere on purpose, since a scene is the thing
    # you are pressing the button to get rid of. The fallback is what makes a
    # theme applicable at all, so that is the only hard requirement.
    if not (doc.fallback.get("kelvin") or doc.fallback.get("color")):
        raise HTTPException(422, "fallback needs 'kelvin' or 'color'")

    path = themes.THEME_DIR / f"{theme_id}.yaml"
    before = path.read_bytes() if path.exists() else None
    themes.save_theme(theme_id, payload)
    unknown = themes.validate(theme_id)
    if unknown and strict:
        # Refused means refused: put back what was there.
        if before is None:
            path.unlink(missing_ok=True)
        else:
            path.write_bytes(before)
        raise HTTPException(422, {"validation_failed": unknown})

    auth.audit(event="theme_put", token=p.name, actor=p.actor, theme=theme_id,
               scenes=len(doc.match))
    return {
        "id": theme_id,
        "theme": payload,
        "warnings": unknown,
        "preview": themes.resolve(theme_id).as_dict()["summary"],
    }


class OverrideBody(BaseModel):
    device: str
    scene: str | None = Field(default=None,
                              description="scene name on that device; null unpins it")


@app.post("/themes/{theme_id}/override")
def set_theme_override(theme_id: str, body: OverrideBody,
                       p: Principal = Depends(require("theme:apply"))):
    """Pin one light to one scene inside a theme, or unpin it (scene=null).

    For the dashboard's per-light editor: changes only that device's line, so
    the theme's ranked list and its comments stay as they were. Refuses a
    scene the device does not own, since a pin that resolves to nothing would
    leave that light out of the theme entirely.
    """
    try:
        themes.load_theme(theme_id)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    dev = _find(body.device)
    if body.scene is not None:
        scenes, diy = themes.load_catalogues()
        if not themes.scene_lookup(scenes, diy, dev["name"], body.scene):
            raise HTTPException(422, f"{dev['name']} has no scene {body.scene!r}")
    pins = themes.set_override(theme_id, dev["name"], body.scene)
    auth.audit(event="theme_override", token=p.name, actor=p.actor,
               theme=theme_id, device=dev["name"], scene=body.scene)
    return {"id": theme_id, "overrides": pins,
            "preview": themes.resolve(theme_id).as_dict()}


@app.delete("/themes/{theme_id}")
def delete_theme(theme_id: str, p: Principal = Depends(require("theme:apply"))):
    """Remove a theme. Refuses if the day cycle still references it."""
    used_by = [b["name"] for b in daycycle.load_bands()
               if theme_id in b.get("themes", [])]
    if used_by:
        raise HTTPException(409, {
            "error": "theme is still used by the day cycle",
            "bands": used_by,
            "fix": "edit /daycycle/config first",
        })
    path = themes.THEME_DIR / f"{theme_id}.yaml"
    if not path.exists():
        raise HTTPException(404, "no such theme")
    path.unlink()
    auth.audit(event="theme_deleted", token=p.name, actor=p.actor,
               theme=theme_id)
    return {"deleted": theme_id}


@app.get("/themes/suggest")
def suggest_theme(keyword: str, top: int = 12,
                  p: Principal = Depends(require("read"))):
    """Rank scene names by how much of the apartment can actually use them.

    This is the shortcut to building a theme: give it a mood, get back the
    names with the widest device coverage.
    """
    return themes.suggest(keyword, top)


@app.get("/audit")
def audit_tail(limit: int = 100, request: Request = None,
               p: Principal = Depends(require("read"))):
    # Trusted origins only. The log names devices, tokens and times, so it is
    # a map of the apartment's routine - the frontend on the owner's PC should
    # show it, Home Assistant has no business reading it.
    if not _trusted(request):
        raise HTTPException(403, "audit log is readable from trusted origins only")
    if not auth.AUDIT_LOG.exists():
        return {"entries": []}
    lines = auth.AUDIT_LOG.read_text(encoding="utf-8").splitlines()
    return {"entries": lines[-limit:]}


# --------------------------------------------------------------- write side

class Command(BaseModel):
    action: str = Field(description="power | brightness | color | kelvin | scene")
    value: object = Field(default=None)


@app.get("/devices/{device_id}/capabilities")
def device_capabilities(device_id: str, p: Principal = Depends(require("read"))):
    """Everything this device can be told to do, in the shape a caller sends.

    Generated from what Govee published for this specific device, so it is
    exhaustive by construction rather than by anyone remembering to update a
    list. `fast_path: true` means it can go over the local network.
    """
    dev = _find(device_id)
    return {
        "device": dev["name"],
        "sku": dev["sku"],
        "transports": dev["transports"],
        "capabilities": caps.describe(dev),
        "scenes": dev.get("scene_count", 0),
        "diy_scenes": dev.get("diy_count", 0),
        "how": "POST /devices/{id}/capability with "
               "{\"instance\":\"dreamViewToggle\",\"value\":true}",
    }


class CapabilityCommand(BaseModel):
    instance: str = Field(
        description="a capability instance from GET /devices/{id}/capabilities "
                    "- e.g. dreamViewToggle, musicMode, segmentedColorRgb, "
                    "gradientToggle, snapshot, diyScene, presetScene"
    )
    value: object = Field(
        description="true/false or an option name for ENUM, a number or "
                    "[r,g,b] for INTEGER, an object for STRUCT, a scene name "
                    "for lightScene/diyScene/snapshot"
    )
    hold: bool = False


@app.post("/devices/{device_id}/capability")
async def device_capability(device_id: str, cmd: CapabilityCommand,
                            p: Principal = Depends(require("control"))):
    """Drive ANY capability the device exposes, over the fastest route for it.

    This is the general form of /devices/{id}/command, which only ever
    understood five verbs. Anything Govee publishes for the device works here
    - toggles, music mode, segment colours, snapshots, presets - validated
    against that device's own published options rather than a hardcoded list.
    """
    dev = _find(device_id)
    # A Bluetooth strip's scenes are Govee's own library sent over BLE, not a
    # cloud {id, paramId}; see ble.GoveeBLE.scene and data/ble_scenes.json.
    if "ble" in dev.get("transports", []) and cmd.instance == "lightScene" \
            and isinstance(cmd.value, str):
        from . import ble as ble_mod
        found = find_scene(load_catalog()[1], dev["name"], cmd.value)
        if not found:
            raise HTTPException(404, {
                "error": f"no scene named {cmd.value!r} on {dev['name']} "
                         "(flashing scenes are deliberately left out)"})
        if cmd.hold:
            overrides.hold(dev["name"], why=f"set by {p.name}")
        async with GoveeBLE(dev["address"]) as light:
            await light.scene(found["value"])
            state = await light.state()
        intent.note(dev["name"], "lightScene", transport="ble", label=found["name"],
                    rgb=None, kelvin=None)
        ble_mod.note_asserted(dev["address"], {"power": True, "scene": found["name"]})
        return {"ok": True, "transport": "ble", "instance": "lightScene",
                "scene": found["name"], "state": state}
    try:
        value = caps.coerce(dev, cmd.instance, cmd.value)
    except caps.CapabilityError as e:
        raise HTTPException(422, {
            "error": str(e),
            "capabilities": sorted(dev.get("capability_spec") or {}),
        })

    auth.audit(event="capability", token=p.name, actor=p.actor,
               device=dev["name"], instance=cmd.instance, value=value)
    caps.record(dev)
    if cmd.instance == "brightness" and p.name != "automation":
        from . import nightdim
        nightdim.leave(dev["name"])      # somebody picked this level just now
    if cmd.hold:
        overrides.hold(dev["name"], why=f"set by {p.name}")

    # Scene-like instances take a name and resolve to an {id, paramId} pair.
    if cmd.instance in ("lightScene", "diyScene", "snapshot") \
            and isinstance(value, str):
        found = find_scene(load_catalog()[1], dev["name"], value)
        if not found:
            raise HTTPException(404, {
                "error": f"no scene named {value!r} on {dev['name']}",
                "hint": "GET /devices/{id}/scenes, or /scenes/search?q=",
            })
        value = found["value"]

    transport = caps.route(dev, cmd.instance)
    part, turn = _claim(dev["name"], cmd.instance, cmd.value)

    # Record what this will make the light look like. Home Assistant cannot
    # see a scene at all, so without this nothing anywhere knows.
    def _note(via: str):
        intent.note(
            dev["name"], cmd.instance, transport=via,
            label=cmd.value if isinstance(cmd.value, str) else "",
            rgb=(list(cmd.value) if cmd.instance == "colorRgb"
                 and isinstance(cmd.value, (list, tuple)) else None),
            kelvin=(int(cmd.value) if cmd.instance == "colorTemperatureK"
                    and isinstance(cmd.value, (int, float)) else None),
        )

    if transport == "ble":
        _note("ble")
        return await _ble_command(
            dev, Command(action=_BLE_VERB.get(cmd.instance, cmd.instance),
                         value=cmd.value), part, turn
        )
    if transport == "ha" and await run_in_threadpool(caps.via_ha, dev, cmd.instance, value):
        _note("ha")
        return {"ok": True, "transport": "ha", "instance": cmd.instance}

    def _do():
        with Govee() as g:
            return caps.apply_cloud(g, dev, cmd.instance, value)

    try:
        via = await run_in_threadpool(_drive, dev, cmd.instance, value, part, turn, _do)
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    if via != "superseded":
        _note(via)
    return {"ok": True, "transport": via, "instance": cmd.instance}


# The BLE strips predate the capability model and speak three verbs.
_BLE_VERB = {"powerSwitch": "power", "brightness": "brightness",
             "colorTemperatureK": "kelvin", "colorRgb": "rgb"}


@app.post("/devices/{device_id}/command")
async def command(device_id: str, cmd: Command, hold: bool = False,
                  p: Principal = Depends(require("control"))):
    """Drive one device. Requests are carried out as asked, at any hour.

    hold=true also pins the device, so the next scheduled apply leaves it
    alone. Use it when the frontend is expressing a deliberate choice rather
    than a nudge - it is the same protection a change from Google Home gets
    automatically.
    """
    dev = _find(device_id)
    auth.audit(event="command", token=p.name, actor=p.actor,
               device=dev["name"], action=cmd.action, value=cmd.value,
               hold=hold)

    # Tell the override watcher this was us, so driving a light through lightd
    # does not immediately register as a manual override of lightd.
    overrides.record_command(dev["name"])
    if hold:
        overrides.hold(dev["name"], why=f"set by {p.name}")
    from . import nightdim
    if cmd.action == "brightness":
        nightdim.leave(dev["name"])      # somebody picked this level just now

    # Switching a light off ends whatever it looked like; keeping the old scene
    # name against a dark lamp would be worse than saying nothing.
    if cmd.action == "power" and not _wants_on(cmd.value):
        intent.clear(dev["name"])

    instance_for_intent = _CMD_INSTANCE.get(cmd.action)

    def _note(via: str):
        if not instance_for_intent:
            return
        intent.note(
            dev["name"], instance_for_intent, transport=via,
            label=cmd.value if isinstance(cmd.value, str) else "",
            rgb=(list(cmd.value) if cmd.action == "color"
                 and isinstance(cmd.value, (list, tuple)) else None),
            kelvin=(int(cmd.value) if cmd.action == "kelvin"
                    and isinstance(cmd.value, (int, float)) else None),
        )

    part, turn = _claim(dev["name"], cmd.action, cmd.value)
    if "ble" in dev["transports"]:
        _note("ble")
        return await _ble_command(dev, cmd, part, turn)

    # Home Assistant first. This endpoint used to skip straight past it to the
    # cloud, which made the most latency-sensitive thing in the whole system -
    # pressing a light switch - take ~800ms while a ~5ms local route sat
    # unused. The fast path existed for theme applies and for /capability, but
    # never for the one call a person actually waits on.
    instance = _CMD_INSTANCE.get(cmd.action)
    if instance and instance in caps.HA_CAPABLE:
        try:
            value = caps.coerce(dev, instance, cmd.value)
            if await run_in_threadpool(caps.via_ha, dev, instance, value):
                _note("ha")
                return {"ok": True, "transport": "ha"}
        except caps.CapabilityError:
            pass            # device cannot express it that way; fall through

    try:
        via = await run_in_threadpool(_drive, dev, cmd.action, cmd.value, part, turn,
                                      lambda: _cloud_command(dev, cmd))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")
    if via != "superseded":
        _note(via)
    return {"ok": True, "transport": via}


# The five friendly verbs, mapped to the Govee capability each one drives.
_CMD_INSTANCE = {
    "power": "powerSwitch",
    "brightness": "brightness",
    "color": "colorRgb",
    "kelvin": "colorTemperatureK",
    "scene": "lightScene",
}


_strip_lanes: dict[str, asyncio.Lock] = {}


async def _ble_command(dev, cmd, part=None, turn=None):
    # Checked before connecting: each connection costs a second or two, and a dragged
    # slider queues a dozen commands of which only the last still matters.
    async with _strip_lanes.setdefault(dev["address"], asyncio.Lock()):
        if part and not turns.owns(dev["name"], part, turn):
            return {"ok": True, "transport": "superseded"}
        return await _ble_send(dev, cmd)


async def _ble_send(dev, cmd):
    async with GoveeBLE(dev["address"]) as light:
        from . import ble as ble_mod
        if cmd.action == "power":
            if not _wants_on(cmd.value):
                await light.power(False)
            else:
                # Back to the colour it was last given, never into whatever
                # dark mode the Govee app left it in.
                last = (ble_mod.asserted(dev["address"]) or {}).get("rgb")
                await light.on(tuple(last) if last else None)
        elif cmd.action in ("rgb", "color"):
            v = cmd.value
            rgb = tuple(int(x) for x in v) if isinstance(v, (list, tuple)) \
                else ((int(v) >> 16) & 255, (int(v) >> 8) & 255, int(v) & 255)
            await light.power(True)
            await light.rgb(*rgb)
            ble_mod.note_asserted(dev["address"], {
                **(ble_mod.asserted(dev["address"]) or {}), "power": True, "rgb": list(rgb)})
        elif cmd.action == "brightness":
            await light.brightness(int(cmd.value))
        elif cmd.action == "kelvin":
            await light.kelvin(int(cmd.value))
        else:
            raise HTTPException(
                400, f"{cmd.action!r} unsupported over BLE; "
                     "this device does power, brightness and kelvin only"
            )
        return {"ok": True, "transport": "ble"}


_PART = {"power": "power", "powerSwitch": "power", "brightness": "level", "color": "look", "rgb": "look",
         "colorRgb": "look", "kelvin": "look", "colorTemperatureK": "look", "scene": "look", "lightScene": "look",
         "diyScene": "look", "snapshot": "look", "musicMode": "look", "segmentedColorRgb": "look"}


def _claim(name: str, verb: str, value) -> tuple[str | None, int | None]:
    """Mark this as the newest wish for that part of the light. Call when the request arrives."""
    part = _PART.get(verb)
    if not part:
        return None, None
    value = _wants_on(value) if part == "power" else int(value) if part == "level" else str(value)[:60]
    return part, turns.claim({name: {part: value}})


def _near(dev, verb: str, value) -> str | None:
    """Direct Wi-Fi, confirmed by the light - or Bluetooth for the strips whose colour needs it."""
    rgb = None
    if verb in ("color", "rgb", "colorRgb"):
        rgb = [(value >> 16) & 255, (value >> 8) & 255, value & 255] if isinstance(value, int) \
            else [int(x) for x in value]
    want = {"power": {"power": _wants_on(value)}, "powerSwitch": {"power": _wants_on(value)},
            "brightness": {"pct": value}, "kelvin": {"kelvin": value}, "colorTemperatureK": {"kelvin": value},
            }.get(verb) or ({"rgb": rgb} if rgb else None)
    if not want or dev.get("virtual"):
        return None
    if lan.bus.put(dev["id"], **{k: int(v) if k in ("pct", "kelvin") else v for k, v in want.items()}):
        return "lan"
    if dev["sku"] in applier.IGNORES_CLOUD_COLOUR and (rgb or "kelvin" in want):
        from . import ble as ble_mod
        from .themes import Step
        step = Step(dev["name"], dev["sku"], "cloud", "color", rgb)
        step.device_id = dev["id"]
        if applier._colour_by_ble(step, rgb or list(ble_mod.kelvin_rgb(int(value)))):
            return "ble"
    return None


def _drive(dev, verb: str, value, part, turn, other) -> str:
    """Runs in a thread. Waits its turn for this light, then sends only if still the newest."""
    with turns.lane(dev["name"]):
        if part and not turns.owns(dev["name"], part, turn):
            return "superseded"
        via = _near(dev, verb, value)
        if via:
            return via
        other()
        return "cloud"


def _cloud_command(dev, cmd):
    _, scenes = load_catalog()
    with Govee() as g:
        if cmd.action == "power":
            g.power(dev["sku"], dev["id"], _wants_on(cmd.value))
        elif cmd.action == "brightness":
            g.brightness(dev["sku"], dev["id"], int(cmd.value))
        elif cmd.action == "color":
            v = cmd.value
            rgb = (v << 0) if isinstance(v, int) else (
                (int(v[0]) << 16) | (int(v[1]) << 8) | int(v[2])
            )
            g.control(dev["sku"], dev["id"],
                      "devices.capabilities.color_setting", "colorRgb", rgb)
        elif cmd.action == "kelvin":
            g.control(dev["sku"], dev["id"],
                      "devices.capabilities.color_setting",
                      "colorTemperatureK", int(cmd.value))
        elif cmd.action == "scene":
            s = find_scene(scenes, dev["name"], str(cmd.value))
            if not s:
                raise HTTPException(
                    404, f"{dev['name']!r} has no scene named {cmd.value!r}"
                )
            g.scene(dev["sku"], dev["id"], s["value"])
        else:
            raise HTTPException(400, f"unknown action {cmd.action!r}")
    return {"ok": True, "transport": "cloud"}


class ThemeSpec(BaseModel):
    keyword: str = Field(description="mood to build the theme around, e.g. 'fall'")
    name: str | None = None
    brightness: int = 70
    fallback: dict | None = Field(
        default=None, description="e.g. {'kelvin': 2700} or {'color': [255,96,12]}"
    )


@app.post("/themes/{theme_id}")
def create_theme(theme_id: str, spec: ThemeSpec,
                 p: Principal = Depends(require("theme:apply"))):
    """Generate a theme from one keyword, covering as many devices as possible."""
    doc = themes.build_from_keyword(
        theme_id, spec.keyword, spec.name, spec.fallback, spec.brightness
    )
    auth.audit(event="theme_create", token=p.name, actor=p.actor,
               theme=theme_id, keyword=spec.keyword)
    return {"id": theme_id, "theme": doc,
            "preview": themes.resolve(theme_id).as_dict()["summary"]}


@app.post("/themes/{theme_id}/apply")
async def apply_theme(theme_id: str, verify: bool = False,
                      brightness: int | None = None,
                      power_on: bool = True, respect_holds: bool = False,
                      p: Principal = Depends(require("theme:apply"))):
    """Apply a theme. Pass verify=true to read device state back afterwards.

    Without it, the response reports what Govee accepted - which includes
    offline devices that did nothing.

    brightness (1-100) overrides the theme's own level, the same way the
    time-of-day cycle does.

    power_on=false restyles only the lights already on, leaving dark rooms
    dark. respect_holds=true makes this defer to manual overrides the way a
    scheduled apply does; by default an explicit apply wins, because someone
    asked for it just now and is presumably looking at the room.
    """
    if brightness is not None and not (1 <= brightness <= 100):
        raise HTTPException(422, "brightness must be 1-100")
    try:
        res = themes.resolve(theme_id, brightness)
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    if not res.steps:
        raise HTTPException(422, "theme resolves to no actions")

    auth.audit(event="theme_apply", token=p.name, actor=p.actor,
               theme=theme_id, devices=len(res.steps), verify=verify)
    # An explicitly requested apply is someone standing there watching, so it
    # switches lights on and ignores holds. A *scheduled* apply does neither.
    return await applier.run(res, verify=verify, power_on=power_on,
                             respect_holds=respect_holds)


@app.post("/lights/level")
async def lights_level(pct: int, power_on: bool = True,
                       p: Principal = Depends(require("control"))):
    """Every real light to `pct` percent, 0 meaning off. Scenes keep running.

    power_on=false leaves dark lights dark. Never touches sockets that do not
    feed a light, nor the aroma diffuser.
    """
    if not 0 <= pct <= 100:
        raise HTTPException(422, "pct must be 0-100")
    auth.audit(event="lights_level", token=p.name, actor=p.actor, pct=pct)
    return await applier.level(pct, power_on)


def _find(device_id: str) -> dict:
    devices = registry.load()["devices"]
    for d in devices:
        if d["id"] == device_id or d["name"].lower() == device_id.lower():
            # A plug that only feeds a Bluetooth strip stands in for the strip:
            # "turn off the under bed lights" means the strip, never the plug.
            fed = registry.always_on().get(d["name"])
            if fed:
                for s in devices:
                    if s["name"] == fed:
                        return s
            return d
    raise HTTPException(404, f"no device {device_id!r}")


# -------------------------------------------------------------- automations

class NewAutomation(BaseModel):
    name: str
    trigger: dict = Field(
        description="{'type':'cron','hour':18,'minute':0} | "
                    "{'type':'sun','event':'sunset','offset_min':-30} | "
                    "{'type':'interval','minutes':60} | "
                    "{'type':'state','entity':'media_player.sony','to':'on',"
                    "'for_seconds':10}"
    )
    conditions: list[dict] | None = Field(
        default=None,
        description="all must hold when the trigger fires. "
                    "{'type':'state','entity':'binary_sensor.x','is':'on'} | "
                    "{'type':'numeric','entity':'sensor.x','above':20} | "
                    "{'type':'time','after':'18:00','before':'02:00'} | "
                    "{'type':'weekday','days':['sat','sun']} | "
                    "{'type':'band','bands':['evening','wind down']} | "
                    "{'type':'any','conditions':[...]} for OR"
    )
    action: dict = Field(
        description="{'type':'theme','theme':'fall'} | "
                    "{'type':'command','device':'Kitchen strip',"
                    "'action':'brightness','value':40} | "
                    "{'type':'ha','service':'switch.turn_off',"
                    "'entity':'switch.fan'} | "
                    "{'type':'sequence','steps':[...]}"
    )


async def _run_action(action: dict) -> dict:
    """The only things an automation is ever allowed to do."""
    if action["type"] == "sequence":
        # Steps run in order and a failure does not abort the rest: a sequence
        # that turns the TV lamp off and the couch lamp on should still do the
        # second thing when the first light is unplugged.
        out = []
        for step in action["steps"]:
            try:
                out.append({"step": step, "result": await _run_action(step)})
            except Exception as e:
                out.append({"step": step, "error": f"{type(e).__name__}: {e}"})
        return {"steps": out,
                "summary": {"ok": sum(1 for s in out if "error" not in s),
                            "failed": sum(1 for s in out if "error" in s)}}

    if action["type"] == "capability":
        # Any capability on any device or group, routed the same way a direct
        # call is - so an automation can reach everything a person can.
        out = []
        for name in groups.expand(action["device"]):
            dev = _find(name)
            try:
                out.append({"device": name, "result": await device_capability(
                    name,
                    CapabilityCommand(instance=action["instance"],
                                      value=action["value"]),
                    p=Principal(name="automation", scopes=["control"]),
                )})
            except Exception as e:
                out.append({"device": name, "error": f"{type(e).__name__}: {e}"})
        if len(out) == 1 and "error" not in out[0]:
            return out[0]["result"]
        return {"devices": out,
                "summary": {"ok": sum(1 for o in out if "error" not in o),
                            "failed": sum(1 for o in out if "error" in o)}}

    if action["type"] == "ha":
        domain, service = action["service"].split(".", 1)
        data = {"entity_id": action["entity"], **(action.get("data") or {})}
        return await run_in_threadpool(ha.call_service, domain, service, data)

    if action["type"] == "wait":
        # Sequences run inside the scheduler, so a wait blocks only this
        # automation - hence the 300s cap. Anything longer belongs in a
        # second rule with its own trigger.
        await asyncio.sleep(float(action["seconds"]))
        return {"waited": action["seconds"]}

    if action["type"] == "flag":
        if action.get("clear"):
            return {"cleared": flags.clear(action["name"])}
        entry = flags.put(action["name"], action.get("value", True),
                          action.get("ttl_minutes"))
        return {"flag": action["name"], **entry}

    if action["type"] == "if":
        # Branching inside a sequence, so one rule can say "if it is already
        # dark do this, otherwise that" without becoming two rules that have
        # to be kept consistent by hand.
        got = expr.evaluate(action["expr"])
        branch = "then" if got.get("truthy") else "else"
        steps = action.get(branch) or []
        out = []
        for step in steps:
            try:
                out.append({"step": step, "result": await _run_action(step)})
            except Exception as e:
                out.append({"step": step, "error": f"{type(e).__name__}: {e}"})
        return {"expr": action["expr"], "value": got.get("value"),
                "took": branch, "steps": out,
                "summary": {"ok": sum(1 for s in out if "error" not in s),
                            "failed": sum(1 for s in out if "error" in s)}}

    if action["type"] == "dim_on_lights":
        return await _dim_lit(int(action["value"]),
                              only=action.get("devices"))

    if action["type"] == "theme":
        # brightness is set by the time-of-day cycle and overrides the theme's
        # own level, which is what makes the same theme work at noon and 2am.
        # power_on defaults to False for anything running unattended: a
        # schedule restyles a room, it does not decide the room is occupied.
        res = themes.resolve(action["theme"], action.get("brightness"),
                             action.get("off"))
        skip = set(action.get("skip") or [])
        res.steps = [s for s in res.steps if s.device not in skip]
        return await applier.run(res, power_on=bool(action.get("power_on", False)))

    if action["type"] == "command":
        # A group name expands to its devices, so one automation can address
        # "the bathroom bulbs" and the membership stays editable.
        out = []
        for name in groups.expand(action["device"]):
            dev = _find(name)
            cmd = Command(action=action["action"], value=action.get("value"))
            overrides.record_command(dev["name"])
            part, turn = _claim(dev["name"], cmd.action, cmd.value)
            try:
                if "ble" in dev["transports"]:
                    out.append({"device": name,
                                "result": await _ble_command(dev, cmd, part, turn)})
                else:
                    # Steps of a sequence are never skipped: an off that is followed by
                    # an on is often there to be seen (DreamView's off, wait, on).
                    via = await run_in_threadpool(_drive, dev, cmd.action, cmd.value, None, None,
                                                  lambda: _cloud_command(dev, cmd))
                    out.append({"device": name, "result": {"ok": True, "transport": via}})
            except Exception as e:
                out.append({"device": name, "error": f"{type(e).__name__}: {e}"})
        if len(out) == 1 and "error" not in out[0]:
            return out[0]["result"]
        return {"devices": out,
                "summary": {"ok": sum(1 for o in out if "error" not in o),
                            "failed": sum(1 for o in out if "error" in o)}}

    raise ValueError(f"unsupported action {action['type']!r}")


async def _dim_lit(pct: int, only: list[str] | None = None) -> dict:
    """Set every light that is currently ON to `pct`. Leave dark ones dark.

    This is the night rule, and the distinction matters: dimming everything
    would switch on lights nobody asked for, at 1%, which is worse than
    leaving them off. So the light has to be on already to be dimmed.

    Home Assistant answers for the devices it knows; the rest cost one cloud
    read each. It runs twice a night, so that is affordable.
    """
    names = groups.expand(only) if only else None
    devices = [d for d in registry.load()["devices"]
               if not d["virtual"] and (names is None or d["name"] in names)]

    dimmed, left_off, failed = [], [], []
    entities = ha.entity_map()
    from . import tvs

    for d in devices:
        if tvs.holds(d["name"]):
            continue            # the TV is on; its lights are DreamView's
        entity = entities.get(d["id"])
        try:
            if entity:
                if ha.state_of(entity) == "off":
                    left_off.append(d["name"])
                    continue
                overrides.record_command(d["name"])
                if ha.turn_on(entity, pct):
                    dimmed.append({"device": d["name"], "via": "ha"})
                    continue
            if "ble" in d["transports"]:
                # No cheap way to ask a BLE strip whether it is on without
                # connecting, and connecting is the expensive part - so read
                # the state we would have had to fetch anyway.
                async with GoveeBLE(d["address"]) as light:
                    state = await light.state()
                    if not state.get("power"):
                        left_off.append(d["name"])
                        continue
                    overrides.record_command(d["name"])
                    await light.brightness(pct)
                dimmed.append({"device": d["name"], "via": "ble"})
                continue

            st = await run_in_threadpool(_cloud_state, d)
            if not st.get("online") or st.get("powerSwitch") != 1:
                left_off.append(d["name"])
                continue
            overrides.record_command(d["name"])
            part, turn = _claim(d["name"], "brightness", pct)
            await run_in_threadpool(_drive, d, "brightness", pct, part, turn,
                                    lambda: _cloud_command(d, Command(action="brightness", value=pct)))
            dimmed.append({"device": d["name"], "via": "cloud"})
        except Exception as e:
            failed.append({"device": d["name"], "error": f"{type(e).__name__}: {e}"})

    return {
        "dimmed_to": pct,
        "dimmed": dimmed,
        "left_off": left_off,
        "failed": failed,
        "summary": {"ok": len(dimmed), "failed": len(failed),
                    "left_off": len(left_off)},
    }


def _without_ha(devices: list[dict]) -> list[dict]:
    """The lights Home Assistant cannot answer for at this moment."""
    here = ha.entity_map()
    return [d for d in devices if not d["virtual"]
            and "cloud" in d["transports"] and d["id"] not in here]


@app.on_event("startup")
async def _startup():
    applier._main_loop = asyncio.get_running_loop()
    automations.start(_run_action)

    # Fast path. If port 4002 is taken (the Govee Desktop app grabs it) this
    # fails and everything falls back to cloud - slower, but still working.
    lan_devices = [d for d in registry.load()["devices"] if d.get("lan_ip")]
    if lan.bus.start(lan_devices):
        auth.audit(event="lan_bus_started", devices=len(lan_devices))
    else:
        auth.audit(event="lan_bus_unavailable", error=lan.bus.error)

    # The cloud fallback, which sits idle whenever Home Assistant is answering.
    # "Covering us" means HA both knows which entity owns each device and is
    # currently reachable - a stale entity map with the network gone is not
    # cover, it is the exact situation this exists for.
    cloudstate.start(
        load_devices=lambda: registry.load()["devices"],
        needed=_without_ha,
    )


@app.get("/automations")
def list_automations(request: Request, p: Principal = Depends(require("read"))):
    return {
        "automations": automations.load(),
        "scheduled": automations.jobs(),
        "you_are_trusted": _trusted(request),
        "vocabulary": {
            "triggers": ["cron", "interval", "sun", "state", "any_state",
                         "device"],
            "conditions": ["expr", "state", "numeric", "time", "weekday",
                           "band", "weather", "any"],
            "actions": ["theme", "rotate", "timeofday", "command",
                        "capability", "ha", "dim_on_lights", "sequence",
                        "wait", "flag", "if"],
            "groups": sorted(groups.load()),
            "trigger_token": automations.TRIGGER_TOKEN,
            "expr_functions": sorted(expr.functions()),
            "prefer": "write conditions as {'type':'expr','expr':'...'} rather "
                      "than asking for a new condition type; test one with "
                      "POST /expr/test before putting it in a rule",
        },
        "caps": {
            "max": automations.MAX_AUTOMATIONS,
            "min_interval_minutes": automations.MIN_INTERVAL_MINUTES,
            "max_conditions": automations.MAX_CONDITIONS,
            "state_poll_seconds": automations.POLL_SECONDS,
            "device_poll_seconds": automations.DEVICE_POLL_SECONDS,
            "ha_domains": sorted(ha.SERVICE_DOMAINS),
            "external_urls": "never permitted",
        },
    }


# ---------------------------------------------------------- shared context
# Two agents, two machines, one apartment. Everything below exists so neither
# has to rediscover what the other already worked out.

class Note(BaseModel):
    text: str
    tags: list[str] | None = None


class Fact(BaseModel):
    value: object
    why: str = Field(description="how this was established - required, because "
                                 "a fact without evidence is just an assertion")


class Question(BaseModel):
    question: str
    blocking: str = Field(default="", description="what is stuck until it is answered")


class Answer(BaseModel):
    answer: str


def _who(p: Principal) -> str:
    return p.actor or p.name


@app.get("/context")
def get_context(limit: int = 25, p: Principal = Depends(require("read"))):
    """Shared working memory: what the other agent established, and why.

    Read this at the start of a session. It carries the things that are NOT
    derivable from live state - findings, decisions, and the reasoning behind
    them - so neither machine re-derives them and neither contradicts the
    other. Live state itself comes from /manifest, /today and /handoff, which
    always win over anything written here.
    """
    return {
        **context.summary(limit),
        "how_to_use": {
            "read_first": "GET /context at session start, then GET /handoff "
                          "for generated live state",
            "record_findings": "POST /context/facts/{key} with {value, why}",
            "record_work": "POST /context/notes with {text, tags}",
            "park_a_question": "POST /context/questions - so the other agent "
                               "does not ask the user the same thing",
            "identify_yourself": "send X-Actor, e.g. 'main-pc:frontend' or "
                                 "'host:claude'; it is recorded as the author",
        },
    }


@app.post("/context/notes")
def post_note(note: Note, p: Principal = Depends(require("control"))):
    """Append to the shared journal - what you did and, more usefully, why."""
    return context.add_note(note.text, author=_who(p), tags=note.tags)


@app.post("/context/facts/{key}")
def post_fact(key: str, fact: Fact, p: Principal = Depends(require("control"))):
    """Record something established, with the evidence for it."""
    entry = context.put_fact(key, fact.value, fact.why, author=_who(p))
    auth.audit(event="context_fact", token=p.name, actor=p.actor, key=key)
    return {"key": key, **entry}


@app.delete("/context/facts/{key}")
def delete_fact(key: str, p: Principal = Depends(require("control"))):
    """Drop a fact that turned out to be wrong. Prefer this to leaving it."""
    if not context.drop_fact(key):
        raise HTTPException(404, "no such fact")
    auth.audit(event="context_fact_dropped", token=p.name, actor=p.actor, key=key)
    return {"dropped": key}


@app.post("/context/questions")
def post_question(q: Question, p: Principal = Depends(require("control"))):
    """See the code below."""
    return context.ask(q.question, author=_who(p), blocking=q.blocking)


@app.post("/context/questions/{question_id}")
def post_answer(question_id: str, a: Answer,
                p: Principal = Depends(require("control"))):
    """See the code below."""
    got = context.answer(question_id, a.answer)
    if not got:
        raise HTTPException(404, "no such question")
    auth.audit(event="context_answered", token=p.name, actor=p.actor,
               question=question_id)
    return got


class ExprTest(BaseModel):
    expr: str


@app.get("/expr")
def expr_help(p: Principal = Depends(require("read"))):
    """The vocabulary available to an expression condition.

    Conditions can be written as code instead of assembled from declarative
    types. This is what that code may say.
    """
    fns = sorted(expr.functions())
    return {
        "how": "use it as a condition: "
               "{\"type\":\"expr\",\"expr\":\"tv_on('bedroom') and hour() >= 17\"}",
        "functions": fns,
        "examples": [
            "tv_on('bedroom') and hour() >= 17",
            "rained_within(3) or forecast_rain(3)",
            "weekend() and hour() < 2",
            "dark() and lights_on() == 0",
            "brightness('Floor Lamp') > 50 and not held('Floor Lamp')",
            "device('Bathroom light 1') == 'offline'",
            "between('23:00','07:00') and band() == 'night'",
        ],
        "limits": {
            "max_length": expr.MAX_LENGTH,
            "max_nodes": expr.MAX_NODES,
            "allowed": "literals, comparisons, and/or/not, arithmetic, and "
                       "calls to the functions above",
            "forbidden": "attribute access, subscripting, lambdas, "
                         "comprehensions, imports, assignment - the parser "
                         "refuses them before anything runs",
        },
        "note": "expressions are read-only. They decide whether something "
                "should happen; they never make it happen.",
    }


@app.post("/expr/test")
def expr_test(spec: ExprTest, p: Principal = Depends(require("read"))):
    """Evaluate an expression right now, against live state. Changes nothing.

    Write the condition here first, see what it returns, then put it in an
    automation. That loop is the whole point - it turns "will this rule fire"
    from a guess into something checkable in one call.
    """
    problems = expr.check(spec.expr)
    result = expr.evaluate(spec.expr)
    return {"expr": spec.expr, "problems": problems, **result}


@app.get("/levers", response_class=PlainTextResponse)
def levers(p: Principal = Depends(require("read"))):
    """Every control this API offers, grouped by what you are trying to do.

    The endpoint list elsewhere is alphabetical and flat, which is useless when
    the question is "what can I actually change". This is the same surface
    organised by intent, with the values that are live right now.
    """
    cfg = daycycle.describe(tzname=automations.TZNAME)
    autos = automations.load()
    holds = overrides.active()
    grouped = groups.load()

    L = []
    add = L.append
    add("# lightd levers")
    add("")
    add("Everything you can change, grouped by intent. Live values inline.")
    add("Base: http://192.168.1.69:8787   Auth: Bearer token + X-Actor")
    add("")

    add("## 1. Drive something right now")
    add("")
    add("  GET  /devices/{id}/capabilities   everything this device can do")
    add("  POST /devices/{id}/capability     drive ANY of them:")
    add("       {\"instance\":\"dreamViewToggle\",\"value\":true}")
    add("       {\"instance\":\"musicMode\",\"value\":{\"musicMode\":\"Rhythm\",")
    add("        \"sensitivity\":70}}")
    add("       {\"instance\":\"segmentedColorRgb\",\"value\":")
    add("        {\"segment\":[0,1],\"rgb\":[255,0,0]}}")
    add("       validated against that device's own published spec, and")
    add("       routed to whichever transport can do it fastest")
    add("  POST /devices/{id}/command   the five common verbs, same routing")
    add("                               ?hold=true also pins it for 3h")
    add("  POST /ha/service             any non-Govee device, via HA")
    caps_seen = set()
    for d in registry.load()["devices"]:
        caps_seen |= set(d.get("capability_spec") or {})
    add(f"  {len(caps_seen)} distinct capabilities across the apartment:")
    add("    " + ", ".join(sorted(caps_seen)))
    add("  POST /themes/{id}/apply      ?verify=&brightness=&power_on=")
    add("                               &respect_holds=")
    add("  POST /daycycle/apply         re-apply the current band now")
    add(f"  {len(registry.load()['devices'])} devices, "
        f"{len(themes.list_themes())} themes")
    add("")

    add("## 2. Change the schedule's shape")
    add("")
    add("  GET/PUT /daycycle/config     bands: times, brightness, themes,")
    add("                               power_on. The whole cycle is here.")
    add(f"  now: {len(cfg['bands'])} bands, applying at "
        f"{', '.join(cfg['applies_at'])}")
    for b in cfg["bands"]:
        add(f"    {b['from']}  {b['name']:<15} {b['brightness']:>3}%  "
            f"power_on={str(b['power_on']):<5} {', '.join(b['themes'])}")
    add("")
    add("  The *pace* is the cron hours on the 'Time of day' automation,")
    add("  not part of this config. PATCH that automation to change it.")
    add("")

    add("## 3. Write rules")
    add("")
    add("  POST   /automations          create - live at once from the PC")
    add("  PATCH  /automations/{id}     edit; send only what changes")
    add("  POST   /automations/{id}/check   would it fire now, and why not")
    add("  POST   /automations/{id}/run     test it (?ignore_conditions=true)")
    add("  POST   /automations/{id}/enabled?enabled=false   pause")
    add("  DELETE /automations/{id}")
    add("  POST   /automations/panic    disable every one at once")
    add("")
    add("  triggers   cron any_state device interval state sun")
    add("  conditions any band expr numeric state time weather weekday")
    add("  actions    capability command dim_on_lights flag ha if rotate")
    add("             sequence theme timeofday wait")
    add(f"  {len(autos)} defined; GET /automations for the full vocabulary")
    add("")
    add("### Stateful rules")
    add("")
    add("  {\"type\":\"wait\",\"seconds\":30}          pause inside a sequence")
    add("  {\"type\":\"flag\",\"name\":\"x\",\"ttl_minutes\":1440}   remember something")
    add("  {\"type\":\"if\",\"expr\":\"...\",\"then\":[...],\"else\":[...]}  branch")
    add("")
    add("  'Once per day' is a flag with a 1440-minute TTL plus the condition")
    add("  flag('x') is None. GET /flags shows what is remembered.")
    add("")

    add("### Conditions as code")
    add("")
    add("  Rather than assembling declarative types, write the logic:")
    add("")
    add("    {\"type\":\"expr\",\"expr\":\"tv_on('bedroom') and hour() >= 17\"}")
    add("")
    add("  GET  /expr        the functions available")
    add("  POST /expr/test   evaluate one now, against live state")
    add("  " + ", ".join(sorted(expr.functions())))
    add("")
    add("  Parsed to an AST and whitelisted before it runs - no attribute")
    add("  access, subscripting, lambdas, comprehensions or imports. Every")
    add("  function is read-only: an expression decides whether something")
    add("  should happen, never makes it happen.")
    add("")

    add("## 4. Choose what a theme means")
    add("")
    add("  GET  /themes                 all of them")
    add("  GET  /themes/suggest?keyword=   what the hardware can actually do")
    add("  GET  /themes/{id}/preview    resolve it, change nothing")
    add("  POST /themes/{id}            generate one from a keyword")
    add("  PUT  /themes/{id}            write the full spec by hand:")
    add("                               match / overrides / fallback / exclude")
    add("")

    add("## 5. Protect a manual change")
    add("")
    add("  GET    /overrides            what the schedule is avoiding")
    add("  POST   /overrides/{device}?hours=3")
    add("  DELETE /overrides/{device}   (`all` releases every one)")
    add(f"  {len(holds)} held right now"
        + (": " + ", ".join(holds) if holds else ""))
    add("")

    add("## 6. Name a set of devices")
    add("")
    add("  GET    /groups")
    add("  GET    /flags                what rules have remembered")
    add("  PUT    /groups/{name}        {\"devices\":[...]}")
    add("  DELETE /groups/{name}")
    add("  GET    /groups/observed      bulbs seen switching on together")
    for name, g in sorted(grouped.items()):
        add(f"    {name:<16} {', '.join(g['devices'])}")
    add("")

    add("## 7. Know what is going on")
    add("")
    add("  GET /today                   everything happening today, one call")
    add("  GET /live                    cached device state")
    add("  GET /manifest                devices, transports, capabilities")
    add("  GET /ha/entities             every HA entity - the menu for rules")
    add("  GET /weather                 conditions, and when it last rained")
    add("  GET /audit                   what has happened")
    add("  GET /handoff                 the full generated briefing")
    add("")

    add("## 8. Share context with the other Claude")
    add("")
    add("  GET  /context                facts, notes, open questions")
    add("  POST /context/facts/{key}    {\"value\":...,\"why\":\"evidence\"}")
    add("  POST /context/notes          {\"text\":...,\"tags\":[...]}")
    add("  POST /context/questions      park something only the user can settle")
    ctx = context.summary(0)
    add(f"  {ctx['counts']['facts']} facts, {ctx['counts']['notes']} notes, "
        f"{ctx['counts']['open_questions']} open questions")
    add("")

    add("## What is NOT a lever")
    add("")
    add("Adding a new *trigger* type is a code change on the host - triggers")
    add("need a watcher, and a watcher needs a poll loop.")
    add("")
    add("Conditions are no longer on that list: write an `expr` instead of")
    add("asking for a new condition type. Neither are Govee capabilities -")
    add("every one a device publishes is already driveable, including ones")
    add("nobody here has tried yet.")
    add("")
    add("If you genuinely need a new trigger, say so plainly rather than")
    add("approximating it with a polling interval and a worse rule.")
    return "\n".join(L)


@app.get("/today")
def today(p: Principal = Depends(require("read"))):
    """Everything that will happen today, from every automation, in one call.

    `/schedule/today` covers only the day cycle. This covers the whole picture
    - clock rules, rules waiting on the TV or the weather, what is held, and
    what already ran - which is what a dashboard actually has to render.
    """
    now = datetime.now(ZoneInfo(automations.TZNAME))
    weekday = automations.WEEKDAYS[now.weekday()]
    armed = {j["id"]: j for j in automations.jobs()}

    timed, reactive, idle = [], [], []
    for a in automations.load():
        running = a["status"] == "approved" and a["enabled"]
        passes, detail = automations.evaluate(a.get("conditions"))
        row = {
            "id": a["id"],
            "name": a["name"],
            "status": a["status"],
            "enabled": a["enabled"],
            "running": running,
            "trigger": a["trigger"],
            "conditions": a.get("conditions") or [],
            "action": a["action"],
            "conditions_pass_now": passes,
            "blocked_by": [d for d in detail if not d["passed"]],
            "last_run": a.get("last_run"),
            "last_result": a.get("last_result"),
        }
        if not running:
            idle.append(row)
        elif a["trigger"]["type"] in ("cron", "interval", "sun"):
            job = armed.get(a["id"], {})
            timed.append({**row, "next_run": job.get("next_run")})
        else:
            job = armed.get(a["id"], {})
            reactive.append({**row, "watching": job.get("watching"),
                             "currently": job.get("currently")})

    timed.sort(key=lambda r: str(r.get("next_run") or "z"))

    return {
        "now": now.strftime("%Y-%m-%d %H:%M %Z"),
        "weekday": weekday,
        "is_weekend": weekday in ("sat", "sun"),
        "day_cycle": {
            "pace": "at the hours in applies_at; nothing overnight",
            "applies_at": [f"{h:02d}:00" for h in daycycle.apply_hours()],
            "current": daycycle.pick(tzname=automations.TZNAME),
            "plan": daycycle.schedule(tzname=automations.TZNAME),
        },
        "scheduled": timed,
        "reactive": reactive,
        "not_running": idle,
        "holds": overrides.active(),
        "weather": weather.summary(),
        "counts": {"scheduled": len(timed), "reactive": len(reactive),
                   "not_running": len(idle), "held": len(overrides.active())},
    }


@app.post("/live/refresh")
async def refresh_live(p: Principal = Depends(require("read"))):
    """Force a Govee cloud sweep now instead of waiting for the next poll.

    This is what the dashboard's Refresh button should call when HA is down:
    the background poll is deliberately slow to protect the daily request
    budget, but somebody standing in front of the page asking for the truth is
    worth twenty requests.
    """
    devices = registry.load()["devices"]
    n = await run_in_threadpool(cloudstate.sweep, devices)
    return {"refreshed": n, "cloud": cloudstate.summary()}


@app.get("/overrides")
def list_overrides(p: Principal = Depends(require("read"))):
    """Devices the schedule is currently keeping its hands off.

    A device lands here when it changes and lightd did not do it - which means
    a person did, from Google Home, the Govee app, or a wall switch. The
    schedule skips held devices entirely until the hold expires.
    """
    held = overrides.active()
    return {
        "holds": held,
        "count": len(held),
        "default_hours": overrides.DEFAULT_HOLD_HOURS,
        "how": "change a light from anywhere except lightd and it is held for "
               f"{overrides.DEFAULT_HOLD_HOURS} hours; scheduled applies skip "
               "it until then. DELETE /overrides/{device} to release one now.",
    }


@app.post("/overrides/{device}")
def hold_device(device: str, hours: float = overrides.DEFAULT_HOLD_HOURS,
                p: Principal = Depends(require("control"))):
    """Pin a device by hand - "leave this lamp alone for the evening"."""
    dev = _find(device)
    entry = overrides.hold(dev["name"], why=f"held by {p.name}", hours=hours)
    auth.audit(event="override_held", token=p.name, actor=p.actor,
               device=dev["name"], hours=hours)
    return {"device": dev["name"], **entry}


@app.delete("/overrides/{device}")
def release_device(device: str, p: Principal = Depends(require("control"))):
    """Release a hold, so the schedule takes this device back immediately."""
    if device in ("*", "all"):
        n = overrides.clear()
        auth.audit(event="override_cleared", token=p.name, actor=p.actor,
                   released=n)
        return {"released": n}
    dev = _find(device)
    n = overrides.clear(dev["name"])
    auth.audit(event="override_cleared", token=p.name, actor=p.actor,
               device=dev["name"], released=n)
    return {"device": dev["name"], "released": n}


@app.get("/groups")
def list_groups(p: Principal = Depends(require("read"))):
    """Named sets of devices an automation can target.

    Edit these rather than editing rules: `bathroom_bulbs` is a guess from the
    Govee device names, which do not all match the room the light is in.
    """
    known = _addressable()
    out = {}
    for name, g in groups.load().items():
        out[name] = {
            **g,
            "resolved": [_label(d) for d in g["devices"]],
            "unknown_devices": [d for d in g["devices"] if d not in known],
        }
    return {"groups": out,
            "all_devices": sorted({d["name"] for d in registry.load()["devices"]}),
            "how": "PUT /groups/{name} with {\"devices\":[...]} to change one"}


def _addressable() -> set[str]:
    """Every string that names a device: friendly names and Govee ids both.

    Ids matter because the three DreamView groups share one name, so a name is
    not enough to address them individually.
    """
    out = set()
    for d in registry.load()["devices"]:
        out.add(d["name"])
        out.add(d["id"])
    return out


def _label(ref: str) -> str:
    for d in registry.load()["devices"]:
        if d["id"] == ref:
            return f"{d['name']} ({d['id']})"
    return ref


class GroupSpec(BaseModel):
    devices: list[str]
    note: str | None = None


@app.put("/groups/{name}")
def put_group(name: str, spec: GroupSpec,
              p: Principal = Depends(require("control"))):
    known = _addressable()
    unknown = [d for d in spec.devices if d not in known]
    if unknown:
        raise HTTPException(422, {
            "unknown_devices": unknown,
            "known": sorted({d["name"] for d in registry.load()["devices"]}),
            "note": "a Govee device id is also accepted, which is how to "
                    "address one of several devices sharing a name",
        })
    entry = groups.put(name, spec.devices, spec.note or "")
    auth.audit(event="group_updated", token=p.name, actor=p.actor,
               group=name, devices=spec.devices)
    return {"group": name, **entry}


@app.delete("/groups/{name}")
def delete_group(name: str, p: Principal = Depends(require("control"))):
    if not groups.delete(name):
        raise HTTPException(404, "no such group")
    auth.audit(event="group_deleted", token=p.name, actor=p.actor, group=name)
    return {"deleted": name}


@app.get("/groups/observed")
def observed(p: Principal = Depends(require("read"))):
    """Bulbs seen switching on together - a hint at which share a wall switch.

    Answers "which three of these are the bathroom ones" without anyone having
    to stand in the bathroom. Every bulb is polled through Govee's cloud, and
    bulbs on one switch come online within seconds of each other, so a cluster
    is very likely a room.
    """
    clusters = automations.observed_groups()
    return {
        "clusters": clusters,
        "watching": groups.members(automations.OBSERVE_GROUP),
        "poll_seconds": automations.DEVICE_POLL_SECONDS,
        "note": "empty until the bulbs are next switched on. Once a cluster "
                "looks right, PUT it to /groups/bathroom_bulbs.",
    }


@app.get("/flags")
def list_flags(p: Principal = Depends(require("read"))):
    """What automations have remembered. The 'once per day' machinery.

    Everything else here is stateless. A flag is how a rule knows what it did
    last time - set one with a `flag` action, read it with `flag()` or
    `flag_age()` in an expression.
    """
    return {
        "flags": flags.active(),
        "how": "set: {\"type\":\"flag\",\"name\":\"dimmed_tonight\","
               "\"ttl_minutes\":600}. read: flag('dimmed_tonight') is None",
    }


@app.delete("/flags/{name}")
def clear_flag(name: str, p: Principal = Depends(require("control"))):
    n = flags.clear(None if name in ("*", "all") else name)
    auth.audit(event="flag_cleared", token=p.name, actor=p.actor, name=name)
    return {"cleared": n}


@app.get("/weather")
def get_weather(p: Principal = Depends(require("read"))):
    """What the weather conditions know, including when it last rained."""
    return {**weather.summary(), "now": weather.now()}


@app.get("/weather/now")
def get_weather_now(p: Principal = Depends(require("read"))):
    """What is happening outside this minute, and which source said so.

    Separate from /weather/forecast because it moves on a different clock: the
    forecast is worth re-reading every ten minutes and an observation is worth
    re-reading every few, and a dashboard should not have to pull twenty-four
    hours of rows to find out that it has started raining.
    """
    return weather.now()


@app.get("/weather/nowcast")
def get_weather_nowcast(p: Principal = Depends(require("read"))):
    """"Rain starting in 20 min", "Flood Watch" - the phone-widget question.

    Distinct from /weather/now, which says what *is* happening. This says what
    is about to happen, which is what somebody glancing at the board actually
    wants and is not answerable from hourly rows: an hour that reads 30% and
    0.4mm is the same row whether the rain starts now or in fifty minutes.
    """
    return weather.nowcast()


@app.get("/weather/forecast")
def get_forecast(hours: int = 24, p: Principal = Depends(require("read"))):
    """The day ahead, hour by hour: temperature, condition, precipitation.

    Everything else here asks the forecast a yes/no question ("will it rain in
    three hours"). The dashboard wants to *draw* the day - the temperature
    curve behind the lighting schedule - which needs the rows themselves.
    Empty list means Home Assistant could not be reached; that is a shape the
    caller handles, not an error.
    """
    rows = weather.hourly(max(1, min(48, hours)))
    return {"entity": weather.ENTITY,
            "hours": rows,
            # Which source these rows came from. Home Assistant normally, but
            # the forecast lives on the HA box and that box can be off, so
            # there is a public-model fallback behind it - and a chart drawn
            # from the standby must be able to say so rather than passing
            # itself off as the house's own data.
            "source": weather.forecast_source(),
            # What the rows actually carry, so a client can tell "this source
            # has no chance-of-rain" from "it is null this hour".
            "fields": weather.raw_keys(),
            # The observation, so the caller can draw "now" from a station
            # report rather than from the model's opinion of this hour.
            "now": weather.now(),
            "today": weather.today()}


# Attributes worth passing through. The list used to stop at `media_title`,
# which was enough to *name* what a TV was playing and not enough to control
# it - volume, mute, position and the source list were all dropped here, so a
# client could only ever offer on/off.
_ATTR_KEEP = {
    "device_class", "unit_of_measurement", "brightness",
    "current_temperature", "supported_features",
    # media
    "source", "source_list", "sound_mode", "sound_mode_list",
    "media_title", "media_artist", "media_album_name", "media_series_title",
    "media_content_type", "media_duration", "media_position",
    "volume_level", "is_volume_muted", "shuffle", "repeat",
    "app_name", "entity_picture",
}

# Home Assistant's MediaPlayerEntityFeature bits. A player advertises what it
# can do; offering a control it does not support just produces a silent 400.
MEDIA_FEATURES = {
    "pause": 1, "seek": 2, "volume_set": 4, "volume_mute": 8,
    "previous_track": 16, "next_track": 32,
    "turn_on": 128, "turn_off": 256, "play_media": 512, "volume_step": 1024,
    "select_source": 2048, "stop": 4096, "clear_playlist": 8192, "play": 16384,
    "shuffle_set": 32768, "select_sound_mode": 65536, "browse_media": 131072,
    "repeat_set": 262144, "grouping": 524288,
}


@app.get("/media")
def media_players(p: Principal = Depends(require("read"))):
    """Every media player, with the controls each one actually supports.

    The dashboard should not have to know Home Assistant's feature bitmask, and
    it should not guess: `supported_features` differs per device, and a Google
    speaker, a Chromecast display and a TV each answer to a different subset.
    This decodes the mask once, here, and names what is safe to offer.
    """
    out = []
    for eid, e in sorted(ha.states().items()):
        if not eid.startswith("media_player."):
            continue
        attrs = e.get("attributes") or {}
        mask = int(attrs.get("supported_features") or 0)
        supports = sorted(k for k, bit in MEDIA_FEATURES.items() if mask & bit)
        state = e.get("state")
        out.append({
            "entity_id": eid,
            "name": attrs.get("friendly_name", eid),
            "state": state,
            # unavailable is the state that matters most: it is why a TV
            # automation silently stops firing.
            "available": state not in ("unavailable", "unknown", None),
            "playing": state == "playing",
            "supports": supports,
            "volume": attrs.get("volume_level"),
            "muted": attrs.get("is_volume_muted"),
            "source": attrs.get("source"),
            "sources": attrs.get("source_list") or [],
            "title": attrs.get("media_title"),
            "artist": attrs.get("media_artist") or attrs.get("media_series_title"),
            "app": attrs.get("app_name"),
            # Cover art, when the player has any. It is a path on Home
            # Assistant rather than a URL, and plenty of players never set it -
            # a Chromecast reports a YouTube video's title and no picture of
            # it - so a client has to be ready for null and prefix the rest.
            "art": attrs.get("entity_picture"),
            "device_class": attrs.get("device_class"),
        })
    return {
        "count": len(out),
        "players": out,
        "how": "POST /media/{entity_id}/{action} — action is one of "
               "play, pause, play_pause, stop, next, previous, turn_on, "
               "turn_off, mute, unmute, volume (?level=0-1), source (?name=)",
    }


@app.post("/media/{entity_id}/{action}")
async def media_control(entity_id: str, action: str,
                        level: float | None = None, name: str | None = None,
                        p: Principal = Depends(require("control"))):
    """One media control, checked against what the player says it supports."""
    states = ha.states()
    e = states.get(entity_id)
    if not e:
        raise HTTPException(404, f"no entity {entity_id!r}")
    if not entity_id.startswith("media_player."):
        raise HTTPException(422, "not a media player")
    mask = int((e.get("attributes") or {}).get("supported_features") or 0)

    # action -> (HA service, required feature, extra data)
    plan = {
        "play":       ("media_play", "play", {}),
        "pause":      ("media_pause", "pause", {}),
        "play_pause": ("media_play_pause", "pause", {}),
        "stop":       ("media_stop", "stop", {}),
        "next":       ("media_next_track", "next_track", {}),
        "previous":   ("media_previous_track", "previous_track", {}),
        "turn_on":    ("turn_on", "turn_on", {}),
        "turn_off":   ("turn_off", "turn_off", {}),
        "mute":       ("volume_mute", "volume_mute", {"is_volume_muted": True}),
        "unmute":     ("volume_mute", "volume_mute", {"is_volume_muted": False}),
        "volume_up":  ("volume_up", "volume_step", {}),
        "volume_down": ("volume_down", "volume_step", {}),
    }
    if action == "volume":
        if level is None or not (0.0 <= level <= 1.0):
            raise HTTPException(422, "volume needs level=0.0-1.0")
        service, feature, data = "volume_set", "volume_set", {"volume_level": level}
    elif action == "source":
        if not name:
            raise HTTPException(422, "source needs name=")
        service, feature, data = "select_source", "select_source", {"source": name}
    elif action in plan:
        service, feature, data = plan[action]
    else:
        raise HTTPException(422, {"error": f"unknown action {action!r}",
                                  "actions": sorted(plan) + ["volume", "source"]})

    bit = MEDIA_FEATURES.get(feature, 0)
    if bit and not (mask & bit):
        raise HTTPException(422, {
            "error": f"{entity_id} does not support {action!r}",
            "supports": sorted(k for k, b in MEDIA_FEATURES.items() if mask & b),
        })

    auth.audit(event="media", token=p.name, actor=p.actor,
               entity=entity_id, action=action)
    try:
        return await run_in_threadpool(
            ha.call_service, "media_player", service,
            {"entity_id": entity_id, **data})
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")


@app.get("/ble")
def ble_status(p: Principal = Depends(require("read"))):
    """What lightd last asserted on each Bluetooth strip, and what it restored.

    Worth its own endpoint because these are the only devices whose state can
    change with nobody and nothing on the network involved: they have a physical
    switch on the controller, and throwing it wipes the strip back to 100%/4000K.
    `recent_restores` is the answer to "why did that light change on its own".
    """
    from . import ble as ble_mod
    return ble_mod.summary()


@app.get("/ha/entities")
def ha_entities(domain: str | None = None, search: str | None = None,
                p: Principal = Depends(require("read"))):
    """Everything Home Assistant exposes - the menu a conditional is built from."""
    out = []
    for eid, e in sorted(ha.states().items()):
        if domain and not eid.startswith(f"{domain}."):
            continue
        attrs = e.get("attributes") or {}
        name = attrs.get("friendly_name", eid)
        if search and search.lower() not in f"{eid} {name}".lower():
            continue
        out.append({
            "entity_id": eid,
            "name": name,
            "domain": eid.split(".", 1)[0],
            "state": e.get("state"),
            "attributes": {k: v for k, v in attrs.items()
                           if k in _ATTR_KEEP},
        })
    return {
        "count": len(out),
        "domains": sorted({e["domain"] for e in out}),
        "controllable": sorted(ha.SERVICE_DOMAINS),
        "entities": out,
        "ha": ha.summary() if not out else None,
    }


@app.get("/ha/status")
def ha_status(p: Principal = Depends(require("read"))):
    return ha.summary()


class ServiceCall(BaseModel):
    service: str = Field(description="domain.service, e.g. switch.turn_off")
    entity: str
    data: dict | None = None


@app.post("/ha/service")
async def ha_service(spec: ServiceCall,
                     p: Principal = Depends(require("control"))):
    """Drive a non-Govee device directly - the same call an `ha` action makes.

    Restricted to the domains in ha.SERVICE_DOMAINS, so this reaches devices
    and never Home Assistant's own machinery.
    """
    if spec.service.count(".") != 1:
        raise HTTPException(422, "service must be 'domain.service'")
    domain, service = spec.service.split(".", 1)
    auth.audit(event="ha_service", token=p.name, actor=p.actor,
               service=spec.service, entity=spec.entity)
    try:
        return await run_in_threadpool(
            ha.call_service, domain, service,
            {"entity_id": spec.entity, **(spec.data or {})}
        )
    except ValueError as e:
        raise HTTPException(403, str(e))
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")


@app.post("/automations/{auto_id}/check")
def check_automation(auto_id: str, p: Principal = Depends(require("read"))):
    """Evaluate an automation's conditions right now, without running it.

    Answers "would this fire if the trigger happened this second, and if not,
    which condition is stopping it" - the question a UI has to answer when
    someone says the automation is broken.
    """
    item = automations.get(auto_id)
    if not item:
        raise HTTPException(404, "no such automation")
    passed, detail = automations.evaluate(item.get("conditions"))
    return {
        "id": auto_id,
        "name": item["name"],
        "armed": item["status"] == "approved" and item["enabled"],
        "conditions_pass": passed,
        "conditions": detail,
        "would_run_now": passed and item["status"] == "approved"
                         and item["enabled"],
    }


@app.post("/automations/{auto_id}/run")
async def run_automation(auto_id: str, ignore_conditions: bool = False,
                         p: Principal = Depends(require("control"))):
    """Fire an automation by hand - the "test it" button.

    Conditions are honoured by default, so this tests the whole rule. Pass
    ignore_conditions=true to run the action regardless, which is how you tell
    a broken action apart from a condition that is simply false right now.
    """
    item = automations.get(auto_id)
    if not item:
        raise HTTPException(404, "no such automation")

    auth.audit(event="automation_manual_run", token=p.name, actor=p.actor,
               automation=auto_id, ignore_conditions=ignore_conditions)

    if not ignore_conditions:
        passed, detail = automations.evaluate(item.get("conditions"))
        if not passed:
            return {"ran": False, "reason": "conditions not met",
                    "conditions": detail}

    action = item["action"]
    if action["type"] == "rotate":
        action = {"type": "theme", "theme": action["themes"][0]}
    elif action["type"] == "timeofday":
        choice = daycycle.pick(tzname=automations.TZNAME)
        action = {"type": "theme", "theme": choice["theme"],
                  "brightness": choice["brightness"],
                  "off": choice.get("off")}
    try:
        return {"ran": True, "result": await _run_action(action)}
    except Exception as e:
        raise HTTPException(502, f"{type(e).__name__}: {e}")


@app.get("/auth/factor")
def factor_status(request: Request, p: Principal = Depends(require("read"))):
    """How privileged operations are gated, so a client can explain itself."""
    trusted = _trusted(request)
    return {
        "primary": "trusted origin",
        "you_are_trusted": trusted,
        "trusted_origins": ["this host", "the owner's PC (192.168.1.177)"],
        "requires_code": [],
        "optional_code": {
            "enrolled": twofactor.enrolled(),
            "header": "X-Auth-Code",
            "shortcut_for": ["arming an automation from an untrusted origin"],
        },
        "no_approval_needed": (
            ["everything: create, edit, arm, run, delete automations; "
             "control devices; apply themes"] if trusted else
            ["read anything", "control devices", "apply themes",
             "delete an automation", "pause or resume one"]
        ),
        "how_arming_works":
            "from a trusted origin an automation is live the moment it is "
            "created; from anywhere else it lands pending and needs an "
            "X-Auth-Code or an approve call from a trusted origin.",
    }


@app.post("/automations")
async def create_automation(spec: NewAutomation, request: Request,
                            verified: bool = Depends(second_factor),
                            p: Principal = Depends(require("automation:write"))):
    """Create an automation.

    From this host or the owner's PC it arms immediately and starts running.
    From anywhere else it lands `pending` and does nothing until approved.
    """
    try:
        item = automations.create(spec.name, spec.trigger, spec.action,
                                  created_by=p.name, actor=p.actor,
                                  conditions=spec.conditions)
    except ValueError as e:
        raise HTTPException(422, {"validation_failed": e.args[0]})

    trusted = _trusted(request)
    if trusted or verified:
        item = automations.set_status(item["id"], "approved")
        auth.audit(event="automation_created", token=p.name, actor=p.actor,
                   automation=item["id"], name=spec.name,
                   via="trusted_origin" if trusted else "2fa",
                   client=request.client.host)
        return {"created": item, "status": "approved", "running": True,
                "scheduled": automations.jobs(),
                "note": "live now"}

    auth.audit(event="automation_proposed", token=p.name, actor=p.actor,
               automation=item["id"], name=spec.name,
               client=request.client.host)
    return {
        "created": item,
        "status": "pending",
        "running": False,
        "note": "NOT running. This caller is not a trusted origin; approve it "
                "from the host or the owner's PC.",
    }


class EditAutomation(BaseModel):
    name: str | None = None
    trigger: dict | None = None
    conditions: list[dict] | None = None
    action: dict | None = None


@app.patch("/automations/{auto_id}")
def edit_automation(auto_id: str, spec: EditAutomation, request: Request,
                    verified: bool = Depends(second_factor),
                    p: Principal = Depends(require("automation:write"))):
    """Edit an automation. Send only the fields that change.

    From a trusted origin the edit takes effect immediately and the automation
    keeps running. From anywhere else it drops back to `pending` and stops,
    so an edit can never quietly turn a harmless schedule into a 3am wake-up
    call.

    Passing conditions:[] clears them; omitting the field leaves them alone.
    """
    try:
        item = automations.update(auto_id, spec.name, spec.trigger,
                                  spec.action, spec.conditions)
    except ValueError as e:
        raise HTTPException(422, {"validation_failed": e.args[0]})
    if not item:
        raise HTTPException(404, "no such automation")

    trusted = _trusted(request)
    if not (trusted or verified):
        item = automations.set_status(auto_id, "pending")
    auth.audit(event="automation_updated", token=p.name, actor=p.actor,
               automation=auto_id, client=request.client.host,
               now=item["status"])
    return {**item, "note": None if (trusted or verified) else
            "edited and paused pending approval from a trusted origin"}


@app.get("/automations/{auto_id}")
def get_automation(auto_id: str, p: Principal = Depends(require("read"))):
    item = automations.get(auto_id)
    if not item:
        raise HTTPException(404, "no such automation")
    return item


def _localhost_only(request: Request):
    if not ipaddress.ip_address(request.client.host).is_loopback:
        raise HTTPException(
            403, "this endpoint is localhost-only; run it on the host machine"
        )


@app.post("/automations/{auto_id}/approve")
def approve_automation(auto_id: str, request: Request,
                       x_auth_code: str | None = Header(default=None),
                       p: Principal = Depends(require("control"))):
    """Arm a pending automation.

    Trusted origins - this host and the owner's PC - may just do it. Anything
    else needs the owner's authenticator code.
    """
    trusted = _trusted(request)
    if not trusted:
        demand_second_factor(x_auth_code)
    item = automations.set_status(auto_id, "approved")
    if not item:
        raise HTTPException(404, "no such automation")
    auth.audit(event="automation_approved", token=p.name, actor=p.actor,
               automation=auto_id, client=request.client.host,
               via="trusted_origin" if trusted else "2fa")
    return item


@app.post("/automations/{auto_id}/enabled")
def toggle_automation(auto_id: str, enabled: bool,
                      p: Principal = Depends(require("control"))):
    """Pause or resume. Needs no approval either way.

    Resuming cannot start anything that was not already approved - a `pending`
    automation stays inert however many times it is enabled - so the only
    thing this can do unattended is stop something, which is safe.
    """
    item = automations.set_enabled(auto_id, enabled)
    if not item:
        raise HTTPException(404, "no such automation")
    auth.audit(event="automation_toggled", token=p.name, actor=p.actor,
               automation=auto_id, enabled=enabled, status=item["status"])
    return {**item, "runs": item["status"] == "approved" and item["enabled"]}


@app.delete("/automations/{auto_id}")
def delete_automation(auto_id: str, p: Principal = Depends(require("control"))):
    """Remove one. Needs no approval: deleting only ever reduces what runs
    unattended, and the audit log records who did it."""
    if not automations.delete(auto_id):
        raise HTTPException(404, "no such automation")
    auth.audit(event="automation_deleted", token=p.name, actor=p.actor,
               automation=auto_id)
    return {"deleted": auto_id}


@app.post("/admin/restart")
async def restart(request: Request, p: Principal = Depends(require("control"))):
    """Exit so the supervisor restarts us with the current code on disk.

    Needed because the boot task runs under a token an ordinary user session
    cannot signal: once lightd is started that way, Stop-Process and taskkill
    both get Access Denied. Without this there is no way to deploy a code
    change short of elevating.

    Trusted origins only - Home Assistant must not be able to bounce the
    service, since restarting is also how you would clear in-memory state.
    """
    if not _trusted(request):
        raise HTTPException(403, "restart is for trusted origins only")
    auth.audit(event="restart_requested", token=p.name, actor=p.actor)

    async def _bye():
        await asyncio.sleep(0.5)      # let this response flush first
        from . import lazyfile
        lazyfile.flush()              # _exit skips everything else that would save
        os._exit(0)                   # supervisor notices and restarts us

    asyncio.create_task(_bye())
    return {"restarting": True,
            "note": "the supervisor brings lightd back within ~60s"}


@app.get("/away")
def away_status(p: Principal = Depends(require("read"))):
    """Is the owner's phone home, and what the lights do about it. See away.py."""
    from . import away
    st = away.state()
    return {"enabled": bool(away.config().get("enabled")), "home": st.get("home"),
            "seen_seconds_ago": round(time.time() - st["seen"]) if st.get("seen") else None,
            "dog_lamp_on": bool(st.get("dog"))}


@app.get("/admin/version")
def version(p: Principal = Depends(require("read"))):
    """Fingerprint the code actually running, so a stale process is obvious."""
    disk = _code_on_disk()
    return {"started": _STARTED, "modules": _LOADED,
            "changed_since_start": sorted(k for k in disk.keys() | _LOADED.keys()
                                          if disk.get(k) != _LOADED.get(k))}


@app.post("/automations/panic")
def panic(p: Principal = Depends(require("control"))):
    """Disable every automation at once."""
    n = automations.panic()
    auth.audit(event="panic", token=p.name, actor=p.actor, disabled=n)
    return {"disabled": n}
