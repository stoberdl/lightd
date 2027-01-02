"""The light engine against pretend lights: nothing real is touched.

Each pretend light takes a realistic moment to obey, and a scene brings its own level
with it, as Govee's do.
"""
import asyncio, collections, sys, threading, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import bedroom_guard  # noqa: E402,F401  (never the two bedroom lights)
from lightd import api, apply, auth, ble, cloud, cloudstate, ha, intent, lan, lazyfile, nightdim, overrides, turns, tvs
from lightd.themes import Resolution, Step

NAMES = [f"L{i}" for i in range(12)]; DEAD = ["D0", "D1", "D2"]; STRIPS = ["S0", "S-gone"]
ROOM, LOG, HOLD = {}, [], set()
LAN = {"L0", "L1", "L2", "L3"}

def reset(on=True):
    time.sleep(.3)
    ROOM.clear(); LOG.clear(); HOLD.clear(); turns._want.clear(); cloud._sent.clear(); apply.missed.clear(); ble._recent_failures.clear(); ble._streak.clear()
    for n in NAMES + STRIPS: ROOM[n] = {"power": on, "look": "old", "level": 50}
    for n in DEAD: ROOM[n] = {"power": False, "look": "old", "level": 50}

class Fake(cloud.Govee):
    def __init__(self): pass
    def _send(self, d, path="/device/control"):
        self._wait(d, path); time.sleep(.12)
        if path.endswith("control"): LOG.append((time.monotonic(), d))
    def state(self, sku, d):
        self._send(d, "/device/state"); r = ROOM[d]; return {"online": d not in DEAD, "powerSwitch": int(r["power"]), "brightness": r["level"]}
    def power(self, sku, d, on): self._send(d); d in DEAD or ROOM[d].update(power=on)
    def brightness(self, sku, d, pct): self._send(d); d in DEAD or ROOM[d].update(level=pct, power=True)
    def scene(self, sku, d, v): self._send(d); d in DEAD or ROOM[d].update(look=v, level=77, power=True)
    def control(self, sku, d, t, i, v): self._send(d); d in DEAD or ROOM[d].update(look=v, power=True)

class FakeLan:
    def read(self, d, wait=0): time.sleep(.02); return {"onOff": int(ROOM[d]["power"]), "brightness": ROOM[d]["level"]} if d in LAN else None
    def state(self, d): return None
    def put(self, d, power=None, pct=None, rgb=None, kelvin=None, wait=0):
        if d not in LAN: return False
        time.sleep(.08)
        if power is not None: ROOM[d]["power"] = power
        if rgb or kelvin: ROOM[d].update(look=tuple(rgb or [kelvin]), power=True)
        if pct is not None: ROOM[d].update(level=pct, power=True)
        return True

class FakeStrip:
    def __init__(self, a): self.a = a
    async def __aenter__(self):
        await ble.radio.acquire(); await asyncio.sleep(3 if "gone" in self.a else .8)
        if "gone" in self.a: ble.radio.release(); raise TimeoutError()
        return self
    async def __aexit__(self, *x): await asyncio.sleep(.5); ble.radio.release()
    async def query(self, c): return bytes([0, 0, 1])
    async def power(self, on): ROOM[self.a]["power"] = on
    async def on(self, rgb=None): ROOM[self.a]["power"] = True
    async def rgb(self, *c): ROOM[self.a].update(look=c, power=True)
    async def brightness(self, p): ROOM[self.a]["level"] = p

DEVS = [{"name": n, "id": n, "sku": "x", "virtual": False, "type": "devices.types.light", "transports": ["ble"] if n in STRIPS else ["cloud"], "address": n} for n in NAMES + DEAD + STRIPS]
for m in (apply, api): m.Govee = Fake; m.GoveeBLE = FakeStrip
apply.load_manifest = api.registry.load = lambda: {"devices": DEVS}
lan.bus = FakeLan(); ha.entity_map = lambda *a: {}; tvs.holds = lambda n: n in HOLD
AUD = []; auth.audit = lambda **k: AUD.append(k)
lazyfile.soon = lambda *a, **k: None
intent._loaded = ble._asserted_loaded = overrides._loaded = True; intent._intent = {}; ble._asserted = {"S0": {"power": True}}; overrides._save = lambda: None
cloudstate.put = lambda *a: None
settle = apply._settle
apply._settle = lambda steps, theme, delay, turn=None: settle(steps, theme, .3, turn)

def theme(look="new", level=100, kind="color"):
    r = Resolution("t"); r.steps = []
    for d in DEVS:
        s = Step(d["name"], "x", d["transports"][0], kind if d["name"] not in STRIPS else "color", ([9, 9, 9] if kind == "color" or d["name"] in STRIPS else look), level, label=look)
        r.steps.append(s)
    return r

async def rest():
    while [t for t in apply._tasks if not t.done()]: await asyncio.gather(*list(apply._tasks), return_exceptions=True)
    for p in (apply._late,): await asyncio.to_thread(lambda: [f.result() for f in [p.submit(int) for _ in range(6)]])

bad = 0
def check(ok, what):
    global bad; bad += not ok; print("ok  " if ok else "FAIL", what, flush=True)
GOOD = NAMES + ["S0"]

async def part_speed():
    # speed, with three dead lights and a strip that is not there
    for kind in ("scene", "color"):
        reset(); t = time.monotonic(); r = await apply.run(theme(kind=kind)); took = time.monotonic() - t
        check(took < 4.5, f"{kind} theme answers in {took:.1f}s with 3 dead lights and a missing strip")
        check(r["summary"]["offline"] == 3, "dead lights are reported as not answering")
        await rest(); check(all(ROOM[n]["level"] == 100 and ROOM[n]["look"] != "old" for n in GOOD), f"{kind} theme reached every light, level included")
    reset(); t = time.monotonic(); r = await apply.level(30); took = time.monotonic() - t; await rest()
    check(took < 3.4 and all(ROOM[n]["level"] == 30 for n in GOOD), f"all lights 30% in {took:.1f}s")
async def part_limits():
    # limits
    reset(); await asyncio.gather(apply.run(theme(kind="scene")), apply.level(40)); await rest(); L = sorted(LOG)
    check(max(sum(1 for t, _ in L if a <= t < a + .95) for a, _ in L) <= 12, "never more than 12 commands in a second")
    per = collections.defaultdict(list); [per[d].append(t) for t, d in L]
    check(all(v[i + 2] - v[i] > .85 for v in per.values() for i in range(len(v) - 2)), "never more than 2 a second to one light")
async def part_newest():
    # newest wins, part by part
    for gap in (.05, .4, 1.0):
        reset(); a = asyncio.create_task(apply.run(theme(kind="scene"))); await asyncio.sleep(gap); await apply.level(20); await a; await rest()
        check(all(ROOM[n]["level"] == 20 and ROOM[n]["look"] != "old" for n in GOOD), f"20% tapped {gap}s into a theme: level 20 and the new look both land")
        reset(); a = asyncio.create_task(apply.run(theme(kind="scene"))); await asyncio.sleep(gap); await apply.level(0); await a; await rest()
        check(not any(ROOM[n]["power"] for n in GOOD), f"off tapped {gap}s into a theme: everything stays off")
        reset(); a = asyncio.create_task(apply.run(theme("one", kind="scene"))); await asyncio.sleep(gap); await apply.run(theme("two", kind="scene")); await a; await rest()
        check(all(ROOM[n]["look"] == "two" for n in NAMES), f"second theme {gap}s after the first wins everywhere")
async def part_level():
    for x, y in ((15, 100), (100, 15)):
        reset(); a = asyncio.create_task(apply.level(x)); await asyncio.sleep(.1); await apply.level(y); await a; await rest()
        check(all(ROOM[n]["level"] == y for n in GOOD), f"{x}% then {y}%: ends at {y}%")
async def part_dark():
    # dark stays dark, TV keeps its lights
    reset(on=False); r = await apply.run(theme(kind="scene"), power_on=False); await rest()
    check(not any(ROOM[n]["power"] for n in NAMES), "a scheduled theme lights nothing in a dark room")
    reset(); a = asyncio.create_task(apply.run(theme(kind="scene"))); await asyncio.sleep(0); HOLD.add("L9"); await a; await rest()
    check(ROOM["L9"]["look"] == "old", "a TV turned on mid-theme keeps its light")
    # a light that missed the command is repaired
    reset(); await apply.level(60); ROOM["L5"]["level"] = 7; ROOM["L6"]["power"] = False; await rest()
    check(ROOM["L5"]["level"] == 60 and ROOM["L6"]["power"], "a light that did not listen is repaired")
async def part_drag():
    # dragging one slider
    api._find = lambda n: next(d for d in DEVS if d["name"] == n); who = api.Principal(name="dashboard", scopes=["control"]); nightdim.leave = lambda n: None; overrides.hold = lambda *a, **k: None
    api._cloud_command = lambda dev, cmd: Fake().brightness("x", dev["name"], cmd.value)
    for light in ("L8", "L1", "S0"):
        reset(); jobs = []; t = time.monotonic()
        for v in range(10, 100, 6): jobs.append(asyncio.create_task(api.command(light, api.Command(action="brightness", value=v), p=who))); await asyncio.sleep(.05)
        await asyncio.gather(*jobs); last = time.monotonic() - t - .75
        check(ROOM[light]["level"] == 94 and last < 3, f"dragging {light}: ends on the last value, {last:.1f}s after letting go, {sum(d == light for _, d in LOG)} internet commands")
    # an automation's off, on is never merged
    reset(); seen = []; real = Fake.power; Fake.power = lambda self, k, d, on: (seen.append(on), real(self, k, d, on)); api.groups.expand = lambda n: [n]
    api._cloud_command = lambda dev, cmd: Fake().power("x", dev["name"], cmd.value)
    await api._run_action({"type": "sequence", "steps": [{"type": "command", "device": "L7", "action": "power", "value": v} for v in (False, True)]}); Fake.power = real
    check(seen == [False, True], "off then on in an automation are both sent")


# No argument: every part, side by side, each in its own process.
if len(sys.argv) < 2:
    import subprocess
    jobs = [subprocess.Popen([sys.executable, __file__, n[5:]], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) for n in list(globals()) if n.startswith("part_")]
    for j in jobs: text = j.communicate(timeout=100)[0]; bad += j.returncode != 0; print(text, end="")
    print("FAILED" if bad else "ALL PASSED"); sys.exit(bool(bad))
asyncio.run(asyncio.wait_for(globals()["part_" + sys.argv[1]](), 90))
sys.exit(bool(bad))
