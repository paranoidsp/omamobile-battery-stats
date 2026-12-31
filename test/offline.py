# SPDX-License-Identifier: MIT
"""Offline tests for omamobile-battery: a fake /proc + /sys phone (SM8150-like: 4+3+1 cores,
Adreno devfreq, fuel gauge, backlight, Wi-Fi, modem, wakeup sources) driven through a scripted
day, plus the power_profile.xml (AXML in an APK) and super (LP metadata) readers.
Usage: python3 -I test/offline.py STAGED_ROOT"""
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import zipfile

STAGED = sys.argv[1]
BIN = os.path.join(STAGED, "usr/bin/omamobile-battery")
SHARE = os.path.join(STAGED, "usr/share/omamobile-battery-stats")
TMP = tempfile.mkdtemp(prefix="omb-test-")
FAKE = os.path.join(TMP, "root")
STATE = os.path.join(TMP, "state")
RUN = os.path.join(TMP, "run")
n_ok = 0


def ok(cond, what):
    global n_ok
    if not cond:
        print("not ok - " + what)
        sys.exit(1)
    n_ok += 1
    print("ok - " + what)


def w(path, text):
    full = FAKE + path
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as f:
        f.write(text)


# ------------------------------------------------------------------ the fake phone

class Phone:
    HZ = 100

    def __init__(self):
        self.t = 1000.0                 # monotonic
        self.susp = 0.0                 # total suspended s
        self.wall0 = 1.80e9
        self.cpu_busy = [0] * 8         # jiffies
        self.cpu_tot = [0] * 8
        self.tis = [{300000: 0, 1785600: 0}, {710400: 0, 2419200: 0}, {825600: 0, 2956800: 0}]
        self.procs = {}                 # pid -> dict
        self.cap, self.ua, self.status, self.plug = 90, 400000, "Discharging", False
        self.screen, self.bright = True, 512
        self.gpu_ms, self.gpu_tr = 0, {257000000: 0, 675000000: 0}
        self.wifi_b, self.wifi_p, self.cell_b, self.cell_p = 0, 0, 0, 0
        self.wake = {"alarmtimer.0.auto": [0, 0, 0, 0], "qcom-battery": [0, 0, 0, 0]}
        self.susp_ok = 0
        self.load = {}                  # pid -> (ticks per s, cpu)
        w("/proc/device-tree/compatible", "oneplus,hotdogb\0qcom,sm8150\0")
        w("/proc/sys/kernel/random/boot_id", "0123456789abcdef\n")
        for i, cpus in enumerate(["0 1 2 3", "4 5 6", "7"]):
            pol = "/sys/devices/system/cpu/cpufreq/policy%d" % [0, 4, 7][i]
            w(pol + "/related_cpus", cpus + "\n")
        w("/sys/class/power_supply/qcom-battery/type", "Battery\n")
        w("/sys/class/power_supply/pm8150b-charger/type", "USB\n")
        w("/sys/class/backlight/ae94000.dsi.0/max_brightness", "1023\n")
        w("/sys/class/devfreq/2c00000.gpu/cur_freq", "257000000\n")
        w("/sys/class/net/wlan0/operstate", "up\n")
        w("/sys/class/net/wlan0/carrier", "1\n")
        w("/sys/class/net/qmapmux0.0/operstate", "up\n")
        w("/sys/class/net/qmapmux0.0/carrier", "1\n")
        w("/sys/class/remoteproc/remoteproc1/name", "4080000.remoteproc-modem\n")
        w("/sys/class/remoteproc/remoteproc1/state", "running\n")
        w("/sys/class/rfkill/rfkill0/type", "bluetooth\n")
        w("/sys/class/rfkill/rfkill0/soft", "1\n")
        w("/sys/class/rfkill/rfkill0/hard", "0\n")
        os.makedirs(FAKE + "/sys/class/bluetooth/hci0", exist_ok=True)
        w("/proc/asound/card0/pcm0p/sub0/status", "closed\n")
        # processes: kernel thread, a system service, the compositor (GPU), a web app, a short-lived job
        self.add(2, "kthreadd", 0, "", [])
        self.add(30, "kworker/u16:1", 2, "", [])
        self.add(500, "NetworkManager", 1, "/system.slice/NetworkManager.service", ["/usr/bin/NetworkManager"])
        self.add(900, "Hyprland", 1, "/user.slice/user-1000.slice/user@1000.service/session.slice/wayland-wm@hyprland.desktop.service",
                 ["Hyprland"], dri=True)
        cg_web = "/user.slice/user-1000.slice/user@1000.service/app.slice/app-Hyprland-chromium\\x2dbrowser-4242.scope"
        self.add(1200, "chromium", 900, cg_web, ["/usr/lib/chromium/chromium", "--app=https://music.youtube.com/"])
        self.add(1201, "chromium", 1200, cg_web, ["/usr/lib/chromium/chromium", "--type=renderer"])
        self.add(1202, "chromium", 1200, cg_web, ["/usr/lib/chromium/chromium", "--type=gpu-process"], dri=True)
        self.add(1300, "foot", 900, "/user.slice/user-1000.slice/user@1000.service/app.slice/app-Hyprland-foot@abc123.service", ["foot"])
        self.load = {30: (2, 0), 500: (1, 1), 900: (8, 4), 1201: (20, 7), 1202: (6, 5), 1300: (1, 2)}
        self.gpu_ns = {900: 0, 1202: 0}
        self.flush()

    def add(self, pid, comm, ppid, cg, cmd, dri=False):
        self.procs[pid] = {"comm": comm, "ppid": ppid, "ticks": 0, "start": int(self.boot() * self.HZ) - 50, "cpu": 0}
        w("/proc/%d/cgroup" % pid, "0::%s\n" % cg)
        w("/proc/%d/cmdline" % pid, "\0".join(cmd) + ("\0" if cmd else ""))
        os.makedirs(FAKE + "/proc/%d/fd" % pid, exist_ok=True)
        if cg:
            procs = FAKE + "/sys/fs/cgroup" + cg + "/cgroup.procs"
            os.makedirs(os.path.dirname(procs), exist_ok=True)
            with open(procs, "a") as f:
                f.write("%d\n" % pid)
        if dri:
            os.symlink("/dev/dri/renderD128", FAKE + "/proc/%d/fd/7" % pid)
            os.symlink("/dev/null", FAKE + "/proc/%d/fd/0" % pid)

    def boot(self):
        return self.t + self.susp

    def flush(self):
        w("/clock", json.dumps({"wall": self.wall0 + self.boot(), "mono": self.t, "boot": self.boot()}))
        lines = ["cpu  0 0 0 0 0 0 0 0 0 0"]
        for i in range(8):
            idle = self.cpu_tot[i] - self.cpu_busy[i]
            lines.append("cpu%d %d 0 0 %d 0 0 0 0 0 0" % (i, self.cpu_busy[i], idle))
        w("/proc/stat", "\n".join(lines) + "\nintr 0\n")
        for i, pol in enumerate([0, 4, 7]):
            w("/sys/devices/system/cpu/cpufreq/policy%d/stats/time_in_state" % pol,
              "".join("%d %d\n" % kv for kv in sorted(self.tis[i].items())))
        for pid, p in self.procs.items():
            f = ["S", str(p["ppid"])] + ["0"] * 9 + [str(p["ticks"]), "0"] + ["0"] * 6 + [str(p["start"])] + ["0"] * 16 + [str(p["cpu"])]
            w("/proc/%d/stat" % pid, "%d (%s) %s\n" % (pid, p["comm"], " ".join(f)))
        for pid, ns in self.gpu_ns.items():
            w("/proc/%d/fdinfo/7" % pid, "pos:\t0\ndrm-driver:\tmsm\ndrm-client-id:\t%d\ndrm-engine-gpu:\t%d ns\n" % (pid, ns))
        b = "/sys/class/power_supply/qcom-battery/"
        w(b + "capacity", "%d\n" % self.cap)
        w(b + "status", self.status + "\n")
        w(b + "current_now", "%d\n" % self.ua)
        w(b + "voltage_now", "3900000\n")
        w(b + "temp", "300\n")
        w(b + "charge_full_design", "3800000\n")
        w("/sys/class/power_supply/pm8150b-charger/online", "1\n" if self.plug else "0\n")
        bl = "/sys/class/backlight/ae94000.dsi.0/"
        w(bl + "brightness", "%d\n" % self.bright)
        w(bl + "actual_brightness", "%d\n" % self.bright)
        w(bl + "bl_power", "0\n" if self.screen else "4\n")
        w("/sys/class/devfreq/2c00000.gpu/trans_stat",
          "     From  :   To\n           : 257000000 675000000   time(ms)\n" +
          "".join("%s%d:  0 0 %d\n" % ("*" if f == 257000000 else " ", f, v) for f, v in sorted(self.gpu_tr.items())) +
          "Total transition : 3\n")
        w("/sys/devices/platform/soc@0/2c00000.gpu/power/runtime_active_time", "%d\n" % self.gpu_ms)
        for ifc, by, pk in (("wlan0", self.wifi_b, self.wifi_p), ("qmapmux0.0", self.cell_b, self.cell_p)):
            st = "/sys/class/net/%s/statistics/" % ifc
            w(st + "rx_bytes", "%d\n" % by)
            w(st + "tx_bytes", "0\n")
            w(st + "rx_packets", "%d\n" % pk)
            w(st + "tx_packets", "0\n")
        for i, (name, v) in enumerate(sorted(self.wake.items())):
            d = "/sys/class/wakeup/wakeup%d/" % i
            w(d + "name", name + "\n")
            for k, x in zip(("wakeup_count", "active_count", "total_time_ms", "prevent_suspend_time_ms"), v, strict=True):
                w(d + k, "%d\n" % x)
        w("/sys/power/suspend_stats/success", "%d\n" % self.susp_ok)
        w("/sys/power/suspend_stats/fail", "0\n")

    def run(self, secs):
        """Advance awake time: CPUs busy per the process load, GPU active while the screen is on."""
        s = int(secs)
        for pid, (tps, cpu) in self.load.items():
            if pid in self.procs and self.screen or pid in (30, 500):
                self.procs[pid]["ticks"] += tps * s
                self.procs[pid]["cpu"] = cpu
                self.cpu_busy[cpu] += tps * s
        for i in range(8):
            self.cpu_tot[i] += self.HZ * s
            self.cpu_busy[i] = min(self.cpu_busy[i], self.cpu_tot[i])
        # a script that keeps running short commands: 8 ticks/s nobody sees in a process list, only in its cgroup
        self.cpu_busy[2] += 8 * s
        self.ghost_us = getattr(self, "ghost_us", 5_000_000) + int(8 * s * 1e6 / self.HZ)
        svc = "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service"
        w(svc + "/cpu.stat", "usage_usec %d\nuser_usec 0\n" % (self.ghost_us + 1000))
        w(svc + "/app.slice/osk-guard.service/cpu.stat", "usage_usec %d\nuser_usec 0\n" % self.ghost_us)
        hi = 0.7 if self.screen else 0.0
        for cl in self.tis:
            fl, fh = sorted(cl)
            cl[fh] += int(s * 100 * hi)
            cl[fl] += int(s * 100 * (1 - hi))
        if self.screen:
            self.gpu_ms += 300 * s
            self.gpu_tr[675000000] += 300 * s
            self.gpu_tr[257000000] += 700 * s
            self.gpu_ns[900] += int(0.1e9 * s)
            self.gpu_ns[1202] += int(0.2e9 * s)
            self.wifi_b += 20000 * s
            self.wifi_p += 20 * s
        self.cell_b += 100 * s
        self.cell_p += s // 10
        self.t += secs
        self.flush()

    def suspend(self, secs):
        self.susp += secs
        self.susp_ok += 1
        self.wake["alarmtimer.0.auto"] = [x + y for x, y in zip(self.wake["alarmtimer.0.auto"], [1, 1, 5, 0], strict=True)]
        self.flush()


# ------------------------------------------------------------------ load the module against the fake root

ph = Phone()
os.environ.update(OMB_ROOT=FAKE, OMB_STATE_DIR=STATE, OMB_RUN_DIR=RUN, OMB_SHARE=SHARE, OMB_CONF=os.path.join(TMP, "none.conf"))
loader = importlib.machinery.SourceFileLoader("omb", BIN)
spec = importlib.util.spec_from_loader("omb", loader)
omb = importlib.util.module_from_spec(spec)
loader.exec_module(omb)

c = omb.conf()
prof, ppath, how = omb.load_profile(c)
ok(ppath and ppath.endswith("profiles/oneplus,hotdogb.json"), "profile chosen by DT compatible (%s)" % ppath)
ok(prof.capacity() == 3800 and len(prof.clusters) == 3 and prof.suspend_ma == 5 and prof.awake_ma == 210 and prof.basis == {"cpu_awake": "measured", "gpu": "estimate"},
   "hotdogb profile: 3800 mAh, 3 clusters, suspended 5 mA, awake 210 mA as measured, and it says so")
ok(prof.at_freq(prof.clusters[2]["speeds"], prof.clusters[2]["power"], 2956800) == 540.04, "prime core at 2.96 GHz = 540.04 mA")

# ------------------------------------------------------------------ scripted day through the daemon loop

script = []      # (before sample N) actions
c["SAMPLE_INTERVAL"], c["SAMPLE_INTERVAL_SCREEN_OFF"], c["ROLLUP_INTERVAL"] = "30", "120", "900"
d = omb.Daemon(c)
step = {"n": 0}
plan = {}
# samples 1-40: screen on (20 min); 41: screen off; 45: 600 s suspend; 50: plug in; 52: unplug at 95%
plan[40] = lambda: setattr(ph, "screen", False)
plan[45] = lambda: ph.suspend(600)
plan[50] = lambda: (setattr(ph, "plug", True), setattr(ph, "status", "Discharging"), setattr(ph, "ua", -1500000))
plan[52] = lambda: (setattr(ph, "plug", False), setattr(ph, "status", "Discharging"), setattr(ph, "cap", 95),
                    setattr(ph, "ua", 400000))
fake_t = {"slept": 0.0}


def fake_sleep(secs):
    ph.run(secs)
    fake_t["slept"] += secs
    interval = 30 if ph.screen else 120
    if fake_t["slept"] >= interval - 1e-6:
        fake_t["slept"] = 0.0
        step["n"] += 1
        if step["n"] % 4 == 0 and not ph.plug:
            ph.cap -= 1
        if step["n"] == 20:
            ph.add(1400, "pacman", 500, "/system.slice/pacman-sync.service", ["pacman"])
            ph.load[1400] = (30, 6)
        if step["n"] == 22:
            del ph.load[1400]
            del ph.procs[1400]
        a = plan.get(step["n"])
        if a:
            a()
        ph.flush()


rc = d.run(max_samples=60, sleep=fake_sleep)
ok(rc == 0, "daemon loop ran 60 samples")
roll = os.path.join(STATE, "rollups.jsonl")
lines = [json.loads(x) for x in open(roll)]
ok(2 <= len(lines) <= 8, "RAM-first: %d disk rollups for 60 samples (window 900 s + plug events + exit)" % len(lines))
live = json.load(open(os.path.join(RUN, "current.json")))
ok(live["pid"] == os.getpid() and "window" in live, "live window mirrored to RUN_DIR/current.json")
ok(oct(os.stat(roll).st_mode & 0o777) == "0o644", "rollups readable by the desktop user (0644)")
store_ = omb.lib("store")
db_ = store_.connect_ro(os.path.join(STATE, "history.db"))
there_ = store_.rollups(db_)
db_.close()
ok([(r["t0"], r["t1"], r["apps"]) for r in there_] == [(r["t0"], r["t1"], r["apps"]) for r in lines] and any(r.get("more") for r in there_),
   "the store has the same rollups as the files, with what the modules measured (%d)" % len(there_))
tot = omb.merge(lines)
ok(abs(tot["susp_s"] - 600) < 1, "suspend time from CLOCK_BOOTTIME - CLOCK_MONOTONIC = %.0f s" % tot["susp_s"])
comp = tot["comp"]
for k in ("screen", "cpu", "gpu", "wifi", "cell", "suspend", "cpu_awake"):
    ok(comp.get(k, 0) > 0, "component %s estimated (%.2f mAh)" % (k, comp.get(k, 0)))
ok(comp["suspend"] - 600 * 5 / 3600 < 0.01, "suspend energy = 600 s x 5 mA")
apps = tot["apps"]
ok("org.chromium.Chromium" in apps, "Chromium --app web app grouped by cgroup (renderer+gpu-process): %s" % sorted(apps))
ok(apps["org.chromium.Chromium"][2] > 0, "web app has GPU time from DRM fdinfo (%.1f s)" % apps["org.chromium.Chromium"][2])
g = apps.get("osk-guard", ["", 0, 0, 0])
ok(g[0] == "user-service" and g[1] > 60, "short-lived processes are charged to the unit that ran them (%s)" % g)
ex = apps.get("kernel (irq, exited)", ["", 0, 0, 0])
ok(ex[1] < g[1], "... and no longer sit in 'kernel (irq, exited)' (%.0f s left, %.0f s charged)" % (ex[1], g[1]))
ok("user@1000" not in apps, "a parent cgroup is not charged for its children")
ok(omb.label_cgroup("/a/app-Hyprland-com.anthropic.Claude-e2899c2a.scope") == ("app", "com.anthropic.Claude"),
   "an app the phone shell starts is labelled by its name")
ok("foot" in apps and apps["foot"][0] == "app", "uwsm app-Hyprland-foot@<id>.service -> app 'foot'")
ok("NetworkManager" in apps and apps["NetworkManager"][0] == "system-service", "system service labelled")
ok("kernel" in apps, "kernel threads grouped")
ok("pacman-sync" in apps and apps["pacman-sync"][1] > 0, "short-lived process inside one interval counted")
ok("wayland-wm@hyprland.desktop" in apps and apps["wayland-wm@hyprland.desktop"][2] > 0, "compositor GPU time attributed")
cpu_apps = sum(v[3] for v in apps.values())
ok(abs(cpu_apps - comp["cpu"] - comp["gpu"]) < 0.05 * (comp["cpu"] + comp["gpu"]) + 0.01,
   "per-app energy sums to CPU+GPU (%.2f vs %.2f mAh)" % (cpu_apps, comp["cpu"] + comp["gpu"]))
ok(tot["wake"].get("alarmtimer.0.auto", [0])[0] == 1, "wakeup source deltas recorded")
ok(tot["susp"].get("success") == 1, "suspend_stats delta recorded")
evs = [e[0] for e in tot["events"]]
ok(evs == ["plug", "unplug"], "plug/unplug events (%s)" % evs)
ok(tot["meas"]["int_mAh"] > 0 and tot["meas"]["cap_drop"] > 0, "fuel gauge: integrated %.1f mAh, capacity drop %d%%" % (
    tot["meas"]["int_mAh"], tot["meas"]["cap_drop"]))
ok(tot["scr"]["on_s"] > 0 and tot["scr"]["off_s"] >= 600, "screen on/off time split (on %.0f s, off %.0f s)" % (
    tot["scr"]["on_s"], tot["scr"]["off_s"]))
ok(all(len(json.dumps(r)) < 6000 for r in lines), "rollups compact (max %d bytes)" % max(len(json.dumps(r)) for r in lines))

# ------------------------------------------------------------------ which way the current flows


def way(ua, plug, status, seen=()):
    """Direction after `seen` readings without a cable; then (discharging?, signed mA) for this one."""
    dr = omb.Direction()
    for x in seen:
        dr.learn({"ua": x}, False)
    return dr.discharging({"ua": ua, "status": status}, plug), dr.charging_ma({"ua": ua, "status": status}, plug)


# kernels up to r17: the status is the wrong way round when the charger's own is unknown; from v0.5.7 it is right
for kern, st_out, st_in in (("r17", "Charging", "Discharging"), ("r1901", "Discharging", "Charging")):
    ok(way(-400000, False, st_out) == (True, -400.0), kern + ": off the cable = discharging, whatever the status says")
    ok(way(1500000, True, st_in) == (False, 1500.0), kern + ": on the cable with current going in = charging")
    ok(way(-134000, True, st_in) == (True, -134.0), kern + ": on a weak cable with current going out = discharging")
ok(way(-1500000, True, "Unknown", seen=[400000] * 4) == (False, 1500.0), "a driver with the opposite sign is learned off the cable")
ok(way(1500000, True, "Unknown", seen=[-400000] * 4 + [300000]) == (False, 1500.0), "one odd reading doesn't flip the sign")
ok(way(None, True, "Discharging") == (True, None) and way(None, True, "Charging") == (False, None), "no current: the status is all there is")
ok(open(os.path.join(STATE, "current-sign")).read() == "-1", "the learned sign is kept for the next start")
ok(omb.Direction(os.path.join(STATE, "current-sign")).charging_ma({"ua": -1500000}, True) == 1500.0, "... and used")

src = omb.Sources(c)
ok(omb.charge_limit(src) == (None, False), "no charge limit on this phone")
w("/usr/share/omamobile/charge-limit.conf", "supply=pm8150b-charger\n")
w("/etc/omamobile/charge-limit", "80\n")
ok(omb.charge_limit(src) == (80, True), "a saved charge limit")
w("/sys/class/power_supply/pm8150b-charger/charge_control_end_threshold", "85\n")
ok(omb.charge_limit(src) == (85, True), "the charger's own threshold wins")
w("/sys/class/power_supply/pm8150b-charger/charge_control_end_threshold", "100\n")
ok(omb.charge_limit(src) == (None, True), "100 is no limit")

# the scripted day: its driver has the opposite sign and its status is wrong on the cable
ok(tot["chg_s"] == 240 and tot["chg_mAh"] > 50, "charging measured from the current (%.0f s, %.0f mAh)" % (tot["chg_s"], tot["chg_mAh"]))
ok(all(min(r["dis_s"], r["chg_s"]) <= 120 for r in lines), "a rollup ends when charging starts or stops, one sample late at most (%s)" % [
    (r["dis_s"], r["chg_s"]) for r in lines])
ok(abs(tot["dis_s"] + tot["chg_s"] - tot["awake_s"] - tot["susp_s"]) < 1, "every second is charging or discharging")
for r in lines:
    ends = [e[0] + e[1] for e in r["trk"]]
    if abs(ends[-1] - r["awake_s"] - r["susp_s"]) > 3 or any(abs(a - b[0]) > 2 for a, b in zip(ends, r["trk"][1:], strict=False)):
        ok(False, "the level track covers its rollup without holes: %s" % r["trk"])
ok(True, "the level track covers each rollup without holes")
ok(any(e[3] & omb.T_SLEEP for r in lines for e in r["trk"]) and any(e[3] & omb.T_SCREEN for r in lines for e in r["trk"]),
   "the track knows sleep and screen")
ok(lines[0]["cap0"] == 90 and lines[-1]["cap1"] == ph.cap, "levels at both ends of the record")
ok(all(e[4] <= e[1] + 0.2 for r in lines for e in r["apps"].values()) and tot["apps"]["osk-guard"][4] > 0, "processor time with the screen off")

# ------------------------------------------------------------------ network and wake-ups per app (the kernel part: test/kernel.py)

ok("cg_ids" in omb.snapshot(d.src) and all(x["state"] != "on" for x in d.per_app.state().values()), "without the kernel's counters the recorder runs on")


class FakeCounter:
    """What a counter in the kernel would say; `now` is set by the test."""
    now, opened, closed = {}, 0, 0

    def __init__(self):
        type(self).opened += 1

    def counts(self):
        return dict(self.now)

    def forget(self, key):
        del type(self).now[key]

    def cost(self):
        return {"runs": 0, "ns": 0}

    def close(self):
        type(self).closed += 1


Net_, Wake_ = type("Net_", (FakeCounter,), {}), type("Wake_", (FakeCounter,), {})


w("/usr/share/applications/yt.desktop", "[Desktop Entry]\nName=Tunes\nExec=omarchy-launch-webapp https://tunes.example/\n")
w("/usr/share/applications/id.desktop", "[Desktop Entry]\nName=Board\nExec=chromium --app-id=abcd\n[Desktop Action x]\nName=no\nExec=no --app=https://no.example\n")
wa_ = omb.WebApps()
ok([wa_.label(["chromium", x]) for x in ("--app=https://tunes.example", "--app-id=abcd", "--app=https://secret.example/a", "--type=renderer")]
   == ["Tunes", "Board", omb.BROWSER, None], "an installed web app has its name, any other page is the browser")
old_ = omb.no_sites({"apps": {"web:a.example": ["app", 1, 2, 3], omb.BROWSER: ["app", 1, 1, 1], "x": ["app", 9, 9, 9]}, "net": {"chrome-app:q": ["app", 5]}})
ok(old_ == {"apps": {omb.BROWSER: ["app", 2, 3, 4], "x": ["app", 9, 9, 9]}, "net": {omb.BROWSER: ["app", 5]}}, "old rows lose the sites, not the numbers")
names_ = ["chrome-192.0.2.7__page-Default", "brave-a.example__-Default", "sshd@3-192.0.2.1:22-192.0.2.9:5000", "wayland-wm@hyprland.desktop", "foot", "@", "web:a", "a-b__c"]
ok([omb.as_today(k, n) for k in ("app", "system") for n in names_] == [omb.lib("store").as_today(k, n) for k in ("app", "system") for n in names_]
   and omb.as_today("app", names_[0]) == ("app", omb.BROWSER) and omb.as_today("system-service", names_[2])[1] == "sshd"
   and omb.SITE_WINDOW == omb.lib("store").SITE_WINDOW, "the files and the store have the same rule for old names")


# the recorder starts before the radios are there
late_, root_ = tempfile.mkdtemp(dir=TMP), omb.ROOT
omb.ROOT = late_
os.makedirs(late_ + "/proc")
src_ = omb.Sources(dict(omb.DEFAULTS))
first_ = omb.snapshot(src_)
for i_, n_ in (("wlan0", 3000), ("rmnet_ipa0", 900), ("qmapmux0.0", 800)):
    w_net = late_ + "/sys/class/net/%s/statistics" % i_
    os.makedirs(w_net)
    for f_ in ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets"):
        with open(w_net + "/" + f_, "w") as fh_:
            fh_.write("%d\n" % (n_ if f_ == "rx_bytes" else 1))
second_ = omb.snapshot(src_)
omb.ROOT = root_
ok((first_["wifi"]["bytes"], second_["wifi"]["bytes"], second_["cell"]["bytes"]) == (0, 3001, 901), "Wi-Fi and mobile data that come after the start are counted, and once")


class Labels_:
    cg_web = {"/user.slice/app-web.scope": "Example"}


for n_, i_ in (("wlan0", 3), ("rmnet_data0", 4), ("tailscale0", 5), ("lo", 1)):
    w("/sys/class/net/%s/ifindex" % n_, str(i_))
ROUTE_ = "Iface\tDestination\tGateway\tFlags\tRefCnt\tUse\tMetric\tMask\n%s\t00000000\t0101A8C0\t0003\t0\t0\t%d\t00000000\n"
w("/proc/net/route", ROUTE_ % ("wlan0", 600))
IDS_ = {10: "/system.slice/sync.service", 11: "/user.slice/app-web.scope", 12: "/lxc.payload.waydroid/uid_10099", 13: "/system.slice/tailscaled.service"}
Net_.now = {(10, 3, 0): 5000}
pc_ = dict(c)
pa_ = omb.PerApp(pc_, d.src, (("PER_APP_NETWORK", Net_), ("PER_APP_WAKEUPS", Wake_)))
pa_.switch()
w_ = omb.new_window(0)
pa_.interval(w_, IDS_, Labels_, True, {"wifi": 0, "cell": 0})
ok(not w_["net"], "what was sent before the recorder started isn't its business")
Net_.now = {(10, 3, 0): 1005000, (10, 3, 1): 500000, (11, 4, 0): 3000000, (11, 5, 1): 7000, (12, 3, 0): 2000000, (99, 3, 1): 9000}
Wake_.now = {(10,): 40, (11,): 7}
pa_.interval(w_, IDS_, Labels_, False, {"wifi": 3600, "cell": 7200}, 30.0)
n_ = w_["net"]
ok(n_["sync"][1:] == [1000000, 500000, 0, 0, 0, 0] and n_["Example"][1:] == [0, 0, 3000000, 0, 0, 7000], "bytes go to their app and interface: %s" % n_)
ok(n_["(ended)"][2] == 9000 and sum(sum(v[1:]) for v in n_.values()) == 6516000, "nothing is lost, not even from what lived shorter than a reading")
android_ = n_["Android app 10099"]
ok(android_[1:] == [2000000, 0, 0, 0, 0, 0], "Android's packets count for the way they leave the phone")
ok(abs(sum(v[3] for v in w_["apps"].values()) - 3) < 1e-9 and abs(w_["apps"]["Example"][3] - 2) < 1e-9, "the radio's power is shared out by bytes")
ok(w_["cpuwake"] == {"sync": ["system-service", 40, 40], "Example": ["app", 7, 7]}, "wake-ups with the screen off")
w("/proc/net/route", ROUTE_ % ("rmnet_data0", 700))
Net_.now[(12, 3, 0)] += 1000
pa_.interval(w_, IDS_, Labels_, True, {})
ok(n_["Android app 10099"][3] == 1000 and omb.label_cgroup("/lxc.payload.waydroid/uid_1000/pid_5") == ("app", "Android"), "... mobile data when that is the way out")
del IDS_[11]
Net_.now[(11, 4, 0)] += 500
pa_.interval(w_, IDS_, Labels_, True, {})
ok(n_["Example"][3] == 3000500 and (11, 4, 0) in Net_.now, "an app that has ended keeps its last bytes")
pa_.interval(w_, IDS_, Labels_, True, {})
ok((11, 4, 0) not in Net_.now and 11 not in pa_.names, "... and is then removed from the kernel's table")
r_ = omb.compact(w_, c)
ok(r_["seen"] == [30, 30] and omb.merge([r_, r_, lines[0]])["seen"] == [60, 60] and lines[0]["seen"] == [0, 0], "how long it was counted is stored: none isn't zero")
ok(r_["net"]["sync"] == ["system-service", 1000, 500, 0, 0, 0, 0] and omb.merge([r_, r_])["net"]["sync"][1] == 2000000, "stored as kB, added up as bytes")
many_ = {"a%d" % i: ["app", i * 1000, 0, 0, 0, 0, 0] for i in range(60)}
t_ = omb.compact(dict(w_, net=many_), c)["net"]
ok(len(t_) == 21 and sum(v[1] for v in t_.values()) == sum(range(60)), "at most 20 apps and the rest: %d" % len(t_))
again_ = omb.compact(omb.merge([dict(r_, net=t_)] * 2), c)["net"]
ok(sum(v[1] for v in again_.values()) == 2 * sum(range(60)) and len(again_) == 21, "merged again nothing is lost")
pc_["PER_APP_NETWORK"] = "off"
pa_.switch()
Net_.now = {(10, 3, 0): 99000000}
pa_.interval(w_, IDS_, Labels_, True, {})
ok(Net_.closed == 1 and Wake_.closed == 0 and n_["sync"][1] == 1000000, "switched off it stops at once, the other goes on")
pc_["PER_APP_NETWORK"] = "on"
pa_.switch()
pa_.interval(w_, IDS_, Labels_, True, {})
ok(Net_.opened == 2 and n_["sync"][1] == 1000000, "switched on again it doesn't count what happened in between")


class Broken_(FakeCounter):
    def __init__(self):
        raise OSError(1, "Operation not permitted")


pa_ = omb.PerApp(dict(c), d.src, (("PER_APP_NETWORK", Broken_), ("PER_APP_WAKEUPS", Wake_)))
pa_.switch()
pa_.switch()
ok(pa_.state()["PER_APP_NETWORK"]["state"].endswith("not permitted") and pa_.state()["PER_APP_WAKEUPS"]["state"] == "on", "a counter that can't run is left out, and `status` says why")
ok(omb.merge([lines[0], r_])["net"] and not omb.merge([dict(lines[0], net={})])["net"] and omb.merge([{k: v for k, v in lines[0].items() if k not in ("net", "cpuwake")}])["t1"], "rows of older versions have neither")
Net_.now = {(10, 3, 0): 1}
pa_ = omb.PerApp(dict(c), d.src, (("PER_APP_NETWORK", Net_), ("PER_APP_WAKEUPS", Wake_)))
pa_.switch()
Net_.now, Wake_.now = {(10, 3): 5}, {(10,): 1000}
w_ = omb.new_window(0)
closed_ = Net_.closed
pa_.interval(w_, IDS_, Labels_, True, {})
ok(pa_.state()["PER_APP_NETWORK"]["state"].startswith("stopped after a fault") and Net_.closed == closed_ + 1 and w_["cpuwake"]["sync"][1] == 960,
   "a fault in one counter takes it off, the other goes on")
Wake_.cost = lambda self: 1 / 0
ok(pa_.state()["PER_APP_WAKEUPS"]["state"].startswith("stopped after a fault") and not pa_.on, "... also when only its cost can't be read")
del Wake_.cost
pa_.switch()
ok(not pa_.on, "... it isn't tried again by itself")
Net_.now = {}
for v_ in ("off", "on"):
    pa_.c["PER_APP_NETWORK"] = v_
    pa_.switch()
ok(list(pa_.on) == ["PER_APP_NETWORK"], "... but by switching it off and on")
ok(omb.label_cgroup("/system.slice/system-sshd.slice/sshd@3-192.0.2.7:22-192.0.2.9:51514.service") == ("system-service", "sshd"), "no address from a service's name")
ok([omb.label_cgroup("/user.slice/user@1000.service/session.slice/%s.service" % n)[1] for n in ("wayland-wm@hyprland.desktop", "x@192.0.2.7.desktop", "a@b@c.desktop")]
   == ["wayland-wm@hyprland.desktop", "x", "a"], "... but the compositor keeps its own")
ok(omb.merge([dict(r_, net={"x": [5, 6, 7, 8]})])["net"] == {}, "a row of another shape is left out")
for prog_ in (omb.net_prog(5, 1), omb.wake_prog(6, 7)):
    at_ = [prog_[i:i + 8] for i in range(0, len(prog_), 8)]
    to_ = [i + 1 + int.from_bytes(x[2:4], "little", signed=True) for i, x in enumerate(at_) if x[0] in (omb.JUMP, omb.IF_EQ, omb.IF_NOT)]
    ok(all(0 < t < len(at_) and at_[t - 1][0] != 0x18 for t in to_) and at_[-1][0] == 0x95, "every jump of a program lands inside it (%s of %d)" % (to_, len(at_)))
for n_ in ("wlan0", "rmnet_data0", "tailscale0", "lo"):
    os.unlink(FAKE + "/sys/class/net/%s/ifindex" % n_)
os.unlink(FAKE + "/proc/net/route")

# ------------------------------------------------------------------ flat battery, wrong clock

SAFE = os.path.join(TMP, "flat")
os.makedirs(SAFE)
with open(os.path.join(SAFE, "rollups.jsonl"), "w") as f:
    f.write(json.dumps(lines[0]) + "\n" + json.dumps(lines[1])[:200])
c2 = dict(c, STATE_DIR=SAFE)
d2 = omb.Daemon(c2)
d2.write_rollup(omb.new_window(1.8e9))
got, _ = omb.load_rollups(dict(c2, RUN_DIR=os.path.join(TMP, "norun")))
ok(len(got) == 2, "half a line left by a flat battery costs only itself")
ph.wall0 -= 40 * 365 * 86400            # the clock starts in the past
c3 = dict(c, STATE_DIR=os.path.join(TMP, "clock"), RUN_DIR=os.path.join(TMP, "clockrun"))
ph.flush()
step["n"], fake_t["slept"] = 0, 0.0
plan.clear()
plan[3] = lambda: setattr(ph, "wall0", ph.wall0 + 40 * 365 * 86400)
omb.Daemon(c3).run(max_samples=6, sleep=fake_sleep)
r = [json.loads(x) for x in open(os.path.join(c3["STATE_DIR"], "rollups.jsonl"))]
ok(all(abs((x["t1"] - x["t0"]) - x["awake_s"] - x["susp_s"]) < 3 for x in r) and r[0]["t0"] > 1.79e9, "a clock set late moves the window along (%s)" % [
    (x["t0"], x["t1"]) for x in r])

# the screen goes on 10 s after a look, for 20 s, in the middle of two minutes of dark
c4, t4_ = dict(c, STATE_DIR=os.path.join(TMP, "edges"), RUN_DIR=os.path.join(TMP, "edgesrun")), {"s": 0.0}


def edges(secs):
    ph.run(secs)
    t4_["s"] += secs
    ph.plug, ph.status, ph.screen = False, "Discharging", 130 <= t4_["s"] < 150
    ph.ua = 600000 if ph.screen else 200000
    ph.flush()


edges(0)
omb.Daemon(c4).run(max_samples=6, sleep=edges)
pw_ = {}
for x in open(os.path.join(c4["STATE_DIR"], "rollups.jsonl")):
    omb.lib("power").merge(pw_, json.loads(x)["pw"])
ma_ = {k: pw_[k][1] / 3.9 * 3600 / pw_[k][0] for k in ("on", "off")}
ok(pw_["mix"][0] == 0 and abs(pw_["on"][0] - 20) < 6 and abs(ma_["on"] - 600) < 5 and abs(ma_["off"] - 200) < 5,
   "a short look at the screen isn't counted as idle (%s, %s)" % (pw_, ma_))

# ------------------------------------------------------------------ the battery page's data

SYN = os.path.join(TMP, "syn")
END = 1789659720
lvl = subprocess.run([sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "synth.py"), SYN, "--end", str(END)],
                     capture_output=True, text=True, check=True, env=dict(os.environ, TZ="UTC")).stdout.strip()
clock0 = omb.clocks
omb.clocks = lambda: (END, 1000.0, 1000.0)
ct = dict(c, STATE_DIR=SYN, RUN_DIR=os.path.join(TMP, "norun"))
t = omb.timeline(ct, 24.0, 0, 24.0)
raw = [r for r in omb.load_rollups(ct)[0] if r["t1"] > END - 86400]
ok(t["schema"] == "omamobile-battery-timeline/1" and t["to"] - t["from"] == 86400, "timeline: a day")
ok(sum(b["drop"] for b in t["buckets"]) == sum(r["meas"]["cap_drop"] for r in raw), "timeline: no drop lost or counted twice")
known = sum(x[1] for b in t["buckets"] for x in b.get("p", []))
ok(abs(known - sum(sum(r["comp"].values()) * omb.on_battery(r) for r in raw)) < 1, "timeline: the parts add up, without the time on the charger")
split = sum(x[1] for b in t["buckets"] for x in b.get("a", []))
cg = sum((r["comp"].get("cpu", 0) + r["comp"].get("gpu", 0)) * omb.on_battery(r) for r in raw)
ok(abs(split - cg) < 0.03 * cg, "timeline: the apps add up to processor and graphics (%.0f, %.0f mAh)" % (split, cg))
ok(t["level"][-1][1] == int(lvl) and all(0 <= x[1] <= 100 for x in t["level"]), "timeline: ends at the last level, %s%%" % lvl)
ok(all(a[0] <= b[0] for a, b in zip(t["level"], t["level"][1:], strict=False)), "timeline: levels in order")
ok(all(b <= a for band in t["bands"].values() for (_x, b, _s), (a, _y, _z) in zip(band, band[1:], strict=False)), "timeline: bands don't overlap")
ok(t["before"] and all(x[1] <= t["from"] for x in t["before"]), "timeline: the day before, totals only")
pws = [b["pw"] for b in t["buckets"] if "pw" in b]
off_s = sum(sum(x[k][0] for k in ("on", "off", "sleep", "mix") if k in x) for x in pws)
ok(pws and t["full_mAh"] > 1000 and off_s <= 86400 * 1.02 and all(set(x) <= {"on", "off", "sleep", "mix", "v"} for x in pws), "timeline: watts for each step (%d of %d)" % (len(pws), len(t["buckets"])))
six = omb.timeline(ct, 6.0, 0, 24.0)
ok(six["to"] - six["from"] == 21600 and 4 <= len(six["buckets"]) < len(t["buckets"]) and six["before"][0][0] < six["from"] - 80000 and six["now"] == t["now"],
   "timeline: six hours, with the day before in front")
wk = omb.timeline(ct, 168.0, 3600)
ok(len(wk["buckets"]) < 220 and len(json.dumps(wk)) < 300000, "timeline: a week in hours (%d steps, %d kB)" % (
    len(wk["buckets"]), len(json.dumps(wk, separators=(",", ":"))) // 1000))
os.environ["TZ"] = "Asia/Kolkata"
time.tzset()
ist = omb.timeline(ct, 168.0, 3600)["buckets"]
ok(all((b["t0"] + 19800) // 86400 == (max(b["t0"], b["t1"] - 901) + 19800) // 86400 for b in ist), "timeline: no hour lies across midnight (but for a row of 15 min) where the clock is half an hour off")
os.environ["TZ"] = "UTC"
time.tzset()
# rollups from before 0.2.0 have no levels, and their status could be wrong
legacy = os.path.join(TMP, "legacy")
os.makedirs(legacy)
with open(os.path.join(legacy, "rollups.jsonl"), "w") as f:
    for i, (plug, drop, ev) in enumerate([(0, 3, []), (0, 5, []), (900, 0, [["plug", END - 5400, 70]]), (900, 1, []),
                                          (0, 4, [["unplug", END - 3600, 90]])]):
        f.write(json.dumps({"v": 1, "t0": END - 7200 + i * 900, "t1": END - 6300 + i * 900, "awake_s": 900.0, "susp_s": 0.0, "plug_s": plug,
                            "scr": {"on_s": 0, "off_s": 900}, "meas": {"int_mAh": 30.0, "cc_mAh": None, "cap_drop": drop},
                            "comp": {"cpu": 5.0}, "comp_s": {}, "apps": {"x": ["app", 1.0, 0.0, 5.0]}, "wake": {}, "susp": {}, "events": ev}) + "\n")
t = omb.timeline(dict(ct, STATE_DIR=legacy), 24.0)
ok([b["bat"] for b in t["buckets"]] == [1, 1, 0, 0, 1], "0.1 rollups: on the cable isn't battery use, even where they claim a drain")
ok(t["level"][0][1] == 78 and any(p[1] == 70 for p in t["level"]) and not any(p[2] for p in t["level"]), "0.1 rollups: levels worked out from the plug events (%s)" % t["level"])
empty = omb.timeline(dict(ct, STATE_DIR=os.path.join(TMP, "nothing")), 24.0)
ok(empty["buckets"] == [] and empty["level"] == [], "timeline without any history")
# ------------------------------------------------------------------ 30 days on disk

LONG = os.path.join(TMP, "long")
synth = [sys.executable, "-I", os.path.join(os.path.dirname(os.path.abspath(__file__)), "synth.py"), LONG, "--end", str(END), "--days", "45", "--net"]
subprocess.run(synth, capture_output=True, check=True, env=dict(os.environ, TZ="UTC"))
cl = dict(c, STATE_DIR=LONG, RUN_DIR=os.path.join(TMP, "norun"))
month = lambda: [r for r in omb.load_rollups(cl, END - 30 * 86400)[0] if r["t0"] >= END - 30 * 86400 + 7200]  # noqa: E731
total = lambda rows: (sum(r["meas"]["cap_drop"] for r in rows), round(sum(sum(r["comp"].values()) for r in rows)),  # noqa: E731
                      round(sum(v[3] for r in rows for v in r["apps"].values())), round(sum(r["dis_s"] for r in rows) / 3600))
full_size = os.path.getsize(os.path.join(LONG, "rollups.jsonl"))
was = total(month())
# as an older version left it: two rotated files beside the current one
allrows = open(os.path.join(LONG, "rollups.jsonl")).readlines()
third = len(allrows) // 3
for name, part in ((".2", allrows[:third]), (".1", allrows[third:2 * third]), ("", allrows[2 * third:])):
    with open(os.path.join(LONG, "rollups.jsonl" + name), "w") as f:
        f.writelines(part)
ok(omb.thin(cl), "the history is thinned out")
now_ = total(month())
ok(all(abs(a - b) <= max(3, 0.003 * a) for a, b in zip(was, now_, strict=True)), "30 days keep their totals (%s, %s)" % (was, now_))
sizes = {f: os.path.getsize(os.path.join(LONG, f)) for f in sorted(os.listdir(LONG))}
ok(set(sizes) == {"days.jsonl", "history.jsonl", "rollups.jsonl"} and sum(sizes.values()) < 6e6, "45 days take %.1f MB (45 days in detail: %.1f MB) %s" % (
    sum(sizes.values()) / 1e6, full_size / 1e6, sizes))
h = omb.read_rows(os.path.join(LONG, "history.jsonl"))
det = omb.read_rows(os.path.join(LONG, "rollups.jsonl"))
span = (h[-1]["t1"] - h[0]["t0"]) / 86400
ok(h[-1]["t1"] <= det[0]["t0"] + 1 and 36 <= span <= 40, "after the first thinning the detail and %.1f days of history meet without overlap" % span)
ok(not omb.thin(cl), "it doesn't run again until a day's worth is due")
before_cut = total(month())
real_unlink, omb.DETAIL_DAYS = omb.os.unlink, 6


def full(*_a):
    raise OSError(28, "No space left on device")


omb.os.unlink = full                                # a cut after the history was written, before moving.json is gone
try:
    omb.thin(cl, force=True)
    ok(False, "a cut in the middle")
except OSError:
    pass
omb.os.unlink = real_unlink
ok(all(abs(a - b) <= 3 for a, b in zip(total(month()), before_cut, strict=True)), "a power cut between the files counts nothing twice")
ok(omb.thin(cl, force=True) and all(abs(a - b) <= 3 for a, b in zip(total(month()), before_cut, strict=True))
   and not os.path.exists(os.path.join(LONG, "moving.json")), "... and the next run cleans up")
real_replace = omb.os.replace
hash_ = [open(os.path.join(LONG, f)).read() for f in sorted(os.listdir(LONG))]
omb.os.replace, omb.DETAIL_DAYS = full, 5
try:
    omb.thin(cl, force=True)
    ok(False, "a full disk is reported")
except OSError:
    pass
omb.os.replace, omb.DETAIL_DAYS = real_replace, 7
ok(hash_ == [open(os.path.join(LONG, f)).read() for f in sorted(os.listdir(LONG))], "a full disk while thinning leaves both files as they were, and no scrap")
real_write = omb.os.write
omb.os.write = lambda fd, data: real_write(fd, data[:20])
try:
    omb.Daemon(cl).write_rollup(omb.new_window(END))
    ok(False, "a short write is reported")
except OSError:
    pass
omb.os.write = real_write
ok(open(os.path.join(LONG, "rollups.jsonl")).read() == hash_[2], "a full disk while appending leaves no half line")
files = lambda: {f: open(os.path.join(LONG, f)).readlines() for f in sorted(os.listdir(LONG))}  # noqa: E731
with open(os.path.join(LONG, "charges.jsonl"), "w") as f:
    f.write(omb.dump({"v": 1, "t0": END - 40 * 86400, "t1": END - 40 * 86400 + 9, "pts": [[0, 1, 1, 1, 1]]}))
was_ = files()
real_setting, all_ = omb.setting, sum(len(x) for v in was_.values() for x in v)
limits = lambda most, step: setattr(omb, "setting", lambda c, k: {"HISTORY_MAX_MB": most, "HISTORY_PRUNE_MB": step}[k] / 1e6)  # noqa: E731
limits(all_ + 1, 500000)
omb.prune(cl)
ok(files() == was_, "one byte under the limit nothing is deleted")
limits(all_, 500000)
omb.prune(cl)
left_ = files()
lost_ = {f: was_[f][:len(was_[f]) - len(left_[f])] for f in was_}
ok(all(was_[f] == lost_[f] + left_[f] for f in was_) and not lost_["rollups.jsonl"] and not lost_["charges.jsonl"]
   and 500000 <= sum(len(x) for v in lost_.values() for x in v) < 510000, "at the limit the oldest part goes, and only that: hours and days, no charges")
ok(max(json.loads(x)["t0"] for f in lost_ for x in lost_[f]) <= min(json.loads(x)["t0"] for f in ("days.jsonl", "history.jsonl") for x in left_[f]),
   "... nothing older is left")
now_ = sum(len(x) for v in left_.values() for x in v)
limits(now_ - 250000, 100000)
omb.prune(cl)
ok(300000 <= now_ - sum(len(x) for v in files().values() for x in v) < 310000, "a lowered limit takes as many steps as it needs, no more")
omb.setting = real_setting
hist_ = os.path.join(LONG, "history.jsonl")
before_ = open(hist_).read()
os.chmod(hist_, 0)
try:
    omb.stored(hist_) if os.getuid() else (_ for _ in ()).throw(PermissionError)
    ok(False, "a read error isn't an empty history")
except OSError:
    pass
os.chmod(hist_, 0o644)
ok(open(hist_).read() == before_, "a read error isn't an empty history")

# ------------------------------------------------------------------ settings with a range

val = lambda k, v: omb.setting({k: v}, k)  # noqa: E731
for key_, default_, lo_, hi_ in (("HISTORY_MAX_MB", 50, 50, 1000), ("HISTORY_PRUNE_MB", 10, 5, 25), ("SAMPLE_INTERVAL", 30, 10, 300),
                                 ("SAMPLE_INTERVAL_SCREEN_OFF", 120, 60, 900)):
    ok(omb.setting({}, key_) == default_ and val(key_, str(lo_)) == lo_ and val(key_, str(hi_)) == hi_
       and all(val(key_, x) == default_ and omb.odd_settings(dict(c, **{key_: x})) for x in (
           "", "x", "0", "-1", "-50", "5 MB", "1e9", "nan", "20.5", "\u0665\u0660", str(lo_ - 1), str(hi_ + 1))),
       "%s: %d to %d, anything else is %d and is logged" % (key_, lo_, hi_, default_))
ok(omb.odd_settings(omb.DEFAULTS) == [], "nothing to log about the defaults")
with open(hist_, "w") as f:
    f.writelines('{"t0":%d,"p":"%s"}\n' % (1700000000 + i * 3600, "x" * 100000) for i in range(700))
for most_, stays_ in (("500", True), ("5000", True), ("500MB", True), ("", True), ("50", False)):
    was_ = os.path.getsize(hist_)
    omb.prune(dict(cl, HISTORY_MAX_MB=most_))
    ok((os.path.getsize(hist_) == was_) == stays_, "70 MB of history with the limit at '%s': %s" % (most_, "all stays" if stays_ else "the oldest goes"))
os.unlink(hist_)
CF = os.path.join(TMP, "conf")
os.makedirs(CF)
omb.CONF_PATH, omb.USER_CONF_PATH = os.path.join(CF, "b.conf"), os.path.join(CF, "b.settings.conf")
with open(omb.CONF_PATH, "w") as f:
    f.write("SAMPLE_INTERVAL=60\nHISTORY_MAX_MB=200\n")


def config(*a):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        rc = omb.main(["config", *a])
    return rc, out.getvalue() or err.getvalue()


got_ = json.loads(config("get")[1])
ok(got_["available"] and (got_["history_limit"], got_["history_remove"], got_["measure_screen_on"], got_["measure_screen_off"]) == (200, 10, 60, 120)
   and got_["changed"] == [] and got_["range"]["history_limit"] == [50, 50, 1000], "config get: the values in use")
d_ = omb.Daemon(dict(omb.conf(), STATE_DIR=os.path.join(TMP, "cs"), RUN_DIR=os.path.join(TMP, "cr")))
d_.reload(first=True)
ok(config("set", "history_limit", "500")[0] == 0 and json.loads(config("get")[1])["history_limit"] == 500
   and json.loads(config("get")[1])["changed"] == ["history_limit"], "config set wins over the package's file")
d_.reload()
ok(omb.setting(d_.c, "HISTORY_MAX_MB") == 500 and d_.c["SAMPLE_INTERVAL"] == "60" and d_.c["STATE_DIR"].endswith("cs"), "the running recorder takes it over")
ok(config("set", "history_remove", "5")[0] == 0 and config("set", "history_remove", "10")[0] == 0 and json.loads(config("get")[1])["changed"] == ["history_limit"],
   "setting the default back removes the line")
ok(config("set", "measure_screen_on", "30")[0] == 0 and json.loads(config("get")[1])["measure_screen_on"] == 30 and config("reset", "measure_screen_on")[0] == 0,
   "... unless the package's file was edited to something else: then the default is stored, and counts")
rc_, msg_ = config("set", "history_limit", "49")
ok(rc_ == 2 and "from 50 to 1000" in msg_ and config("set", "nonsense", "9")[0] == 2 and json.loads(config("get")[1])["history_limit"] == 500,
   "config set refuses what is out of range (%s)" % msg_.strip())
with open(omb.USER_CONF_PATH, "a") as f:
    f.write("HISTORY_PRUNE_MB=900\nSTATE_DIR=/elsewhere\n")
ok(omb.setting(omb.conf(), "HISTORY_PRUNE_MB") == 10 and "elsewhere" not in omb.conf()["STATE_DIR"], "a hand edit gets no further than the range, or to other settings")
ok(config("reset", "history_limit")[0] == 0 and config("reset", "history_remove")[0] == 0 and not os.path.exists(omb.USER_CONF_PATH)
   and json.loads(config("get")[1])["history_limit"] == 200, "config reset: the package's value counts again")
d_.reload()
ok(omb.setting(d_.c, "HISTORY_MAX_MB") == 200, "... in the running recorder too")

# ------------------------------------------------------------------ a year on disk, and every charge in it

YEAR = os.path.join(TMP, "year")
os.makedirs(YEAR)
year_rows = []
one_piece = [json.loads(x) for x in allrows]
for k in range(8, -1, -1):                          # the 45 days nine times over
    back = k * 45 * 86400
    year_rows += [dict(r, t0=r["t0"] - back, t1=r["t1"] - back, events=[[e[0], e[1] - back, e[2]] for e in r["events"]])
                  for r in one_piece if r["t0"] - back > END - 380 * 86400]
with open(os.path.join(YEAR, "rollups.jsonl"), "w") as f:
    f.writelines(omb.dump(r) for r in year_rows)
cy = dict(c, STATE_DIR=YEAR, RUN_DIR=os.path.join(TMP, "norun"))
inside = [r for r in year_rows if r["t0"] >= END - 300 * 86400 + 86400]
cl_, cl_src = omb.ChargeLog(cy), omb.Sources(c)
real_fsync = omb.os.fsync
omb.os.fsync = lambda fd: None                      # 400 charges; the test disk has better things to do
for r in year_rows:
    for x in range(int(r["t0"]) + 120, int(r["t1"]) + 1, 120):
        f = (x - r["t0"]) / max(1, r["t1"] - r["t0"])
        ma = r["chg_mAh"] * 3600 / (r["t1"] - r["t0"]) if r["plug_s"] else -200.0
        cl_.sample(x, bool(r["plug_s"]), {"cap": round(r["cap0"] + (r["cap1"] - r["cap0"]) * f), "uv": 3900000 + x % 7000,
                                          "temp": 280 + x % 40}, ma, cl_src)
omb.os.fsync = real_fsync
raw_total = total(inside)
ok(omb.thin(cy), "a year is thinned out")
sizes = {f: os.path.getsize(os.path.join(YEAR, f)) for f in sorted(os.listdir(YEAR))}
charges = omb.load_charges(cy)
print("# a made-up year on disk: %s, %d charges" % (", ".join("%s %.2f MB" % (k, v / 1e6) for k, v in sizes.items()), len(charges)))
full_ = {"some-app-name-%02d" % i: ["app"] + [98765] * 6 for i in range(40)}, {"some-app-name-%02d" % i: ["app", 123456, 12345] for i in range(40)}
full_ = omb.compact(dict(omb.new_window(0), net={k: [v[0]] + [x * 1000 for x in v[1:]] for k, v in full_[0].items()}, cpuwake=full_[1]), dict(c, APPS_PER_ROLLUP="15"))
worst_ = 366 * 25 * len(json.dumps([full_["net"], full_["cpuwake"]], separators=(",", ":")))       # hours and days
ok(sum(sizes.values()) + worst_ < omb.setting(c, "HISTORY_MAX_MB") * 1e6 * 0.9,
   "a year fits into what is kept (%.1f MB), also with every row full of apps (%.1f MB)" % (sum(sizes.values()) / 1e6, (sum(sizes.values()) + worst_) / 1e6))
span = (omb.read_rows(os.path.join(YEAR, "history.jsonl"))[-1]["t1"] - omb.read_rows(os.path.join(YEAR, "history.jsonl"))[0]["t0"]) / 86400
ok(356 <= span <= 373, "a year of hours is kept (%.0f days beside the 7 in detail)" % span)
for by_day in (False, True):
    got = total([r for r in omb.load_rollups(cy, END - 300 * 86400, by_day=by_day)[0] if r["t0"] >= END - 300 * 86400 + 86400 - END % 86400])
    ok(all(abs(a - b) <= max(3, 0.01 * a) for a, b in zip(raw_total, got, strict=True)), "300 days keep their totals, read by %s (%s, %s)" % ("day" if by_day else "hour", raw_total, got))
t0_ = omb.time.perf_counter()
yr = omb.timeline(cy, 8760.0, 86400)
t1_ = omb.time.perf_counter()
mo = omb.timeline(cy, 720.0, 14400)
t2_ = omb.time.perf_counter()
us_ = omb.timeline(cy, 720.0, 14400, use=True)
ok(sum(x[1] + x[2] for b in us_["buckets"] for x in b.get("n", [])) > 1000 and all(x[0] < len(us_["users"]) for b in us_["buckets"] for x in b.get("n", []) + b.get("c", []))
   and all(0 < b["seen"][0] <= b["t1"] - b["t0"] for b in us_["buckets"] if "n" in b) and us_["per_app"] == ["", ""]
   and not any("n" in b or "c" in b or "seen" in b for b in mo["buckets"]), "timeline --use has network use and wake-ups per app; without it nothing is added")
cli_ = subprocess.run([sys.executable, "-I", BIN, "timeline", "-H", "24", "--use"], capture_output=True, text=True, env=dict(os.environ, OMB_STATE_DIR=YEAR))
if cli_.returncode:                      # say why, not only "not ok"
    print("# timeline --use said", cli_.returncode, cli_.stderr[-600:])
ok(cli_.returncode == 0 and "users" in json.loads(cli_.stdout), "timeline --use on the command line")
print("# timeline: a year %.2f s, %d kB; 30 days %.2f s, %d kB" % (t1_ - t0_, len(omb.dump(yr)) / 1000, t2_ - t1_, len(omb.dump(mo)) / 1000))
late = END - 20 * 86400
ok(omb.read_rows(os.path.join(YEAR, "history.jsonl"), late, ordered=True) == [r for r in omb.read_rows(os.path.join(YEAR, "history.jsonl")) if r["t1"] >= late],
   "the last weeks are found in a year without reading all of it")
ok(len(omb.dump(yr)) < 950000 and yr["level"][0][0] < END - 355 * 86400 and yr["level"][-1][0] > END - 7200, "timeline: a year, from end to end")
ok(all(a[0] <= b[0] for a, b in zip(yr["level"], yr["level"][1:], strict=False)), "timeline: a year's levels in order")
ok(len(charges) > 380 and all(x["pts"][0][1] == x["cap0"] and x["pts"] == sorted(x["pts"]) and x["cap1"] >= x["cap0"] for x in charges), "every charge has its curve")
deep = max(charges, key=lambda x: x["cap1"] - x["cap0"])
steps_ = list(zip(deep["pts"], deep["pts"][1:], strict=False))
ok(len(deep["pts"]) <= 600 and max(b[1] - a[1] for a, b in steps_) <= 3 and max(b[0] - a[0] for a, b in steps_) <= 1020,
   "a charge from %d to %d%% has %d points, no jump over 3 %% and no gap over 17 min" % (deep["cap0"], deep["cap1"], len(deep["pts"])))
mah = (deep["cap1"] - deep["cap0"]) * 38.0
ok(abs(deep["mAh"] - mah) < 0.1 * mah, "... and its charge: %.0f mAh for %.0f" % (deep["mAh"], mah))

# a charge over a restart, a flat battery, and one that ended unseen
CH = os.path.join(TMP, "charge")
os.makedirs(CH)
cc_ = dict(c, STATE_DIR=CH)
src_ = omb.Sources(c)
bat_ = lambda cap: {"cap": cap, "uv": 4000000, "temp": 300}  # noqa: E731
g_ = omb.ChargeLog(cc_)
for i in range(20):
    g_.sample(END + i * 60, True, bat_(20 + i), 1500.0, src_)
g_.save()
g_ = omb.ChargeLog(cc_)
g_.sample(END + 25 * 60, True, bat_(45), 1500.0, src_)
ok(g_.rec["t0"] == END and not os.path.exists(os.path.join(CH, "charges.jsonl")), "a restart in the middle of a charge goes on with it")
ok(omb.load_charges(cc_)[-1]["running"] == 1, "the running charge is shown")
g_.save()
g_ = omb.ChargeLog(cc_)
g_.sample(END + 20000, False, bat_(80), -200.0, src_)
one = omb.load_charges(cc_)
ok(len(one) == 1 and one[0]["cut"] == 1 and one[0]["cap1"] == 45 and g_.rec is None, "a charge that ended while the recorder was off is kept, marked")
g_.sample(END + 21000, True, bat_(50), 900.0, src_)
g_.sample(END + 21060, True, bat_(50), 900.0, src_)
g_.sample(END + 21090, False, bat_(50), -200.0, src_)
ok(len(omb.load_charges(cc_)) == 1, "a cable in for a minute is no charge")
w("/proc/device-tree/compatible", "oneplus,hotdogb\0qcom,sm8150\0")
g_.sample(END + 22000, True, dict(bat_(50), temp=240), 900.0, src_)
ok(g_.rec["pts"][0][4] is None and omb.temp_stuck(240) and not omb.temp_stuck(251), "the 7T's 24.0 degrees are not kept as a temperature")
os.unlink(FAKE + "/proc/device-tree/compatible")
with open(os.path.join(CH, "charge-now.json"), "w") as f:
    f.write('{"v":1,"t0":17')
ok(omb.ChargeLog(cc_).rec is None, "half a file from a power cut is no charge")

# ------------------------------------------------------------------ estimates, and how good they were

row_ = lambda t, bat, pct, put=0.0: (t, t + 600, bat, pct, put)  # noqa: E731
e_ = omb.estimate([row_(END - 7200 + i * 600, True, 2.0) for i in range(12)], END, 60, False, -300.0, 3800)
ok(e_["k"] == "left" and abs(e_["s"] - 5 * 3600) < 5, "12 % an hour at 60 %: 5 h left")
def maps_(mins, share):
    """A quiet day at 1 % an hour, then maps at 20 %; the battery holds `share` of its profile. Hours said at 50 %."""
    lv_, at_, out_ = 100.0, 0, []
    for secs, rate in [(900, 1.0)] * 48 + [(300, 20.0)] * (mins // 5):
        was, lv_ = lv_, lv_ - rate * secs / 3600
        out_.append((at_, at_ + secs, True, (was - lv_) * share, 0, round(was) - round(lv_)))
        at_ += secs
    got = omb.estimate(out_, at_, 50, False, -900.0, 3800)
    return got["s"] / 3600, got["secs"]


said_ = {(m, s): maps_(m, s) for m in (0, 30, 60, 120) for s in (1.0, 0.77)}
ok(all(2.2 < said_[m, s][0] < 2.9 and said_[m, s][1] == 1800 for m in (30, 60, 120) for s in (1.0, 0.77)),
   "maps after a quiet day: from half an hour on it says what is left, also when the battery holds less than its profile (%s)" % said_)
ok(said_[0, 1.0][0] > 45 and said_[0, 1.0][1] == 10800, "a quiet day: one per cent more or less in half an hour changes nothing")
night_ = {m: omb.estimate([(0, 28800, True, 4.0, 0, 4)] + [(28800 + i * 300, 29100 + i * 300, True, 20 / 12, 0, 1 + (i % 3 > 0)) for i in range(m // 5)],
                          28800 + m * 60, 50, False, -900.0, 3800)["s"] / 3600 for m in (10, 20, 30, 40)}
ok(night_[10] < 8 and night_[20] < 4 and night_[30] < 2.7 and night_[40] < 2.7, "maps after a night asleep, which is one row: %s" % night_)
ok(omb.estimate([row_(END - 600, True, 2.0)], END, 60, False, -300.0, 3800) is None, "ten minutes on battery are too little to tell")
e_ = omb.estimate([], END, 40, True, 1900.0, 3800, 80)
ok(e_ == {"k": "full", "s": 2880, "goal": 80, "mA": 1900}, "40 to a limit of 80 % at 1900 mA: 48 min")
ok(omb.estimate([], END, 40, True, -50.0, 3800) is None and omb.estimate([], END, 80, True, 500.0, 3800, 80) is None, "no time to full while it drains or is at the limit")
AC = os.path.join(TMP, "acc")
os.makedirs(AC)
ca = dict(c, STATE_DIR=AC, RUN_DIR=os.path.join(TMP, "norun"))
with open(os.path.join(AC, "charges.jsonl"), "w") as f:
    f.write(omb.dump({"t0": END - 20000, "t1": END - 12000, "cap0": 20, "cap1": 100, "mAh": 1, "pts": [[i * 100, 20 + i, 1, 1, None] for i in range(81)]}))
with open(os.path.join(AC, "rollups.jsonl"), "w") as f:
    for i in range(10):
        f.write(omb.dump({"t0": END - 11000 + i * 900, "t1": END - 10100 + i * 900, "awake_s": 900, "susp_s": 0, "dis_s": 900, "cap0": 100 - 2 * i, "cap1": 98 - 2 * i,
                          "meas": {"int_mAh": 76, "cap_drop": 2}, "events": []}))
with open(os.path.join(AC, "predictions.jsonl"), "w") as f:
    f.write(omb.dump({"t0": END - 20000, "t1": END - 20000, "cap": 20, "k": "full", "s": 8800, "goal": 100, "mA": 1}))
    f.write(omb.dump({"t0": END - 11000, "t1": END - 11000, "cap": 100, "k": "left", "s": 36000, "rate": 1}))
    f.write(omb.dump({"t0": END - 3000, "t1": END - 3000, "cap": 84, "k": "left", "s": 36000, "rate": 1}))
a_ = omb.accuracy(ca)
ok([(x["k"], x["real"], x["err"]) for x in a_["compared"]] == [("full", 8000, 0.1), ("left", 45000, -0.2)], "accuracy: 10 %% too long to full, 20 %% too short on battery, the short stretch isn't judged (%s)" % a_["compared"])
os.unlink(FAKE + "/sys/class/power_supply/pm8150b-charger/charge_control_end_threshold")
w("/usr/share/omamobile/charge-limit.conf", "command=/usr/bin/x\n")
w("/etc/omamobile/charge-limit", "80\n")
w("/run/omamobile-charge-limit/state.json", '{"state": "holding", "note": "x"}')
n_ = omb.battery_now(c)
ok((n_["limit"], n_["can_limit"], n_["held"]) == (80, True, True), "the charge limit and that it is being held")
w("/etc/omamobile/charge-once", "")
ok(omb.battery_now(c)["limit"] is None, "to 100 % this once: no limit")
for f in ("/usr/share/omamobile/charge-limit.conf", "/etc/omamobile/charge-limit", "/run/omamobile-charge-limit/state.json", "/etc/omamobile/charge-once"):
    os.unlink(FAKE + f)

mo = omb.timeline(cl, 720.0, 14400)
ok(len(json.dumps(mo, separators=(",", ":"))) < 400000 and mo["buckets"], "timeline: 30 days")

omb.clocks = clock0

ok(omb.gnss_receiving() is None, "no omamobile-gnss on this system: location daemons are what there is to go by")
w("/usr/lib/systemd/system/omamobile-gnss.service", "[Service]\n")
ok(omb.gnss_receiving() is False, "omamobile-gnss installed and not running: the receiver is off")
w("/sys/fs/cgroup/system.slice/omamobile-gnss.service/cgroup.procs", "812\n")
ok(omb.gnss_receiving() is True, "omamobile-gnss running: the receiver is on")
os.unlink(FAKE + "/sys/fs/cgroup/system.slice/omamobile-gnss.service/cgroup.procs")
os.unlink(FAKE + "/usr/lib/systemd/system/omamobile-gnss.service")

# ------------------------------------------------------------------ CLI against the fake root


def cli(*args):
    r = subprocess.run([sys.executable, "-I", BIN] + list(args), capture_output=True, text=True, env=dict(os.environ))
    return r.returncode, r.stdout, r.stderr


rc, out, err = cli("summary", "--json")
ok(rc == 0, "summary --json runs (%s)" % err.strip()[:200])
j = json.loads(out)
ok(j["schema"] == "omamobile-battery-stats/1", "JSON schema tag")
for key in ("window", "battery", "drain", "components", "apps", "wakeups", "suspend", "events", "profile", "collector"):
    ok(key in j, "JSON has %s" % key)
ok(j["window"]["label"] == "since last full charge", "default window = since last full charge (unplug at 95%%): %s" % j["window"]["label"])
rc, out, err = cli("apps", "-H", "48", "--json")
ok(rc == 0, "apps -H 48 --json runs (%s)" % err.strip()[-300:])
j = json.loads(out)
ok(rc == 0 and j["apps"] and {"id", "label", "kind", "mAh", "pct", "cpu_s", "gpu_s"} <= set(j["apps"][0]), "apps --json rows")
ok(j["drain"]["unaccounted_mAh"] is not None, "unaccounted = measured - estimated (%s mAh)" % j["drain"]["unaccounted_mAh"])
ok(abs(sum(c_["pct"] for c_ in j["components"]) - 100) < 2 or j["drain"]["measured_mAh"] > j["drain"]["estimated_mAh"],
   "component percentages are of max(measured, estimated)")
for sub in (["summary"], ["summary", "--since", "boot"], ["apps"], ["components"], ["wakeups"], ["sessions"], ["procs", "-H", "6"],
            ["now"], ["now", "--json"], ["timeline"], ["timeline", "-H", "168", "--bucket", "3600", "--before", "168", "--json"], ["status"], ["charges"], ["charges", "--json"], ["accuracy"], ["accuracy", "--json"], ["profile"], ["profile", "show"], ["sample"]):
    rc, out, err = cli(*sub)
    ok(rc == 0 and out.strip(), "CLI %s (%s)" % (" ".join(sub), (out.strip().splitlines() or [""])[0][:90]))
rc, out, _ = cli("summary", "-H", "48")
print("# " + out.replace("\n", "\n# "))
ok("by component" in out and "org.chromium.Chromium" in out and "alarmtimer" in out, "summary text shows components, apps, wakeups")
rc, out, _ = cli("bogus")
ok(rc == 2, "unknown command -> usage, rc 2")

# ------------------------------------------------------------------ power_profile.xml from an APK (binary XML)


class AXML:
    """Tiny AXML writer (UTF-16 string pool) for tests."""

    def __init__(self):
        self.strings, self.chunks = [], []

    def s(self, x):
        if x not in self.strings:
            self.strings.append(x)
        return self.strings.index(x)

    def start(self, tag, attrs):
        body = b""
        for k, v in attrs.items():
            if isinstance(v, int):
                body += struct.pack("<iiiHBBI", -1, self.s(k), -1, 8, 0, 0x10, v & 0xFFFFFFFF)
            else:
                body += struct.pack("<iiiHBBI", -1, self.s(k), self.s(v), 8, 0, 3, self.s(v))
        hdr = struct.pack("<iiHHHHHH", -1, self.s(tag), 20, 20, len(attrs), 0, 0, 0)
        size = 16 + 8 + len(hdr) + len(body) - 8
        self.chunks.append(struct.pack("<HHI", 0x0102, 16, size) + struct.pack("<II", 1, 0xFFFFFFFF) + hdr + body)

    def end(self, tag):
        self.chunks.append(struct.pack("<HHIIIii", 0x0103, 16, 24, 1, 0xFFFFFFFF, -1, self.s(tag)))

    def text(self, t):
        self.chunks.append(struct.pack("<HHIIIiII", 0x0104, 16, 28, 1, 0xFFFFFFFF, self.s(t), 0, 0))

    def bytes(self):
        data = b""
        offs = []
        for x in self.strings:
            offs.append(len(data))
            enc = x.encode("utf-16le")
            data += struct.pack("<H", len(x)) + enc + b"\0\0"
        while len(data) % 4:
            data += b"\0"
        hsize = 28
        pool = struct.pack("<HHIIIIII", 0x0001, hsize, hsize + 4 * len(offs) + len(data), len(offs), 0, 0,
                           hsize + 4 * len(offs), 0) + struct.pack("<%dI" % len(offs), *offs) + data
        body = pool + b"".join(self.chunks)
        return struct.pack("<HHI", 0x0003, 8, 8 + len(body)) + body


def make_profile_xml(screen_on, cap):
    a = AXML()
    a.start("device", {"name": "Android"})
    for k, v in (("screen.on", screen_on), ("cpu.idle", 5), ("battery.capacity", cap)):
        a.start("item", {"name": k})
        a.text(str(v))
        a.end("item")
    a.start("array", {"name": "cpu.clusters.cores"})
    for v in ("4", "4"):
        a.start("value", {})
        a.text(v)
        a.end("value")
    a.end("array")
    a.end("device")
    return a.bytes()


def make_manifest(priority):
    a = AXML()
    a.start("manifest", {"package": "com.example.overlay"})
    a.start("overlay", {"priority": priority, "targetPackage": "android", "isStatic": -1})
    a.end("overlay")
    a.end("manifest")
    return a.bytes()


apks = []
for name, pr, so, cap in (("low.apk", 500, 11, 1000), ("high.apk", 1004, 85, 3700), ("base.apk", None, 1, 1)):
    p = os.path.join(TMP, name)
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("res/xml/power_profile.xml", make_profile_xml(so, cap))
        if pr is not None:
            z.writestr("AndroidManifest.xml", make_manifest(pr))
    apks.append(p)
outp = os.path.join(TMP, "extracted.json")
rc, out, err = cli("profile", "extract", "--apk", *apks, "--name", "test", "--compatible", "vendor,test", "-o", outp)
ok(rc == 0, "profile extract --apk (%s)" % (out.strip() or err.strip()))
pj = json.load(open(outp))
ok(pj["items"]["screen.on"] == 85 and pj["items"]["battery.capacity"] == 3700 and pj["arrays"]["cpu.clusters.cores"] == [4, 4],
   "highest-priority static overlay targeting android wins (priority 1004)")
ok(pj["compatible"] == ["vendor,test"] and pj["source"]["overlay_priority"] == 1004, "profile records its compatible and source")
txt = (b'<?xml version="1.0"?><device name="Android"><item name="screen.on">77</item>'
       b'<array name="cpu.clusters.cores"><value>8</value></array></device>')
ok(omb.power_profile_from_axml(txt) == {"items": {"screen.on": 77}, "arrays": {"cpu.clusters.cores": [8]}}, "text XML profiles parse too")

# ------------------------------------------------------------------ dynamic partitions: LP metadata in super


def make_super(path):
    tables = b""
    parts = [("system_a", 0, 1), ("odm_a", 1, 1), ("system_b", 2, 1)]
    ext = [(8, 0, 2048 // 512 * 0 + 40), (4, 0, 60), (8, 0, 80)]          # (num_sectors, type linear, start sector)
    p_tab = b"".join(struct.pack("<36sIIII", n.encode(), 0, f, k, 0) for n, f, k in parts)
    e_tab = b"".join(struct.pack("<QIQI", ns, t, s, 0) for ns, t, s in ext)
    tables = p_tab + e_tab
    desc = struct.pack("<IIIIIIIIIIII", 0, len(parts), 52, len(p_tab), len(ext), 24, 0, 0, 0, 0, 0, 0)
    hdr = struct.pack("<IHHI32sI32s", 0x414C5030, 10, 2, 128, b"\0" * 32, len(tables), b"\0" * 32) + desc
    hdr += b"\0" * (128 - len(hdr))
    geo = struct.pack("<II32sIII", 0x616C4467, 52, b"\0" * 32, 65536, 2, 4096)
    img = bytearray(4096 * 8 + 64 * 512)
    img[4096:4096 + len(geo)] = geo
    img[4096 * 3:4096 * 3 + len(hdr)] = hdr
    img[4096 * 3 + 128:4096 * 3 + 128 + len(tables)] = tables
    with open(path, "wb") as f:
        f.write(bytes(img))


sp = os.path.join(TMP, "super.img")
make_super(sp)
lp = omb.lp_partitions(sp, "_a")
ok(lp == {"system": [(40 * 512, 8 * 512)], "odm": [(60 * 512, 4 * 512)]}, "LP metadata: slot-a partitions and extents (%s)" % lp)

print("%d tests passed" % n_ok)
