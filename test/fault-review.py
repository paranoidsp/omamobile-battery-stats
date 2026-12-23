#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Review of the rows held in memory (bin/omamobile-battery, History) and of `history delete`. Made-up data only."""
import importlib.machinery
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "lib"))
import store as S  # noqa: E402

load = importlib.machinery.SourceFileLoader("battery", str(HERE.parent / "bin/omamobile-battery"))
B = importlib.util.module_from_spec(importlib.util.spec_from_loader("battery", load))
load.exec_module(B)
B.ROOT = "/nowhere"
bad = 0


def ok(good, text):
    global bad
    print(("PASS " if good else "FAIL ") + text)
    bad += not good


def row(i):
    r = B.compact(B.new_window(1_750_000_000 + 900 * i), dict(B.DEFAULTS))
    return dict(r, t0=1_750_000_000 + 900 * i, t1=1_750_000_900 + 900 * i, awake_s=900, susp_s=0)


def begin(folder):
    return B.History(dict(B.DEFAULTS, STATE_DIR=folder, RUN_DIR=folder), None)


def rollup(h, folder, r):
    with open(folder + "/rollups.jsonl", "a") as f:             # as write_rollup does: the file first
        f.write(json.dumps(r) + "\n")
    h.wait = 0                                                  # the quarter of an hour is over
    h.rollup(r)


# one row that SQLite refuses must not hold up the rows after it
for name, extra in (("a number that is too large", {"awake_s": 900, "trk": [[2 ** 70, 1, 1, 1, 1]]}),
                    ("a fraction where a whole number belongs", {"trk": [[0.5, 1, 1, 1, 1]]}),
                    ("not a number", {"scr": {"on_s": float("nan")}})):
    with tempfile.TemporaryDirectory() as d:
        h = begin(d)
        h.guarded(lambda: None)
        for i in range(5):
            rollup(h, d, dict(row(i), **(extra if i == 1 else {})))
        n = len(S.rollups(S.connect_ro(d + "/history.db")))
        ok(n >= 4, "%s: the other four rows are in the database (%d are, %d wait, fault %r)" % (name, n, len(h.held), h.fault))
        h.close()

# a fault, and the recorder is restarted (an update, a flat battery) before it is over
with tempfile.TemporaryDirectory() as d:
    h = begin(d)
    h.guarded(lambda: None)
    rollup(h, d, row(0))
    h.close()
    h.store = None
    os.rename(d + "/history.db", d + "/aside")
    os.mkdir(d + "/history.db")
    for i in range(1, 4):
        rollup(h, d, row(i))
    h.close()
    os.rmdir(d + "/history.db")
    os.rename(d + "/aside", d + "/history.db")
    h = begin(d)
    h.guarded(lambda: None)
    rollup(h, d, row(4))
    n = len(S.rollups(h.store.db))
    ok(n == 5, "restarted during a fault: all five rows of rollups.jsonl are in the database (%d are)" % n)
    h.close()

# deleting: only the history's own names, a link is removed and not followed, nothing next to the folder
with tempfile.TemporaryDirectory() as d:
    state, other = pathlib.Path(d, "st[a]te*"), pathlib.Path(d, "other")
    state.mkdir()
    other.mkdir()
    pathlib.Path(d, "stateX").mkdir()
    keep = [other / "history.db", other / "days.jsonl", pathlib.Path(d, "stateX", "history.db"), state / "current-sign", state / "tuning.json", state / "notes"]
    for p in keep:
        p.write_text("x")
    for n in ("history.db", "rollups.jsonl", "rollups.jsonl.1"):
        (state / n).write_text("x")
    (state / "days.jsonl").symlink_to(other / "days.jsonl")
    env = dict(os.environ, OMB_STATE_DIR=str(state), OMB_RUN_DIR=str(state), OMB_CONF=d + "/none")
    cmd = [sys.executable, "-B", str(HERE.parent / "bin/omamobile-battery"), "history", "delete"]
    for args in ([], ["yes"], ["--yes", "x"], ["-y"]):
        ok(subprocess.run([*cmd, *args], capture_output=True, env=env).returncode == 2 and (state / "history.db").exists(), "delete %s: refused" % args)
    rc = subprocess.run([*cmd, "--yes"], capture_output=True, env=env).returncode
    ok(rc == 0 and all(p.exists() for p in keep) and sorted(os.listdir(state)) == ["current-sign", "notes", "tuning.json"],
       "delete --yes: the history only, nothing outside its folder")

# more of the restart during a fault: a wrong clock before it, charges and forecasts, the time in front, and nothing twice
for name, shift in (("", 0), (", the clock was a year ahead before it", 365 * 86400), (", the clock stood in 1970 before it", -1_750_000_000)):
    with tempfile.TemporaryDirectory() as d:
        h = begin(d)
        h.guarded(lambda: None)
        r = row(0)
        rollup(h, d, dict(r, t0=r["t0"] + shift, t1=r["t1"] + shift))
        h.close()
        with open(d + "/rollups.jsonl", "a") as f:
            f.writelines(json.dumps(dict(row(i), front={"foot": 60})) + "\n" for i in (1, 2))
        for n, x in (("charges", {"t0": 1_750_000_100, "t1": 1_750_000_800, "curve": []}), ("predictions", {"t0": 1_750_001_000, "t1": 1_750_001_000, "cap": 50})):
            pathlib.Path(d, n + ".jsonl").write_text(json.dumps(x) + "\n")
        for _ in range(2):                                      # and once more: nothing comes twice
            h = begin(d)
            h.guarded(lambda: None)
            got = S.rollups(h.store.db)
            front = sum(v for r in got for m, _k, _n, v in r.get("more", ()) if m == "app.screen_s")
            ok((len(got), front, len(S.charges(h.store.db)), len(S.predictions(h.store.db))) == (3, 120, 1, 1),
               "the files' newest rows, charge and forecast are added once" + name)
            h.close()

# a fault that ends without a restart: the waiting row knows more than the file (memory, temperatures), and that is kept
with tempfile.TemporaryDirectory() as d:
    h = begin(d)
    os.mkdir(d + "/history.db")
    h.guarded(lambda: None)
    rollup(h, d, row(0))
    h.held[0][1][0]["more"] = [["app.screen_s", "app", "foot", 7]]
    os.rmdir(d + "/history.db")
    S.Store(d + "/history.db").close()                          # the same database again, not a new one
    s = S.Store(d + "/history.db")
    s.write(s.db.execute, "INSERT INTO note VALUES('taken over', '{}')")
    s.close()
    rollup(h, d, row(1))
    got = S.rollups(h.store.db)
    ok(len(got) == 2 and got[0].get("more") == [["app.screen_s", "app", "foot", 7]], "what waited in memory goes before the file's copy")
    h.close()

# deleting always stops the recorder, and starts it unless it was off
B.ROOT = ""
os.environ.pop("OMB_STATE_DIR", None)
for state, starts in (("active", True), ("activating", True), ("failed", True), ("inactive", False)):
    with tempfile.TemporaryDirectory() as d:
        pathlib.Path(d, "history.db").write_text("x")
        asked, real = [], subprocess.run

        def fake(cmd, **_kw):
            assert cmd[0] == "systemctl"
            asked.append((cmd[1], os.path.exists(d + "/history.db")))        # noqa: B023
            return subprocess.CompletedProcess(cmd, 0, state + "\n", "")      # noqa: B023
        subprocess.run = fake
        try:
            rc = B.cmd_delete(dict(B.DEFAULTS, STATE_DIR=d, RUN_DIR=d), ["--yes"])
        finally:
            subprocess.run = real
        ok(rc == 0 and asked == [("is-active", True), ("stop", True)] + [("start", False)] * starts, "delete with the recorder %s: %s" % (state, [a for a, _ in asked]))
sys.exit(1 if bad else 0)
