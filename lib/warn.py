# SPDX-License-Identifier: MIT
"""User-session battery fault notices (unreadable gauge, unreadable temperature, charge limit not holding).

Runs inside the omamobile-battery daemon sample loop (no extra process, no extra wakeups), and can also be
run directly via `omamobile-battery warn` for inspection or mock-sysfs testing.

Three conditions are checked:
  - gauge: no phone Battery supply, or capacity/voltage missing, unparseable, or out of range
  - temp:  battery temperature missing/invalid (excluding known r21 7T constant 24.0 C handled by charge-heat),
           or kernel log reporting blind fallback charging while plugged in
  - limit: a charge limit (50..95 or charge_control_end_threshold) is set without charge-once, cable is online,
           the battery is actively charging, and capacity exceeds limit + LIMIT_MARGIN (or charge-limit says fault
           at or above the limit)

Notices are rate-limited per fault (confirm after BAD_READS, repeat at most every NOTICE_GAP s), suppressed during
quiet hours (03:30-08:00 local time, deferred until 08:00 if still active), and reset/closed after GOOD_READS
healthy readings in a row.

Test hooks: OMB_ROOT, OMB_WARN_NOTICES (append JSON lines instead of calling notify-send),
OMB_KERNEL_LOG (read kernel log lines from this file instead of journalctl).
"""
import glob
import json
import os
import pwd
import subprocess
import time

SCHEMA = "omamobile-battery-warn/1"
BAD_READS = 3
GOOD_READS = 2
LIMIT_MARGIN = 3
CHARGING_MA = 50.0
NOTICE_GAP = 3600
QUIET_START = (3, 30)
QUIET_END = (8, 0)
TEMP_MIN, TEMP_MAX = -200, 800
VOLT_MIN, VOLT_MAX = 2_000_000, 5_000_000
KERNEL_LOG_CHECK_S = 300
KINDS = ("gauge", "temp", "limit")
BUSES = "/run/user/*/bus"
# One title per fault: the shell takes a card away by its title (dismiss_card).
TITLES = {"gauge": "Battery can't be read", "temp": "Battery temperature unknown", "limit": "Charge limit not holding"}
OMARCHY_PATH = "/usr/share/omarchy"

BLIND_MARK = "no battery temperature: charging with at most"
RECOVER_MARK = "battery at "


def _rd(path):
    try:
        with open(path) as f:
            return f.read(128).strip()
    except OSError:
        return None


def _rdi(path):
    s = _rd(path)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def in_quiet_hours(wall_s):
    """True during local quiet hours [03:30, 08:00)."""
    lt = time.localtime(wall_s)
    hm = (lt.tm_hour, lt.tm_min)
    return QUIET_START <= hm < QUIET_END


def find_phone_battery(root=""):
    """Find the phone's own Battery power_supply directory, even if capacity is unreadable."""
    for d in sorted(glob.glob(root + "/sys/class/power_supply/*")):
        if _rd(d + "/type") == "Battery" and _rd(d + "/scope") != "Device":
            return d
    return None


def find_chargers(root=""):
    out = []
    for d in sorted(glob.glob(root + "/sys/class/power_supply/*")):
        if _rd(d + "/type") in ("USB", "Mains", "USB_C", "USB_PD", "Wireless"):
            out.append(d)
    return out


def parse_kernel_blind(lines):
    """True if the most recent relevant qcom_smbx line says it has no battery temperature."""
    blind = False
    for line in lines:
        if BLIND_MARK in line:
            blind = True
        elif RECOVER_MARK in line and "charging with at most" in line:
            blind = False
    return blind


def check_kernel_blind():
    """Check kernel log for qcom_smbx blind-charging fallback. Never raises."""
    log_file = os.environ.get("OMB_KERNEL_LOG")
    if log_file is not None:
        try:
            with open(log_file, errors="replace") as f:
                return parse_kernel_blind(f.readlines()[-200:])
        except OSError:
            return False
    try:
        r = subprocess.run(
            ["journalctl", "-kb", "--no-pager", "-n", "400", "-o", "cat"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2,
        )
        if r.returncode != 0:
            return False
        return parse_kernel_blind(r.stdout.splitlines())
    except (OSError, subprocess.TimeoutExpired):
        return False


def read_limit(root, battery_dir, charger_dirs):
    """(limit % or None, once bool, state str or None)."""
    once = os.path.exists(root + "/etc/omamobile/charge-once")
    state = None
    raw_state = _rd(root + "/run/omamobile-charge-limit/state.json")
    if raw_state:
        try:
            state = json.loads(raw_state).get("state")
        except (ValueError, AttributeError):
            state = None
    for d in ([battery_dir] if battery_dir else []) + list(charger_dirs):
        v = _rdi(d + "/charge_control_end_threshold")
        if v is not None:
            return (v if 0 < v < 100 else None), once, state
    if not os.path.exists(root + "/usr/share/omamobile/charge-limit.conf"):
        return None, once, state
    v = _rdi(root + "/etc/omamobile/charge-limit")
    return (v if v is not None and 50 <= v <= 95 else None), once, state


def _default_temp_stuck(raw, root):
    if raw != 240:
        return False
    compat = _rd(root + "/proc/device-tree/compatible") or ""
    return "oneplus,hotdogb" in compat.split("\0")


def _default_flow_ma(ua, status, plug):
    if ua is None:
        return None
    if status == "Charging":
        return abs(ua) / 1000.0
    if status == "Discharging":
        return -abs(ua) / 1000.0
    if plug and status in ("Full", "Not charging"):
        return 0.0
    return ua / 1000.0


def read_health(root="", battery_dir=None, charger_dirs=None, flow_ma_fn=None, temp_stuck_fn=None,
                kernel_blind=False):
    """Read current battery health snapshot from sysfs under root."""
    bat = battery_dir if battery_dir is not None else find_phone_battery(root)
    chargers = list(charger_dirs) if charger_dirs is not None else find_chargers(root)
    plug = any(_rd(d + "/online") == "1" for d in chargers)
    limit, once, limit_state = read_limit(root, bat, chargers)

    faults = {}
    cap = uv = ua = temp = None
    status = None
    charging = False
    flow_ma = None

    if bat is None or not os.path.isdir(bat):
        faults["gauge"] = "No battery gauge found."
        return {"battery": None, "plugged": plug, "charging": False, "capacity": None,
                "voltage_uV": None, "temp_dC": None, "flow_mA": None, "status": None,
                "limit": limit, "once": once, "limit_state": limit_state, "faults": faults}

    cap = _rdi(bat + "/capacity")
    uv = _rdi(bat + "/voltage_now")
    ua = _rdi(bat + "/current_now")
    temp = _rdi(bat + "/temp")
    status = _rd(bat + "/status")

    cap_ok = cap is not None and 0 <= cap <= 100
    uv_ok = uv is not None and VOLT_MIN <= uv <= VOLT_MAX
    if not cap_ok or not uv_ok:
        if not cap_ok and not uv_ok:
            why = "level and voltage"
        elif not cap_ok:
            why = "level"
        else:
            why = "voltage"
        faults["gauge"] = "Can't read the battery %s. Charging may be limited or the charge limit may not hold." % why

    is_stuck = temp_stuck_fn(temp) if temp_stuck_fn else _default_temp_stuck(temp, root)
    temp_ok = temp is not None and TEMP_MIN <= temp <= TEMP_MAX
    if not temp_ok:
        faults["temp"] = "Can't read the battery temperature. Charging slowly to stay safe."
    elif plug and kernel_blind and not is_stuck:
        faults["temp"] = "The charger can't read the battery temperature. Charging slowly to stay safe."

    if flow_ma_fn is not None:
        flow_ma = flow_ma_fn({"ua": ua, "status": status}, plug)
    else:
        flow_ma = _default_flow_ma(ua, status, plug)
    charging = (flow_ma > CHARGING_MA) if flow_ma is not None else (status == "Charging")

    if limit is not None and not once and plug and charging and cap_ok:
        if cap >= limit + LIMIT_MARGIN:
            faults["limit"] = "Charging past the %d%% limit (now %d%%). The charge limit isn't holding." % (limit, cap)
        elif limit_state == "fault" and cap >= limit:
            faults["limit"] = "Charging past the %d%% limit (now %d%%). The charge limit isn't holding." % (limit, cap)

    return {"battery": os.path.basename(bat), "plugged": plug, "charging": charging,
            "capacity": cap if cap_ok else None, "voltage_uV": uv if uv_ok else None,
            "temp_dC": temp if temp_ok else None, "flow_mA": None if flow_ma is None else round(flow_ma, 1),
            "status": status, "limit": limit, "once": once, "limit_state": limit_state,
            "kernel_blind": bool(kernel_blind), "faults": faults}


def _find_user_buses():
    out = []
    for bus in sorted(glob.glob(BUSES)):
        parts = bus.split("/")
        try:
            uid = int(parts[-2])
        except (IndexError, ValueError):
            continue
        if uid >= 1000:
            out.append((uid, bus))
    return out


def _run_as_user(uid, bus, *cmd):
    if os.geteuid() == 0:
        gid = pwd.getpwuid(uid).pw_gid
        argv = ["setpriv", "--reuid=%d" % uid, "--regid=%d" % gid, "--clear-groups",
                "env", "DBUS_SESSION_BUS_ADDRESS=unix:path=" + bus, *cmd]
    else:
        argv = ["env", "DBUS_SESSION_BUS_ADDRESS=unix:path=" + bus, *cmd]
    return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)


def _service_key(uid, bus):
    try:
        who = _run_as_user(uid, bus, "busctl", "--user", "call", "org.freedesktop.DBus",
                           "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner",
                           "s", "org.freedesktop.Notifications")
        if who.returncode != 0:
            return None
        return [bus, os.stat(bus).st_ino, who.stdout.strip()]
    except (OSError, KeyError, subprocess.TimeoutExpired):
        return None


def _session_targets():
    if os.geteuid() != 0 and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        addr = os.environ["DBUS_SESSION_BUS_ADDRESS"]
        bus = addr[len("unix:path="):] if addr.startswith("unix:path=") else ""
        return [(os.geteuid(), bus, addr)]
    return [(uid, bus, "unix:path=" + bus) for uid, bus in _find_user_buses()]


def send_notice(kind, body, old_record=None, title=None):
    """Send a critical desktop notice to the active user session. Returns (ok, new_record)."""
    title = title or TITLES[kind]
    if "OMB_WARN_NOTICES" in os.environ:
        with open(os.environ["OMB_WARN_NOTICES"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "title": title, "body": body}) + "\n")
        return True, {"service": ["mock", 0, kind], "id": "1"}

    for uid, bus, addr in _session_targets():
        try:
            service = _service_key(uid, bus) if bus else None
            old_id = None
            if service and isinstance(old_record, dict) and old_record.get("service") == service:
                cand = str(old_record.get("id", ""))
                if cand.isdigit():
                    old_id = cand
            # No -a flag: app_name stays "notify-send", which lets critical alerts through DND and on the lock screen.
            # -r replaces the previous card for the same fault; x-omamobile-alert marks it as news for notify-feedback.
            cmd = ["notify-send", "-p", *(["-r", old_id] if old_id else []),
                   "-h", "boolean:x-omamobile-alert:true", "-u", "critical", title, body]
            if os.geteuid() == 0:
                r = _run_as_user(uid, bus, *cmd)
            else:
                r = subprocess.run(["env", "DBUS_SESSION_BUS_ADDRESS=" + addr, *cmd],
                                   stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
        except (OSError, KeyError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0:
            nid = r.stdout.strip()
            rec = {"service": service, "id": nid} if service and nid.isdigit() else None
            return True, rec
    return False, old_record


def dismiss_card(kind):
    """The shell keeps a card on screen after its sender has closed it (CloseNotification), so ask the shell to take it away."""
    done = False
    for uid, bus, _addr in _session_targets():
        cmd = ["env", "XDG_RUNTIME_DIR=/run/user/%d" % uid, "OMARCHY_PATH=" + OMARCHY_PATH,
               "omarchy-shell", "-q", "notifications", "dismiss", TITLES[kind]]
        try:
            r = _run_as_user(uid, bus, *cmd) if os.geteuid() == 0 else subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            done = r.returncode == 0 or done
        except (OSError, KeyError, subprocess.TimeoutExpired):
            continue
    return done


def card_keys(store, title):
    """The keys under which the shell's notice files hold cards of this title."""
    keys = []
    for name in ("live.json", "history.json"):
        try:
            with open(os.path.join(store, name), encoding="utf-8") as f:
                todo = [json.load(f)]
        except (OSError, ValueError):
            continue
        while todo:
            x = todo.pop()
            if isinstance(x, dict) and x.get("summary") == title and isinstance(x.get("key"), str):
                keys.append(x["key"])
            else:
                todo.extend(x.values() if isinstance(x, dict) else x if isinstance(x, list) else ())
    return sorted(set(keys))


def forget_cards(kind, settle=1.0):
    """A dismissed card stays in the shell's history, which the lock screen shows: have the shell forget it."""
    time.sleep(settle)          # the shell writes its files a moment after a change
    for uid, bus, _addr in _session_targets():
        try:
            store = os.path.join(pwd.getpwuid(uid).pw_dir, ".local/state/omarchy/notifications")
        except KeyError:
            continue
        for key in card_keys(store, TITLES[kind]):
            cmd = ["env", "XDG_RUNTIME_DIR=/run/user/%d" % uid, "OMARCHY_PATH=" + OMARCHY_PATH,
                   "omarchy-shell", "-q", "notifications", "forget", key]
            try:
                _run_as_user(uid, bus, *cmd) if os.geteuid() == 0 else subprocess.run(
                    cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5)
            except (OSError, KeyError, subprocess.TimeoutExpired):
                continue


def close_notice(kind, old_record):
    """Take our card away, from the screen and from what the shell remembers."""
    done = _close_live(kind, old_record)
    if "OMB_WARN_NOTICES" not in os.environ and isinstance(old_record, dict):
        forget_cards(kind)
    return done


def _close_live(kind, old_record):
    """Dismiss our previously shown notification if the same notification service is still running."""
    if "OMB_WARN_NOTICES" in os.environ:
        with open(os.environ["OMB_WARN_NOTICES"], "a", encoding="utf-8") as f:
            f.write(json.dumps({"kind": kind, "closed": True}) + "\n")
        return True
    if not isinstance(old_record, dict):
        return False
    # first: this also works after a restart of the shell, which brings the card back under another id
    dismissed = dismiss_card(kind)
    service = old_record.get("service")
    nid = str(old_record.get("id", ""))
    if not service or not nid.isdigit():
        return dismissed
    for uid, bus, addr in _session_targets():
        try:
            if bus:
                cur = _service_key(uid, bus)
                if cur != service:
                    continue
                cmd = ["busctl", "--user", "call", "org.freedesktop.Notifications",
                       "/org/freedesktop/Notifications", "org.freedesktop.Notifications",
                       "CloseNotification", "u", nid]
                r = _run_as_user(uid, bus, *cmd) if os.geteuid() == 0 else subprocess.run(
                    ["env", "DBUS_SESSION_BUS_ADDRESS=" + addr, *cmd],
                    stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5,
                )
                if r.returncode == 0:
                    return True
        except (OSError, KeyError, subprocess.TimeoutExpired):
            continue
    return dismissed


class BatteryWarn:
    """Debounced, rate-limited, quiet-hours-aware fault notifier with state persistence."""

    def __init__(self, run_dir, repeat_s=NOTICE_GAP):
        self.run_dir = run_dir
        self.path = os.path.join(run_dir, "warn.json")
        self.repeat_s = repeat_s
        self.kernel_checked_mono = -KERNEL_LOG_CHECK_S
        self.kernel_blind = False
        self.items = {k: {"bad": 0, "good": 0, "active": False, "last_sent": None,
                          "deferred": False, "notice": None, "msg": None} for k in KINDS}
        self.load()

    def load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
            raw = data.get("items") or {}
            for k in KINDS:
                if isinstance(raw.get(k), dict):
                    s = self.items[k]
                    for field in ("bad", "good", "active", "last_sent", "deferred", "notice", "msg"):
                        if field in raw[k]:
                            s[field] = raw[k][field]
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def save(self):
        try:
            os.makedirs(self.run_dir, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"schema": SCHEMA, "items": self.items}, f, separators=(",", ":"))
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
        except OSError:
            pass

    def kernel_blind_cached(self, plugged, mono=None, check_fn=None):
        """Query kernel log only when plugged in (or OMB_KERNEL_LOG set), at most every KERNEL_LOG_CHECK_S."""
        if not plugged:
            self.kernel_blind = False
            return False
        now = time.monotonic() if mono is None else mono
        force = "OMB_KERNEL_LOG" in os.environ
        if force or now - self.kernel_checked_mono >= KERNEL_LOG_CHECK_S:
            self.kernel_checked_mono = now
            self.kernel_blind = bool((check_fn or check_kernel_blind)())
        return self.kernel_blind

    def step(self, health, wall_s, send_fn=None, close_fn=None, save_state=True):
        """Advance state machine by one reading. Returns list of event tuples."""
        sender = send_fn or send_notice
        closer = close_fn or close_notice
        faults = health.get("faults") or {}
        quiet = in_quiet_hours(wall_s)
        events = []
        changed = False

        for kind in KINDS:
            s = self.items[kind]
            msg = faults.get(kind)
            if msg:
                s["bad"] += 1
                s["good"] = 0
                s["msg"] = msg
                changed = True
                if not s["active"] and s["bad"] >= BAD_READS:
                    s["active"] = True
                if s["active"]:
                    due = s["last_sent"] is None or (wall_s - s["last_sent"]) >= self.repeat_s or s["deferred"]
                    if quiet:
                        if due and not s["deferred"]:
                            s["deferred"] = True
                            events.append(("deferred", kind, msg))
                    elif due:
                        ok, rec = sender(kind, msg, s["notice"])
                        if ok:
                            s["last_sent"] = wall_s
                            s["deferred"] = False
                            s["notice"] = rec
                            events.append(("sent", kind, msg))
                        else:
                            events.append(("send_failed", kind, msg))
            else:
                if s["bad"] or s["good"] or s["active"] or s["deferred"] or s["notice"]:
                    changed = True
                s["bad"] = 0
                if s["active"]:
                    s["good"] += 1
                    if s["good"] >= GOOD_READS:
                        if s["notice"] is not None:
                            closer(kind, s["notice"])
                        s["active"] = False
                        s["good"] = 0
                        s["last_sent"] = None
                        s["deferred"] = False
                        s["notice"] = None
                        s["msg"] = None
                        events.append(("cleared", kind, ""))
                else:
                    s["good"] = 0
                    s["msg"] = None

        if save_state and changed:
            self.save()
        return events

    def clear_all(self, close_fn=None):
        closer = close_fn or close_notice
        closed = []
        for kind in KINDS:
            s = self.items[kind]
            if s["notice"] is not None:
                if closer(kind, s["notice"]):
                    closed.append(kind)
            self.items[kind] = {"bad": 0, "good": 0, "active": False, "last_sent": None,
                                "deferred": False, "notice": None, "msg": None}
        try:
            os.unlink(self.path)
        except OSError:
            pass
        return closed

    def status(self):
        return {"schema": SCHEMA, "items": {k: dict(v) for k, v in self.items.items()}}
