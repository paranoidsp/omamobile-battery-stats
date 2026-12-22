# SPDX-License-Identifier: MIT
"""galadriel, 2026-12-23: time left under a heavy load across a restart, a moment on the cable, a gap and a night's sleep.
Usage: python3 -I test/heavy-review.py"""
import importlib.machinery
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True
ld = importlib.machinery.SourceFileLoader("omb", os.path.join(HERE, "../bin/omamobile-battery"))
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld))
ld.exec_module(omb)
fails = 0
MAPS, QUIET, CABLE, GONE = (300, 20.0), (900, 1.0), "cable", "gone"


def said(*parts):
    """Hours said at 50 %. parts: (seconds, % an hour) on battery, (CABLE, s), (GONE, s): nothing recorded."""
    rows, at, lv = [], 0, 100.0
    for a, b in parts:
        secs = b if a in (CABLE, GONE) else a
        if a == CABLE:
            rows.append((at, at + secs, False, 0, secs * 0.5, 0))
        elif a != GONE:
            was, lv = lv, lv - b * secs / 3600
            rows.append((at, at + secs, True, was - lv, 0, round(was) - round(lv)))
        at += secs
    e = omb.estimate(rows, at, 50, False, None, 3800)
    return e["s"] / 3600 if e else None


def check(what, got, lo, hi):
    global fails
    good = got is not None and lo <= got <= hi
    fails += not good
    print("%s - %s: says %s h" % ("ok" if good else "not ok", what, got and round(got, 1)))


day = [QUIET] * 40
check("40 min of maps", said(*day, *[MAPS] * 8), 2.2, 2.9)
check("a restart in the middle (2 min unrecorded, short rows)", said(*day, *[MAPS] * 4, (100, 20.0), (GONE, 120), (60, 20.0), *[MAPS] * 4), 2.2, 2.9)
check("the cable in for a minute", said(*day, *[MAPS] * 4, (CABLE, 60), *[MAPS] * 4), 2.2, 2.9)
check("the cable out and in and out", said(*day, *[MAPS] * 7, (CABLE, 1800), (30, 20.0), (CABLE, 60), (30, 20.0)), 2.2, 2.9)
check("three hours without a record", said(*day, *[MAPS] * 4, (GONE, 10800), *[MAPS] * 4), 2.2, 2.9)
# the three hour mean still holds the maps then, as in 0.2.0: too short, the safe side
check("maps, two hours on the cable, half an hour of quiet", said(*[MAPS] * 12, (CABLE, 7200), *[QUIET] * 2), 4, 60)
for m in (10, 20, 25, 30):
    awake, slept = said(*day, *[MAPS] * (m // 5)), said(*day, (8 * 3600, 0.5), *[MAPS] * (m // 5))
    check("%d min of maps after a night asleep in one row (after a quiet day awake: %.1f h)" % (m, awake), slept, 2.2, awake * 1.3)
sys.exit(1 if fails else 0)
