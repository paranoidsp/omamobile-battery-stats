# SPDX-License-Identifier: MIT
"""The recorder's history as one SQLite file: one writer (the daemon), everybody else reads.

A *span* is a stretch of recorded time (a rollup, 5 to 15 min) and carries many *values*: (metric, label) -> number. Spans exist in
three steps: 0 = as recorded, 3600 = an hour, 86400 = a day (UTC). How long a metric stays in each step is in its own row; FOREVER is
until the file reaches its limit, then the oldest part goes. Nothing goes that isn't in the next step yet, and nothing depends on the
clock being right: a span knows the longer span it went into (up). What isn't a number per span has its own table: events, the
battery's level track, charges, predictions.

    s = Store(path); s.rollup(r); s.charge(r, running=True); s.prediction(r); s.thin(limit, remove)      the daemon
    db = connect_ro(path); rollups(db, since); charges(db, since); predictions(db, since)                a reader

Errors are sqlite3.Error; a failed write leaves the file as it was.
"""
import json
import os
import re
import secrets
import sqlite3
from itertools import zip_longest

VERSION = 1
SCHEMA = """
CREATE TABLE boot  (id INTEGER PRIMARY KEY, boot TEXT NOT NULL UNIQUE) STRICT;
-- keep_*: days; 0 = not in this step, -1 = up to the size limit
CREATE TABLE metric(id INTEGER PRIMARY KEY, module TEXT NOT NULL, name TEXT NOT NULL UNIQUE, unit TEXT NOT NULL,
  agg TEXT NOT NULL CHECK (agg IN ('sum','avg','max','first','last')),
  keep_detail INTEGER NOT NULL, keep_hour INTEGER NOT NULL, keep_day INTEGER NOT NULL) STRICT;
CREATE TABLE label (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, UNIQUE (kind, name)) STRICT;
-- grp: 1 = charging, a step never mixes the two; up: the hour (day) it is part of
CREATE TABLE span  (id INTEGER PRIMARY KEY, step INTEGER NOT NULL, t0 INTEGER NOT NULL, t1 INTEGER NOT NULL,
  awake_s REAL NOT NULL, asleep_s REAL NOT NULL, grp INTEGER NOT NULL DEFAULT 0,
  n INTEGER NOT NULL DEFAULT 1, boot INTEGER REFERENCES boot(id), up INTEGER) STRICT;
CREATE INDEX span_up ON span(up);
CREATE INDEX span_time ON span(step, t0);
CREATE TABLE value (span INTEGER NOT NULL, metric INTEGER NOT NULL, label INTEGER NOT NULL, v ANY NOT NULL,
  PRIMARY KEY (span, metric, label)) STRICT, WITHOUT ROWID;
CREATE TABLE track (span INTEGER NOT NULL, i INTEGER NOT NULL, off_s INTEGER, dur_s INTEGER, level INTEGER, flags INTEGER,
  ma INTEGER, PRIMARY KEY (span, i)) STRICT, WITHOUT ROWID;
-- at, grp: t0 and grp of the span it was seen in
CREATE TABLE event (id INTEGER PRIMARY KEY, at INTEGER NOT NULL, grp INTEGER NOT NULL, t INTEGER NOT NULL, name TEXT NOT NULL,
  data ANY) STRICT;
CREATE INDEX event_at ON event(at);
CREATE TABLE charge(id INTEGER PRIMARY KEY, t0 INTEGER NOT NULL, t1 INTEGER NOT NULL, running INTEGER NOT NULL DEFAULT 0,
  data TEXT NOT NULL, UNIQUE (t0, t1)) STRICT;
CREATE TABLE note(name TEXT PRIMARY KEY, v ANY) STRICT;
CREATE TABLE prediction(id INTEGER PRIMARY KEY, t INTEGER NOT NULL, data TEXT NOT NULL) STRICT;
CREATE INDEX prediction_time ON prediction(t);
"""
DAY = 86400
FOREVER = -1
MB = 1_000_000
STEPS = (0, 3600, DAY)
PREDICTIONS = 13000                     # the newest that stay: 90 days at one every 10 minutes. By number, a clock can be wrong
BROWSER = "org.chromium.Chromium"       # as in bin/omamobile-battery
SITES = ("web:", "chrome-app:")
SITE_WINDOW = re.compile(r"chrome-.*|[^.]*-.*__.*|.*-(Default|Profile[ _]?[0-9]+|Guest Profile)"
                         r"|(chromium|brave|msedge|microsoft-edge|vivaldi|thorium|opera|helium)\b.*-.*[.].*", re.I | re.S)
PLAIN = set()
COL = {0: "keep_detail", 3600: "keep_hour", DAY: "keep_day"}

# a rollup's fields <-> metrics; the numbers of a row stand in this order after its kind
TOP = {"plug_s": "s", "self_cpu_s": "s", "dis_s": "s", "chg_s": "s", "chg_mAh": "mAh"}
SCREEN = {"on_s": "s", "off_s": "s", "on_mAh": "mAh", "off_mAh": "mAh", "on_drop": "%", "off_drop": "%", "bright_s": "s"}
MEASURED = {"int_mAh": "mAh", "cc_mAh": "mAh", "cap_drop": "%"}
APP = ("app.cpu_s", "app.gpu_s", "app.mAh", "app.cpu_off_s")
NET = ("net.wifi_in", "net.wifi_out", "net.mobile_in", "net.mobile_out", "net.other_in", "net.other_out")
CPUWAKE = ("cpuwake.times", "cpuwake.screen_off")
WAKE = ("wake.wakeups", "wake.activations", "wake.active_ms", "wake.prevent_ms")
SEEN = ("seen.net", "seen.cpuwake")
POWER = {"power.s": "s", "power.mWh": "mWh", "power.known_s": "s"}      # by state (on, off, sleep), as the gauge measured it
VOLT = {"power.volt_s": "V s", "power.volt_known_s": "s"}
MEMORY = ("mem.app", "mem.app_max")                            # lib/modules.py; in a rollup it stands in "more"
ROWS = {"apps": APP, "net": NET, "cpuwake": CPUWAKE}
# in hours and days: how many rows stay, which of the numbers say what is large, and whether the rest becomes (other)
LARGEST = ((APP, (2,), 15, True), (NET, range(6), 11, True), (CPUWAKE, (0,), 11, True), (WAKE, (0, 2), 10, False),
           (MEMORY, (0,), 15, False))


def connect(path):
    """The writer. Only the daemon calls this."""
    db = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        new = not db.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]
        if new:
            db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            db.execute("PRAGMA application_id=%d" % (secrets.randbits(31) | 1))      # tells a history from one begun anew
        # WAL: readers never wait for the writer. FULL: a span is safe once written, the battery can run flat at any time.
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA cache_size=-512")
        db.execute("PRAGMA journal_size_limit=1048576")
        if new:
            db.executescript("BEGIN;%sPRAGMA user_version=%d; COMMIT;" % (SCHEMA, VERSION))
        have = db.execute("PRAGMA user_version").fetchone()[0]
        if have != VERSION:
            raise sqlite3.DatabaseError("the history has version %s, this program knows %d" % (have, VERSION))
    except BaseException:
        db.close()
        raise
    return db


def connect_ro(path):
    """A reader that may not write the folder. While the daemon runs, or after a crash, -wal and -shm are there and a read-only open
    works. After a clean stop they are gone and SQLite can't open a WAL file in a folder it can't write; nobody writes then, so
    'immutable' is right."""
    uri = "file:%s?mode=ro" % path.replace("%", "%25").replace("?", "%3f").replace("#", "%23")
    db = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
    try:
        db.execute("SELECT count(*) FROM metric").fetchone()
        return db
    except sqlite3.OperationalError:
        db.close()
        if os.path.exists(path + "-wal"):
            raise
        return sqlite3.connect(uri + "&immutable=1", uri=True, isolation_level=None)


class Store:
    """The daemon's side. Every call is one transaction."""

    def __init__(self, path):
        self.db = connect(path)
        self.write(self.declare_all)

    def close(self):
        self.db.close()

    def write(self, f, *args):
        self.load()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            out = f(*args)
            self.db.execute("COMMIT")
            return out
        except BaseException:
            if self.db.in_transaction:
                self.db.execute("ROLLBACK")
            self.known = False                                  # ids handed out in it are gone
            raise

    known = False

    def load(self):
        if not self.known:
            self.metrics = {n: i for i, n in self.db.execute("SELECT id, name FROM metric")}
            self.labels = {(k, n): i for i, k, n in self.db.execute("SELECT id, kind, name FROM label")}
            self.boots = {b: i for i, b in self.db.execute("SELECT id, boot FROM boot")}
            self.known = True

    def declare(self, module, name, unit, agg="sum", keep=(7, FOREVER, FOREVER)):
        """keep: days as recorded, in hours, in days. A change in the code changes the file at the next start."""
        self.metrics[name] = self.db.execute(
            "INSERT INTO metric(module,name,unit,agg,keep_detail,keep_hour,keep_day) VALUES(?,?,?,?,?,?,?) ON CONFLICT(name) DO UPDATE "
            "SET module=excluded.module, unit=excluded.unit, agg=excluded.agg, keep_detail=excluded.keep_detail, "
            "keep_hour=excluded.keep_hour, keep_day=excluded.keep_day RETURNING id", (module, name, unit, agg, *keep)).fetchone()[0]

    def declare_all(self):
        for prefix, fields in (("battery.", TOP), ("screen.", SCREEN), ("measured.", MEASURED), ("", POWER), ("", VOLT)):
            for k, unit in fields.items():
                self.declare("battery", prefix + k, unit)
        self.declare("battery", "battery.level_first", "%", "first")
        self.declare("battery", "battery.level_last", "%", "last")
        self.declare("battery", "battery.profile", "", "last")
        self.declare("battery", "comp.mAh", "mAh")
        self.declare("battery", "comp.s", "s")
        for module, names, units in (("apps", APP, ("s", "s", "mAh", "s")), ("network", NET, ("kB",) * 6), ("cpuwake", CPUWAKE, ("", "")),
                                     ("wakeups", WAKE, ("", "", "ms", "ms")), ("wakeups", ("suspend.success", "suspend.fail"), ("", "")),
                                     ("network", SEEN[:1], ("s",)), ("cpuwake", SEEN[1:], ("s",))):
            for name, unit in zip(names, units, strict=True):
                self.declare(module, name, unit)

    def add_metrics(self, metrics):
        """More of them, [(module, name, unit, agg, keep), ...]; their values come in a rollup's "more"."""
        def put():
            for m in metrics:
                self.declare(*m)
        self.write(put)

    def label(self, kind="", name=""):
        k = (kind, name)
        if k not in self.labels:
            self.labels[k] = self.db.execute("INSERT INTO label(kind,name) VALUES(?,?)", k).lastrowid
        return self.labels[k]

    def boot(self, b):
        if b and b not in self.boots:
            self.boots[b] = self.db.execute("INSERT INTO boot(boot) VALUES(?)", (b,)).lastrowid
        return self.boots.get(b)

    # ---- what the daemon writes
    def rollup(self, r):
        """One rollup, the dict that goes into rollups.jsonl; r["more"], if there is one: [[metric, kind, label, number], ...]."""
        return self.write(self._rollup, r)

    def _rollup(self, r, step=0):
        r = no_sites(r)
        v = {("battery." + k, "", ""): r[k] for k in TOP if k in r}
        v.update({("screen." + k, "", ""): x for k, x in r.get("scr", {}).items()})
        v.update({("measured." + k, "", ""): x for k, x in r.get("meas", {}).items() if x is not None})
        v.update({(m, "", ""): r[k] for k, m in (("cap0", "battery.level_first"), ("cap1", "battery.level_last")) if r.get(k) is not None})
        v.update({(m, "", ""): x for m, x in zip(SEEN, r.get("seen", ()), strict=False)})
        for k, a in r.get("pw", {}).items():
            state = ("", "") if k == "v" else ("state", k)
            v.update({(m, *state): x for m, x in zip(VOLT if k == "v" else POWER, a, strict=True)})
        if r.get("profile"):
            v["battery.profile", "profile", r["profile"]] = 1
        v.update({("comp.mAh", "comp", k): x for k, x in r.get("comp", {}).items()})
        v.update({("comp.s", "comp", k): x for k, x in r.get("comp_s", {}).items()})
        rows = [(m, a[0], k, a[1:]) for field, m in ROWS.items() for k, a in r.get(field, {}).items()]
        rows += [(WAKE, "wake", k, a) for k, a in r.get("wake", {}).items()]
        for metrics, kind, name, numbers in rows:                # the first number always: it says that the row is there
            v.update({(m, kind, name): x for i, (m, x) in enumerate(zip(metrics, numbers, strict=False)) if x or not i})
        v.update({("suspend." + k, "", ""): x for k, x in r.get("susp", {}).items()})
        v.update({(m, kind, name): x for m, kind, name, x in r.get("more", ())})
        t0, t1 = int(r["t0"]), int(r["t1"])
        grp = charging(r)
        sid = self.db.execute("INSERT INTO span(step,t0,t1,awake_s,asleep_s,grp,n,boot) VALUES(?,?,?,?,?,?,?,?)",
                              (step, t0, t1, r["awake_s"], r["susp_s"], grp, r.get("n", 1), self.boot(r.get("boot")))).lastrowid
        self.db.executemany("INSERT INTO value VALUES(?,?,?,?)",
                            [(sid, self.metrics[m], self.label(k, n), x) for (m, k, n), x in v.items()])
        self.db.executemany("INSERT INTO event(at,grp,t,name,data) VALUES(?,?,?,?,?)",
                            [(t0, grp, int(t), name, data) for name, t, data in r.get("events", ())])
        self.db.executemany("INSERT INTO track VALUES(?,?,?,?,?,?,?)", [(sid, i, *e) for i, e in enumerate(r.get("trk", ()))])
        return sid

    def charge(self, r, running=False):
        """A charge; the one that is running is written again as it grows."""
        def put():
            self.db.execute("DELETE FROM charge WHERE t0=? AND running=1", (r["t0"],))
            self.db.execute("INSERT OR IGNORE INTO charge(t0,t1,running,data) VALUES(?,?,?,?)", (r["t0"], r["t1"], int(running), dump(r)))
        self.write(put)

    def prediction(self, r):
        self.write(self.db.execute, "INSERT INTO prediction(t,data) VALUES(?,?)", (r["t1"], dump(r)))

    # ---- thinning
    def due(self):
        """Is a day's worth of detail waiting? By the span written last: one with a wrong clock would make it due for ever."""
        first = self.db.execute("SELECT min(t0) FROM span WHERE step=0 AND up IS NULL").fetchone()[0]
        last = self.db.execute("SELECT t1 FROM span WHERE step=0 ORDER BY id DESC LIMIT 1").fetchone()
        return first is not None and last[0] - first >= DAY + 3600

    def thin(self, limit=50 * MB, remove=10 * MB):
        """Hours from the detail and days from the hours; then the detail goes that is older than its metric says; then, only over the
        limit, the oldest spans. Ages count from the span written last. Safe to repeat or to interrupt. True if anything changed."""
        before = self.db.total_changes
        self.write(self._thin)
        if used(self.db) > limit:
            while used(self.db) > limit - remove and self.write(self._drop_oldest):
                pass
        changed = self.db.total_changes > before
        if changed:
            self.db.execute("PRAGMA incremental_vacuum").fetchall()
        return changed

    def _thin(self):
        last = self.db.execute("SELECT t1 FROM span WHERE step=0 ORDER BY id DESC LIMIT 1").fetchone()
        if not last:
            return
        self.db.execute("DELETE FROM prediction WHERE id<=(SELECT max(id) FROM prediction)-?", (PREDICTIONS,))
        for src, dst in ((0, 3600), (3600, DAY)):
            self._roll(src, dst, last[0] - last[0] % dst)
        for step in STEPS:
            by_keep = {}
            for mid, keep in self.db.execute("SELECT id, %s FROM metric" % COL[step]):
                by_keep.setdefault(keep, []).append(mid)
            for keep, mids in by_keep.items():
                if keep < 0 or keep == 0 and step:
                    continue
                cut = last[0] - keep * DAY
                cut -= cut % (3600 if step == 0 else DAY)
                old = self.db.execute("SELECT id FROM span WHERE step=? AND t0<? AND (up IS NOT NULL OR step=?)",
                                      (step, cut, DAY)).fetchall()
                self.db.executemany("DELETE FROM value WHERE span=? AND metric IN (%s)" % ",".join(map(str, mids)), old)
                if keep == max(by_keep) and min(by_keep) >= 0:      # nothing of these is kept any longer
                    self._drop(old)

    def _drop_oldest(self):
        """Charges stay: they are small, and the estimates learn from them."""
        # a day before its first hour: cut off in between, the rest makes a new day, and no day counts what is gone
        old = self.db.execute("SELECT id FROM span ORDER BY t0, step DESC LIMIT 200").fetchall()
        if len(old) < 200:
            return False
        self.db.executemany("DELETE FROM value WHERE span=?", old)
        self._drop(old)
        self.db.execute("DELETE FROM event WHERE at<(SELECT min(t0) FROM span)")
        return True

    def _drop(self, ids):
        self.db.executemany("DELETE FROM track WHERE span=?", ids)
        self.db.executemany("UPDATE span SET up=NULL WHERE up=?", ids)
        self.db.executemany("DELETE FROM span WHERE id=?", ids)

    def _roll(self, src, dst, end):
        """The spans of src that are in no dst span yet, into new ones. Only whole hours (days) before end: one that lies after it was
        written with a wrong clock and waits there."""
        groups = self.db.execute(
            "SELECT grp, min(t0), max(t1), sum(awake_s), sum(asleep_s), sum(n), max(boot), group_concat(id) FROM span "
            "WHERE step=? AND up IS NULL AND t0<? GROUP BY t0/?, grp ORDER BY 2", (src, end, dst)).fetchall()
        for grp, t0, t1, awake, asleep, n, boot, ids in groups:
            new = self.db.execute("INSERT INTO span(step,t0,t1,awake_s,asleep_s,grp,n,boot) VALUES(?,?,?,?,?,?,?,?)",
                                  (dst, t0, t1, awake, asleep, grp, n, boot)).lastrowid
            self.db.execute("""INSERT INTO value SELECT ?, metric, label, CASE agg WHEN 'sum' THEN sum(v) WHEN 'max' THEN max(v)
                WHEN 'avg' THEN sum(v*w)/sum(w) WHEN 'first' THEN max(v) FILTER (WHERE t0=lo) ELSE max(v) FILTER (WHERE t0=hi) END
                FROM (SELECT v.metric, v.label, v.v, m.agg, s.t0, max(s.awake_s+s.asleep_s, 0.001) AS w,
                      min(s.t0) OVER (PARTITION BY v.metric, v.label) AS lo, max(s.t0) OVER (PARTITION BY v.metric, v.label) AS hi
                      FROM value v JOIN span s ON s.id=v.span JOIN metric m ON m.id=v.metric WHERE v.span IN (%s) AND m.%s<>0)
                GROUP BY metric, label""" % (ids, COL[dst]), (new,))
            for args in LARGEST:
                if args[0][0] in self.metrics:
                    self._largest(new, *args)
            self._roll_track(new, t0, ids, dst)
            self.db.execute("UPDATE span SET up=? WHERE id IN (%s)" % ids, (new,))

    def _largest(self, sid, metrics, by, most, other):
        """Keep the `most` largest labels of these metrics in a span; the rest goes, added up as (other) or not at all."""
        mids = [self.metrics[m] for m in metrics]
        rows, rest = {}, self.label("other", "(other)")
        marks = ",".join(map(str, mids))
        for m, lb, v in self.db.execute("SELECT metric, label, v FROM value WHERE span=? AND metric IN (%s)" % marks, (sid,)):
            rows.setdefault(lb, [0] * len(mids))[mids.index(m)] = v
        small = sorted((lb for lb in rows if lb != rest), key=lambda lb: tuple(-rows[lb][i] for i in by) if len(by) < 3
                       else -sum(rows[lb]))[most:]
        if not small:
            return
        self.db.executemany("DELETE FROM value WHERE span=? AND label=? AND metric IN (%s)" % marks, [(sid, lb) for lb in small])
        if other:
            total = [sum(x) for x in zip(*(rows[lb] for lb in [*small, *([rest] if rest in rows else [])]), strict=True)]
            self.db.executemany("INSERT OR REPLACE INTO value VALUES(?,?,?,?)",
                                [(sid, m, rest, x) for i, (m, x) in enumerate(zip(mids, total, strict=True)) if x or not i])

    def _roll_track(self, new, t0, ids, dst):
        """One entry per span the hour had, or per 4 hours in a day."""
        parts = {}
        for r in self.db.execute("SELECT s.t0, s.t1, k.level, k.flags, k.ma, k.dur_s FROM span s JOIN track k ON k.span=s.id "
                                 "WHERE s.id IN (%s) ORDER BY s.t0, k.i" % ids):
            parts.setdefault(r[0] if dst == 3600 else r[0] // 14400, []).append(r)
        for i, g in enumerate(parts.values()):
            total = sum(r[5] for r in g) or 1
            flags = sum(bit for bit in (1, 2, 4, 8) if sum(r[5] for r in g if (r[3] or 0) & bit) > total / 2)
            known = [(r[4], r[5]) for r in g if r[4] is not None]
            secs = sum(s for _ma, s in known)
            ma = round(sum(ma * s for ma, s in known) / secs) if secs else None
            self.db.execute("INSERT INTO track VALUES(?,?,?,?,?,?,?)", (new, i, g[0][0] - t0, g[-1][1] - g[0][0], g[-1][2], flags, ma))

    # ---- the files from before
    def take_over(self, folder):
        """Read the .jsonl history of this recorder's earlier versions, once in the life of this file: later the old version may have made
        hours of what is here as recorded. The files stay as they are. Says how much came from where, and how many rows were unusable."""
        return self.write(self._take_over, folder)

    def _take_over(self, folder):
        if self.db.execute("SELECT 1 FROM note WHERE name='taken over'").fetchone():
            return {}
        count = {}

        def add(source, put, r):
            self.db.execute("SAVEPOINT one")
            try:
                put(r)
                count[source] = count.get(source, 0) + 1
            except sqlite3.OperationalError:                    # the disk, not the row
                raise
            except (KeyError, TypeError, ValueError, AttributeError, sqlite3.Error):
                self.db.execute("ROLLBACK TO one")
                self.known = False
                self.load()
                count["unusable"] = count.get("unusable", 0) + 1
            self.db.execute("RELEASE one")

        def rows(name):
            return read_rows(os.path.join(folder, name))
        detail = [r for f in ("rollups.jsonl.2", "rollups.jsonl.1", "rollups.jsonl") for r in rows(f)]
        hours = list(rows("history.jsonl"))
        # cut off while hours were on their way into the history: they are in no other file, and their days aren't complete
        try:
            with open(os.path.join(folder, "moving.json")) as f:
                moving = json.load(f)
            late = moving["rows"] if moving["last"] not in detail else []
        except (FileNotFoundError, ValueError, KeyError, TypeError):
            late = []
        hours += [r for r in late if r not in hours]
        remake = {r["t0"] // DAY for r in late}
        for r in rows("days.jsonl"):
            if r["t0"] // DAY not in remake:
                add("days", lambda r: self._rollup(r, DAY), r)
        for r in hours:
            add("hours", lambda r: self._rollup(r, 3600), r)
        for r in {dump(r): r for r in detail}.values():         # a cut can leave a row in two of the files
            add("as recorded", self._rollup, r)
        # the hours are also in the days: say so, or they count twice
        self.db.execute("UPDATE span SET up=(SELECT u.id FROM span u WHERE u.step=? AND u.grp=span.grp AND u.t0<=span.t0 "
                        "AND u.t1>=span.t1) WHERE step=3600", (DAY,))
        for r in rows("charges.jsonl"):
            add("charges", lambda r: self.db.execute("INSERT OR IGNORE INTO charge(t0,t1,data) VALUES(?,?,?)",
                                                     (r["t0"], r["t1"], dump(r))), r)
        for r in rows("predictions.jsonl"):
            add("predictions", lambda r: self.db.execute("INSERT INTO prediction(t,data) VALUES(?,?)", (r["t1"], dump(r))), r)
        self.db.execute("INSERT INTO note VALUES('taken over', ?)", (dump(count),))
        return count


# ---------------------------------------------------------------- reading
def rollups(db, since=0, until=1 << 40, by_day=False, ids=None):
    """The spans as rollups, oldest first: the detail where it is still there and hours before that; by_day: days instead of hours.
    ids: just these spans."""
    names = dict(db.execute("SELECT id, name FROM metric"))
    labels = {i: (k, n) for i, k, n in db.execute("SELECT id, kind, name FROM label")}
    place = {m: (field, i, len(ms)) for field, ms in {**ROWS, "wake": WAKE}.items() for i, m in enumerate(ms)}
    out = []
    # each stretch of time once: the shortest step there is, or with by_day the longest
    once = "s.up IS NULL" if by_day else "NOT EXISTS (SELECT 1 FROM span c WHERE c.up=s.id)"
    if ids is not None:
        once = "s.id IN (%s)" % ",".join(str(int(i)) for i in ids)
    spans = db.execute("SELECT s.id,t0,t1,awake_s,asleep_s,n,boot.boot,grp FROM span s LEFT JOIN boot ON boot.id=s.boot "
                       "WHERE t1>=? AND t0<=? AND %s ORDER BY t0, s.id" % once, (since, until)).fetchall()
    for sid, t0, t1, awake, asleep, n, boot, grp in spans:
        r = {"v": 1, "t0": t0, "t1": t1, "awake_s": awake, "susp_s": asleep,
             "scr": {}, "meas": {}, "comp": {}, "comp_s": {}, "apps": {}, "wake": {}, "susp": {}}
        seen = {}
        for m, lb, v in db.execute("SELECT metric, label, v FROM value WHERE span=?", (sid,)):
            m, (kind, name) = names[m], labels[lb]
            a, _, b = m.partition(".")
            if m in place:
                field, i, size = place[m]
                kinds = 0 if field == "wake" else 1             # a wakelock has no kind before its numbers
                r.setdefault(field, {}).setdefault(name, [kind] * kinds + [0] * size)[i + kinds] = v
            elif a == "comp":
                r["comp" if b == "mAh" else "comp_s"][name] = v
            elif a in ("screen", "measured", "suspend"):
                r[{"screen": "scr", "measured": "meas", "suspend": "susp"}[a]][b] = v
            elif m in POWER:
                r.setdefault("pw", {}).setdefault(name, [0] * len(POWER))[list(POWER).index(m)] = v
            elif m in VOLT:
                r.setdefault("pw", {}).setdefault("v", [0] * len(VOLT))[list(VOLT).index(m)] = v
            elif a == "seen":
                seen[m] = v
            elif m == "battery.profile":
                r["profile"] = name
            elif m in ("battery.level_first", "battery.level_last"):
                r["cap0" if b == "level_first" else "cap1"] = v
            elif a == "battery":
                r[b] = v
            else:
                r.setdefault("more", []).append([m, kind, name, v])
        if seen:                                                # without it: from before use per app was counted
            r["seen"] = [seen.get(m, 0) for m in SEEN]
            r.setdefault("net", {})
            r.setdefault("cpuwake", {})
        if r["meas"]:
            r["meas"].setdefault("cc_mAh", None)
        r["trk"] = [list(e) for e in db.execute("SELECT off_s,dur_s,level,flags,ma FROM track WHERE span=? ORDER BY i", (sid,))]
        r["events"] = [list(e) for e in db.execute("SELECT name,t,data FROM event WHERE at>=? AND at<? AND grp=? ORDER BY id",
                                                   (t0, max(t1, t0 + 1), grp))]
        if boot:
            r["boot"] = boot
        if n > 1:
            r["n"] = n
        out.append(no_sites(r))
    return out


def charges(db, since=0):
    return [dict(json.loads(d), **({"running": 1} if run else {}))
            for d, run in db.execute("SELECT data, running FROM charge WHERE t1>=? ORDER BY t0", (since,))]


def predictions(db, since=0):
    return [json.loads(d) for d, in db.execute("SELECT data FROM prediction WHERE t>=? ORDER BY t, id", (since,))]


def as_today(kind, name):
    """(kind, name) as it would be recorded now. Before 0.4.1 a web app's window or site was named by its address, before 0.4.0
    a service with its instance, which for a login over SSH is both addresses."""
    if name.startswith(SITES) or kind == "app" and SITE_WINDOW.fullmatch(name):
        return "app", BROWSER
    if "@" in name and not re.fullmatch(r"[^@]+@[A-Za-z][A-Za-z0-9_-]*\.desktop", name):
        name = name.split("@", 1)[0] or "service"
    return kind, name


def old_names(d):
    """The names in one part of a row that are called something else today. PLAIN: those that need no second look."""
    out = []
    for k in d.keys() - PLAIN:
        if as_today(d[k][0], k)[1] != k:
            out.append(k)
        elif as_today("app", k)[1] == k:
            PLAIN.add(k)
    return out


def no_sites(r):
    """A row under today's names: no address gets into this file, and an old one in it isn't shown. The same rule is in
    bin/omamobile-battery."""
    r = dict(r)
    for part in ("apps", "net", "cpuwake"):
        if old_names(r.get(part) or {}):
            out = {}
            for k, v in r[part].items():
                kind, name = as_today(v[0], k)
                old = out.get(name)
                out[name] = [old[0], *(a + b for a, b in zip_longest(old[1:], v[1:], fillvalue=0))] if old else [kind, *v[1:]]
            r[part] = out
    if any(as_today(kind, name)[1] != name for _m, kind, name, _v in r.get("more", ())):
        out = {}
        for metric, kind, name, v in r["more"]:
            k = (metric, *as_today(kind, name))
            out[k] = out.get(k, 0) + v
        r["more"] = [[*k, v] for k, v in out.items()]
    return r


def charging(r):
    """1: a charging rollup. The same rule as in the .jsonl files (on_battery), so that their hours find their days."""
    span = r["awake_s"] + r["susp_s"]
    if span <= 0:
        return 1
    if "dis_s" in r:
        return int(r["dis_s"] / span < .5)
    return int(r.get("plug_s", 0) >= span / 2 and r.get("meas", {}).get("cap_drop", 0) <= 1)


def used(db):
    pages, free, size = (db.execute("PRAGMA " + k).fetchone()[0] for k in ("page_count", "freelist_count", "page_size"))
    return (pages - free) * size


def dump(r):
    return json.dumps(r, separators=(",", ":"))


def read_rows(path):
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                    if r["t0"] <= r["t1"]:
                        yield r
                except (ValueError, KeyError, TypeError):
                    continue                                    # half a line after a power cut
    except FileNotFoundError:
        return
