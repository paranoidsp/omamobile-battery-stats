# SPDX-License-Identifier: MIT
"""Why the battery drains: what the rest of the history doesn't say. For two weeks, then it ends by itself (switch: `detail`).

    d = Detail(c, root)
    d.sample(prev, cur, signal)     with every sample: two snapshots of the recorder, and what ModemManager last said
    r["more"] += d.values()         with every rollup

- The screen off and no sleep: the seconds by the reason omamobile-sleepd logged ("Stay awake is on", "the cable is in", an
  inhibitor's holder), and what woke the phone. From its lines in the journal, read once per rollup.
- Sleeps that failed, with the driver's name; how often and how long the chip reached its deep states (qcom_stats), where
  the kernel has them; the devices that stayed powered in the dark.
- Screen time by brightness, which connection carried the traffic, Wi-Fi power saving, the mobile network's kind, clocks.

It only reads, and only while the recorder samples, which it does only while the phone is awake: nothing here sets a timer
or wakes anything. No names of networks, places or people, and no free text: a reason that isn't on the list is "another".
"""
import json
import os
import re
import subprocess
import time

DAYS = 14
UNTIL = "detail-until"
FOREVER = -1
KEEP = (7, FOREVER, FOREVER)
TICKS = 19_200_000                  # qcom_stats counts the processor's 19.2 MHz timer
CHIP = ("aosd", "cxsd", "ddr", "modem", "adsp", "cdsp", "slpi")
DEVICES = 25                        # rows per rollup, the ones that were on longest
LEAST = 0.2                         # a device on for less than this share of the dark time awake isn't named
RESCAN = 3600                       # which devices the kernel may switch off: looked for this often
TECH = ((1 << 15, "5G"), (1 << 14, "LTE"), (0x3fe0, "3G"), (0x1f, "2G"))

NONE = "no reason yet (screen just off, or just woke)"
WOKE = "just woken, waiting to sleep again"
GOING = "going to sleep or coming back"
ASLEEP = "asleep"                                                   # only between "sleeping" and "resumed"
REASONS = ("the screen is on", "the lock isn't secure", "Stay awake is on", "an SSH session is open", "the cable is in",
           "a download or upload is running")
STARTS = ("the omamobile-sleep toggle is off", "audio is playing", "an alarm is due soon", "an update is running")
INHIBITOR = re.compile(r"a sleep inhibitor is held \(([A-Za-z0-9 ._-]{1,40})\)$")
NAME = re.compile(r"[A-Za-z0-9_.:@,+-]{1,48}")
MAC = re.compile(r"([0-9A-Fa-f]{2}[:_]){5}")
# not parts with power of their own: functions of the power chips (SPMI), and the SCSI layers on top of the storage controller
NOISE = re.compile(r"\d+-\d\d$|host\d+$|target\d|\d+:\d+:\d+:\d+$")


def reason(message):
    """What one line of omamobile-sleepd means: (the state from then on or None, what woke the phone or None)."""
    m = message.removeprefix("omamobile-sleepd: ")
    if m.startswith("not sleeping: "):
        r = m[len("not sleeping: "):]
        if r in REASONS:
            return r, None
        for start in STARTS:                                        # without the names in brackets
            if r.startswith(start):
                return start, None
        held = INHIBITOR.match(r)
        if held:
            return "inhibitor: " + held[1], None
        return ("inhibitor: another" if r.startswith("a sleep inhibitor") else "another reason"), None
    if m.startswith("sleeping ("):
        return ASLEEP, None
    if m.startswith("resumed, woken by "):
        by = m[len("resumed, woken by "):].split()
        if not by or "no wake IRQ" in m:
            return WOKE, "no interrupt recorded"
        return WOKE, by[-1] if NAME.fullmatch(by[-1]) else "another"
    if m.startswith("a radio wake"):
        return "held awake after a modem wake", "modem (radio)"
    return None, None


def share(intervals, events, state):
    """The seconds awake with the screen off, by reason. intervals: [(from, to, seconds awake, dark)], events: [(t, message)],
    both oldest first; state: the reason in force before them. -> ({reason: s}, {woke: times}, the reason in force now)."""
    said, woke, i = {}, {}, 0
    parsed = []
    for t, message in events:
        to, by = reason(message)
        if by and intervals and t > intervals[0][0]:                # an older line only says what held at the start
            woke[by] = woke.get(by, 0) + 1
        if to:
            parsed.append((t, to))
    for w0, w1, awake, dark in intervals:
        while i < len(parsed) and parsed[i][0] <= w0:
            state, i = parsed[i][1], i + 1
        parts, at = [], w0
        while i < len(parsed) and parsed[i][0] <= w1:
            parts.append((state, parsed[i][0] - at, parsed[i][1]))
            at, state, i = parsed[i][0], parsed[i][1], i + 1
        parts.append((state, w1 - at, parsed[i][1] if i < len(parsed) else None))
        if not dark:
            state = None                                            # the screen came on: what held before is over
            continue
        weights = {}
        for now, length, then in parts:
            if now == ASLEEP:
                if then == WOKE:
                    continue                                        # that time isn't in the seconds awake
                now = GOING
            weights[now or NONE] = weights.get(now or NONE, 0) + max(0.0, length)
        total = sum(weights.values())
        if total <= 0:
            weights, total = {GOING: 1.0}, 1.0
        for name, x in weights.items():
            said[name] = said.get(name, 0) + awake * x / total
    while i < len(parsed):
        state, i = parsed[i][1], i + 1
    return said, woke, state


class Detail:
    metrics = tuple(("detail", name, unit, agg, KEEP) for name, unit, agg in (
        ("why.awake_s", "s", "sum"), ("why.woke", "", "sum"), ("why.failed", "", "sum"),
        ("chip.s", "s", "sum"), ("chip.count", "", "sum"), ("dev.on_s", "s", "sum"), ("dev.seen_s", "s", "sum"),
        ("lit.level_s", "s", "sum"), ("route.s", "s", "sum"), ("wifi.ps_s", "s", "sum"), ("mobile.tech_s", "s", "sum"),
        ("clock.MHz", "MHz", "avg")))

    def __init__(self, c, root="", journal=None, powersave=None, clock=time.time):
        self.c, self.root, self.clock = c, root, clock
        if journal:
            self.journal = journal
        if powersave:
            self.powersave = powersave
        self.state, self.read_to = None, None
        self.devices, self.scanned, self.dev_last = [], 0.0, None
        self.counters = None
        self.clear()

    def clear(self):
        self.pending, self.slept = [], 0.0
        self.got, self.mean = {}, {}

    # ---- the switch and the end
    def until(self):
        """When it ends; written down at the first sample, so two weeks after it was installed or switched on again."""
        path = os.path.join(self.c["STATE_DIR"], UNTIL)
        now = self.clock()
        try:
            with open(path) as f:
                end = int(f.read().strip())
            if end - now <= (DAYS + 1) * 86400:
                return end
        except (OSError, ValueError):
            pass
        if now < 1_790_000_000:                                     # a clock that was never set
            return 0
        end = int(now) + DAYS * 86400
        try:
            os.makedirs(self.c["STATE_DIR"], exist_ok=True)
            with open(path, "w") as f:
                f.write("%d\n" % end)
        except OSError:
            return 0
        return end

    def on(self):
        return str(self.c.get("DRAIN_DETAIL", "on")).strip().lower() not in ("off", "0", "no", "false") and self.clock() < self.until()

    # ---- reading
    def rd(self, path):
        try:
            with open(self.root + path, errors="replace") as f:
                return f.read().strip()
        except (OSError, ValueError):
            return ""

    def add(self, metric, kind, name, v):
        k = (metric, kind, name)
        self.got[k] = self.got.get(k, 0) + v

    def sample(self, prev, cur, signal=None):
        if not self.on():
            self.pending, self.dev_last, self.counters, self.read_to, self.state = [], None, None, None, None
            return
        if self.counters is None:
            self.counters = self.read_counters()                    # the start of the first window
        awake = max(0.0, cur["mono"] - prev["mono"])
        length = max(awake, cur["boot"] - prev["boot"])
        w1, dark = cur["wall"], not prev.get("screen")
        if self.read_to is None:
            self.read_to = w1 - length - 3600                       # once further back: the reason in force now
        self.pending.append((w1 - length, w1, awake, dark))
        self.slept += max(0.0, length - awake)
        self.devices_step(awake if dark else 0.0, cur)
        if not dark:
            level = min(3, int(max(0.0, cur.get("bright", 0.0)) * 4))
            self.add("lit.level_s", "level", ("0-25%", "25-50%", "50-75%", "75-100%")[level], awake)
        kind = "dark" if dark else "lit"
        route = self.route()
        self.add("route.s", kind, route, awake)
        for i, (a, b) in enumerate(zip(prev.get("tis", ()), cur.get("tis", ()), strict=False)):
            d = {f: t - a.get(f, 0) for f, t in b.items() if t > a.get(f, 0)}
            total = sum(d.values())
            if total:
                k = ("clock.MHz", kind, "cluster%d" % i)
                s, n = self.mean.get(k, (0.0, 0.0))
                self.mean[k] = (s + awake * sum(f * t for f, t in d.items()) / total / 1000, n + awake)
        if signal and signal.get("tech"):
            name = next((n for bits, n in TECH if signal["tech"] & bits), "other")
            self.add("mobile.tech_s", kind, name, awake)

    def route(self):
        best = None
        for line in self.rd("/proc/net/route").splitlines()[1:]:
            f = line.split()
            if len(f) > 7 and f[1] == "00000000" and f[7] == "00000000" and (best is None or int(f[6]) < best[0]):
                best = (int(f[6]), f[0])
        if not best:
            return "none"
        return next((n for start, n in (("wl", "Wi-Fi"), ("rmnet", "mobile"), ("qmap", "mobile"), ("wwan", "mobile"), ("usb", "USB"))
                     if best[1].startswith(start)), "other")

    def scan(self):
        """The devices whose power the kernel manages: [(name, their counter of milliseconds powered)]."""
        found = []
        for folder, _dirs, files in os.walk(self.root + "/sys/devices"):
            if os.path.basename(folder) != "power" or "runtime_active_time" not in files:
                continue
            name = os.path.basename(os.path.dirname(folder)).replace(" ", "_")
            if name.startswith(("genpd:", "cpu")) or NOISE.match(name) or MAC.search(name) or not NAME.fullmatch(name):
                continue
            if self.rd(folder[len(self.root):] + "/runtime_status") not in ("", "unsupported"):
                found.append((name, folder[len(self.root):] + "/runtime_active_time"))
        return found

    def devices_step(self, dark_awake, cur):
        """What was powered in the stretch that just ended, if it was dark. Read while the screen is off, or for the start of that."""
        if not dark_awake and cur.get("screen"):
            self.dev_last = None
            return
        if not self.devices or cur["mono"] - self.scanned >= RESCAN:
            self.devices, self.scanned = self.scan(), cur["mono"]
        now = {}
        for name, path in self.devices:
            v = self.rd(path)
            if v.isdigit():
                now[path] = (name, int(v))
        if self.dev_last is not None and dark_awake > 0:
            self.add("dev.seen_s", "all", "dark", dark_awake)
            for path, (name, ms) in now.items():
                was = self.dev_last.get(path)
                if was and ms > was[1]:
                    self.add("dev.on_s", "device", name, min(dark_awake, (ms - was[1]) / 1000))
        self.dev_last = now

    def read_counters(self):
        out = {"fail": int(self.rd("/sys/power/suspend_stats/fail") or 0)}
        for name in CHIP:
            text = self.rd("/sys/kernel/debug/qcom_stats/" + name)
            m = re.search(r"Count: (\d+).*?Accumulated Duration: (\d+)", text, re.S)
            if m:
                out[name] = (int(m[1]), int(m[2]) / TICKS)
        # the processor's two clusters powered down as a whole: the deepest the cores' side goes while awake
        for i in (0, 1):
            rows = re.findall(r"^S(\d+) +(\d+) +(\d+)", self.rd("/sys/kernel/debug/pm_genpd/power-domain-cpu-cluster%d/idle_states" % i), re.M)
            if rows:
                out["cluster%d off" % i] = (sum(int(r[2]) for r in rows), sum(int(r[1]) for r in rows) / 1000)
        return out

    def powersave(self):
        for dev in sorted(os.listdir(self.root + "/sys/class/net") if os.path.isdir(self.root + "/sys/class/net") else ()):
            if dev.startswith("wl"):
                try:
                    p = subprocess.run(["iw", "dev", dev, "get", "power_save"], capture_output=True, text=True, timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    return None
                m = re.search(r"Power save: (on|off)", p.stdout)
                return m[1] if m else None
        return None

    def journal(self, since):
        """omamobile-sleepd's own lines since then: [(time, message)]."""
        p = subprocess.run(["journalctl", "-q", "--no-pager", "-o", "json", "--output-fields=MESSAGE", "--since=@%d" % int(since),
                            "_SYSTEMD_USER_UNIT=omamobile-sleepd.service", "SYSLOG_IDENTIFIER=omamobile-sleepd"],
                           capture_output=True, text=True, timeout=15)
        out = []
        for line in p.stdout.splitlines():
            x = json.loads(line)
            if isinstance(x.get("MESSAGE"), str):
                out.append((int(x["__REALTIME_TIMESTAMP"]) / 1e6, x["MESSAGE"]))
        return out

    def values(self):
        """Rows for the rollup that is being written; then it starts over."""
        if not self.pending:
            return []
        dark = sum(p[2] for p in self.pending if p[3])
        if dark or self.slept:                                      # a lit phone that didn't sleep: nothing to ask
            try:
                events = [e for e in self.journal(self.read_to) if e[0] > self.read_to]
            except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
                events = []
            said, woke, self.state = share(self.pending, events, self.state)
            if events:
                self.read_to = events[-1][0]
            for name, s in said.items():
                self.add("why.awake_s", "reason", name, s)
            for name, n in woke.items():
                self.add("why.woke", "wake", name, n)
        else:
            self.state, self.read_to = None, self.pending[-1][1]
        now = self.read_counters()
        before, self.counters = self.counters or now, now
        failed = now["fail"] - before["fail"]
        if failed > 0:
            stats = "/sys/power/suspend_stats/last_failed_"
            dev = self.rd(stats + "dev").replace(" ", "_")
            step = self.rd(stats + "step")
            what = "%s (%s, %s)" % (dev if NAME.fullmatch(dev) and not MAC.search(dev) else "no device named",
                                    step if NAME.fullmatch(step) else "step unknown", self.rd(stats + "errno") or "?")
            self.add("why.failed", "device", what, failed)          # the kernel keeps only the last one's name
        for name, v in now.items():
            was = before.get(name)
            if name != "fail" and was and v[0] >= was[0] and v[1] >= was[1]:
                self.add("chip.count", "chip", name, v[0] - was[0])
                self.add("chip.s", "chip", name, v[1] - was[1])
        ps = self.powersave()
        if ps:
            for d, kind in ((True, "dark"), (False, "lit")):
                s = sum(p[2] for p in self.pending if p[3] == d)
                if s:
                    self.add("wifi.ps_s", kind, ps, s)
        seen = self.got.get(("dev.seen_s", "all", "dark"), 0)
        on = sorted((k for k in self.got if k[0] == "dev.on_s" and self.got[k] >= LEAST * seen), key=lambda k: -self.got[k])
        keep = set(on[:DEVICES])
        # a zero is left out, but not for the chip's states: "never reached" is what there is to know
        rows = [[*k, round(v, 1)] for k, v in self.got.items() if (round(v, 1) or k[0].startswith("chip.")) and (k[0] != "dev.on_s" or k in keep)]
        rows += [[*k, round(s / n)] for k, (s, n) in self.mean.items() if n]
        self.clear()
        return rows
