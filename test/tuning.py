# SPDX-License-Identifier: MIT
"""Does the forecast learn, and never get worse? Made-up phones with a known battery and owner, months of `tune` every
two days; judged by what it says about days that it has not seen. Usage: python3 -I test/tuning.py [omamobile-battery] [phones]"""
import contextlib
import importlib.machinery
import importlib.util
import io
import math
import os
import random
import shutil
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "../bin/omamobile-battery")
TMP = tempfile.mkdtemp(prefix="omb-tune-")
os.environ["OMB_ROOT"], os.environ["OMB_CONF"] = os.path.join(TMP, "root"), os.path.join(TMP, "none.conf")
sys.dont_write_bytecode = True
ld = importlib.machinery.SourceFileLoader("omb", BIN)
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld))
ld.exec_module(omb)
CAP, DAY, T0 = 3800, 86400, 1_790_000_000 // 86400 * 86400
PROF = types.SimpleNamespace(capacity=lambda: CAP)
fails = []


def ok(cond, what):
    print(("ok - " if cond else "not ok - ") + what, flush=True)
    if not cond:
        fails.append(what)


class Phone:
    """share: what is left of the capacity. taper: mA from 80 % on, None = as the package assumes. use: % an hour."""

    def __init__(self, seed, share=1.0, taper=None, use=6.0, moods=(0.4, 2.2), chargers=(1900, 1900, 900)):
        self.rng, self.share, self.taper, self.use, self.moods, self.chargers = random.Random(seed), share, taper, use, moods, chargers
        self.t, self.level, self.mood = float(T0), 90.0, 1.0
        self.rows, self.charges = [], []

    def discharge(self, down_to):
        while self.level > down_to:
            if self.rng.random() < 0.12:                           # a mood lasts about two hours
                self.mood = self.rng.uniform(*self.moods)
            pct = max(0.05, self.use * self.mood * self.rng.uniform(0.7, 1.3) / 4)
            pct = min(pct, self.level)
            before, self.level = self.level, self.level - pct
            w = omb.new_window(self.t)
            w.update(t1=self.t + 900, awake_s=900, dis_s=900, cap0=round(before), cap1=round(self.level))
            w["meas"].update(int_mAh=pct / 100 * CAP * self.share, cap_drop=round(before) - round(self.level))
            self.rows.append(omb.compact(w, omb.DEFAULTS))
            self.t += 900

    def most(self, x, top):
        if x < 80:
            return top
        if self.taper is None:
            return top * max(0.1, 1 - (x - 80) / 20.0 * 0.9)
        return min(top, [m for a, m in zip(omb.TAPER_FROM, self.taper, strict=True) if x >= a][-1])

    def charge(self, up_to):
        top = self.rng.choice(self.chargers) * self.rng.uniform(0.92, 1.05)
        t0, lvl0, mah, pts, last = self.t, round(self.level), 0.0, [], None
        while self.level < up_to:
            ma = self.most(self.level, top) * self.rng.uniform(0.95, 1.05)
            if last != int(self.level):
                last = int(self.level)
                pts.append([int(self.t - t0), last, int(ma), 4000, 300])
            mah += ma / 60
            self.level += ma / 60 / (CAP * self.share) * 100
            self.t += 60
        pts.append([int(self.t - t0), int(up_to), pts[-1][2], 4000, 300])
        self.charges.append({"v": 1, "t0": int(t0), "t1": int(self.t), "cap0": lvl0, "cap1": int(up_to), "limit": 100, "mAh": round(mah, 1), "pts": pts})
        self.level = float(int(up_to))

    def live(self, days):
        end = self.t + days * DAY
        while self.t < end:
            self.discharge(self.rng.uniform(12, 45))
            self.charge(self.rng.choice((100, 100, 100, 88)))


def state(name):
    c = dict(omb.DEFAULTS, STATE_DIR=os.path.join(TMP, name), RUN_DIR=os.path.join(TMP, name))
    shutil.rmtree(c["STATE_DIR"], ignore_errors=True)
    os.makedirs(c["STATE_DIR"])
    return c


def store(c, phone):
    for n, rows in (("rollups", phone.rows), ("charges", phone.charges)):
        with open(os.path.join(c["STATE_DIR"], n + ".jsonl"), "w") as f:
            f.writelines(omb.dump(r) for r in rows)


def run(c, phone, gauge="bat"):
    new, log = omb.tune(c, PROF, types.SimpleNamespace(battery="/x/" + gauge, chargers=[]), phone.t + 1)
    with open(os.path.join(c["STATE_DIR"], "tuning.json"), "w") as f:
        f.write(omb.dump(new))
    return new["values"], log


def judge(phone, values):
    """Typical error in % (time to full, time left) on 40 more days of the same phone."""
    a, b = len(phone.rows), len(phone.charges)
    phone.live(40)
    out = []
    for cases, error in ((omb.charge_cases(phone.charges[b:]), omb.full_error), (omb.left_cases(phone.rows[a:]), omb.left_error)):
        out.append([100 * (math.exp(omb.mean_error([error(x, CAP, v) for x in cases])) - 1) for v in (omb.FACTORY, values)])
    return out


KINDS = {"as the package assumes": {}, "aged, 70 % left": dict(share=0.7, taper=(1500, 1000, 600, 350, 200)),
         "holds its current to the end": dict(taper=(1900, 1900, 1700, 1200, 700)),
         "light use": dict(use=1.5, taper=(1600, 1100, 700, 400, 250)), "steady use": dict(share=0.85, moods=(0.9, 1.1)),
         "slow charger only": dict(chargers=(480,), taper=(1500, 1000, 600, 400, 250))}
phones = int(sys.argv[2]) if len(sys.argv) > 2 else 2
worse, seen = [], {}
for kind, how in KINDS.items():
    for seed in range(phones):
        c, p = state("s"), Phone(seed, **how)
        values = dict(omb.FACTORY)
        for _ in range(12):
            p.live(2)
            store(c, p)
            values, log = run(c, p)
        full, left = judge(p, values)
        seen.setdefault(kind, []).append((full, left))
        worse += ["%s %d %s" % (kind, seed, x) for x in (full, left) if x[1] > x[0] * 1.03 + 0.3]
        if seed == 0:
            print("# %s: time to full off by %.0f %% untuned, %.0f %% tuned; time left %.0f %%, %.0f %% %s" % (
                kind, *full, *left, omb.dump(values).strip()), flush=True)
ok(not worse, "never worse than untuned on days it hasn't seen (%d phones) %s" % (phones * len(KINDS), worse))
by = {k: [[sum(x[i][j] for x in v) / len(v) for j in (0, 1)] for i in (0, 1)] for k, v in seen.items()}
aged = by["aged, 70 % left"]
ok(aged[0][1] < aged[0][0] / 3 and aged[1][1] < aged[1][0] * 0.85, "an aged battery is learned: time to full off by %.0f %% instead of %.0f, time left %.0f instead of %.0f" % (
    aged[0][1], aged[0][0], aged[1][1], aged[1][0]))

# a day unlike the others (Galadriel's T1): the usual use must not promise hours that aren't there
def says(values, rates):
    """Hours said at 50 % after quarters of an hour at `rates` % an hour."""
    pace = [(i * 900, i * 900 + 900, True, r / 4, 0, 0) for i, r in enumerate(rates)]
    return omb.estimate(pace, len(rates) * 900, 50, False, None, CAP, None, values)["s"] / 3600


for use, recent in ((1.0, 0.0), (1.0, 0.25), (3.0, 0.5)):
    v = dict(omb.FACTORY, usual=use, recent=recent)
    maps, pause = says(v, [20] * 12), says(v, [20] * 10 + [0.5] * 2)
    alone = says(omb.FACTORY, [20] * 10 + [0.5] * 2)
    ok(maps < 2.6 and pause <= alone * 1.51, "used to %.0f %% an hour, then maps at 20 %%: says %.1f h of 2.5; after a pause %.1f h, the last hours alone %.1f" % (use, maps, pause, alone))

# what must change nothing
c, p = state("g"), Phone(5, share=0.7, taper=(1500, 1000, 600, 350, 200))
p.live(2)
store(c, p)
values, log = run(c, p)
ok(all(x["result"] == "too little data" for x in log) and values == omb.FACTORY, "with a few days of data nothing changes yet")
for _ in range(6):
    p.live(2)
    store(c, p)
    before, (values, log) = values, run(c, p)
    ok(all(before[k] * 0.799 <= values[k] <= before[k] * 1.201 for k in ("cap_in", "cap_out")), "no value moves more than a fifth in one run (%s, %s)" % (values["cap_in"], values["cap_out"]))
ok(values["cap_in"] < 0.75 and values["taper"], "two weeks later it has learned")
good, rng, charges, rows = values, random.Random(1), p.charges, p.rows
odd = [None, "x", -5, 0, 1e12, float("nan"), [], {}]


def spoil(r):
    r = dict(r)
    for k in rng.sample(sorted(set(r) - {"t0", "t1"}), 2):
        r[k] = rng.choice(odd)
    if "pts" in r and isinstance(r["pts"], list) and r["pts"]:
        r["pts"] = [[rng.choice(odd + [v] * 8) for v in x] for x in r["pts"]]
    return r


SRC = types.SimpleNamespace(battery="/x/bat", chargers=[])
omb.load_profile, omb.Sources = lambda c: (PROF, None, None), lambda c: SRC
omb.clocks = lambda: (p.t + 60, 1e6, 1e6)


def tune(*a):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        rc = omb.cmd_tune(c, list(a))
    return rc, out.getvalue(), omb.load_tuning(c, SRC, CAP)


def wrong(v):
    """How far off `v` is on the good history: (time to full, time left)."""
    good_rows = sorted(rows, key=lambda r: r["t0"])
    return [omb.mean_error([error(x, CAP, v) for x in cases]) for cases, error in (
        (omb.charge_cases(charges), omb.full_error), (omb.left_cases(good_rows), omb.left_error))]


bad, was = 0, wrong(good)
for _ in range(15):                              # it may learn from the few rows that are whole
    p.charges, p.rows = [spoil(r) for r in charges], [spoil(r) for r in rows]
    store(c, p)
    rc, _out, now = tune()
    bad += rc != 0 or any(x > y * 1.05 + 0.005 for x, y in zip(wrong(now), was, strict=True))
ok(not bad, "15 times garbage for history: the forecast doesn't get worse")
rng.shuffle(rows)
p.charges = [dict(r, mAh=r["mAh"] * rng.choice((0.2, 1, 5)), pts=[[x[0], x[1], rng.randint(60, 4000), 4000, 300] for x in r["pts"]]) for r in charges]
p.rows = [dict(r, meas=dict(r["meas"], int_mAh=rng.uniform(1, 400), cap_drop=rng.randint(0, 9))) for r in rows]
store(c, p)
_rc, _out, now = tune()
ok(all(good[k] * 0.799 <= now[k] <= good[k] * 1.201 for k in ("cap_in", "cap_out")), "possible but wrong numbers move it by a fifth at most")
p.charges, p.rows = charges, sorted(rows, key=lambda r: r["t0"])
store(c, p)
path = os.path.join(c["STATE_DIR"], "tuning.json")
ok("before" in omb.tuning_file(c), "the values used before are kept in the file")
for text in ("", "{", "[]", '{"gauge":"bat"}', '{"gauge":"bat","values":{"cap_in":9,"cap_out":1,"recent":1,"usual":null,"taper":null}}',
             '{"gauge":"bat","values":{"cap_in":1,"cap_out":1,"recent":1,"usual":null,"taper":[1,2]}}', '{"gauge":"bat","t":"x","since":"y","values":7}'):
    with open(path, "w") as f:
        f.write(text)
    if omb.load_tuning(c, SRC, CAP) != omb.FACTORY or tune("--dry-run")[0] or tune("--scheduled")[0]:
        ok(False, "a broken file: " + text)
ok(True, "a broken file means the package's values, and is written anew")

# the profile's capacity is corrected: the same battery, not corrected a second time
tune()
was = CAP * omb.load_tuning(c, SRC, CAP)["cap_in"]
ok(abs(2660 * omb.load_tuning(c, SRC, 2660)["cap_in"] / was - 1) < 0.01, "a corrected capacity in the profile isn't corrected twice (%d mAh)" % was)
for key, value in (("dis_s", "x"), ("meas", None), ("t1", None), ("t0", "x")):
    p.rows = [dict(r, **{key: value}) if i == len(rows) // 2 else r for i, r in enumerate(sorted(rows, key=lambda r: r["t0"]))]
    store(c, p)
    _v, log = run(c, p)
    ok(all(x["result"] != "too little data" for x in log), "one odd row (%s=%r) doesn't stop the learning" % (key, value))
p.rows = sorted(rows, key=lambda r: r["t0"])
store(c, p)

# another gauge counts the same battery differently: start again, from what it recorded itself
for _ in range(4):
    tune()
learned = omb.load_tuning(c, SRC, CAP)
SRC.battery = "/x/bq27411-0"
ok(learned != omb.FACTORY and omb.load_tuning(c, SRC, CAP) == omb.FACTORY, "with another gauge the package's values count")
_rc, out, now = tune()
ok(now == omb.FACTORY and out.count("too little data") == 2 and omb.tuning_file(c)["since"] >= p.t, "... and it learns from its own data only")
SRC.battery = "/x/bat"

# when it runs
store(c, p)
os.unlink(path)
level = {"capacity": 20}
omb.rdi, omb.rd = lambda f: level["capacity"], lambda f: "1"
ok("battery low" in tune("--scheduled")[1] and not os.path.exists(path), "below 30 % without a cable it waits a day")
SRC.chargers = ["/x/usb"]
ok("time to full" in tune("--scheduled")[1] and "not due" in tune("--scheduled")[1], "on the cable it runs, and then not again for two days")
omb.clocks = lambda: (p.t + 60 + 45 * 3600, 1e6, 1e6)
ok("time to full" in tune("--scheduled")[1], "two days later it does")
omb.clocks = lambda: (p.t - 400 * DAY, 1e6, 1e6)
ok("time" in tune("--scheduled")[1], "a clock that was ahead before doesn't stop it for good")
omb.clocks = lambda: (p.t + 60, 1e6, 1e6)
ok(tune("--reset")[2] == omb.FACTORY and tune()[1].count("too little data") == 2, "reset: the package's values, learning starts anew")
ok(tune("--nonsense")[0] == 2, "an unknown option is refused")
with open(os.path.join(c["STATE_DIR"], "tuning.jsonl")) as f:
    ok(sum("before_pct" in x for x in f) > 5, "every run leaves its error before and after in tuning.jsonl")

shutil.rmtree(TMP)
print("%d failed" % len(fails) if fails else "the forecast learns, and garbage makes it no worse")
sys.exit(1 if fails else 0)
