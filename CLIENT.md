# lightd — client guide

Local lighting API for the apartment. Runs on the Windows host (HOST).

Every request except `/healthz` needs:

```
Authorization: Bearer <token>
X-Actor: <who you are acting for>   # recorded in the audit log
```

---

## Read this first if you are an agent

- **`/manifest` is your map.** It lists every device, which transports reach it,
  what it can do, and how many scenes it has. It deliberately does *not* include
  the 1,340 scene records — fetch those per device or by search.
- **Find scenes with `/scenes/search?q=…`**, not by pulling every catalogue.
- **A 200 means Govee accepted the command, not that the light obeyed it.**
  Offline devices return success and do nothing. Read state back if it matters.
- **You cannot ask a light which scene it is running.** Govee never reports
  `lightScene` in state. Track intent yourself; treat it as belief, not fact.
- **Scene names contain non-breaking spaces** (`Green\xa0Reign`) and DIY names
  repeat. Address scenes by name through this API and it handles the matching.

---

## Endpoints

| Method | Path | Scope | Purpose |
|---|---|---|---|
| GET | `/healthz` | — | liveness, no auth |
| GET | `/manifest` | `read` | every device, transport, capability, scene count |
| GET | `/scenes/search?q=&limit=` | `read` | find scenes across all devices |
| GET | `/devices/{id}/scenes` | `read` | full scene list for one device |
| GET | `/devices/{id}/state` | `read` | live state |
| GET | `/themes` | `read` | available themes |
| GET | `/themes/suggest?keyword=` | `read` | rank scenes by device coverage |
| GET | `/themes/{id}/preview` | `read` | what a theme would do, changing nothing |
| GET | `/levers` | `read` | **every control, grouped by intent**, with live values |
| GET | `/devices/{id}/capabilities` | `read` | everything one device can be told to do |
| POST | `/devices/{id}/capability` | `control` | **drive any of them**, routed by cost |
| GET | `/expr` | `read` | functions available to an expression condition |
| POST | `/expr/test` | `read` | evaluate an expression now, against live state |
| GET | `/context` | `read` | **shared memory** between the two Claudes |
| POST | `/context/facts/{key}` | `control` | record a finding, with its evidence |
| POST | `/context/notes` | `control` | append to the shared journal |
| POST | `/context/questions` | `control` | park something only the user can settle |
| GET | `/today` | `read` | **everything happening today**, from every automation |
| GET | `/daycycle/config` | `read` | the raw band config |
| PUT | `/daycycle/config` | `theme:apply` | rewrite the whole day cycle |
| PUT | `/themes/{id}` | `theme:apply` | write a theme by hand, full spec |
| DELETE | `/themes/{id}` | `theme:apply` | remove one (refused if the cycle uses it) |
| GET | `/automations` | `read` | automations, schedule, vocabulary, hard caps |
| GET | `/overrides` | `read` | devices the schedule is currently avoiding |
| POST | `/overrides/{device}?hours=` | `control` | pin a device against the schedule |
| DELETE | `/overrides/{device}` | `control` | release it (`all` releases every one) |
| GET | `/groups` | `read` | named device sets a rule can target |
| PUT | `/groups/{name}` | `control` | set a group's members |
| DELETE | `/groups/{name}` | `control` | remove a group |
| GET | `/weather` | `read` | conditions, and when it last rained |
| GET | `/ha/entities?domain=&search=` | `read` | every Home Assistant entity, with live state |
| GET | `/ha/status` | `read` | is Home Assistant reachable from lightd |
| GET | `/audit?limit=` | `read` | recent activity (trusted origins only) |
| POST | `/devices/{id}/command` | `control` | drive one Govee device |
| POST | `/ha/service` | `control` | drive anything else, via Home Assistant |
| POST | `/manifest/refresh` | `control` | re-probe and rebuild the manifest |
| POST | `/themes/{id}` | `theme:apply` | generate a theme from a keyword |
| POST | `/themes/{id}/apply` | `theme:apply` | apply a whole theme |
| POST | `/automations` | `automation:write` | create — live at once from a trusted origin |
| PATCH | `/automations/{id}` | `automation:write` | edit; send only what changes |
| POST | `/automations/{id}/check` | `read` | would it fire now; if not, which condition stops it |
| POST | `/automations/{id}/run` | `control` | fire by hand (`?ignore_conditions=true`) |
| POST | `/automations/{id}/approve` | `control` | arm one that landed `pending` |
| POST | `/automations/{id}/enabled?enabled=` | `control` | pause or resume |
| DELETE | `/automations/{id}` | `control` | remove |
| POST | `/automations/panic` | `control` | disable every automation at once |

## Setting the whole apartment to a theme

Scene libraries are per-model and uneven, so a theme declares intent as a
**ranked preference list** and each device gets the first scene it actually
owns. Devices with no match fall back to colour or warm white; switch-only
devices just turn on. Nothing has to be listed by hand, and new lights are
picked up automatically.

```bash
# 1. what scenes exist for a mood, and how much of the flat they cover?
GET  /themes/suggest?keyword=fall

# 2. build a theme from that keyword in one call
POST /themes/autumn   {"keyword":"fall","brightness":70,
                       "fallback":{"kelvin":2700}}

# 3. see exactly what it would do - no lights change
GET  /themes/autumn/preview

# 4. do it
POST /themes/autumn/apply
```

`preview` returns a `why` for every device (`scene 'Fall'`, `override -> Cornfield`,
`no matching scene; fallback white`) plus anything `unreachable` or `excluded`.
**Prefer previewing before applying** when you generated the theme yourself.

Theme files live in `themes/*.yaml` and are editable by hand:

```yaml
name: Fall
brightness: 70
match:                    # tried in order, per device
  - Fall
  - Rustling leaves
  - Thanksgiving
overrides:
  Floor Lamp: Cornfield   # pin one device regardless of the list
fallback:
  kelvin: 2700            # devices with no matching scene
exclude:
  Aroma Diffuser Pro: not a light; runs dry if switched on without water
```

## Two speeds

| | latency | what |
|---|---|---|
| **LAN** | ~25 ms | power, brightness, colour — devices with LAN Control on |
| **cloud** | ~900 ms | the same actions on everything else |
| **cloud** | seconds | scenes and themes, always — they exist only in the cloud API |

`GET /live` returns every device's state from cache in ~25 ms and never touches
the network; a background thread refreshes LAN devices every 5 seconds. Poll it
freely. Devices with `live: false` have no fast path — use
`/devices/{id}/state` for a real read of those.

Commands route themselves: LAN when the device has it, cloud otherwise. Nothing
to configure.

To widen the fast path, enable **LAN Control** per device in the Govee mobile
app, then `POST /manifest/refresh`. Sockets (H5083) and appliances (H7161) have
no LAN API and never will.

The fast path needs UDP 4002. **The Govee Desktop app holds that port
exclusively** — while it runs, everything falls back to cloud.

## Time of day

The lights follow the clock: an hourly automation picks a theme and a
brightness from `config/daycycle.yaml`. Each band decides both, so the same
theme reads very differently at noon and at 2am.

```
morning        07:00   100%   reading, bluesky, forest
midday         10:00   100%   reading, rainbow, bluesky
afternoon      13:00   100%   reading, forest, ocean
late afternoon 16:00   100%   sunset, fall, desert
evening        19:00   100%   fire, fall, cozy, aurora
night          22:00   100%   cozy, romantic, fire
```

**Pace.** It fires at those six times and **not at all overnight**. It used to
run hourly, which made the apartment change constantly and meant a lamp set by
hand was overwritten within the hour.

**It switches everything on.** Every daytime band is `power_on: true`: the
whole apartment goes on at 100% with the band's theme. The 22:00 band is the
exception — it restyles without switching anything on, since an hour later the
night rules dim everything to 1% anyway.

**It defers to manual overrides**, which is what makes the above tolerable —
see below. A cycle that turned the flat on every three hours *and* overrode a
lamp you had just set by hand would be unbearable.

The theme rotates by *day*, not by hour, so the same date always resolves the
same way while consecutive days differ.

**This is a schedule, not a limit.** It says what happens on its own; it
constrains nothing you ask for. There is no overnight brightness ceiling and no
`/quiet` endpoint — both were removed. A request for 100% at 3am is carried out.

The night is owned by three automations rather than by a band: dim whatever is
lit to 1% at 23:00 (Mon–Thu, Sun) and at midnight (Sat, Sun), plus one rule
that catches any light switched on between 23:00 and 07:00.

## Manual overrides

Change a light from Google Home, the Govee app or a wall switch, and lightd
sees it within five seconds and **holds** that device for three hours.
Scheduled applies skip held devices entirely.

```
GET    /overrides                       what is held, and for how long
POST   /overrides/{device}?hours=3      pin one by hand
DELETE /overrides/{device}              release it (`all` releases every one)
POST   /devices/{id}/command?hold=true  set it AND pin it
```

Detection is by elimination: lightd records every command it issues, the Home
Assistant poller notices state changes, and anything that changed without a
matching recent command from lightd was somebody else. Holds survive a restart,
because lightd restarting is not a reason to steamroll a change made ten
minutes ago.

A held light showing the "wrong" theme is correct behaviour, not a fault.

## Groups

A `command` action or a `device` trigger can name a group instead of a device,
so membership is editable without touching any rule.

```
GET    /groups                 all of them, with unresolvable names flagged
PUT    /groups/{name}          {"devices":[…],"note":"…"}
DELETE /groups/{name}
```

Seeded: `bathroom_bulbs`, `bulbs`, `dreamview`. An entry may be a Govee device
**id** as well as a name — which is how the three groups all called "Scenic
DreamView" are addressed separately.

`bathroom_bulbs` is a **guess**: the apartment has four `Bathroom light` and
two `Kitchen light` devices and the Govee names do not all match the room the
bulb is now in.

`GET /groups/observed` will likely settle it. Every bulb is polled through the
Govee cloud, and bulbs sharing a wall switch come online within seconds of each
other, so it clusters them by switch-on time. Empty until the bulbs are next
switched on; when a cluster looks right, `PUT` it to `/groups/bathroom_bulbs`.

```
GET  /daycycle          the whole plan, and which band is active
GET  /daycycle/now      what it would pick right now
POST /daycycle/apply    apply it on demand (?verify=true supported)
```

Edit `config/daycycle.yaml` to retune; no restart needed, it is read per firing.

## Verifying what actually happened

Govee returns HTTP 200 for devices that are offline and did nothing. Add
`?verify=true` to `/themes/{id}/apply` or `/daycycle/apply` to read state back:

```jsonc
"summary": {"ok": 19, "failed": 0, "confirmed": 13, "unconfirmed": 6}
```

`confirmed` means the device reports online **and** powered on. Which *scene*
is running can never be confirmed - Govee does not report `lightScene` at all.

## Deploying code changes

Once lightd is started by the boot task it runs under a token an ordinary user
session cannot signal; `Stop-Process` and `taskkill` both get Access Denied.

```
POST /admin/restart     exit and let the supervisor restart with new code
GET  /admin/version     sha of every module actually loaded - spots a stale process
```

Both are restricted to trusted origins. `admin\restart-service.ps1` is the
elevated fallback.

## Automations

Three parts: a **trigger** (when to consider it), **conditions** (all must
hold), and an **action**.

```jsonc
POST /automations
{
  "name": "Bedroom TV on -> dim the bedroom lamp",
  "trigger":    {"type":"state","entity":"media_player.bedroom_tv",
                 "to":"on","for_seconds":5},
  "conditions": [{"type":"time","after":"17:00","before":"03:00"}],
  "action":     {"type":"command","device":"Bedroom Lamp",
                 "action":"brightness","value":15}
}
```

From the host or the owner's PC this comes back `status: "approved"`,
`running: true` — it is live immediately. From any other origin it lands
`pending` and needs an approve call or an `X-Auth-Code`.

**Triggers**

```
state     {"type":"state","entity":"media_player.bedroom_tv","to":"on",
           "from":"off","for_seconds":10}
          one HA entity changed. `to` and/or `from`; either may be omitted.
          `for_seconds` waits for the state to stick, which kills flapping.
          Polled every 5s, so reaction is 0-5s (measured ~4s).
any_state {"type":"any_state","domain":"light","to":"on","exclude":[...]}
          EVERY entity in a domain, including ones added later.
device    {"type":"device","device":"bathroom_bulbs","to":"on"}
          a Govee device or group Home Assistant cannot see, polled through
          the cloud every 120s. States are on / off / offline - a bulb on a
          wall switch reads offline, so offline->on is someone walking in.
cron      {"type":"cron","hour":[7,10,13,16,19,22],"minute":0}
          hour takes one value, a list, "7,10,13", or "*"
interval  {"type":"interval","minutes":60}          minimum 1
sun       {"type":"sun","event":"sunset","offset_min":-30}
```

`{{trigger}}` anywhere in an action is replaced with whatever fired it — an
entity id for state triggers, a device name for device triggers. One rule can
therefore dim whichever light was just switched on, rather than seven
near-identical rules.

**Conditions** — all must pass, up to 8. One that cannot be evaluated (HA
unreachable, entity missing) counts as **failed**: a rule whose preconditions
are unknown must not run.

The general form is `expr`, which is logic written as code and evaluated here:

```
{"type":"expr","expr":"tv_on('bedroom') and hour() >= 17 and not held('Bedroom Lamp')"}
{"type":"expr","expr":"rained_within(3) or forecast_rain(3)"}
{"type":"expr","expr":"dark() and lights_on() == 0"}
```

`GET /expr` lists the functions; `POST /expr/test` evaluates one against live
state so a condition can be checked before it goes into a rule. Prefer this
over asking for a new condition type.

It is not `eval`: the string is parsed to an AST and whitelisted before
anything runs — no attribute access, subscripting, lambdas, comprehensions or
imports, and no names beyond the listed read-only functions.

```
state     {"type":"state","entity":"light.h6046","is":"on"}  or "is_not"
numeric   {"type":"numeric","entity":"sensor.x","above":20,"below":30}
          optional "attribute" reads an attribute instead of the state
time      {"type":"time","after":"22:00","before":"07:00"}   wraps midnight
weekday   {"type":"weekday","days":["sat","sun"]}
band      {"type":"band","bands":["evening","night"]}
weather   {"type":"weather","within_hours":3}
          true if it rained in the last 3h OR is forecast within 3h.
          {"is":["rainy","pouring"]} checks the current condition instead;
          "negate":true inverts either form.
any       {"type":"any","conditions":[...]}   OR, one level, no nesting
```

**Actions**

```
theme     {"type":"theme","theme":"fall"}
rotate    {"type":"rotate","themes":["fall","cozy","fire"]}  advances each fire
timeofday {"type":"timeofday"}    whatever the day cycle says right now
command   {"type":"command","device":"Bedroom Lamp","action":"brightness",
           "value":15}            a Govee device OR a group, by name
ha        {"type":"ha","service":"switch.turn_off","entity":"switch.fan",
           "data":{}}             anything Home Assistant exposes
dim_on_lights {"type":"dim_on_lights","value":1,"devices":[...]}
          set every light ALREADY ON to this level; dark ones stay dark.
          `devices` is optional and defaults to all of them.
sequence  {"type":"sequence","steps":[...]}   up to 10 of the above, in order
wait      {"type":"wait","seconds":30}        1-300, inside a sequence
flag      {"type":"flag","name":"x","ttl_minutes":1440}
          remember something between firings; {"clear":true} forgets it
if        {"type":"if","expr":"after_sunset()","then":[...],"else":[...]}
          branch inside a sequence
```

"Once per day" is a flag with a 1440-minute TTL plus the condition
`flag('name') is None`. `GET /flags` shows what rules have remembered.

**Scene before brightness, always.** A Govee scene carries its own level, so a
sequence that sets brightness first has it overwritten.

A `theme` action takes `"power_on": true` to switch dark lights on. It defaults
to false for anything scheduled.

A sequence does not abort on a failed step — six of nineteen lights here are
usually unreachable, and a rule touching two lights should still do the one
that works.

`ha` actions are limited to device domains (`light`, `switch`, `fan`,
`climate`, `media_player`, `cover`, `lock`, `scene`, …).
`homeassistant.*`, `shell_command.*` and `hassio.*` are not callable at all.
`GET /automations` → `caps.ha_domains` is the live list; read that rather than
trusting this paragraph.

**Debugging one.** `POST /automations/{id}/check` evaluates the conditions now
and returns each with `passed` and a readable `why` (`"local time is 09:07"`).
`last_result` records the last fire *including skips*, as
`{"skipped":"conditions not met","blocked_by":[…],"trigger":{…}}` — without
that, a rule working correctly and doing nothing looks identical to a broken
one.

**The TVs report `unavailable`, not `off`.** They are Google Cast devices, so
`{"from":"off","to":"on"}` never fires. Check the live value in `/ha/entities`
before writing a rule.

`{id}` accepts either the Govee device id or the friendly name (URL-encoded),
so `/devices/Bookcase%20light/state` works.

## Commands

The five common verbs:

```jsonc
POST /devices/Bookcase light/command
{"action": "power",      "value": true}
{"action": "brightness", "value": 60}          // 1-100
{"action": "color",      "value": [255,96,12]} // or a packed int
{"action": "kelvin",     "value": 2700}
{"action": "scene",      "value": "Fall"}      // resolved from the catalogue
```

Everything else — and there is a lot else — goes through the capability
endpoint, which drives whatever a device publishes:

```jsonc
GET  /devices/Floor Lamp/capabilities          // what this one can do
POST /devices/Floor Lamp/capability
{"instance":"dreamViewToggle",  "value": true}
{"instance":"snapshot",         "value": "Christmas"}
{"instance":"musicMode",        "value": {"musicMode":"Rhythm","sensitivity":70}}
{"instance":"segmentedColorRgb","value": {"segment":[0,1],"rgb":[255,0,0]}}
{"instance":"sideLightToggle",  "value": false}
```

Across the apartment: `powerSwitch brightness colorRgb colorTemperatureK
lightScene diyScene snapshot musicMode segmentedBrightness segmentedColorRgb
gradientToggle dreamViewToggle baseLightToggle bottomLightToggle
pillarLightToggle rippleLightToggle sideLightToggle presetScene`.

Nothing is hardcoded: values are validated against each device's own published
spec, so a capability on a device nobody has tried yet works immediately.
Read `GET /devices/{id}/capabilities` rather than trusting this list — options
differ per device.

**Routing is automatic.** `powerSwitch`, `brightness`, `colorRgb` and
`colorTemperatureK` go over the local network via Home Assistant (~25 ms) when
HA has the device; the BLE strips go over Bluetooth; everything else goes to
Govee's cloud (~900 ms). The response reports which was used.

## Transports, and what each can do

The manifest tells you which apply to a given device.

| Transport | Reaches | Supports |
|---|---|---|
| `cloud` | 23 devices | everything: scenes, DIY, segments, colour |
| `lan` | LAN-enabled devices | fast local power / brightness / colour |
| `ble` | 2 strips **nothing else can see** | power, brightness, kelvin only |

Asking a BLE device for a scene returns **400** with an explanation — BLE has no
scene concept at all.

---

## Enrolling a new client

On the host:

```
python scripts/enroll_code.py main-pc read control theme:apply automation:write
```

That prints a code like `42E7-YWPS`. It works **once**, expires in 30 minutes
whether used or not, and grants only the scopes named when it was minted.
Enrollment attempts are capped at 10/hour across all codes.

From the client:

Returns the bearer token. Then `GET /handoff` with it for a full briefing —
device inventory, day cycle, endpoints, gotchas — generated from live state, so
it cannot drift out of date the way a pasted prompt would.

## Token handling

Tokens are stored only as SHA-256 digests; the plaintext exists once, at mint
time. Keep the client's token in a config file the server side of the frontend
reads — never in page source a browser can view. To rotate:

```
python scripts/mint_token.py mint main-pc read control theme:apply automation:write
python scripts/mint_token.py revoke <name>
python scripts/mint_token.py list
```

Scopes are still granted separately, so a token can be issued that drives the
lights but cannot write automations. `automation:write` plus a trusted source
address is what allows a client to create something that runs unattended.
