#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Review of lib/store.py: no history lost or counted twice. Made-up data only (synth.py)."""
import importlib.machinery, importlib.util, json, os, pathlib, stat, subprocess, sys, tempfile, unittest
HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    m = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(m)
    return m


S, B = load("store", HERE.parent / "lib/store.py"), load("battery", HERE.parent / "bin/omamobile-battery")
YEAR = 400 * 86400
awake = lambda rows: round(sum(r["awake_s"] + r["susp_s"] for r in rows))


class Review(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = pathlib.Path(t.name)
        self.s = S.Store(str(self.d / "history.db"))
        self.s.db.execute("PRAGMA synchronous=OFF")               # only here, for speed
        self.addCleanup(self.s.close)

    def synth(self, days):
        subprocess.run([sys.executable, HERE / "synth.py", self.d, "--days", str(days), "--net"], check=True, stdout=subprocess.DEVNULL)
        return list(S.read_rows(str(self.d / "rollups.jsonl")))

    def both(self, total, what=""):
        for day in (False, True):
            self.assertEqual(awake(S.rollups(self.s.db, by_day=day)), total, what + (" (days)" if day else " (hours)"))

    def old_thin(self):
        B.thin(dict(B.DEFAULTS, STATE_DIR=str(self.d)), force=True)

    def test_files_that_the_old_version_thinned(self):
        """The hours are also in the days: after the take-over each stretch of time counts once."""
        total = awake(self.synth(20))
        self.old_thin()
        self.assertTrue((self.d / "days.jsonl").exists())
        self.s.take_over(str(self.d))
        self.both(total, "taken over")
        self.s.thin()
        self.both(total, "and thinned")

    def test_take_over_again_after_thinning(self):
        total = awake(self.synth(20))
        self.s.take_over(str(self.d))
        self.s.thin()
        self.both(total, "first")
        self.s.take_over(str(self.d))
        self.both(total, "same files again")
        self.old_thin()
        self.s.take_over(str(self.d))
        self.both(total, "files thinned by the old version, again")

    def test_a_cut_in_the_old_versions_move(self):
        """moving.json holds hours that are in no other file."""
        total = awake(self.synth(20))
        real, B.finish_move = B.finish_move, lambda c: None
        try:
            self.old_thin()
        finally:
            B.finish_move = real
        self.assertTrue((self.d / "moving.json").exists())
        self.s.take_over(str(self.d))
        self.both(total)

    def test_one_odd_line_does_not_stop_the_rest(self):
        rows = self.synth(2)
        bad = {k: v for k, v in rows[5].items() if k != "susp_s"}
        (self.d / "rollups.jsonl").write_text("".join(S.dump(r) + "\n" for r in [*rows[:5], bad, *rows[6:]]))
        self.s.take_over(str(self.d))
        self.assertGreaterEqual(len(S.rollups(self.s.db)), len(rows) - 1)

    def test_last_span_with_a_wrong_clock(self):
        for off in (YEAR, None):
            with self.subTest(off):
                self.setUp()
                rows = self.synth(12)
                r = rows[-1]
                rows[-1] = dict(r, t0=r["t0"] + YEAR, t1=r["t1"] + YEAR) if off else dict(r, t0=1000, t1=1000 + r["t1"] - r["t0"])
                for x in rows:
                    self.s.rollup(x)
                self.s.thin()
                self.both(awake(rows))
                for x in self.synth(12)[-3:]:
                    self.s.rollup(dict(x, t0=x["t0"] + 86400, t1=x["t1"] + 86400))
                self.s.thin()
                self.both(awake(rows) + awake(self.synth(12)[-3:]))

    def test_pruned_history_is_a_clean_cut(self):
        """After the limit: what is left is exactly the newest part, once, also after more thinning."""
        rows = self.synth(25)
        for r in rows:
            self.s.rollup(r)
        self.s.thin()
        size = S.used(self.s.db)
        self.s.thin(limit=size - 1, remove=size // 4)
        for again in range(2):
            hours, days = S.rollups(self.s.db), S.rollups(self.s.db, by_day=True)
            left = awake(r for r in rows if r["t0"] >= hours[0]["t0"])
            self.assertLessEqual(abs(awake(hours) - left), 7200)
            self.assertLessEqual(abs(awake(days) - awake(hours)), 0)
            self.s.thin()


if __name__ == "__main__":
    unittest.main()
