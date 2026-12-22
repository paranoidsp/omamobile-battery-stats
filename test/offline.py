# SPDX-License-Identifier: MIT
"""Offline tests for omamobile-battery: a fake /proc + /sys phone (SM8150-like: 4+3+1 cores,
Adreno devfreq, fuel gauge, backlight, Wi-Fi, modem, wakeup sources) driven through a scripted
day, plus the power_profile.xml (AXML in an APK) and super (LP metadata) readers.
Usage: python3 -I test/offline.py STAGED_ROOT"""
import importlib.machinery
import importlib.util
import json
import os
import struct
import subprocess
import sys
import tempfile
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
ok(prof.capacity() == 3800 and len(prof.clusters) == 3 and prof.suspend_ma == 5 and prof.awake_ma == 8,
   "hotdogb profile: 3800 mAh, 3 clusters, legacy cpu.idle=suspend 5 mA / cpu.awake 8 mA")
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
plan[50] = lambda: (setattr(ph, "plug", True), setattr(ph, "status", "Charging"))
plan[52] = lambda: (setattr(ph, "plug", False), setattr(ph, "status", "Discharging"), setattr(ph, "cap", 95))
fake_t = {"slept": 0.0}


def fake_sleep(secs):
    ph.run(secs)
    fake_t["slept"] += secs
    interval = 30 if ph.screen else 120
    if fake_t["slept"] >= interval - 1e-6:
        fake_t["slept"] = 0.0
        step["n"] += 1
        if step["n"] % 4 == 0 and ph.status == "Discharging":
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
tot = omb.merge(lines)
ok(abs(tot["susp_s"] - 600) < 1, "suspend time from CLOCK_BOOTTIME - CLOCK_MONOTONIC = %.0f s" % tot["susp_s"])
comp = tot["comp"]
for k in ("screen", "cpu", "gpu", "wifi", "cell", "suspend", "cpu_awake"):
    ok(comp.get(k, 0) > 0, "component %s estimated (%.2f mAh)" % (k, comp.get(k, 0)))
ok(comp["suspend"] - 600 * 5 / 3600 < 0.01, "suspend energy = 600 s x 5 mA")
apps = tot["apps"]
ok("web:music.youtube.com" in apps, "Chromium --app web app grouped by cgroup (renderer+gpu-process): %s" % sorted(apps))
ok(apps["web:music.youtube.com"][2] > 0, "web app has GPU time from DRM fdinfo (%.1f s)" % apps["web:music.youtube.com"][2])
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
            ["now"], ["now", "--json"], ["status"], ["profile"], ["profile", "show"], ["sample"]):
    rc, out, err = cli(*sub)
    ok(rc == 0 and out.strip(), "CLI %s (%s)" % (" ".join(sub), (out.strip().splitlines() or [""])[0][:90]))
rc, out, _ = cli("summary", "-H", "48")
print("# " + out.replace("\n", "\n# "))
ok("by component" in out and "web:music.youtube.com" in out and "alarmtimer" in out, "summary text shows components, apps, wakeups")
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
