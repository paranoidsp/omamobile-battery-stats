# SPDX-License-Identifier: MIT
"""Can a wrong clock, a full disk or a power cut cost more than 15 minutes of history?
Review tests for omamobile-battery 0.2.0 (galadriel). Every case runs on its own; exit 1 if one loses data.
Usage: python3 -I test/data-loss.py [path of omamobile-battery]"""
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import random
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "../bin/omamobile-battery")
TMP = tempfile.mkdtemp(prefix="omb-loss-")
os.environ["OMB_ROOT"] = os.path.join(TMP, "root")
os.environ["OMB_CONF"] = os.path.join(TMP, "none.conf")
sys.dont_write_bytecode = True
ld = importlib.machinery.SourceFileLoader("omb", BIN)
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld))
ld.exec_module(omb)
omb.os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os)})
omb.os.fsync = lambda fd: None
DAY, NOW = 86400, 1_790_000_000 // 86400 * 86400 + 43200
fails = []


def ok(cond, what):
    print(("ok - " if cond else "not ok - ") + what)
    if not cond:
        fails.append(what)


def conf(name):
    c = dict(omb.DEFAULTS, STATE_DIR=os.path.join(TMP, name), RUN_DIR=os.path.join(TMP, name + "-run"))
    os.makedirs(c["STATE_DIR"])
    os.makedirs(c["RUN_DIR"])
    return c


def row(t0, t1, cap=50):
    w = omb.new_window(t0)
    w.update(t1=t1, awake_s=t1 - t0, dis_s=t1 - t0, cap0=cap, cap1=cap, trk=[[0, t1 - t0, cap, 0, -100]])
    w["meas"]["int_mAh"] = 1.0
    r = omb.compact(w, omb.DEFAULTS)
    r["boot"], r["profile"] = "b", "p"
    return r


def daemon(c):
    """Only what write_rollup needs."""
    d = omb.Daemon.__new__(omb.Daemon)
    d.c, d.boot_id, d.prof, d.last_disk = c, "b", types.SimpleNamespace(name="p"), 0
    d.charge = types.SimpleNamespace(done=[], rec=None)
    d.history = types.SimpleNamespace(rollup=lambda r: None)       # the store has tests of its own
    return d


def roll(d, t0, t1):
    w = omb.new_window(t0)
    w.update(t1=t1, awake_s=t1 - t0, dis_s=t1 - t0, cap0=50, cap1=50, trk=[[0, t1 - t0, 50, 0, -100]])
    w["meas"]["int_mAh"] = 1.0
    with contextlib.redirect_stderr(io.StringIO()):
        d.write_rollup(w)


def fill(c, days):
    """`days` of history up to NOW, thinned out the way the daemon does it."""
    with open(os.path.join(c["STATE_DIR"], "rollups.jsonl"), "w") as f:
        for t in range(NOW - days * DAY, NOW, 900):
            f.write(omb.dump(row(t, t + 900)))
    omb.thin(c)
    for n in ("charges.jsonl", "predictions.jsonl"):
        with open(os.path.join(c["STATE_DIR"], n), "w") as f:
            for t in range(NOW - days * DAY, NOW, DAY):
                f.write(omb.dump({"v": 1, "t0": t, "t1": t + 3600, "cap0": 20, "cap1": 80, "pts": [[0, 20, 1, 1, 1]], "k": "left"}))


def hours(c, a=0, b=9e12):
    """Hours that are still on disk between a and b, whatever the page makes of them."""
    seen = {}
    for n in ("history.jsonl", "rollups.jsonl"):
        for r in omb.read_rows(os.path.join(c["STATE_DIR"], n)):
            if a <= r["t0"] and r["t1"] <= b:
                seen[r["t0"]] = r["t1"] - r["t0"]
    return sum(seen.values()) / 3600


def shown(c, a, b):
    return sum(r["t1"] - r["t0"] for r in omb.load_rollups(c, a)[0] if a <= r["t0"] and r["t1"] <= b) / 3600


def lines(c, n):
    return len(omb.read_rows(os.path.join(c["STATE_DIR"], n)))


def charge(log, t, secs, src, cap=40):
    for i in range(0, secs + 1, 60):
        log.sample(t + i, True, {"cap": min(100, cap + i // 120), "uv": 4000000, "temp": 300}, 1500.0, src)
    log.save()
    with contextlib.redirect_stderr(io.StringIO()):
        log.sample(t + secs + 30, False, {"cap": 90}, -200.0, src)


SRC = types.SimpleNamespace(chargers=[], battery=None)

# 1. the clock runs ahead for ONE rollup, two years, then it is put right
c = conf("ahead")
fill(c, 200)
before, ch, pr = hours(c), lines(c, "charges.jsonl"), lines(c, "predictions.jsonl")
d = daemon(c)
roll(d, NOW + 730 * DAY, NOW + 730 * DAY + 900)
ok(hours(c) >= before - .25, "clock 2 years ahead for one rollup: %d of %d h left" % (hours(c), before))
ok(lines(c, "charges.jsonl") == ch, "  ... %d of %d charges left" % (lines(c, "charges.jsonl"), ch))
ok(lines(c, "predictions.jsonl") == pr, "  ... %d of %d predictions left" % (lines(c, "predictions.jsonl"), pr))

# 2. ahead by a month, not enough to expire anything: what is recorded afterwards, with the right clock?
c = conf("month")
fill(c, 30)
d = daemon(c)
for i in range(900):                                     # nine days with the clock a month ahead
    roll(d, NOW + 30 * DAY + i * 900, NOW + 30 * DAY + i * 900 + 900)
for i in range(4 * 24 * 12):
    roll(d, NOW + i * 900, NOW + i * 900 + 900)
ok(shown(c, NOW, NOW + 12 * DAY) >= 287, "after nine days a month ahead, 12 days with the right clock: the page shows %d of 288 h" % shown(c, NOW, NOW + 12 * DAY))
omb.thin(c, force=True)
ok(hours(c, NOW, NOW + 12 * DAY) >= 287, "  ... and after the next thinning %d of 288 h are on disk" % hours(c, NOW, NOW + 12 * DAY))

# 3. behind: a flat battery, then hours without a network (a trip). The clock starts where it was last saved
c = conf("behind")
fill(c, 30)
d = daemon(c)
late = NOW - 20 * DAY + 450
for i in range(32):                                      # 8 h with the clock 20 days behind
    roll(d, late + i * 900, late + i * 900 + 900)
for i in range(4 * 24 * 2):
    roll(d, NOW + DAY + i * 900, NOW + DAY + i * 900 + 900)
had = 24 * 30 + 8 + 48
omb.thin(c, force=True)
ok(hours(c) >= had - .25, "8 h with a clock 20 days behind: thinning keeps %d of %d h" % (hours(c), had))

# 4. charges and the clock
c = conf("chg-behind")
with open(os.path.join(c["STATE_DIR"], "charges.jsonl"), "w") as f:
    f.write(omb.dump({"v": 1, "t0": NOW - 7200, "t1": NOW - 3600, "cap0": 20, "cap1": 80, "pts": [[0, 20, 1, 1, 1]]}))
charge(omb.ChargeLog(c), NOW - DAY, 5400, SRC)
ok(lines(c, "charges.jsonl") == 2, "a charge of 90 min with the clock a day behind is kept")
c = conf("chg-ahead")
log = omb.ChargeLog(c)
charge(log, NOW + 365 * DAY, 3600, SRC)
for i in range(5):
    charge(log, NOW + i * DAY, 3600, SRC)
ok(lines(c, "charges.jsonl") == 6, "one charge with the clock a year ahead, then five with the right one: %d of 6 kept" % lines(c, "charges.jsonl"))

# 5. a full disk at the moment the cable comes out, room again a minute later
c = conf("chg-full")
log = omb.ChargeLog(c)
real_write = omb.os.write
omb.os.write = lambda fd, data: (_ for _ in ()).throw(OSError(28, "No space left on device"))
charge(log, NOW, 7200, SRC)
omb.os.write = real_write
charge(log, NOW + 10000, 3600, SRC)
ok(lines(c, "charges.jsonl") == 2, "a full disk at the unplug: %d of 2 charges kept" % lines(c, "charges.jsonl"))

# 6. a cut between the history and the rest, at every write of thin()
c = conf("cuts")
with open(os.path.join(c["STATE_DIR"], "rollups.jsonl"), "w") as f:
    for t in range(NOW - 20 * DAY, NOW, 900):
        f.write(omb.dump(row(t, t + 900)))
want = hours(c)


class Cut(BaseException):
    pass


for step in range(1, 30):
    s = conf("cut%d" % step)
    shutil.copy(os.path.join(c["STATE_DIR"], "rollups.jsonl"), s["STATE_DIR"])
    left = [step]

    def gate(fn, left=left):
        def g(*a, **k):
            left[0] -= 1
            if left[0] <= 0:
                raise Cut
            return fn(*a, **k)
        return g
    saved = {n: getattr(omb.os, n) for n in ("write", "replace", "fsync", "unlink", "open")}
    for n, fn in saved.items():
        setattr(omb.os, n, gate(fn))
    done = True
    try:
        omb.thin(s)
    except Cut:
        done = False
    for n, fn in saved.items():
        setattr(omb.os, n, fn)
    omb.thin(s, force=True)
    got = shown(s, NOW - 21 * DAY, NOW + DAY)
    if abs(got - want) > .25:
        ok(False, "a cut at write %d of thin(): %d of %d h" % (step, got, want))
    if done:
        break
ok(True, "thin() cut at each of its %d writes" % (step - 1))

# 7. does a year with the most a row may hold fit into what is left after pruning?
big = row(NOW, NOW + 3600)
big["apps"] = {"com.example.application.number%02d" % i: ["app", 1234.56, 123.456, 12.3456, 123.4] for i in range(16)}
big["wake"] = {"some-wakeup-source.%02d.auto" % i: [123, 1234, 123456, 0] for i in range(10)}
big["comp"] = {k: 12.3456 for k in ("screen", "cpu", "gpu", "wifi", "cell", "modem", "bt", "audio", "suspend", "cpu_awake", "base")}
big["comp_s"] = {k: 1234.5 for k in big["comp"]}
big["trk"] = [[i * 300, 300, 55, 3, -250] for i in range(12)]
big["net"] = {"com.example.application.number%02d" % i: ["app", 12345, 1234, 12345, 1234, 0, 0] for i in range(12)}
big["cpuwake"] = {"com.example.application.number%02d" % i: ["app", 123456, 12345] for i in range(12)}
big["seen"] = [3600, 3600]
size = len(omb.dump(big))
days = (int(omb.DEFAULTS["HISTORY_MAX_MB"]) - int(omb.DEFAULTS["HISTORY_PRUNE_MB"])) * 1e6 / size / 26
ok(days >= 365, "the history at its fullest (%d bytes an hour, 26 rows a day) holds %d days" % (size, days))

# 8. everything at once: the clock jumps, the disk is full or the power goes at any write. Each row is worth 1 mAh
chaos, worst, cuts, omb.DETAIL_DAYS = random.Random(8), 0, 0, 1
for run in range(12):
    c = conf("chaos%d" % run)
    d, t, n = daemon(c), NOW, 0
    for _i in range(420):
        if chaos.random() < .02:
            t = NOW + chaos.choice((-400, -20, -1, 0, 1, 30, 900)) * DAY + chaos.randrange(90000)
        left = [chaos.randrange(1, 40) if chaos.random() < .5 else 10**9]
        err = chaos.choice((Cut, OSError))

        def gate(fn, left=left, err=err):
            def g(*a, **k):
                left[0] -= 1
                if left[0] <= 0:
                    raise err(28, "no")
                return fn(*a, **k)
            return g
        for name, fn in saved.items():
            setattr(omb.os, name, gate(fn))
        size = os.path.getsize(c["STATE_DIR"] + "/rollups.jsonl") if n else 0
        ino = os.stat(c["STATE_DIR"] + "/rollups.jsonl").st_ino if n else 0
        try:
            roll(d, t, t + 900)
            n += 1
        except (Cut, OSError):
            cuts += 1
            now = os.stat(c["STATE_DIR"] + "/rollups.jsonl") if os.path.exists(c["STATE_DIR"] + "/rollups.jsonl") else None
            n += bool(now and (now.st_ino != ino or now.st_size > size))      # it was written before the cut
        for name, fn in saved.items():
            setattr(omb.os, name, fn)
        t += 900
        if _i % 20 == 19:
            for by_day in (False, True):
                got = sum(r["meas"]["int_mAh"] for r in omb.load_rollups(c, 0, by_day)[0])
                worst = max(worst, abs(got - n))
ok(cuts > 100 and worst < .5, "12 runs with wrong clocks, a full disk and %d cuts: at most %.1f rows lost or counted twice" % (cuts, worst))

# 9. a charge that waits for room lives through a restart, and through the next charge
c = conf("chg-wait")
log = omb.ChargeLog(c)
real_append, omb.append_lines = omb.append_lines, lambda *a, **k: (_ for _ in ()).throw(OSError(28, "full"))
charge(log, NOW, 7200, SRC)
log.sample(NOW + 9000, True, {"cap": 60, "uv": 4000000, "temp": 300}, 1500.0, SRC)
with contextlib.redirect_stderr(io.StringIO()):
    log.save()
ok(len(omb.load_charges(c)) == 2, "a charge that waits for room is shown")
omb.append_lines = real_append
log = omb.ChargeLog(c)
charge(log, NOW + 9060, 3600, SRC, cap=60)
got = omb.load_charges(c)
ok([x["t0"] for x in got] == [NOW, NOW + 9000] and not os.path.exists(os.path.join(c["STATE_DIR"], "charge-now.json")),
   "  ... and is written after a restart, beside the next one")

shutil.rmtree(TMP)
print("%d case(s) lose data" % len(fails) if fails else "no data lost")
sys.exit(1 if fails else 0)
