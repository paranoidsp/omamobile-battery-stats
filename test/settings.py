#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The rows for the Settings app: their defaults are the recorder's, and the app, the root action and the recorder
have the same ranges."""
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib

os.chdir(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
failures = 0


def ok(cond, what):
    global failures
    print(("ok - " if cond else "not ok - ") + what)
    failures += not cond


def battery(*args):
    with tempfile.TemporaryDirectory() as t:   # a phone where nothing was ever changed
        env = dict(os.environ, OMB_ROOT=t, OMB_CONF=t + "/none", OMB_STATE_DIR=t + "/state", OMB_RUN_DIR=t + "/run")
        return subprocess.run([sys.executable, "-B", "bin/omamobile-battery", *args], capture_output=True, text=True, env=env, timeout=60)


with open("share/settings.d/50-battery-history.toml", "rb") as f:
    rows = tomllib.load(f)
with open("share/settings-root.d/50-battery-history.conf") as f:
    actions = {x.split()[0]: x.split() for x in f if x.strip() and not x.startswith("#")}
ok(actions.pop("battery_history_delete", [])[1:] == ["yes", "/usr/bin/omamobile-battery", "history", "delete", "--yes"], "deleting is asked for in Settings itself")
send, action = rows.pop("battery.history_send"), actions.pop("battery_history_send", [])
ok(action[1:] == ["(on|off)", "/usr/bin/omamobile-battery", "config", "send", "{value}"] and send["set"][1] == "battery_history_send"
   and send["get"] == send["requires"] == ["/usr/bin/omamobile-battery", "config", "send"] and send["default"] is send["enforce"] is False,
   "sending: a row and a root action of its own, off unless it was chosen")
with tempfile.TemporaryDirectory() as t:
    env = dict(os.environ, OMB_ROOT=t, OMB_CONF=t + "/battery-stats.conf")

    def sending(*args):
        p = subprocess.run([sys.executable, "-B", "bin/omamobile-battery", "config", "send", *args], capture_output=True, text=True, env=env, timeout=60)
        return p.returncode if args else tuple(json.loads(p.stdout)[k] for k in ("available", "send"))

    def profile(text):
        with open(t + "/history-export.conf", "w") as f:
            f.write(text)
    ok(sending() == (False, False) and sending("on") == 2 and not os.listdir(t), "sending: no computer in the profile, no row, and it can't be turned on")
    profile("TO=desk\nSEND=on\n")
    ok(sending() == (True, True) and sending("off") == 0 and sending() == (True, False), "sending: Settings wins over the profile")
    ok(os.stat(t + "/history-export.settings.conf").st_mode & 0o444 == 0o444, "sending: whoever fetches the history can read the switch")
    profile("TO=desk\nSEND=off\n")
    ok(sending("on") == 0 and sending() == (True, True) and sending("maybe") == 2, "sending: on, though the profile says off")
    profile("")
    ok(sending() == (False, False), "sending: a profile without a computer ends it")
    ok(sending("off") == 0, "sending: off can always be chosen")
ok(len(rows) == len(actions) == 7, "seven rows, seven root actions")
for sid, s in rows.items():
    name, regex, *command = actions[s["set"][1]]
    if s["type"] == "bool":
        ok(regex == "(on|off)" and command == ["/usr/bin/omamobile-battery", "config", "set", s["get_path"], "{value}"], sid + ": on or off")
        ok(battery("config", "set", s["get_path"], "maybe").returncode == 2, sid + ": the recorder refuses anything else")
        continue
    ok({v for v in range(12000) if re.fullmatch(regex, str(v))} == set(range(s["min"], s["max"] + 1)) and not re.fullmatch(regex, "0%d" % s["min"]),
       "%s: the root action takes exactly %d to %d" % (sid, s["min"], s["max"]))
    ok(command == ["/usr/bin/omamobile-battery", "config", "set", s["get_path"], "{value}"], sid + ": and changes this value")
    ok(s["default"] in s["choices"] and s["choices"][0] == s["min"] and s["choices"][-1] == s["max"] and s["choices"] == sorted(s["choices"]),
       sid + ": the choices go from the lowest to the highest and include the default")
    for v in (s["min"] - 1, s["max"] + 1, "x", ""):
        p = battery("config", "set", s["get_path"], str(v))
        ok(p.returncode == 2 and str(s["min"]) in p.stderr and str(s["max"]) in p.stderr, "%s: the recorder refuses %r and names the range" % (sid, v))
ok(all(s.get("enforce") is False for s in rows.values()), "a session start applies nothing: a limit set by hand would lose history")
p = battery("config", "get")
try:
    now = json.loads(p.stdout)
except ValueError:
    now = {}
ok(p.returncode == 0 and now.get("available") is True and all(now.get(s["get_path"]) == s["default"] for s in rows.values()),
   "the defaults are the recorder's (%s%s)" % (p.stdout.strip()[:300], p.stderr.strip()[-200:]))
sys.exit(1 if failures else 0)
