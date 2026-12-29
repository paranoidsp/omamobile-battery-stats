#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""lib/history.py and the `history` command, with the made-up history of synth.py.   history.py [FOLDER for the answers]"""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time

HERE = pathlib.Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE.parent / "lib"))
import history as H  # noqa: E402

END = 1_790_000_000


def ok(cond, what):
    print(("ok - " if cond else "not ok - ") + what)
    if not cond:
        sys.exit(1)


os.environ["TZ"] = "Asia/Kolkata"           # half an hour off the hours the history is kept in
time.tzset()
d = tempfile.TemporaryDirectory()
subprocess.run([sys.executable, HERE / "synth.py", d.name, "--days", "35", "--end", str(END), "--net", "--store"], check=True, stdout=subprocess.DEVNULL,
               env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"))
rows = [json.loads(x) for x in open(d.name + "/rollups.jsonl")]
boot = """import runpy, sys, time
real = time.time; time.time = lambda: %d + 0.0
time.clock_gettime = lambda c, f=time.clock_gettime: %d + 0.0 if c == time.CLOCK_REALTIME else f(c)
sys.argv = ["omamobile-battery", *sys.argv[1:]]; runpy.run_path(%r, run_name="__main__")""" % (END, END, str(HERE.parent / "bin/omamobile-battery"))


def ask(rng, state=d.name):
    p = subprocess.run([sys.executable, "-B", "-c", boot, "history", rng], capture_output=True, text=True, env=dict(
        os.environ, OMB_STATE_DIR=state, OMB_RUN_DIR=state, OMB_CONF=state + "/none", OMB_SHARE=str(HERE.parent / "share")))
    if p.returncode:
        print(p.stderr)
    return json.loads(p.stdout)


for rng, n in (("day", 24), ("week", 7), ("month", 30)):
    t0 = time.monotonic()
    h = ask(rng)
    took = time.monotonic() - t0
    a, b = h["slots"][0][0], h["slots"][-1][1]
    ok(h["source"] == "store" and len(h["slots"]) == n and b >= END and all(x[1] == y[0] for x, y in zip(h["slots"], h["slots"][1:], strict=False)),
       "%s: %d slots without gaps up to now, from the store (%.2f s, %d kB)" % (rng, n, took, len(json.dumps(h)) // 1000))
    want = sum(r["scr"]["on_s"] * max(0, min(b, r["t1"]) - max(a, r["t0"])) / (r["t1"] - r["t0"]) for r in rows if r["t1"] > a)
    got = sum(x or 0 for x in h["by"]["screen"])
    ok(abs(got - want) < max(60, want * .01), "%s: screen time is the recorder's (%.1f h of %.1f)" % (rng, got / 3600, want / 3600))
    one = max(h["apps"], key=lambda x: x["sum"].get("screen", 0))
    ok(sum(x["sum"].get("screen", 0) for x in h["apps"]) <= got and one["sum"]["mem_max"] >= one["sum"]["mem"] > 0
       and abs(sum(x or 0 for x in one["by"]["wifi"]) - one["sum"]["wifi"]) < 5, "%s: %s has time, memory and data" % (rng, one["name"]))
ok({"Battery", "Processor"} == set(h["temp"]) and h["free_MB"] and h["by"]["signal"][-1] and h["woke"], "temperatures, storage, signal and what woke it")

# the days' sums, and the small program for the page
import store as S  # noqa: E402

plain = {r: ask(r) for r in H.DAYS}
st = S.Store(d.name + "/history.db")
n = 0
while H.keep_days(st.db, END, st.write):
    n += 1
kept = st.db.execute("SELECT count(*), sum(length(v)) FROM note WHERE name LIKE 'day/%'").fetchone()
ok(kept[0] == 29 and n == 15, "29 past days are ready (%d kB), two at a time" % (kept[1] // 1000))


def close(a, b):
    if isinstance(a, dict):
        return set(a) == set(b) and all(close(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(close(x, y) for x, y in zip(a, b, strict=True))
    return abs(a - b) <= max(1.0, abs(a) * 1e-3) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else a == b


for r in H.DAYS:
    h = ask(r)
    ok(all(close(h[k], plain[r][k]) for k in ("slots", "by", "temp", "woke", "free_MB")) and
       close({a["name"]: a for a in h["apps"]}, {a["name"]: a for a in plain[r]["apps"]}), r + ": the same with the days' sums")
live = {"window": dict(rows[-1], t0=END, t1=END + 1), "history": "ok", "version": "x", "capacity_mAh": plain["month"]["capacity_mAh"], "pid": 1,
        "state_dir": "/nowhere"}
pathlib.Path(d.name, "current.json").write_text(json.dumps(live))
code = """import sys, time; time.time = lambda: %d + 0.0; sys.path.insert(0, %r); import os; b = sum(os.times()[:2]); import history
history.main(["month"]); print(round(sum(os.times()[:2]) - b, 2), file=sys.stderr)""" % (END, str(HERE.parent / "lib"))
p = subprocess.run([sys.executable, "-B", "-c", code], capture_output=True, text=True, env=dict(os.environ, OMB_STATE_DIR=d.name, OMB_RUN_DIR=d.name))
h = json.loads(p.stdout)
ok(h["source"] == "store" and close(h["by"]["wifi"][:-1], plain["month"]["by"]["wifi"][:-1]), "the page's own program says the same, in %s s of processor time" % p.stderr.strip())
os.unlink(d.name + "/current.json")

# the database has a fault for a while; then all of it is deleted
load = importlib.machinery.SourceFileLoader("battery", str(HERE.parent / "bin/omamobile-battery"))
B = importlib.util.module_from_spec(importlib.util.spec_from_loader("battery", load))
load.exec_module(B)
B.ROOT = "/nowhere"
t = tempfile.TemporaryDirectory()
hist = B.History(dict(B.DEFAULTS, STATE_DIR=t.name, RUN_DIR=t.name), None)
some = [dict(B.new_window(0), **r) for r in rows[-9:]]
os.mkdir(t.name + "/history.db")            # as good as a broken one
hist.guarded(lambda: None)
for i, r in enumerate(some):
    if i == 6:
        os.rmdir(t.name + "/history.db")
        hist.wait = 0
        with open(t.name + "/rollups.jsonl", "w") as f:          # the files went on; the store takes them over when it opens
            f.writelines(json.dumps(x) + "\n" for x in some[:3])
    hist.rollup(r)
    hist.prediction({"t0": r["t1"], "t1": r["t1"], "cap": 50})
got = [(r["t0"], r["t1"]) for r in S.rollups(hist.store.db)]
ok(got == [(r["t0"], r["t1"]) for r in some] and len(S.predictions(hist.store.db)) == 9 and not hist.held, "after a fault nothing is missing and nothing is there twice")
hist.close()
for n in ("history.jsonl", "days.jsonl", "charges.jsonl", "charge-now.json", "predictions.jsonl", "moving.json", "tuning.jsonl", "rollups.jsonl.1", "tuning.json", "current.json"):
    pathlib.Path(t.name, n).write_text("{}")
env = dict(os.environ, OMB_STATE_DIR=t.name, OMB_RUN_DIR=t.name, OMB_CONF=t.name + "/none")
cmd = [sys.executable, "-B", str(HERE.parent / "bin/omamobile-battery"), "history", "delete"]
ok(subprocess.run(cmd, capture_output=True, env=env).returncode == 2 and len(os.listdir(t.name)) > 9, "without --yes nothing is deleted")
ok(subprocess.run([*cmd, "--yes"], capture_output=True, env=env).returncode == 0 and os.listdir(t.name) == ["tuning.json"], "with it only what was learned stays")
lone = tempfile.TemporaryDirectory()
pathlib.Path(lone.name, "rollups.jsonl").write_text("\n".join(json.dumps(r) for r in rows[-300:]))
f, s = ask("day", lone.name), ask("day")
ok(f["source"] == "files" and f["by"]["screen"] == s["by"]["screen"] and f["by"]["mAh"] == s["by"]["mAh"]
   and {a["name"]: a["sum"].get("mAh") for a in f["apps"]} == {a["name"]: a["sum"].get("mAh") for a in s["apps"]}, "without a store the files say the same")
if len(sys.argv) > 1:                       # the same answers as fixtures for the page
    for rng in H.DAYS:
        pathlib.Path(sys.argv[1], "history-%s.json" % rng).write_text(json.dumps(ask(rng), separators=(",", ":")) + "\n")
ok(ask("day", tempfile.mkdtemp())["apps"] == [], "nothing recorded yet")
os.environ["TZ"] = "Europe/Berlin"
time.tzset()
ok([b - a for a, b in H.slots("week", 1_792_900_000)].count(90000) == 1, "a day of 25 hours is one day")

# The recorder asks at every write how much time the detail holds (#157): only what was appended is read again.
loader = importlib.machinery.SourceFileLoader("omb", str(HERE.parent / "bin/omamobile-battery"))
B = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", loader))
loader.exec_module(B)
detail = pathlib.Path(tempfile.mkdtemp(), "rollups.jsonl")
line = [json.dumps({"t0": n * 600, "t1": n * 600 + 300}) + "\n" for n in range(40)]
detail.write_text("".join(line[:30]))
parsed, loads = [], B.json.loads
B.json.loads = lambda x: parsed.append(1) or loads(x)
ok(B.recorded(str(detail)) == 9000 and len(parsed) == 30, "the first time the whole detail is read")
with detail.open("a") as f:
    f.write("".join(line[30:]) + '{"t0": 99999, "t1"')
parsed.clear()
ok(B.recorded(str(detail)) == 12000 and len(parsed) == 10, "then only what was appended, without a line still being written")
B.replace_file(str(detail), line[:5])
ok(B.recorded(str(detail)) == 1500, "a file that was replaced is counted again")
B.json.loads = loads
