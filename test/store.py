#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""lib/store.py with the made-up history of synth.py: what goes in comes out the same, thinning keeps the sums, readers can't write.

  store.py [HISTORY_FOLDER]     a folder: take over that history instead, compare, print only counts and the names of fields"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(m)
    return m


S = load("store", HERE.parent / "lib/store.py")
B = load("battery", HERE.parent / "bin/omamobile-battery")


def mah(r):
    return sum(a[3] for a in r["apps"].values())


class History(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = pathlib.Path(t.name)
        self.s = S.Store(str(self.d / "history.db"))
        self.s.db.execute("PRAGMA synchronous=OFF")             # only here, for speed
        self.addCleanup(self.s.close)

    def synth(self, days):
        subprocess.run([sys.executable, HERE / "synth.py", self.d, "--days", str(days), "--net"], check=True, stdout=subprocess.DEVNULL)
        return list(S.read_rows(str(self.d / "rollups.jsonl")))

    def window(self):
        """A rollup as the daemon makes it, every field filled."""
        w = B.new_window(1_790_000_000)
        w.update(t1=1_790_000_300, awake_s=200.0, susp_s=100.0, chg_s=1.5, chg_mAh=2.5, dis_s=290.0, plug_s=1.5, self_cpu_s=.25,
                 cap0=50, cap1=49, seen=[300, 200], events=[["plug", 1_790_000_005, 50]], trk=[[0, 200, 50, 1, -120], [200, 100, 49, 8, None]])
        w["scr"].update(on_s=100.0, off_s=200.0, on_mAh=5.0, off_mAh=1.0, on_drop=1, bright_s=45.0)
        w["meas"].update(int_mAh=6.0, cap_drop=1)
        w["comp"], w["comp_s"], w["susp"] = {"cpu": 1.5}, {"screen": 100.0}, {"success": 2, "fail": 0}
        w["apps"] = {"foot": ["app", 1.5, 0.25, 0.5, 0.5], "rtkit": ["system-service", 0.0, 0.0, 0.0, 0.0]}
        w["net"] = {"foot": ["app", 5000, 6000, 0, 7000, 0, 0], "tailscaled": ["system-service", 0, 90000, 1000, 0, 0, 0]}
        w["pw"] = {"on": [100.0, 180.5, 100.0], "sleep": [100.0, 3.5, 0.0], "v": [390.0, 100.0]}
        w["cpuwake"], w["wake"] = {"foot": ["app", 40, 12]}, {"rtc": [1, 2, 30, 0]}
        return dict(B.compact(w, B.DEFAULTS), boot="abcd1234", profile="made up")

    def test_a_rollup_of_the_daemon_comes_out_the_same(self):
        r = self.window()
        self.assertTrue(all(r[k] for k in B.new_window(0) if k not in ("v", "front")),
                        "a new field of the window is missing in this test")   # front: as app.screen_s, in more
        r.pop("front")
        self.s.rollup(r)
        self.assertEqual(S.rollups(self.s.db), [r])

    def test_the_old_files_come_out_the_same_and_only_once(self):
        rows = self.synth(3)
        self.assertTrue(any(r["net"] for r in rows) and any(r["cpuwake"] for r in rows))
        old = {k: v for k, v in rows[0].items() if k not in ("net", "cpuwake", "seen", "dis_s", "chg_s", "chg_mAh")}     # before 0.2 and 0.4
        old.update(t0=rows[0]["t0"] - 900, t1=rows[0]["t0"])
        ch, pr = [{"v": 1, "t0": 5, "t1": 900, "pts": [[0, 5, 900]]}], [{"t0": i, "t1": i, "k": "left"} for i in (1, 1, 2)]
        for name, x in (("rollups", [old, *rows]), ("charges", ch), ("predictions", pr)):
            (self.d / (name + ".jsonl")).write_text("".join(S.dump(r) + "\n" for r in x) + '{"half a li')
        self.s.take_over(str(self.d))
        self.assertEqual(self.s.take_over(str(self.d)), {})
        self.assertEqual(S.rollups(self.s.db), [old, *rows])
        self.assertEqual((S.charges(self.s.db), S.predictions(self.s.db)), (ch, pr))

    def test_hours_and_days_keep_the_sums(self):
        rows = self.synth(12)
        for r in rows:                                          # more apps than an hour keeps
            r["net"].update({"app %d" % i: ["app", i, 0, 0, 0, 0, 1] for i in range(14)})
            self.s.rollup(r)
        self.assertTrue(self.s.due())
        self.assertTrue(self.s.thin())
        self.assertFalse(self.s.due() or self.s.thin())         # nothing left to do
        hours, days = S.rollups(self.s.db), S.rollups(self.s.db, by_day=True)
        self.assertLess(len(days), len(hours))
        self.assertLess(len(hours), len(rows))
        for pick in (lambda r: r["awake_s"], lambda r: r["scr"]["off_mAh"], lambda r: r["chg_mAh"], lambda r: r["seen"][0], lambda r: len(r["events"]),
                     mah, lambda r: sum(sum(a[1:]) for a in r["net"].values()),
                     lambda r: sum(a[2] for a in r["cpuwake"].values())):
            for got in (hours, days):
                self.assertAlmostEqual(sum(map(pick, got)), sum(map(pick, rows)), places=3)
        self.assertLessEqual(max(len(r["net"]) for r in days if r.get("n", 1) > 1), 12)
        self.assertFalse([r for r in hours if r["chg_s"] and r["dis_s"] and r.get("n", 1) > 1 and min(r["chg_s"], r["dis_s"]) > 900])

    def test_a_wrong_clock_loses_nothing(self):
        rows, year = self.synth(4), 400 * 86400
        for i, r in enumerate(rows):
            self.s.rollup(dict(r, t0=r["t0"] + year, t1=r["t1"] + year) if 100 <= i < 103 else r)
        for _ in range(2):
            self.s.thin()
            for day in (False, True):
                self.assertAlmostEqual(sum(map(mah, S.rollups(self.s.db, by_day=day))), sum(map(mah, rows)), places=3)

    def test_at_the_limit_the_oldest_goes_and_charges_stay(self):
        rows = self.synth(12)
        for r in rows:
            self.s.rollup(r)
        self.s.charge({"t0": 5, "t1": 600}, running=True)
        self.s.charge({"t0": 5, "t1": 900})
        self.s.thin()
        self.assertEqual(S.rollups(self.s.db)[0]["t0"], rows[0]["t0"])
        size = S.used(self.s.db)
        self.s.thin(limit=size - 1, remove=size // 4)
        left = S.rollups(self.s.db)
        self.assertLess(S.used(self.s.db), size * .76)
        self.assertGreater(left[0]["t0"], rows[0]["t0"])
        self.assertEqual(left[-1], rows[-1])
        self.assertEqual(S.charges(self.s.db), [{"t0": 5, "t1": 900}])

    def test_no_address_gets_in_and_old_predictions_go(self):
        r = self.window()
        for part, row in (("apps", ["app", 1.5, 0, 0.5, 0]), ("net", ["app", 5, 0, 0, 0, 0, 0]), ("cpuwake", ["app", 4, 1])):
            r[part] = {"web:secret.example": row, S.BROWSER: row, "chrome-app:secret": row, "foot": row}
        self.s.add_metrics([("memory", "mem.app", "MB", "avg"), ("memory", "mem.app_max", "MB", "max")])
        r["more"] = [["mem.app", "app", "web:secret.example", 5], ["mem.app", "app", "foot", 7]]
        (self.d / "rollups.jsonl").write_text(S.dump(r))
        self.s.take_over(str(self.d))
        self.s.rollup(dict(r, t0=r["t1"], t1=r["t1"] + 300))
        for got in S.rollups(self.s.db):
            self.assertEqual((got["apps"][S.BROWSER], got["net"][S.BROWSER][1], got["cpuwake"][S.BROWSER]), (["app", 4.5, 0, 1.5, 0], 15, ["app", 12, 3]))
            self.assertEqual(sorted(got["more"]), [["mem.app", "app", "foot", 7], ["mem.app", "app", S.BROWSER, 5]])
        self.assertNotIn("secret", " ".join(self.s.db.iterdump()))
        S.PREDICTIONS = 3
        for i in range(5):
            self.s.prediction({"t0": i, "t1": i})
        self.s.thin()
        self.assertEqual([p["t0"] for p in S.predictions(self.s.db)], [2, 3, 4])

    def test_a_failed_write_leaves_nothing_behind(self):
        r = self.window()
        with self.assertRaises(sqlite3.Error):
            self.s.rollup(dict(r, boot="new", trk=[[0, "x", 1, 1, 1]]))
        self.assertEqual(S.rollups(self.s.db), [])
        self.s.rollup(dict(r, boot="new"))
        self.assertEqual(S.rollups(self.s.db)[0]["boot"], "new")

    def test_a_reader_works_and_cannot_write(self):
        self.s.rollup(self.window())
        p = str(self.d / "history.db")
        for stopped in (False, True):
            if stopped:                                         # a clean stop: the file is alone in a folder that can't be written
                self.s.close()
                self.assertFalse(os.path.exists(p + "-wal"))
                os.chmod(self.d, 0o555)
                self.addCleanup(os.chmod, self.d, 0o755)
            ro = S.connect_ro(p)
            self.assertEqual(len(S.rollups(ro)), 1)
            with self.assertRaises(sqlite3.OperationalError):
                ro.execute("DELETE FROM span")
            ro.close()

    def test_old_names(self):
        """Stored before today's naming rule: shown under today's names everywhere, no number lost, nothing in the file changed."""
        old = {"chrome-192.0.2.7__page-Default": ["app", 1, 0, 10, 0], S.BROWSER: ["app", 2, 0, 5, 0], "thorium-secret.example__-Default": ["app", 1, 0, 1, 0],
               "sshd@3-192.0.2.1:22-192.0.2.9:5000": ["system-service", 1, 0, 2, 0], "sshd@4-192.0.2.1:22-192.0.2.9:5001": ["system-service", 1, 0, 3, 0],
               "wayland-wm@hyprland.desktop": ["session", 1, 0, 4, 0], "a-b__c": ["system", 1, 0, 7, 0]}
        new = {S.BROWSER: ["app", 4, 0, 16, 0], "sshd": ["system-service", 2, 0, 5, 0], "wayland-wm@hyprland.desktop": ["session", 1, 0, 4, 0], "a-b__c": ["system", 1, 0, 7, 0]}
        r = dict(self.window(), apps=old)
        rule, S.no_sites = S.no_sites, lambda r: r              # as a version without the rule wrote it
        self.s.rollup(r)
        S.no_sites = rule
        names = self.s.db.execute("SELECT name FROM label ORDER BY id").fetchall()
        self.assertEqual(S.rollups(self.s.db)[0]["apps"], new)
        sys.path.insert(0, str(HERE.parent / "lib"))            # history.py finds store.py beside it
        page = load("history", HERE.parent / "lib/history.py").Page("day", r["t1"], lambda r: 1.0)
        page.store(self.s.db)
        text = json.dumps(page.out(4000))
        self.assertNotRegex(text, "192[.]0|secret")
        self.assertEqual({a["name"]: a["sum"]["mAh"] for a in page.out(4000)["apps"] if "mAh" in a["sum"]}, {k: round(v[3] * 290 / 300, 1) for k, v in new.items()})   # off the cable
        self.assertEqual(self.s.db.execute("SELECT name FROM label ORDER BY id").fetchall(), names)


def compare(folder):
    """A history that stays where it is: says only how much there is and which fields differ."""
    with tempfile.TemporaryDirectory() as t:
        s = S.Store(os.path.join(t, "history.db"))
        print("taken over:", s.take_over(folder), "%d kB" % (S.used(s.db) // 1000))
        want = list(S.read_rows(os.path.join(folder, "rollups.jsonl")))
        for r in want:                                          # rows from before 0.2.0 have fewer numbers and no level track
            r.setdefault("trk", [])
            r["apps"] = {k: a + [0] * (5 - len(a)) for k, a in r["apps"].items()}
        got = {(r["t0"], r["t1"]): r for r in S.rollups(s.db)}
        bad = {k for r in want for k in {*r, *got.get((r["t0"], r["t1"]), {})} if r.get(k) != got.get((r["t0"], r["t1"]), {}).get(k)}
        print("rows as recorded:", len(want), "fields that differ:", sorted(bad) or "none")
        s.thin()
        print("after thinning: %d rows, %d kB" % (len(S.rollups(s.db)), S.used(s.db) // 1000))
        s.close()
        return bool(bad)


if __name__ == "__main__":
    sys.exit(compare(sys.argv[1])) if len(sys.argv) > 1 else unittest.main()
