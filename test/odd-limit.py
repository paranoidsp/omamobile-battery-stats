#!/usr/bin/env python3
"""A limit of 500 MB that got a typo must not cut the history back to 50 MB (galadriel). Exit 1: history was lost."""
import importlib.machinery, importlib.util, os, sys, tempfile
W = os.path.dirname(os.path.dirname(os.path.abspath(__file__))); sys.dont_write_bytecode = True
bad = 0
with tempfile.TemporaryDirectory() as t:
    os.environ.update(OMB_CONF=t + "/b.conf", OMB_STATE_DIR=t + "/s", OMB_RUN_DIR=t + "/r", OMB_SHARE=W + "/share")
    os.mkdir(t + "/s")
    ld = importlib.machinery.SourceFileLoader("omb", W + "/bin/omamobile-battery")
    o = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld)); ld.exec_module(o)
    hist = t + "/s/history.jsonl"
    for name, line, keeps in (("500", "HISTORY_MAX_MB=500", True), ("5000 for 500", "HISTORY_MAX_MB=5000", True),
                              ("500MB for 500", "HISTORY_MAX_MB=500MB", True), ("no value", "HISTORY_MAX_MB=", True),
                              ("50, meant", "HISTORY_MAX_MB=50", False)):
        with open(t + "/b.conf", "w") as f: f.write(line + "\n")
        with open(hist, "w") as f:
            for i in range(1200): f.write('{"t0":%d,"p":"%s"}\n' % (1700000000 + i * 3600, "x" * 100000))
        was = os.path.getsize(hist); o.prune(o.conf()); now = os.path.getsize(hist); ok = (now == was) == keeps
        bad |= not ok; print("%s - %s: %.0f MB -> %.0f MB" % ("ok" if ok else "NOT OK", name, was / 1e6, now / 1e6))
sys.exit(bad)
