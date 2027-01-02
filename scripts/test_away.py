"""python scripts/test_away.py - no light, phone or network is touched."""
import asyncio, sys, tempfile, unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from lightd import auth, automations, away, flags, tvs, tvwatch
TZ = ZoneInfo("America/New_York")
MON, SAT = datetime(2026, 12, 28, 10, tzinfo=TZ), datetime(2026, 12, 26, 10, tzinfo=TZ)
CFG = {"enabled": True, "bluetooth": "x", "dog": {"workdays": True, "lamp": "Table Lamp living room", "brightness": 25}}

class Away(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.audits, self.flags, self.sent = [], {}, []
        for p in (mock.patch.object(away, "STATE", Path(d.name) / "s.json"), mock.patch.object(away, "_state", None),
                  mock.patch.object(away, "_since", None), mock.patch.object(away, "AGAIN_AFTER", 0),
                  mock.patch.object(away, "config", lambda: CFG),
                  mock.patch.object(auth, "audit", lambda **k: self.audits.append(k)),
                  mock.patch.object(flags, "get", self.flags.get), mock.patch.object(tvs, "holds", lambda n: n in self.held)):
            p.start(); self.addCleanup(p.stop)
        self.held = set()
    async def run_(self, a): self.sent.append(a); return {"summary": {}}
    def steps(self): return self.sent[0]["steps"]

    def test_leaves_only_after_ten_silent_minutes(self):
        self.assertIsNone(away.step(True, 0)); self.assertIsNone(away.step(False, 599)); self.assertFalse(away.active())
        self.assertEqual(away.step(False, 600), "left"); self.assertTrue(away.active())
        self.assertIsNone(away.step(False, 5000)); self.assertEqual(away.step(True, 5030), "back"); self.assertFalse(away.active())
    def test_never_seen_or_cannot_look_changes_nothing(self):
        for t in range(0, 9000, 30): self.assertIsNone(away.step(False, t))
        away.step(True, 9000)
        for t in range(9030, 20000, 30): self.assertIsNone(away.step(None, t))
        self.assertIsNone(away.step(False, 20000)); self.assertEqual(away.step(False, 20600), "left")
    def test_restart_is_not_absence(self):
        away.step(True, 0); away._since = None
        self.assertIsNone(away.step(False, 9000)); self.assertEqual(away.step(False, 9600), "left")
    def test_workday_leaves_dog_lamp(self):
        asyncio.run(away.leave(self.run_, MON, CFG)); s = self.steps()
        self.assertEqual([x["action"] for x in s if x["device"] == "Table Lamp living room"], ["power", "kelvin", "brightness"])
        self.assertTrue(s[0]["value"]); self.assertTrue(all(x["value"] is False for x in s[3:])); self.assertGreater(len(s), 10)
    def test_weekend_and_late_all_off_never_bedroom_or_tv(self):
        self.held = {"Floor Lamp"}
        for now in (SAT, MON.replace(hour=23)):
            self.sent.clear(); asyncio.run(away.leave(self.run_, now, CFG)); s = self.steps(); n = {x["device"] for x in s}
            self.assertTrue(all(x["value"] is False for x in s)); self.assertIn("Table Lamp living room", n)
            self.assertFalse(n & {"Kitchen light 2", "TV Light Bars", "Floor Lamp", "Living room fan", "Aroma Diffuser Pro"})
    def test_back(self):
        for now, tv, level in ((SAT, False, 100), (MON.replace(hour=18), False, 100), (MON, True, 40), (SAT.replace(hour=2), False, 1)):
            self.sent.clear(); self.flags["living_tv"] = tv; asyncio.run(away.come_back(self.run_, now, "America/New_York"))
            self.assertEqual((self.sent[0]["type"], self.sent[0]["brightness"]), ("theme", level)); self.assertIn("Kitchen light 2", self.sent[0]["skip"])
    def test_back_in_work_hours_stays_dark(self):
        away.state()["dog"] = True; asyncio.run(away.come_back(self.run_, MON, "America/New_York"))
        self.assertEqual([(a["device"], a["value"]) for a in self.sent], [("Table Lamp living room", False)])
    def test_clock_rules_wait_but_tv_rules_and_flags_run(self):
        away.state()["home"] = False
        def item(t, a): return {"id": "i", "name": "n", "status": "approved", "enabled": True, "conditions": [], "trigger": {"type": t}, "action": a}
        cmd = {"type": "command", "device": "Kitchen strip", "action": "power", "value": True}
        for it, runs in ((item("cron", cmd), 0), (item("state", cmd), 1), (item("cron", {"type": "flag", "name": "x"}), 1)):
            self.sent.clear()
            with mock.patch.object(automations, "load", lambda: [it]), mock.patch.object(automations, "_record", lambda *a, **k: None), \
                 mock.patch.object(automations, "_runner", self.run_): asyncio.run(automations._fire("i"))
            self.assertEqual(len(self.sent), runs, it["trigger"])
    def test_tv_off_while_away_stays_dark(self):
        away.state()["home"] = False; tv = {"dreamview": {"groups": []}, "holds": ["Floor Lamp", "TV Light Bars"]}
        with mock.patch.object(tvs, "_load", lambda: {"tv.x": tv}), mock.patch.dict(tvs._settled, {"tv.x": "on"}), \
             mock.patch.object(tvwatch, "OFF_AFTER", 0), mock.patch.object(tvwatch, "_follow_theme") as f:
            asyncio.run(tvwatch.tick({"tv.x": {"state": "off"}}, self.run_, "America/New_York")); f.assert_not_called()
        self.assertEqual([x["device"] for x in self.sent[-1]["steps"]], ["Floor Lamp"])
unittest.main()
