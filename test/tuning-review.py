# SPDX-License-Identifier: MIT
"""galadriel, 2026-12-23: what the learned forecast says on a day unlike the others, after a corrected capacity, and with one bad row.
Usage: python3 -I test/tuning-review.py"""
import os
import re
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
src = open(os.path.join(HERE, "tuning.py")).read().split("KINDS = {")[0].replace("sys.argv[1] if len(sys.argv) > 1 else ", "")
__file__ = os.path.join(HERE, "tuning.py")
exec(compile(src, "tuning.py", "exec"))
SRC = types.SimpleNamespace(battery="/x/bat", chargers=[])


def day(values, rate):
    """50 % left after three hours at `rate` % an hour: hours said, hours it lasts"""
    pace = [(i * 900, i * 900 + 900, 1.0, rate / 4, 0) for i in range(12)]
    e = omb.estimate(pace, 12 * 900, 50, False, None, CAP, None, values)
    return e["s"] / 3600, 50 / rate


worst = 0
for seed, how in enumerate((dict(use=1.5), dict(use=3.0, moods=(0.2, 3.0)), dict(use=6.0), dict(use=1.0, moods=(0.8, 1.2)))):
    c, p = state("d"), Phone(seed, **how)
    for _ in range(15):
        p.live(2)
        store(c, p)
        values, log = run(c, p)
    said, real = day(values, 20.0)
    worst = max(worst, said / real)
    print("# usual use %.1f %%/h, learned usual %s recent %s; a day of maps at 20 %%/h, 50 %% left: says %.1f h, lasts %.1f h" % (
        how["use"], values["usual"], values["recent"], said, real))
ok(worst <= 1.5, "on a heavy day time left is never more than half again too long (worst: %.1f times)" % worst)

c, p = state("cap"), Phone(5, share=0.7, taper=(1500, 1000, 600, 350, 200))
for _ in range(10):
    p.live(2)
    store(c, p)
    run(c, p)
v = omb.load_tuning(c, SRC, CAP)
full = CAP * v["cap_in"]
v2 = omb.load_tuning(c, SRC, round(CAP * 0.7))
print("# learned: a charge takes %d mAh; the profile corrected to that: %d mAh" % (full, CAP * 0.7 * v2["cap_in"]))
ok(abs(CAP * 0.7 * v2["cap_in"] / full - 1) < 0.1, "a corrected capacity in the profile isn't corrected a second time")

for key, val in (("dis_s", "x"), ("meas", None), ("t1", None)):
    c = state("bad")
    rows = list(p.rows)
    rows[len(rows) // 2] = dict(rows[len(rows) // 2], **{key: val})
    q = types.SimpleNamespace(rows=rows, charges=p.charges, t=p.t)
    store(c, q)
    try:
        _v, log = run(c, q)
        ok(all(x["result"] != "too little data" for x in log), "one bad row (%s=%r) doesn't stop the learning" % (key, val))
    except (ArithmeticError, AttributeError, KeyError, IndexError, TypeError, ValueError) as e:
        ok(False, "one bad row (%s=%r) stops all learning for 90 days: %r" % (key, val, e))
shutil.rmtree(TMP)
sys.exit(1 if fails else 0)
