#!/usr/bin/python3
# SPDX-License-Identifier: MIT
"""lib/warn.py: battery fault notices (gauge, temp, charge limit), quiet hours, rate limits, recovery."""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

sys.dont_write_bytecode = True
os.environ["TZ"] = "UTC"
time.tzset()
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "lib"))
import warn as W  # noqa: E402

# 2026-12-28 10:00 UTC (outside quiet hours 03:30-08:00)
DAY = 1_798_452_000
# 2026-12-28 04:00 UTC (inside quiet hours 03:30-08:00)
NIGHT = 1_798_430_400
# 2026-12-28 08:05 UTC (just after quiet hours)
MORNING = 1_798_445_100


def make_sysfs(root, bat="bq27541-0", cap="80", uv="4000000", ua="-200000",
               temp="320", status="Discharging", charger_online="1", limit=None,
               once=False, limit_state=None, compat="oneplus,guacamoleb\0qcom,sm8150\0",
               end_threshold=None):
    r = pathlib.Path(root)
    if bat:
        b = r / "sys/class/power_supply" / bat
        b.mkdir(parents=True, exist_ok=True)
        (b / "type").write_text("Battery\n")
        if cap is not None:
            (b / "capacity").write_text(str(cap) + "\n")
        if uv is not None:
            (b / "voltage_now").write_text(str(uv) + "\n")
        if ua is not None:
            (b / "current_now").write_text(str(ua) + "\n")
        if temp is not None:
            (b / "temp").write_text(str(temp) + "\n")
        if status is not None:
            (b / "status").write_text(str(status) + "\n")
        if end_threshold is not None:
            (b / "charge_control_end_threshold").write_text(str(end_threshold) + "\n")
    c = r / "sys/class/power_supply/pm8150b-charger"
    c.mkdir(parents=True, exist_ok=True)
    (c / "type").write_text("USB\n")
    (c / "online").write_text(str(charger_online) + "\n")
    if compat is not None:
        dt = r / "proc/device-tree"
        dt.mkdir(parents=True, exist_ok=True)
        (dt / "compatible").write_bytes(compat.encode())
    if limit is not None:
        (r / "usr/share/omamobile").mkdir(parents=True, exist_ok=True)
        (r / "usr/share/omamobile/charge-limit.conf").write_text("enabled\n")
        (r / "etc/omamobile").mkdir(parents=True, exist_ok=True)
        (r / "etc/omamobile/charge-limit").write_text(str(limit) + "\n")
    if once:
        (r / "etc/omamobile").mkdir(parents=True, exist_ok=True)
        (r / "etc/omamobile/charge-once").write_text("plugged\n")
    if limit_state is not None:
        (r / "run/omamobile-charge-limit").mkdir(parents=True, exist_ok=True)
        (r / "run/omamobile-charge-limit/state.json").write_text(json.dumps({"state": limit_state}))


class BatteryWarnTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        self.closed = []

    def sender(self, kind, body, old_rec):
        self.sent.append((kind, body, old_rec))
        return True, {"service": ["test", 1, ":1.1"], "id": str(len(self.sent))}

    def closer(self, kind, old_rec):
        self.closed.append((kind, old_rec))
        return True

    def test_healthy_sends_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap="99", uv="4237000", ua="-731000", temp="357", status="Discharging", charger_online="1")
            w = W.BatteryWarn(d)
            for i in range(5):
                ev = w.step(W.read_health(d), DAY + i * 60, self.sender, self.closer)
                self.assertEqual(ev, [])
            self.assertEqual(self.sent, [])
            self.assertEqual(self.closed, [])

    def test_device_scope_battery_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, bat="hid-mouse-battery")
            pathlib.Path(d, "sys/class/power_supply/hid-mouse-battery/scope").write_text("Device\n")
            h = W.read_health(d)
            self.assertIsNone(h["battery"])
            self.assertIn("gauge", h["faults"])
            self.assertNotIn("temp", h["faults"])

    def test_gauge_unreadable_and_recovery(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap=None, uv="4000000", temp="320")
            w = W.BatteryWarn(d)
            # Needs 3 consecutive bad reads
            self.assertEqual(w.step(W.read_health(d), DAY, self.sender, self.closer), [])
            self.assertEqual(w.step(W.read_health(d), DAY + 30, self.sender, self.closer), [])
            ev = w.step(W.read_health(d), DAY + 60, self.sender, self.closer)
            self.assertEqual(len(ev), 1)
            self.assertEqual(ev[0][0], "sent")
            self.assertEqual(ev[0][1], "gauge")
            self.assertIn("level", ev[0][2])
            self.assertEqual(len(self.sent), 1)
            # Rate-limited: no repeat 5 min later
            self.assertEqual(w.step(W.read_health(d), DAY + 360, self.sender, self.closer), [])
            self.assertEqual(len(self.sent), 1)
            # Repeats after 1 hour
            ev = w.step(W.read_health(d), DAY + 60 + 3600, self.sender, self.closer)
            self.assertEqual(ev[0][0], "sent")
            self.assertEqual(len(self.sent), 2)
            # Recover after 2 consecutive good reads and dismiss card
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/capacity").write_text("72\n")
            self.assertEqual(w.step(W.read_health(d), DAY + 3700, self.sender, self.closer), [])
            self.assertEqual(len(self.closed), 0)
            ev = w.step(W.read_health(d), DAY + 3730, self.sender, self.closer)
            self.assertEqual(ev[0][:2], ("cleared", "gauge"))
            self.assertEqual(len(self.closed), 1)
            self.assertEqual(self.closed[0][0], "gauge")

    def test_voltage_out_of_range_triggers_gauge(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap="55", uv="900000", temp="300")
            h = W.read_health(d)
            self.assertIn("gauge", h["faults"])
            self.assertIn("voltage", h["faults"]["gauge"])

    def test_temp_missing_and_invalid(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, temp=None)
            w = W.BatteryWarn(d)
            for i in range(3):
                ev = w.step(W.read_health(d), DAY + i * 30, self.sender, self.closer)
            self.assertEqual(ev[0][:2], ("sent", "temp"))
            # Invalid (-273.1 C raw = -2731)
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/temp").write_text("-2731\n")
            self.assertIn("temp", W.read_health(d)["faults"])
            # Valid again
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/temp").write_text("310\n")
            w.step(W.read_health(d), DAY + 120, self.sender, self.closer)
            ev = w.step(W.read_health(d), DAY + 150, self.sender, self.closer)
            self.assertEqual(ev[0][:2], ("cleared", "temp"))

    def test_r21_7t_constant_24c_no_false_kernel_blind(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, bat="qcom-battery", temp="240", compat="oneplus,hotdogb\0qcom,sm8150\0")
            h = W.read_health(d, kernel_blind=True)
            self.assertNotIn("temp", h["faults"])

    def test_kernel_blind_fallback_warns_when_plugged(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, bat="bq27411-0", temp="310", charger_online="1", compat="oneplus,hotdogb\0qcom,sm8150\0")
            h = W.read_health(d, kernel_blind=True)
            self.assertIn("temp", h["faults"])
            self.assertIn("charger", h["faults"]["temp"])
            # Unplugged does not warn from kernel log
            h_off = W.read_health(d, kernel_blind=False)
            self.assertNotIn("temp", h_off["faults"])

    def test_parse_kernel_blind_lines(self):
        lines = [
            "qcom-smbx-charger: battery at 33.0 C: charging with at most 1950 mA",
            "qcom-smbx-charger: no battery temperature: charging with at most 500 mA",
        ]
        self.assertTrue(W.parse_kernel_blind(lines))
        lines.append("qcom-smbx-charger: battery at 32.0 C: charging with at most 1950 mA")
        self.assertFalse(W.parse_kernel_blind(lines))

    def test_charge_limit_not_holding(self):
        with tempfile.TemporaryDirectory() as d:
            # At 82% with 80% limit: within margin, no fault
            make_sysfs(d, cap="82", ua="800000", status="Charging", charger_online="1", limit="80")
            self.assertNotIn("limit", W.read_health(d)["faults"])
            # At 84% actively charging: fault
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/capacity").write_text("84\n")
            w = W.BatteryWarn(d)
            for i in range(3):
                ev = w.step(W.read_health(d), DAY + i * 30, self.sender, self.closer)
            self.assertEqual(ev[0][:2], ("sent", "limit"))
            self.assertIn("80%", ev[0][2])
            self.assertIn("84%", ev[0][2])
            # Draining while tethered at 84%: NO fault
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/current_now").write_text("-500000\n")
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/status").write_text("Discharging\n")
            self.assertNotIn("limit", W.read_health(d)["faults"])
            # Unplugged at 84%: NO fault
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/current_now").write_text("800000\n")
            pathlib.Path(d, "sys/class/power_supply/bq27541-0/status").write_text("Charging\n")
            pathlib.Path(d, "sys/class/power_supply/pm8150b-charger/online").write_text("0\n")
            self.assertNotIn("limit", W.read_health(d)["faults"])

    def test_charge_once_and_fault_state_and_threshold(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap="90", ua="600000", status="Charging", charger_online="1", limit="80", once=True)
            self.assertNotIn("limit", W.read_health(d)["faults"])
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap="81", ua="600000", status="Charging", charger_online="1", limit="80", limit_state="fault")
            self.assertIn("limit", W.read_health(d)["faults"])
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, cap="85", ua="600000", status="Charging", charger_online="1", end_threshold="80")
            self.assertIn("limit", W.read_health(d)["faults"])

    def test_quiet_hours_defer_until_morning(self):
        self.assertTrue(W.in_quiet_hours(NIGHT))
        self.assertFalse(W.in_quiet_hours(MORNING))
        self.assertFalse(W.in_quiet_hours(DAY))
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, temp=None)
            w = W.BatteryWarn(d)
            for i in range(3):
                ev = w.step(W.read_health(d), NIGHT + i * 30, self.sender, self.closer)
            self.assertEqual(self.sent, [])
            self.assertEqual(ev[0][:2], ("deferred", "temp"))
            # Reload from disk simulates restart during quiet hours
            w2 = W.BatteryWarn(d)
            ev = w2.step(W.read_health(d), NIGHT + 1800, self.sender, self.closer)
            self.assertEqual(self.sent, [])
            # First reading after 08:00 sends it
            ev = w2.step(W.read_health(d), MORNING, self.sender, self.closer)
            self.assertEqual(ev[0][:2], ("sent", "temp"))
            self.assertEqual(len(self.sent), 1)

    def test_cli_mock_sysfs_send_and_clear(self):
        with tempfile.TemporaryDirectory() as d:
            make_sysfs(d, temp=None)
            notices = os.path.join(d, "notices.jsonl")
            env = dict(os.environ, OMB_ROOT=d, OMB_STATE_DIR=d + "/state", OMB_RUN_DIR=d + "/run",
                       OMB_CONF=d + "/none", OMB_WARN_NOTICES=notices)
            script = str(pathlib.Path(__file__).resolve().parent.parent / "bin/omamobile-battery")
            # Override clock? Test inside daytime or check deferred/sent cleanly.
            r = subprocess.run([sys.executable, "-B", script, "warn", "--once", "--count", "3", "--send", "--json"],
                               capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual(out["schema"], W.SCHEMA)
            self.assertIn("temp", out["health"]["faults"])
            self.assertTrue(out["state"]["items"]["temp"]["active"])
            # Clear resets state
            r2 = subprocess.run([sys.executable, "-B", script, "warn", "--clear", "--json"],
                                capture_output=True, text=True, env=env, timeout=30)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertFalse(os.path.exists(d + "/run/warn.json"))


class CardTests(unittest.TestCase):
    """A recovery or 'warn --clear' takes the card off the screen (#87: the three cards stayed on the lock screen)."""

    def test_close_dismisses_the_card_by_its_own_title(self):
        calls = []
        saved = W.subprocess.run, W._session_targets, W._service_key, W.forget_cards
        forgotten = []
        W.forget_cards = forgotten.append
        env = os.environ.pop("OMB_WARN_NOTICES", None)
        try:
            W._session_targets = lambda: [(os.geteuid(), "/bus", "unix:path=/bus")]
            W._service_key = lambda uid, bus: ["now"]
            W.subprocess.run = lambda argv, **kw: calls.append(argv) or subprocess.CompletedProcess(argv, 0, "", "")
            if os.geteuid() == 0:
                self.skipTest("root")
            # another shell than the one that showed it: no CloseNotification, the card still goes
            self.assertTrue(W.close_notice("temp", {"service": ["before"], "id": "7"}))
            self.assertEqual(calls[-1][-4:], ["-q", "notifications", "dismiss", W.TITLES["temp"]])
            self.assertIn("OMARCHY_PATH=/usr/share/omarchy", calls[-1])
            self.assertFalse(any("CloseNotification" in c for c in calls))
            W.close_notice("limit", {"service": ["now"], "id": "8"})
            self.assertTrue(any("CloseNotification" in c for c in calls))
            self.assertEqual(forgotten, ["temp", "limit"])
        finally:
            W.subprocess.run, W._session_targets, W._service_key, W.forget_cards = saved
            if env is not None:
                os.environ["OMB_WARN_NOTICES"] = env

    def test_the_card_is_forgotten_and_no_other(self):
        with tempfile.TemporaryDirectory() as d:
            with open(d + "/history.json", "w") as f:
                json.dump([{"key": "a1", "summary": W.TITLES["temp"]}, {"key": "b2", "summary": "Wi-Fi has internet"}], f)
            with open(d + "/live.json", "w") as f:
                json.dump({"rows": [{"key": "c3", "summary": W.TITLES["temp"]}]}, f)
            self.assertEqual(W.card_keys(d, W.TITLES["temp"]), ["a1", "c3"])
            self.assertEqual(W.card_keys(d, W.TITLES["gauge"]), [])
            self.assertEqual(W.card_keys(d + "/none", W.TITLES["temp"]), [])

    def test_titles_do_not_contain_each_other(self):
        for a in W.TITLES.values():
            self.assertEqual([b for b in W.TITLES.values() if a in b], [a])

if __name__ == "__main__":
    unittest.main()
