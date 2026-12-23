#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""lib/history.py and the `history` command, with the made-up history of synth.py.   history.py [FOLDER for the answers]"""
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
