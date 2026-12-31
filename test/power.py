#!/usr/bin/python3
# SPDX-License-Identifier: MIT
"""lib/power.py: watts as the gauge measured them. Made-up rows."""
import json
import os
import pathlib
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
os.environ["TZ"] = "UTC"
time.tzset()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
import power as W  # noqa: E402

DAY0 = 1_750_032_000                          # midnight
HOUR = 3600


def gauge(ma, cn=None, uv=4_000_000):
    return {"ua": -ma * 1000, "uv": uv, "cn": cn and int(cn * 1000)}


def new(t, secs, on=False, ma=250, asleep=0, gone=None):
    """A row as it is written now, from one reading at each end."""
    w = {"t0": t, "t1": t + secs, "awake_s": secs - asleep, "susp_s": asleep, "plug_s": 0}
    W.measure(w, gauge(ma, 3000), gauge(ma, None if gone is None else 3000 - gone), on, on, secs - asleep, asleep)
    return w


def old(t, secs, flags, ma, cap0=80, cap=80):
    return {"t0": t, "t1": t + secs, "awake_s": 0 if flags & 8 else secs, "susp_s": secs if flags & 8 else 0, "cap0": cap0,
            "plug_s": secs if flags & 2 else 0, "trk": [[0, secs, cap, flags, ma]]}


def run(rows, full=3700, **kw):
    return W.power(rows, rows[-1]["t1"], full, **kw)


class Power(unittest.TestCase):
    def test_awake(self):
        d = run([new(DAY0 + i * 900, 900, on=i < 2, ma=500 if i < 2 else 250) for i in range(6)])
        self.assertEqual((d["since"]["on"], d["since"]["off"]), ({"W": 2.0, "s": 1800}, {"W": 1.0, "s": 3600}))
        self.assertEqual((d["idle"]["W"], d["idle"]["of"], d["idle"]["lasts_h"], d["since"]["running"]), (1.0, "since", 14.8, True))
        self.assertAlmostEqual(d["since"]["W"], 4 / 3, 3)

    def test_asleep_by_the_counter(self):
        # a minute awake at 250 mA (4.17 mAh) and 59 asleep; 10 mAh gone in all
        d = run([new(DAY0, 3600, asleep=3540, gone=10)])["since"]
        self.assertAlmostEqual(d["sleep"]["W"], (10 - 250 / 60) * 4 / 1000 / (3540 / 3600), 3)

    def test_asleep_without_a_counter(self):
        self.assertIsNone(run([new(DAY0, 7200, asleep=7140)])["idle"])             # never the awake minute alone
        self.assertIsNone(run([new(DAY0, 7200, asleep=7140, gone=-900)])["idle"])    # the counter was set anew
        rows = [old(DAY0 + i * 7200, 7200, 8, -200, 80 - i, 79 - i) for i in range(4)]
        self.assertIsNone(run(rows[:2])["idle"])
        w = run(rows)["idle"]["W"]                                              # 4 % in 8 h
        self.assertAlmostEqual(w, 0.04 * 3700 * W.volts(77.5) / 1000 / 8, 2)

    def test_the_cable_doesnt_count(self):
        rows = [old(DAY0, HOUR, 0, -250), old(DAY0 + HOUR, HOUR, 6, 900), old(DAY0 + 2 * HOUR, HOUR, 3, -700), old(DAY0 + 3 * HOUR, HOUR, 1, -500)]
        d = run(rows)
        self.assertEqual((d["since"]["t0"], d["since"]["s"], d["days"][0]["s"]), (DAY0 + 3 * HOUR, 3600, 7200))
        self.assertEqual(d["idle"]["of"], "day")                                # none since then: the day has it
        self.assertFalse(run(rows[:2])["since"]["running"])

    def test_a_change_of_the_screen_isnt_idle(self):
        w = new(DAY0, HOUR)                                                    # 1 W for an hour, then someone looks at it
        W.measure(w, gauge(250), gauge(1000), False, True, 120, 0)
        W.measure(w, gauge(1000), gauge(1000), True, True, 600, 0)
        w["t1"] += 720
        w["awake_s"] += 720
        w["scr"] = {"on_s": 600}
        d = run([w])
        self.assertEqual((d["idle"]["W"], d["idle"]["s"], d["since"]["s"], d["since"]["mix"]["s"]), (1.0, 3600, 4320, 120))
        # hours merged from dark rows and rows in use keep that; the average has all of it
        self.assertAlmostEqual(d["since"]["W"], (1.0 * 3600 + 2.5 * 120 + 4.0 * 600) / 4320, 3)
        before = dict(w, pw={k: v for k, v in w["pw"].items() if k != "mix"})      # from 0.6.0: can't be told apart
        self.assertIsNone(run([before])["idle"])
        self.assertEqual(run([before])["since"]["off"]["s"], 0)

    def test_older_rows_only_when_dark(self):
        used = [dict(old(DAY0 + i * 900, 900, 0, -400), scr={"on_s": 90}) for i in range(4)]
        dark = [dict(old(DAY0 + HOUR + i * 900, 900, 0, -220), scr={"on_s": 30}) for i in range(4)]
        self.assertIsNone(run(used)["idle"])
        self.assertAlmostEqual(run(used + dark)["idle"]["W"], 0.22 * W.volts(80), 3)
        self.assertGreater(run(used + dark)["since"]["W"], 0.3 * W.volts(80))

    def test_too_little(self):
        d = run([new(DAY0, 300)])
        self.assertEqual((d["since"], d["idle"], d["best"], d["days"][0]["idle"]), (None, None, None, None))
        self.assertEqual(run([new(DAY0, 900)])["since"]["on"]["W"], None)

    def test_hours_and_days(self):
        rows = [new(DAY0 + i * HOUR, HOUR, ma=m) for i, m in enumerate((250, 125, 500))] + [new(DAY0 + 86400, HOUR, ma=100)]
        d = run(rows, names=[(DAY0 - 9, "1.1"), (DAY0 + 50, "1.2"), (DAY0 + 90000, "1.3")])
        self.assertEqual((d["best"]["t0"], d["worst"]["t0"], d["worst"]["W"]), (DAY0 + 86400, DAY0 + 2 * HOUR, 2.0))
        self.assertEqual([x["releases"] for x in d["days"]], [["1.1", "1.2"], ["1.2", "1.3"]])
        self.assertEqual([x["idle"] for x in d["days"]], [1.167, 0.4])

    def test_odd_rows(self):
        run([{"t0": DAY0, "t1": DAY0 + 900}, dict(old(DAY0, 900, 0, None), cap0=None), {"t0": 5, "t1": 9}, new(DAY0 + 900, 900)])

    def test_steps_add_up_to_the_whole(self):
        """The page adds up steps itself: the same watts as from the rows, however they are cut."""
        rows = [new(DAY0 + i * 900, 900, ma=m) for i, m in enumerate((250, 125, 500, 300))]
        whole = run(rows)["since"]
        for cut in (1, 2, 4):
            steps = [W.step(rows[i:i + cut]) for i in range(0, 4, cut)]
            for k in ("on", "off", "sleep"):
                secs, mwh, known = (sum(x[k][j] for x in steps if k in x) for j in range(3))
                self.assertEqual(secs, whole[k]["s"])
                if whole[k]["W"] is not None:
                    self.assertAlmostEqual(mwh / known * 3.6, whole[k]["W"], 2)
        self.assertEqual(W.step([{"t0": DAY0, "t1": DAY0 + 900, "plug_s": 900}]), {})
        r = new(DAY0, 900)
        r["pw"] = dict(r["pw"], sleep=[0, -20.0, 0])
        self.assertEqual(W.step([r])["sleep"][:3], [0, -20.0, 0], "a correction without seconds counts")

    def test_releases(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d, "log")
            p.write_text("[2026-12-24T10:07:55+0530] [ALPM] upgraded omamobile-sm8150-release (1.2.8-1 -> 1.2.9-1)\n"
                         "[2026-12-24T10:07:55+0530] [ALPM] upgraded omamobile-shell (1.44-1 -> 1.45-1)\n[x] -release (\n")
            self.assertEqual([n for _t, n in W.releases(p)], ["1.2.9"])
        self.assertEqual(W.releases("/nowhere"), [])

    def test_the_command(self):
        with tempfile.TemporaryDirectory() as d:
            now = int(time.time())
            rows = [dict(new(now - 7200 + i * 900, 900), v=1) for i in range(6)]
            pathlib.Path(d, "rollups.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            out = os.popen("OMB_ROOT=%s OMB_STATE_DIR=%s OMB_RUN_DIR=%s %s %s power" % (
                d, d, d, sys.executable, pathlib.Path(__file__).parent.parent / "bin/omamobile-battery")).read()
            self.assertEqual(json.loads(out)["since"]["off"], {"W": 1.0, "s": 5400})


if __name__ == "__main__":
    unittest.main()
