# SPDX-License-Identifier: MIT
"""What the recorder measures besides the battery: memory per app, temperatures, storage, the mobile signal.

    m = Modules(label)                      label(cgroup path) -> (kind, name), the names of the rest of the history
    store.add_metrics(m.metrics)
    m.sample(seconds_awake, cgroup_paths)   with every sample
    r["more"] = m.values(); store.rollup(r); m.clear()          with every rollup; without clear() it goes on adding up

Sleep needs no module: time asleep, suspends and what woke the phone are in every rollup. Nothing here wakes the phone or asks a
radio: the signal is what ModemManager knows anyway. A module that fails is left out for a while, the others go on.
"""
import json
import os
import re
import subprocess
import sys

FOREVER = -1
KEEP = (7, FOREVER, FOREVER)            # days: as recorded, in hours, in days
MB = 1_000_000
OWN = ("anon", "shmem")
ZONES = (("cpu", "Processor"), ("cluster", "Processor"), ("gpu", "Graphics"), ("modem", "Modem"), ("wlan", "Wi-Fi"), ("pm", "Power chip"),
         ("camera", "Camera"))
OTHER_ZONES = re.compile(r"(aoss|mem|ddr|video|npu|compute|q6|nspss|ddrss)")


class Modules:
    metrics = (
        ("memory", "mem.app", "MB", "avg", KEEP), ("memory", "mem.app_max", "MB", "max", KEEP),
        ("memory", "mem.used", "MB", "avg", KEEP), ("memory", "mem.used_max", "MB", "max", KEEP),
        ("temperature", "temp.avg", "C", "avg", (7, 0, 0)), ("temperature", "temp.max", "C", "max", KEEP),
        ("storage", "disk.read", "MB", "sum", KEEP), ("storage", "disk.written", "MB", "sum", KEEP),
        ("storage", "disk.free", "MB", "last", KEEP),
        ("signal", "signal.mobile", "%", "avg", KEEP),
        ("modules", "module.cpu_s", "s", "sum", KEEP), ("modules", "module.failed", "", "sum", KEEP))
    # module: read with every n-th sample
    every = {"memory": 4, "temperature": 2, "storage": 2, "signal": 10}
    apps = 30                           # rows of memory per rollup

    def __init__(self, label=None, root=""):
        self.label = label or (lambda path: ("system", path.rsplit("/", 1)[-1]))
        self.root = root
        self.agg = {m[1]: m[3] for m in self.metrics}
        self.n, self.wait, self.disk, self.zones = 0, {}, None, None
        self.mobile = {}                # what ModemManager last said, also for lib/detail.py
        self.since = dict.fromkeys(self.every, 0.0)
        self.clear()

    def clear(self):
        self.sum, self.secs = {}, {}

    def rd(self, path):
        try:
            with open(self.root + path, errors="replace") as f:
                return f.read()
        except OSError:
            return ""

    def sample(self, secs, cgroups=()):
        for name, every in self.every.items():
            self.since[name] += max(secs, 0.001)
            if self.n % every or self.wait.get(name, 0) > self.n:
                continue
            cpu = sum(os.times()[:4])
            try:
                # all of it first: half a reading of a module that fails doesn't count
                for metric, kind, label, v in list(getattr(self, name)(cgroups)):
                    self.add(metric, kind, label, v, self.since[name])
            except Exception as e:
                print("omamobile-battery: %s: %r" % (name, e), file=sys.stderr)
                self.wait[name] = self.n + 20 * every
                self.add("module.failed", "module", name, 1)
            self.since[name] = 0.0
            self.add("module.cpu_s", "module", name, sum(os.times()[:4]) - cpu)
        self.n += 1

    def add(self, metric, kind, label, v, secs=0.0):
        k, how = (metric, kind, label), self.agg[metric]
        if how == "avg":
            self.sum[k] = self.sum.get(k, 0) + v * secs
            self.secs[k] = self.secs.get(k, 0) + secs
        elif how == "max":
            self.sum[k] = max(self.sum.get(k, v), v)
        else:
            self.sum[k] = v if how == "last" else self.sum.get(k, 0) + v

    def values(self):
        got = {k: round(v / self.secs[k] if k in self.secs else v, 3 if k[0] == "module.cpu_s" else 1) for k, v in self.sum.items()}
        most = sorted((k for k in got if k[0] == "mem.app"), key=lambda k: -got[k])[self.apps:]
        drop = {k[1:] for k in most}
        return [[*k, v] for k, v in got.items() if k[0] not in ("mem.app", "mem.app_max") or k[1:] not in drop]

    # ---------------------------------------------------------------- the modules
    def memory(self, cgroups):
        """What an app needs for itself, the part in compressed memory included. Not the files it has read: those go when others
        need the room. A container (Android) counts as one."""
        info = dict(re.findall(r"^(\w+): +(\d+)", self.rd("/proc/meminfo"), re.M))
        if "MemAvailable" in info:
            used = (int(info["MemTotal"]) - int(info["MemAvailable"])) * 1024 / MB
            yield "mem.used", "", "", used
            yield "mem.used_max", "", "", used
        paths = set()
        for p in cgroups:
            m = re.match(r"(.*?/[^/]*(?:waydroid|lxc)[^/]*)(?:/|$)", p)
            paths.add(m[1] if m else p)
        parents = {p.rsplit("/", 1)[0] for p in paths}
        total = {}
        for p in paths - parents - {"", "/"}:
            stat = self.rd("/sys/fs/cgroup" + p + "/memory.stat")
            if stat:
                size = sum(int(x) for k, x in re.findall(r"^(\w+) (\d+)$", stat, re.M) if k in OWN)
                size += int(self.rd("/sys/fs/cgroup" + p + "/memory.swap.current") or 0)
                k = self.label(p)
                total[k] = total.get(k, 0) + size / MB
        for (kind, name), size in total.items():
            yield "mem.app", kind, name, size
            yield "mem.app_max", kind, name, size

    def temperature(self, _cgroups):
        """The hottest sensor of each part; the battery's own from its gauge."""
        if self.zones is None:
            base = self.root + "/sys/class/"
            supplies = set(os.listdir(base + "power_supply")) if os.path.isdir(base + "power_supply") else set()
            self.zones = [("Battery", "/sys/class/power_supply/%s/temp" % n, 10) for n in sorted(supplies)
                          if self.rd("/sys/class/power_supply/%s/type" % n).strip() == "Battery"]
            for z in sorted(os.listdir(base + "thermal")) if os.path.isdir(base + "thermal") else ():
                kind = self.rd("/sys/class/thermal/%s/type" % z).strip()
                if z.startswith("thermal_zone") and kind not in supplies:
                    name = next((n for start, n in ZONES if kind.startswith(start)), "Other chips" if OTHER_ZONES.match(kind) else kind)
                    self.zones.append((name, "/sys/class/thermal/%s/temp" % z, 1000))
        hot = {}
        for name, path, unit in self.zones:
            try:
                v = int(self.rd(path)) / unit
            except ValueError:
                continue                                        # a sensor of a part that is off
            if -40 < v < 150 and v:
                hot[name] = max(v, hot.get(name, v))
        for name, v in hot.items():
            yield "temp.avg", "part", name, v
            yield "temp.max", "part", name, v

    def storage(self, _cgroups):
        now = [0, 0]
        for line in self.rd("/proc/diskstats").splitlines():
            f = line.split()
            if re.fullmatch(r"(sd|vd)[a-z]+|nvme\d+n\d+|mmcblk\d+", f[2]):
                now = [now[0] + int(f[5]), now[1] + int(f[9])]
        if self.disk:
            for metric, a, b in zip(("disk.read", "disk.written"), self.disk, now, strict=True):
                yield metric, "", "", max(0, b - a) * 512 / MB
        self.disk = now
        s = os.statvfs(self.root or "/")
        yield "disk.free", "", "", s.f_bavail * s.f_frsize / MB

    def signal(self, _cgroups):
        p = self.modem_manager()
        for objects in json.loads(p)["data"] if p else ():
            for interfaces in objects.values():
                modem = interfaces.get("org.freedesktop.ModemManager1.Modem", {})
                self.mobile = {"tech": modem.get("AccessTechnologies", {}).get("data", 0)}
                q = modem.get("SignalQuality", {}).get("data")
                if q and q[0]:
                    yield "signal.mobile", "", "", q[0]
                    return

    def modem_manager(self):
        """What it knows, as JSON. It isn't started for this, and it answers from memory."""
        p = subprocess.run(["busctl", "--system", "--json=short", "--auto-start=no", "--timeout=2", "call", "org.freedesktop.ModemManager1",
                            "/org/freedesktop/ModemManager1", "org.freedesktop.DBus.ObjectManager", "GetManagedObjects"],
                           capture_output=True, text=True, timeout=5)
        return p.stdout if p.returncode == 0 else ""


def history(rows):
    """For a page: [{t0, t1, awake_s, asleep_s, suspends, woke: {source: times}, <metric>: {name: number}}, ...] from store.rollups()."""
    out = []
    for r in rows:
        b = {"t0": r["t0"], "t1": r["t1"], "awake_s": r["awake_s"], "asleep_s": r["susp_s"], "suspends": r["susp"].get("success", 0),
             "woke": {k: v[0] for k, v in sorted(r["wake"].items(), key=lambda kv: -kv[1][0])[:5] if v[0]}}
        for metric, _kind, name, v in r.get("more", ()):
            b.setdefault(metric, {})[name] = v
        out.append(b)
    return out
