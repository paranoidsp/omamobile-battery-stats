#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""lib/modules.py on a made-up /proc and /sys, and its values through lib/store.py."""
import contextlib
import importlib.util
import io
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


M, S = load("modules"), load("store")
APP = "/user.slice/user@1000.service/app.slice/app-foot-1.scope"
ANDROID = "/system.slice/waydroid-container.service"
PATHS = ["/", "/user.slice", "/user.slice/user@1000.service", "/user.slice/user@1000.service/app.slice", APP, ANDROID, ANDROID + "/uid_1/pid_2"]


class All(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = pathlib.Path(t.name)
        self.put("proc/meminfo", "MemTotal:       8000000 kB\nMemFree: 1 kB\nMemAvailable:    3000000 kB\n")
        self.memory(100)
        self.put("sys/fs/cgroup" + ANDROID + "/memory.stat", "anon 900000000\n")
        self.put("sys/fs/cgroup/user.slice/memory.stat", "anon 5000000000\n")          # a parent: its children are in it
        for i, (kind, v) in enumerate((("cpu0-thermal", 41000), ("cpu4-top-thermal", 52000), ("gauge", 99000), ("skin", 33000), ("gpu-thermal", 0))):
            self.put("sys/class/thermal/thermal_zone%d/type" % i, kind + "\n")
            self.put("sys/class/thermal/thermal_zone%d/temp" % i, v)
        self.put("sys/class/power_supply/gauge/type", "Battery\n")
        self.put("sys/class/power_supply/gauge/temp", 305)
        self.disk(1000, 2000)
        self.m = M.Modules(lambda p: ("app", "foot") if p == APP else ("app", "Android"), str(self.d))
        self.m.every = dict.fromkeys(self.m.every, 1)
        self.m.modem_manager = lambda: json.dumps({"type": "a", "data": [{"/Modem/0": {"org.freedesktop.ModemManager1.Modem": {
            "SignalQuality": {"type": "(ub)", "data": [60, True]}}}}]})

    def put(self, path, text):
        p = self.d / path.lstrip("/")
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(str(text))

    def memory(self, mb):
        self.put("sys/fs/cgroup" + APP + "/memory.stat", "anon %d000000\nfile 700000000\nshmem 0\n" % mb)
        self.put("sys/fs/cgroup" + APP + "/memory.swap.current", 50_000_000)

    def disk(self, read, written):
        self.put("proc/diskstats", "8 0 sda 1 0 %d 0 1 0 %d 0 0 0 0\n8 1 sda1 1 0 77777 0 1 0 77777 0 0 0 0\n" % (read, written))

    def test_values_and_their_way_through_the_store(self):
        self.m.sample(30, PATHS)
        self.memory(400)
        self.disk(1000, 2000 + 20000)
        self.m.sample(90, PATHS)
        got = {(m, n): v for m, _k, n, v in self.m.values()}
        for k, v in {("mem.app", "foot"): 375, ("mem.app_max", "foot"): 450, ("mem.app", "Android"): 900, ("mem.used", ""): 5120,
                     ("temp.max", "Processor"): 52, ("temp.max", "Battery"): 30.5, ("temp.avg", "skin"): 33, ("disk.read", ""): 0,
                     ("disk.written", ""): 10.2, ("signal.mobile", ""): 60}.items():
            self.assertEqual(got[k], v, k)
        self.assertFalse({("temp.max", "gauge"), ("temp.max", "Graphics"), ("mem.app", "user.slice")} & set(got))
        s = S.Store(str(self.d / "h.db"))
        self.addCleanup(s.close)
        s.add_metrics(self.m.metrics)
        for i in range(8 * 24 * 4):
            t = 1_790_000_000 + i * 900
            s.rollup({"t0": t, "t1": t + 900, "awake_s": 100, "susp_s": 800, "susp": {"success": 3}, "wake": {"rtc": [2, 2, 9, 0]}, "more": self.m.values()})
        self.assertEqual(sorted(S.rollups(s.db)[0]["more"]), sorted(self.m.values()))
        s.thin()
        first, last = (M.history(S.rollups(s.db))[i] for i in (0, -1))
        self.assertEqual((first["temp.max"], first["mem.app"]["foot"], first["woke"]), (last["temp.max"], 375, {"rtc": 2 * (first["t1"] - first["t0"]) // 900}))
        self.assertTrue("temp.avg" in last and "temp.avg" not in first)
        self.m.clear()
        self.assertEqual(self.m.values(), [])

    def test_a_broken_module_stops_nothing(self):
        self.put("proc/diskstats", "rubbish\n")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.m.sample(30, PATHS)
            self.m.sample(30, PATHS)
        self.assertEqual(err.getvalue().count("storage"), 1)
        got = {(m, n): v for m, _k, n, v in self.m.values()}
        self.assertEqual((got["module.failed", "storage"], got["mem.app", "foot"]), (1, 150))

    def test_nothing_there(self):
        m = M.Modules(root=str(self.d / "empty"))
        (self.d / "empty").mkdir()
        m.modem_manager = lambda: ""
        m.sample(30, PATHS)
        self.assertEqual({x[0] for x in m.values()}, {"disk.free", "module.cpu_s"})


if __name__ == "__main__":
    unittest.main()
