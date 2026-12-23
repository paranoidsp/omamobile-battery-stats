#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""galadriel, 2026-12-23: second read of 0.4.0 (9a65fd5). No root, no phone. Usage: python3 test/per-app-review.py"""
import errno
import importlib.machinery
import importlib.util
import os
import re
import sys
import types
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True
ld = importlib.machinery.SourceFileLoader("omb", os.path.join(HERE, "../bin/omamobile-battery"))
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld))
ld.exec_module(omb)


def open_fds():
    return len(os.listdir("/proc/self/fd"))


class PerApp(unittest.TestCase):
    def per_app(self, *kinds):
        return omb.PerApp(dict(omb.DEFAULTS), types.SimpleNamespace(c=dict(omb.DEFAULTS)), kinds)

    def test_no_address_in_a_name(self):
        # with sshd.socket each login is a service of its own, and systemd puts both addresses in its name
        for cg in ("/system.slice/system-sshd.slice/sshd@3-100.64.0.7:22-100.64.0.9:51514.service",
                   "/system.slice/system-sshd.slice/sshd@4-fd7a:115c::7:22-fd7a:115c::9:51514.service"):
            _kind, label = omb.label_cgroup(cg)
            self.assertIsNone(re.search(r"\d+\.\d+\.\d+\.\d+|[0-9a-f]+:[0-9a-f]*:", label), label)

    def test_the_kernel_says_no_at_every_step(self):
        # whichever call fails, nothing stays open (what is open is what the kernel keeps), and the recorder goes on
        for cls, steps in ((omb.AppNet, 5), (omb.AppWakes, 4)):
            for bad in range(steps + 1):
                n = [0]

                def call(_self, _cmd, _attr, n=n, bad=bad):
                    n[0] += 1
                    if n[0] > bad:
                        raise OSError(errno.EPERM, "Operation not permitted")
                    return os.open("/dev/null", os.O_RDONLY)
                fake = type("Fake", (cls,), {"call": call})
                with self.subTest(cls=cls.__name__, fails_at=bad + 1):
                    before = open_fds()
                    p = self.per_app(("PER_APP_NETWORK", fake))
                    p.switch()
                    self.assertEqual(p.state()["PER_APP_NETWORK"]["state"], "[Errno 1] Operation not permitted")
                    self.assertEqual(open_fds(), before)

    def test_without_root_it_is_left_out(self):
        if os.geteuid() == 0:
            self.skipTest("root")
        before = open_fds()
        p = omb.PerApp(dict(omb.DEFAULTS), types.SimpleNamespace(c=dict(omb.DEFAULTS)))
        p.switch()
        self.assertFalse(p.on)
        self.assertEqual(open_fds(), before)

    def test_a_fault_in_the_new_part_doesnt_take_the_recorder_along(self):
        # level, charges and the estimates matter more than these two counts
        class Odd:
            fds = []

            def counts(self):
                return {}

            def cost(self):
                return {"runs": 0, "ns": 0}

            def close(self):
                pass
        p = self.per_app(("PER_APP_NETWORK", Odd))
        p.switch()
        Odd.counts = lambda self: {(1, 2): 5}       # not the shape it expects
        try:
            p.interval(omb.new_window(0), {}, types.SimpleNamespace(cg_web={}), True, {})
        except Exception as e:                      # noqa: BLE001
            self.fail("the daemon's loop would end here: %r" % e)


if __name__ == "__main__":
    unittest.main()
