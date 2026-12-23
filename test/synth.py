# SPDX-License-Identifier: MIT
"""Made-up battery history, for tests and for screenshots of the battery page. No real phone's data is in here.

  synth.py STATE_DIR [--days 15] [--end EPOCH] [--ends discharging|charging] [--net] [--store]

Writes STATE_DIR/rollups.jsonl as the daemon would: nights on the charger or asleep, a commute, bursts of use, a
long call, a top-up in the afternoon. The same arguments always give the same file. Prints the last level."""
import json
import os
import random
import sys
import time

CAP = 3800.0
APPS = {                      # name: (kind, share of app energy with the screen on, share with it off)
    "com.anthropic.Claude": ("app", 26, 3), "org.chromium.Chromium": ("app", 20, 2), "YouTube Music": ("app", 8, 22),
    "foot": ("app", 6, 1), "org.gnome.Maps": ("app", 5, 0), "omamessages": ("app", 3, 2), "Discord": ("app", 6, 5),
    "wayland-wm@hyprland.desktop": ("session", 14, 2), "omarchy-shell": ("session", 6, 3), "kernel": ("kernel", 3, 9),
    "kernel (irq, exited)": ("kernel", 3, 10), "gpu (unattributed)": ("system", 5, 0), "tailscaled": ("system-service", 1, 14),
    "ModemManager": ("system-service", 0.5, 4), "systemd-journald": ("system-service", 0.7, 5),
    "NetworkManager": ("system-service", 0.4, 3), "omatel-agent": ("user-service", 0.4, 3),
    "omamobile-sleepd": ("user-service", 0.3, 3), "pipewire": ("user-service", 1.2, 5), "(other)": ("other", 1.5, 4)}
WAKES = [("4080000.remoteproc:glink-edge", 5), ("alarmtimer.0.auto", 4), ("c440000.spmi:pmic@0:rtc@6000", 3),
         ("a600000.usb", 1), ("18800000.wifi", 2)]


def day_plan(rng, dow):
    """[(minutes, screen share, load, plugged)] from midnight to midnight."""
    j = lambda a, b: rng.randint(a, b)  # noqa: E731
    p = [(j(20, 50), .9, .7, 0), (j(60, 100), 0, .05, 1), (j(280, 320), 0, .03, 1), (j(15, 30), .8, .6, 1),
         (j(25, 40), .6, .9, 0), (j(90, 130), .06, .1, 0), (j(15, 35), .95, 1.0, 0), (j(60, 100), .1, .15, 0),
         (j(20, 40), .8, .8, 0), (j(40, 70), 0, .04, 0), (j(30, 55), .9, 1.2, 0)]
    if dow in (1, 4, 5):
        p += [(j(30, 50), .3, .4, 1)]
    p += [(j(80, 120), .1, .12, 0), (j(40, 70), .95, 1.1, 0), (j(50, 80), .15, .2, 0)]
    left = 1440 - sum(x[0] for x in p)
    if left > 0:
        p += [(left, .35, .5, 0)]
    return p


def main(argv):
    out, days, end, ends, net = argv[0], 15, 1_790_000_000, "discharging", "--net" in argv
    store = "--store" in argv
    if "--days" in argv:
        days = int(argv[argv.index("--days") + 1])
    if "--end" in argv:
        end = int(argv[argv.index("--end") + 1])
    if "--ends" in argv:
        ends = argv[argv.index("--ends") + 1]
    rng = random.Random(7)
    lt = time.localtime(end)
    midnight = end - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)
    t = midnight - (days - 1) * 86400
    steps = []
    for d in range(days):
        for mins, scr, load, plug in day_plan(rng, d % 7):
            steps.append([mins * 60, scr, load, plug])
    lvl, plugged, rows = 62.0, 0, []
    for left, scr, load, plug in steps:
        while left > 0 and t < end:
            if ends == "charging" and end - t < 2400:
                plug, scr, load = 1, .1, .1
            dt = min(left, 300 if scr > .5 else 900, end - t)
            if dt < 30:
                t += dt
                break
            left -= dt
            on = dt * min(1.0, scr * rng.uniform(.7, 1.2)) if scr else 0.0
            susp = max(0.0, (dt - on) * rng.uniform(.75, .95)) if load < .3 else 0.0
            awake = dt - susp
            use = load * rng.uniform(.75, 1.3)
            comp = {"screen": on * (85 + 205 * .45), "cpu": awake * 95 * use, "cpu_awake": awake * 8, "suspend": susp * 5,
                    "gpu": on * 95 * use, "wifi": dt * 8 * .6 + awake * 8 * use, "cell": dt * 2 + awake * 22 * use, "bt": dt * 2}
            if load == 1.2:
                comp["audio"] = awake * 37
            comp = {k: v / 3600 for k, v in comp.items() if v}
            est = sum(comp.values())
            meas = est * rng.uniform(1.6, 2.0)
            r = {"v": 1, "t0": int(t), "t1": int(t + dt), "awake_s": round(awake, 1), "susp_s": round(susp, 1),
                 "plug_s": dt if plug else 0.0, "dis_s": 0.0 if plug else dt, "chg_s": 0.0, "chg_mAh": 0.0,
                 "meas": {"int_mAh": 0.0, "cc_mAh": None, "cap_drop": 0}, "events": [], "self_cpu_s": .9}
            c0 = int(lvl)
            ma = -meas * 3600 / dt
            if plug:
                ma = max(120.0, 1700 * min(1.0, (101 - lvl) / 25)) if lvl < 100 else 0.0
                lvl = min(100.0, lvl + ma * dt / 3600 / CAP * 100)
                r["chg_s"], r["chg_mAh"] = (dt, round(ma * dt / 3600, 1)) if ma else (0.0, 0.0)
            else:
                lvl = max(3.0, lvl - meas / CAP * 100)
                r["meas"].update(int_mAh=round(meas * .9, 2), cap_drop=max(0, c0 - int(lvl)))
            c1 = int(lvl)
            if plug != plugged:
                r["events"].append(["plug" if plug else "unplug", int(t), c0])
                plugged = plug
            off = dt - on
            r["scr"] = {"on_s": round(on, 1), "off_s": round(off, 1), "on_mAh": 0, "off_mAh": 0, "on_drop": 0, "off_drop": 0,
                        "bright_s": round(on * .45, 1)}
            fl = (2 if plug else 0) | (4 if r["chg_s"] else 0)
            trk = []
            if on >= 1:
                trk.append([0, int(on), c0, fl | 1, int(ma * 1.2)])
            if off >= 1:
                trk.append([int(on), int(dt - int(on)), c1, fl | (8 if susp > off / 2 else 0), int(ma * .8)])
            r.update(cap0=c0, cap1=c1, trk=trk)
            r["comp"] = {k: round(v, 4) for k, v in comp.items()}
            r["comp_s"] = {"screen": round(on, 1), "cpu": round(awake * use * .8, 1), "gpu": round(on * .4, 1),
                           "cpu_awake": round(awake, 1), "suspend": round(susp, 1)}
            w = {k: (v[1] * on + v[2] * (awake - min(on, awake)) * .5) * rng.uniform(.3, 1.8) for k, v in APPS.items()}
            tot = sum(w.values()) or 1
            e = comp.get("cpu", 0) + comp.get("gpu", 0)
            cpu = r["comp_s"]["cpu"]
            r["apps"] = {k: [APPS[k][0], round(cpu * x / tot, 2), round(on * .3 * x / tot, 2), round(e * x / tot, 4),
                             round(0 if on > dt / 2 else cpu * x / tot, 1)] for k, x in w.items() if x}
            if net:
                r["net"], r["cpuwake"], r["seen"] = {}, {}, [round(awake + susp)] * 2
                for k, m in (("org.chromium.Chromium", 9e4), ("com.anthropic.Claude", 6e3), ("YouTube Music", 3e4),
                             ("Discord", 8e3), ("tailscaled", 900), ("org.gnome.Maps", 2e4)):
                    b = int(m * r["apps"].get(k, [0, 0])[1] * rng.uniform(.4, 1.6)) // 100      # kB
                    home = plug or load < .5
                    r["net"][k] = ["app", b, b // 9, 0, 0, 0, 0] if home else ["app", 0, 0, b, b // 9, 0, 0]
                r["net"]["foot"] = ["app", 0, 0, 0, 0, b // 9, b // 40]          # over the VPN
                for k in r["apps"]:
                    often = {"org.chromium.Chromium": 9, "com.anthropic.Claude": 4, "YouTube Music": 25, "tailscaled": 3}.get(k, .4)
                    n = int(often * (awake - on) * rng.uniform(.5, 1.5))
                    if n:
                        r["cpuwake"][k] = [r["apps"][k][0], n + int(often * 3 * on), n]
            if store:                        # what only the store keeps: time in front, memory, temperatures, storage, signal
                use_ = {k: v for k, v in r["apps"].items() if v[0] == "app"}
                sum_ = sum(v[3] for v in use_.values()) or 1
                r["front"] = {k: round(on * .85 * v[3] / sum_) for k, v in use_.items() if on * v[3] / sum_ > 20}
                hot = 31 + 9 * on / dt + (4 if plug else 0)
                r["more"] = [["mem.app", "app", k, 60 + 14 * i] for i, k in enumerate(use_)] + [
                    ["mem.app_max", "app", k, 90 + 25 * i] for i, k in enumerate(use_)] + [
                    ["temp.max", "part", "Battery", round(hot, 1)], ["temp.max", "part", "Processor", round(hot + 6 + 12 * on / dt, 1)],
                    ["disk.written", "", "", round(8 + on * .09, 1)], ["disk.free", "", "", 61200 - round((t - midnight) / 3000)],
                    ["signal.mobile", "", "", 40 + rng.randint(0, 35)]]
            r["wake"] = {n: [rng.randint(0, k), rng.randint(k, 9), rng.randint(0, 9000 * k), 0] for n, k in WAKES} if susp else {}
            r["susp"] = {"success": max(1, int(susp // 240)) if susp else 0, "fail": rng.randint(0, 9) // 9}
            r["boot"], r["profile"] = "5eed5eed", "made-up phone"
            rows.append(r)
            t += dt
    os.makedirs(out, exist_ok=True)
    with open(os.path.join(out, "rollups.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":")) + "\n")
    if store:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../lib"))
        import modules
        import store as st
        s = st.Store(os.path.join(out, "history.db"))
        s.add_metrics([*modules.Modules.metrics, ("screen", "app.screen_s", "s", "sum", (7, -1, -1))])
        for r in rows:
            s.rollup(dict(r, more=r["more"] + [["app.screen_s", "app", k, v] for k, v in r["front"].items()]))
            if s.due():
                s.thin()
        s.close()
    print(int(lvl))


if __name__ == "__main__":
    main(sys.argv[1:])
