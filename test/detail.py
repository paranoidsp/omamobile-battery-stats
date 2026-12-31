#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""lib/detail.py on a made-up phone: the time awake in the dark by reason, what woke it, failed sleeps, the chip, devices."""
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

sys.dont_write_bytecode = True
LIB = pathlib.Path(__file__).resolve().parent.parent / "lib"


def load(name):
    spec = importlib.util.spec_from_file_location(name, LIB / (name + ".py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


D, S = load("detail"), load("store")
T = 1_800_000_000
P = "omamobile-sleepd: "


class Reasons(unittest.TestCase):
    def test_lines(self):
        for line, want in (
                ("not sleeping: Stay awake is on", ("Stay awake is on", None)),
                ("not sleeping: a sleep inhibitor is held (Omamobile calls)", ("inhibitor: Omamobile calls", None)),
                ("not sleeping: a sleep inhibitor is held (x <https://a.example/y>)", ("inhibitor: another", None)),
                ("not sleeping: audio is playing (bluez_output.AA_BB_CC_DD_EE_FF.1)", ("audio is playing", None)),
                ("not sleeping: an alarm is due soon (mobile-os-alarm-dentist.timer)", ("an alarm is due soon", None)),
                ("not sleeping: the omamobile-sleep toggle is off (the screen is off and locked; Settings)", ("the omamobile-sleep toggle is off", None)),
                ("not sleeping: something new with a name", ("another reason", None)),
                ("resumed, woken by IRQ 111: 3 0 0 GICv3 1 Edge pm8941_pwrkey", (D.WOKE, "pm8941_pwrkey")),
                ("resumed, woken by no wake IRQ recorded", (D.WOKE, "no interrupt recorded")),
                ("sleeping (dark resume, 5 s grace)", (D.ASLEEP, None)),
                ("watching: sleep 30 s after", (None, None))):
            self.assertEqual(D.reason(P + line), want, line)

    def test_seconds_add_up_to_the_time_awake_in_the_dark(self):
        events = [(T + 30, P + "not sleeping: Stay awake is on"), (T + 230, P + "not sleeping: the cable is in"),
                  (T + 300, P + "sleeping (x)"), (T + 1300, P + "resumed, woken by IRQ 1: 2 rtc")]
        dark = [(T, T + 120, 120, True), (T + 120, T + 240, 120, True), (T + 240, T + 1320, 80, True)]
        said, woke, state = D.share(dark, events, None)
        self.assertAlmostEqual(sum(said.values()), 320)
        self.assertAlmostEqual(said[D.NONE], 30)
        self.assertAlmostEqual(said["Stay awake is on"], 200)
        # the last stretch: 60 s before "sleeping" and 20 s after "resumed"; the time asleep counts for nothing
        self.assertAlmostEqual(said["the cable is in"], 10 + 60)
        self.assertAlmostEqual(said[D.WOKE], 20)
        self.assertEqual((woke, state), ({"rtc": 1}, D.WOKE))
        # the screen on ends what held; "sleeping" without a "resumed" is time spent trying
        said, _, _ = D.share([(T, T + 10, 10, False), (T + 10, T + 70, 60, True)], [], "Stay awake is on")
        self.assertEqual(said, {D.NONE: 60})
        said, _, _ = D.share([(T, T + 100, 100, True)], [(T + 40, P + "sleeping (x)"), (T + 70, P + "not sleeping: the cable is in")], None)
        self.assertEqual(said, {D.NONE: 40, D.GOING: 30, "the cable is in": 30})


class Phone(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = pathlib.Path(t.name)
        self.now = T
        self.lines = []
        self.c = {"STATE_DIR": str(self.d / "state")}
        for name, ms, status in (("ac4a000.cci", 1000, "active"), ("ufs", 5000, "suspended"), ("genpd:0:cpu1", 1, "active"),
                                 ("hci0:AA:BB:CC:DD:EE:FF", 1, "active"), ("plain", 0, "unsupported"), ("0-02", 1, "active")):
            self.dev(name, ms, status)
        self.counters(0, 0, 0)
        self.put("proc/net/route", "Iface Destination Gateway Flags RefCnt Use Metric Mask\nwlan0 00000000 1 3 0 0 600 00000000\n")
        self.study = self.make()

    def make(self):
        return D.Detail(self.c, str(self.d), journal=lambda since: self.lines, powersave=lambda: "off", clock=lambda: self.now)

    def put(self, path, text):
        p = self.d / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(text))

    def dev(self, name, ms, status="active"):
        self.put("sys/devices/platform/%s/power/runtime_active_time" % name, ms)
        self.put("sys/devices/platform/%s/power/runtime_status" % name, status)

    def counters(self, fail, count, ticks):
        self.put("sys/power/suspend_stats/fail", fail)
        self.put("sys/power/suspend_stats/last_failed_dev", "1d84000.ufshc")
        self.put("sys/power/suspend_stats/last_failed_step", "suspend")
        self.put("sys/power/suspend_stats/last_failed_errno", "-16")
        self.put("sys/kernel/debug/qcom_stats/cxsd", "Count: %d\nLast Entered At: 1\nLast Exited At: 2\nAccumulated Duration: %d\n" % (count, ticks))

    def snap(self, at, mono, screen=False):
        return {"wall": T + at, "mono": mono, "boot": at, "screen": screen, "bright": 0.3, "tis": [{300000: at}]}

    def test_a_rollup(self):
        self.lines = [(T + 1, P + "not sleeping: Stay awake is on")]
        a, b, c = self.snap(0, 0), self.snap(100, 100), self.snap(700, 160)
        self.study.sample(a, b)
        self.dev("ac4a000.cci", 1000 + 90_000)
        self.counters(2, 3, 5 * D.TICKS)
        self.study.sample(b, c, {"tech": 1 << 14})
        got = {(m, n): v for m, _k, n, v in self.study.values()}
        self.assertAlmostEqual(sum(v for (m, _), v in got.items() if m == "why.awake_s"), 160)
        self.assertEqual(got["dev.on_s", "ac4a000.cci"], 60)
        self.assertEqual(got["dev.seen_s", "dark"], 60)
        self.assertFalse([k for k in got if k[1].startswith(("genpd", "hci", "plain", "0-02"))] or ("dev.on_s", "ufs") in got)
        self.assertEqual(got["why.failed", "1d84000.ufshc (suspend, -16)"], 2)
        self.assertEqual((got["chip.count", "cxsd"], got["chip.s", "cxsd"]), (3, 5))
        self.assertNotIn(("chip.s", "aosd"), got)                      # the kernel doesn't have it here
        self.assertEqual((got["route.s", "Wi-Fi"], got["wifi.ps_s", "off"], got["mobile.tech_s", "LTE"]), (160, 160, 60))
        self.assertEqual(got["clock.MHz", "cluster0"], 300)
        self.assertEqual(self.study.values(), [])                      # nothing sampled since
        self.study.sample(c, self.snap(800, 260))
        again = {(m, n): v for m, _k, n, v in self.study.values()}
        self.assertEqual(again["chip.s", "cxsd"], 0)                   # never reached is said, not left out
        s = S.Store(str(self.d / "h.db"))
        self.addCleanup(s.close)
        s.add_metrics(self.study.metrics)
        s.rollup({"t0": T, "t1": T + 700, "awake_s": 160, "susp_s": 540, "more": [[m, k, n, v] for (m, k, n), v in
                                                                                 ((("why.awake_s", "reason", "x"), 3),)]})

    def test_the_switch_and_the_end(self):
        a, b = self.snap(0, 0), self.snap(10, 10, True)
        self.study.sample(a, b)
        self.assertEqual(int((self.d / "state" / D.UNTIL).read_text()), T + 14 * 86400)
        self.assertTrue(self.study.values())
        self.c["DRAIN_DETAIL"] = "off"
        self.study.sample(a, b)
        self.assertEqual(self.study.values(), [])
        del self.c["DRAIN_DETAIL"]
        self.now = T + 14 * 86400 + 1
        self.study = self.make()
        self.study.sample(a, b)
        self.assertEqual(self.study.values(), [])
        (self.d / "state" / D.UNTIL).unlink()                          # what "switched on again" does
        self.study.sample(a, b)
        self.assertTrue(self.study.values())


if __name__ == "__main__":
    unittest.main()
