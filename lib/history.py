#!/usr/bin/python3
# SPDX-License-Identifier: MIT
"""What the History page shows: a day by the hour, a week or a month by the day, for the phone and for each app.

    p = Page("day" | "week" | "month", now, on_battery); p.store(db) or p.rollup(row) for each; p.out(capacity_mAh) -> dict for JSON

Every list under "by" has one number per slot. None: nothing was recorded or measured then, which isn't the same as 0.

Run as a program (history.py day|week|month) it answers from the store by itself: loading the whole recorder takes longer than
the page. What it can't answer it hands to `omamobile-battery history`.

A past day's sums are kept in the store (keep_days, by the daemon), under its start and end: in another time zone the days are others
and are added up anew.
"""
import datetime
import json
import os
import sqlite3
import sys
import time

SCHEMA = "omamobile-history/1"
DAYS = {"day": 1, "week": 7, "month": 30}
APPS = 40
BROWSER = "org.chromium.Chromium"        # as in store.py
DAY = "day/%d/%d"
# what is shown of an app: (field of a rollup, the numbers in it to add up)
APP = {"mAh": ("apps", (3,)), "cpu": ("apps", (1,)), "wifi": ("net", (1, 2)), "mobile": ("net", (3, 4)), "vpn": ("net", (5, 6)),
       "wakes": ("cpuwake", (2,))}


def slots(rng, now):
    """[(t0, t1), ...] in local time: the last 24 hours, or whole days with today as the last. A day can have 23 or 25 hours."""
    at = datetime.datetime.fromtimestamp(now)
    if rng == "day":
        end = int(at.replace(minute=0, second=0, microsecond=0).timestamp()) + 3600
        return [(end - (24 - i) * 3600, end - (23 - i) * 3600) for i in range(24)]
    n, today = DAYS[rng], at.date()
    edge = [int(datetime.datetime.combine(today + datetime.timedelta(days=i - n + 1), datetime.time()).timestamp()) for i in range(n + 1)]
    return list(zip(edge, edge[1:], strict=False))


def shares(r, sl):
    """[(slot, part of the row that lies in it), ...]"""
    span = max(1, r["t1"] - r["t0"])
    return [(i, (min(b, r["t1"]) - max(a, r["t0"])) / span) for i, (a, b) in enumerate(sl) if r["t0"] < b and r["t1"] > a]


class Sums:
    def __init__(self, n):
        self.n, self.v, self.w = n, {}, {}

    def add(self, key, i, x):
        a = self.v.setdefault(key, [None] * self.n)
        a[i] = (a[i] or 0) + x

    def most(self, key, i, x):
        a = self.v.setdefault(key, [None] * self.n)
        a[i] = x if a[i] is None else max(a[i], x)

    def mean(self, key, i, x, secs):
        """weighted by time; finished by done()"""
        self.add(key, i, x * secs)
        w = self.w.setdefault(key, [0] * self.n)
        w[i] += secs

    def done(self):
        for key, w in self.w.items():
            self.v[key] = [None if x is None else x / max(w[i], 1e-9) for i, x in enumerate(self.v[key])]

    def one(self):
        """slot 0 as it is kept: [{key: value}, {key: seconds it is the mean of}]"""
        return [{k: a[0] for k, a in self.v.items() if a[0] is not None}, {k: w[0] for k, w in self.w.items()}]

    def put(self, i, kept):
        values, secs = kept
        for k, x in values.items():
            if k in secs:
                self.add(k, i, x)
                self.w.setdefault(k, [0] * self.n)[i] += secs[k]
            elif k in ("mem_max", "t"):
                self.most(k, i, x)
            else:
                self.add(k, i, x)

    def out(self, digits=1):
        return {k: [None if x is None else round(x, digits) for x in a] for k, a in self.v.items()}


class Page:
    def __init__(self, rng, now, on_battery, sl=None):
        self.rng, self.now, self.on_battery = rng, now, on_battery
        self.sl = sl or slots(rng, now)
        n = self.n = len(self.sl)
        self.total, self.apps, self.kinds, self.woke, self.temps = Sums(n), {}, {}, {}, {}
        self.free = self.first = None
        from store import as_today                              # beside this file; whoever loads it has the folder in its path
        self.today = as_today

    def app(self, name, kind=""):
        was, name = name, self.today(kind or "app", name)[1]     # an old row may still have an address in it
        kind = "app" if name != was and name == BROWSER else kind
        if kind or name not in self.kinds:
            self.kinds[name] = kind or "app"
        return self.apps.setdefault(name, Sums(self.n))

    def kept(self, db):
        """The days whose sums are ready; returns the slots that are left."""
        left = []
        for i, slot in enumerate(self.sl):
            row = db.execute("SELECT v FROM note WHERE name=?", (DAY % slot,)).fetchone() if self.rng != "day" else None
            if not row:
                left.append(i)
                continue
            d = json.loads(row[0])
            if d["first"] is not None:
                self.first = min(d["first"], self.first or d["first"])
            self.total.put(i, d["total"])
            for name, (kind, sums) in d["apps"].items():
                self.app(name, kind).put(i, sums)
            for name, sums in d["temps"].items():
                self.temps.setdefault(name, Sums(self.n)).put(i, sums)
            for name, x in d["woke"].items():
                self.woke[name] = self.woke.get(name, 0) + x
        return left

    def pack(self):
        """This page's only slot, to be kept."""
        return json.dumps({"first": self.first, "total": self.total.one(),
                           "apps": {k: [self.kinds[k], a.one()] for k, a in self.apps.items()},
                           "temps": {k: a.one() for k, a in self.temps.items()}, "woke": self.woke}, separators=(",", ":"))

    def store(self, db):
        """Everything the store has for these slots, the days that aren't ready added up by SQLite. True if it has anything."""
        left = self.kept(db)
        db.execute("CREATE TEMP TABLE IF NOT EXISTS part(span INTEGER, slot INTEGER, share REAL, secs REAL, bat REAL)")
        db.execute("DELETE FROM part")
        dis = db.execute("SELECT id FROM metric WHERE name='battery.dis_s'").fetchone()
        put, runs = [], []
        for i in left:                                           # stretches without a gap, not all of the time between them
            if runs and runs[-1][-1] == i - 1:
                runs[-1].append(i)
            else:
                runs.append([i])
        for run in runs:
            for sid, t0, t1, awake, asleep, grp in db.execute(
                    "SELECT id, t0, t1, awake_s, asleep_s, grp FROM span s WHERE t1>? AND t0<? AND t1<=? AND t1>t0 AND "
                    "NOT EXISTS (SELECT 1 FROM span c WHERE c.up=s.id)",
                    (self.sl[run[0]][0], self.sl[run[-1]][1], self.now + 300)).fetchall():
                secs = awake + asleep
                x = db.execute("SELECT v FROM value WHERE span=? AND metric=?", (sid, dis[0])).fetchone() if dis else None
                bat = min(1.0, x[0] / secs) if x and secs > 0 else float(not grp)
                self.first = min(t0, self.first or t0)
                for i, share in shares({"t0": t0, "t1": t1}, self.sl):
                    if i in run:
                        put.append((sid, i, share, secs, bat))
                        self.total.add("rec", i, secs * share)
                        self.total.add("asleep", i, asleep * share)
        db.executemany("INSERT INTO part VALUES(?,?,?,?,?)", put)
        apps = {"app.mAh": "mAh", "app.cpu_s": "cpu", "app.screen_s": "screen", "net.wifi_in": "wifi", "net.wifi_out": "wifi",
                "net.mobile_in": "mobile", "net.mobile_out": "mobile", "net.other_in": "vpn", "net.other_out": "vpn",
                "cpuwake.screen_off": "wakes"}
        seen, cc = set(), {}
        # CROSS: from these spans to their numbers. Left to itself SQLite reads all the numbers there are
        for i, metric, kind, name, x, on_bat, top, weighted, w in db.execute(
                "SELECT p.slot, m.name, l.kind, l.name, sum(v.v*p.share), sum(v.v*p.share*p.bat), max(v.v), sum(v.v*p.share*p.secs), "
                "sum(p.share*p.secs) FROM part p CROSS JOIN value v ON v.span=p.span JOIN metric m ON m.id=v.metric "
                "JOIN label l ON l.id=v.label "
                "WHERE m.name IN (%s) GROUP BY 1, v.metric, v.label" % ",".join("'%s'" % k for k in (
                    *apps, "screen.on_s", "measured.int_mAh", "mem.app", "mem.app_max", "temp.max", "disk.written", "signal.mobile",
                    "seen.net", "wake.wakeups"))):
            if metric in apps:
                v = on_bat if metric == "app.mAh" else x
                if v:
                    self.app(name, kind).add(apps[metric], i, v)
                    if apps[metric] in ("wifi", "mobile"):
                        cc[apps[metric], i] = cc.get((apps[metric], i), 0) + v
            elif metric == "screen.on_s":
                self.total.add("screen", i, x)
            elif metric == "measured.int_mAh":
                self.total.add("mAh", i, max(0, on_bat))
            elif metric == "mem.app":
                self.app(name, kind).mean("mem", i, weighted / max(w, 1e-9), w)
            elif metric == "mem.app_max":
                self.app(name, kind).most("mem_max", i, top)
            elif metric == "temp.max":
                self.temps.setdefault(name, Sums(self.n)).most("t", i, top)
            elif metric == "disk.written":
                self.total.add("written", i, x)
            elif metric == "signal.mobile":
                self.total.mean("signal", i, weighted / max(w, 1e-9), w)
            elif metric == "seen.net" and x:
                seen.add(i)
            elif metric == "wake.wakeups" and x:
                self.woke[name] = self.woke.get(name, 0) + x
        for i in seen:
            for k in ("wifi", "mobile"):
                self.total.add(k, i, cc.get((k, i), 0))
        r = db.execute("SELECT v.v FROM value v JOIN span s ON s.id=v.span JOIN metric m ON m.id=v.metric WHERE m.name='disk.free' "
                       "AND s.step=0 ORDER BY s.id DESC LIMIT 1").fetchone()
        self.free = r[0] if r else None
        return self.first is not None

    def rollup(self, r):
        """One that isn't in the store: from the files, or the window that is still open."""
        if not self.sl[0][0] < r["t1"] <= self.now + 300 or r["t1"] <= r["t0"]:
            return
        total, app = self.total, self.app
        self.first = min(r["t0"], self.first or r["t0"])
        f, secs = self.on_battery(r), r.get("awake_s", 0) + r.get("susp_s", 0)
        net = r.get("net", {})
        for i, part in shares(r, self.sl):
            total.add("rec", i, secs * part)
            total.add("screen", i, r.get("scr", {}).get("on_s", 0) * part)
            total.add("asleep", i, r.get("susp_s", 0) * part)
            total.add("mAh", i, max(0, r.get("meas", {}).get("int_mAh", 0)) * f * part)
            for name, v in r.get("front", {}).items():
                app(name).add("screen", i, v * part)
            for metric, (field, which) in APP.items():
                for name, v in r.get(field, {}).items():
                    x = sum(v[j] for j in which if j < len(v)) * (f if metric == "mAh" else 1)
                    if x:
                        app(name, v[0]).add(metric, i, x * part)
            if r.get("seen", [0])[0]:
                for metric, (_field, which) in (("wifi", APP["wifi"]), ("mobile", APP["mobile"])):
                    total.add(metric, i, sum(sum(v[j] for j in which) for v in net.values()) * part)
        for k, v in r.get("wake", {}).items():
            if v[0]:
                self.woke[k] = self.woke.get(k, 0) + v[0]

    def out(self, capacity):
        self.total.done()
        out = []
        for name, s in self.apps.items():
            s.done()
            by = s.out()
            tot = {k: round(sum(x or 0 for x in a), 1) for k, a in by.items() if not k.startswith("mem")}
            if "mem" in by:
                known = [x for x in by["mem"] if x is not None]
                tot["mem"], tot["mem_max"] = round(sum(known) / len(known)), round(max(x for x in by.pop("mem_max") if x is not None))
            out.append({"name": name, "kind": self.kinds[name], "sum": tot, "by": by})
        # what is large in any one of them stays
        keep = set()
        for k in ("screen", "mAh", "wifi", "mobile", "wakes", "mem"):
            keep |= {a["name"] for a in sorted(out, key=lambda a: -a["sum"].get(k, 0))[:APPS // 2] if a["sum"].get(k, 0) > 0}
        out = [a for a in out if a["name"] in keep]
        out.sort(key=lambda a: (-a["sum"].get("screen", 0), -a["sum"].get("mAh", 0), a["name"]))
        return {"schema": SCHEMA, "range": self.rng, "now": int(self.now), "capacity_mAh": capacity, "since": self.first,
                "slots": [list(x) for x in self.sl], "by": self.total.out(), "temp": {k: v.out()["t"] for k, v in self.temps.items()},
                "free_MB": self.free, "woke": sorted(([k, round(v)] for k, v in self.woke.items()), key=lambda kv: -kv[1])[:5], "apps": out}


def keep_days(db, now, write, most=2):
    """Adds up past days of this month that aren't ready yet, at most so many at once. The daemon calls it after a rollup."""
    time.tzset()                                                 # the phone may have travelled
    sl = slots("month", now)
    have = {n for n, in db.execute("SELECT name FROM note WHERE name LIKE 'day/%'")}
    last = db.execute("SELECT t1 FROM span WHERE step=0 ORDER BY id DESC LIMIT 1").fetchone()
    todo = [x for x in sl[:-1] if DAY % x not in have and last and last[0] >= x[1]][-most:]
    for slot in todo:
        p = Page("one", now, None, [slot])
        p.store(db)
        write(db.execute, "INSERT OR REPLACE INTO note VALUES(?,?)", (DAY % slot, p.pack()))
    old = [(n,) for n in have if int(n.split("/")[1]) < sl[0][0] - 86400]
    if old:
        write(db.executemany, "DELETE FROM note WHERE name=?", old)
    return len(todo)


def from_battery(r):
    """on_battery for the window that is still open"""
    span = r["awake_s"] + r["susp_s"]
    return min(1.0, r.get("dis_s", 0) / span) if span > 0 else 0.0


def main(argv):
    rng = argv[0] if argv and argv[0] in DAYS else "day"
    try:
        with open(os.path.join(os.environ.get("OMB_RUN_DIR", "/run/omamobile-battery-stats"), "current.json")) as f:
            live = json.load(f)
        if live["history"] != "ok":
            raise ValueError(live["history"])
        sys.dont_write_bytecode = True
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        from store import connect_ro
        page = Page(rng, time.time(), from_battery)
        db = connect_ro(os.path.join(os.environ.get("OMB_STATE_DIR", live["state_dir"]), "history.db"))
        if not page.store(db):
            raise ValueError("empty")
        page.rollup(live["window"])
        out = dict(page.out(live["capacity_mAh"]), version=live["version"], source="store",
                   running=os.path.exists("/proc/%s" % live["pid"]))
    except (OSError, ValueError, KeyError, TypeError, ImportError, sqlite3.Error):
        os.execv("/usr/bin/omamobile-battery", ["omamobile-battery", "history", rng])
    print(json.dumps(out, separators=(",", ":")))


if __name__ == "__main__":
    main(sys.argv[1:])
