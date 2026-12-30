#!/usr/bin/python3
# SPDX-License-Identifier: MIT
"""`omamobile-battery cost`: the recorder's own processor time, judged and named by release. Made-up rows.
Usage: python3 -I test/cost.py PROGRAM"""
import json
import os
import subprocess
import sys
import tempfile
import unittest

PROGRAM = os.path.abspath(sys.argv.pop(1))
NOW = 1_800_000_000


def row(k, pct, release="1.5.7", screen=1.0, awake=900, asleep=0):
    """The k-th quarter of an hour before now."""
    r = {"v": 1, "t0": NOW - (k + 1) * 900, "t1": NOW - k * 900, "awake_s": awake, "susp_s": asleep,
         "scr": {"on_s": awake * screen}, "self_cpu_s": awake * pct / 100.0}
    if release:
        r["release"] = release
    return r


class Cost(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.env = dict(os.environ, OMB_ROOT=self.tmp + "/root", OMB_STATE_DIR=self.tmp + "/state", OMB_RUN_DIR=self.tmp + "/run",
                        OMB_CONF=self.tmp + "/none.conf", PYTHONDONTWRITEBYTECODE="1")
        for d in ("root/var/log", "state", "run"):
            os.makedirs(os.path.join(self.tmp, d))
        self.write("root/clock", json.dumps({"wall": NOW, "mono": 90000, "boot": 90000}))

    def write(self, name, text):
        with open(os.path.join(self.tmp, name), "w") as f:
            f.write(text)

    def cost(self, rows):
        self.write("state/rollups.jsonl", "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        p = subprocess.run([sys.executable, PROGRAM, "cost"], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(p.stderr, "")
        return p.returncode, p.stdout

    def test_below(self):
        rc, out = self.cost([row(k, 0.38) for k in range(8)])
        self.assertEqual(rc, 0, out)
        self.assertIn("screen on: 0.38 % of one core", out)

    def test_above_with_the_screen_on_only(self):
        rc, out = self.cost([row(k, 0.42) for k in range(8)] + [row(k, 0.05, screen=0) for k in range(8, 40)])
        self.assertEqual(rc, 1, out)
        self.assertIn("screen on: 0.42 %", out)
        self.assertIn("screen off: 0.05 %", out)
        rc, out = self.cost([row(k, 0.1) for k in range(8)] + [row(k, 0.9, screen=0) for k in range(8, 16)])
        self.assertEqual(rc, 0, out)

    def test_a_mixed_row_is_neither(self):
        rc, out = self.cost([row(k, 0.1) for k in range(8)] + [row(8, 5.0, screen=0.5)])
        self.assertEqual(rc, 0, out)
        self.assertIn("screen on and off in one row: 5.00 %", out)

    def test_too_little(self):
        self.assertEqual(self.cost([])[0], 2)
        self.assertEqual(self.cost([row(k, 0.9) for k in range(7)])[0], 2)                          # 1 h 45
        self.assertEqual(self.cost([row(k, 0.9) for k in range(100, 120)])[0], 2)                   # more than a day ago
        self.assertEqual(self.cost([row(k, 0.9, screen=0) for k in range(8)])[0], 2)                # never on

    def test_the_live_window_doesnt_count(self):
        live = row(0, 0, awake=36000)
        self.write("run/current.json", json.dumps({"window": live}))
        self.assertEqual(self.cost([row(k, 0.42) for k in range(8)])[0], 1)

    def test_two_releases_in_a_day(self):
        rc, out = self.cost([row(k, 0.65, "1.5.8") for k in range(8)][::-1] + [row(k, 0.31) for k in range(8, 16)])
        self.assertEqual(rc, 1, out)
        self.assertIn("0.65 % on 1.5.8", out)
        self.assertIn("0.31 % on 1.5.7", out)

    def test_no_release(self):
        rc, out = self.cost([row(k, 0.2, None) for k in range(8)])
        self.assertEqual(rc, 0, out)
        self.assertIn("0.20 % on an unrecorded release", out)

    def test_each_start_keeps_the_release(self):
        start = ("import importlib.machinery as m, importlib.util as u, sys\n"
                 "l = m.SourceFileLoader('omb', sys.argv[1]); o = u.module_from_spec(u.spec_from_loader('omb', l)); l.exec_module(o)\n"
                 "o.Daemon(o.conf()).write_rollup(o.new_window(%d))\n" % NOW)

        def started():
            subprocess.run([sys.executable, "-c", start, PROGRAM], env=self.env, check=True, capture_output=True, timeout=60)
            with open(self.tmp + "/state/rollups.jsonl") as f:
                return json.loads(f.readlines()[-1]).get("release")

        self.assertIsNone(started())                                               # no log
        line = "[2027-01-%02dT10:00:00+0000] [ALPM] %s omamobile-sm8150-release (%s)\n"
        log = line % (1, "installed", "1.5.7-1")
        self.write("root/var/log/pacman.log", log)
        self.assertEqual(started(), "1.5.7")
        self.write("root/var/log/pacman.log", log + line % (2, "upgraded", "1.5.7-1 -> 1.5.8-1"))
        self.assertEqual(started(), "1.5.8")


if __name__ == "__main__":
    unittest.main()
