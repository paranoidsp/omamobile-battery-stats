# SPDX-License-Identifier: MIT
"""Watts, as the battery's gauge measured them: idle, on average, and by state. `omamobile-battery power` for the Battery page.

Only time off the cable counts. Awake it is current x voltage at each reading. Asleep nothing can be read: there it is the charge that
was gone after it, from the whole percents once enough of them went, or by a counter where the gauge has one (OnePlus 7 and 7T: no).
Nothing here comes from the estimate of what each part uses; None means that there isn't enough to say it.

A rollup has it as "pw": {"on" (screen on), "off" (screen off, awake), "sleep", "mix": [seconds, mWh, seconds that were measured],
"v": [volts x seconds, seconds]}. "mix" is the time between two readings in which the screen went on or off: it counts for the average,
but it is neither one nor the other, least of all idle. Before 0.6.1 it went to the state it began in. So of those rows only the ones
that were dark as good as all the time count as idle. Rows from before 0.6 have the currents of each stretch; their voltage goes by the
level.
"""
import datetime
import re

SCHEMA = "omamobile-battery-power/1"
STATES = ("on", "off", "sleep", "mix")
IDLE = ("off", "sleep")
DARK = 0.05                                  # a row from before 0.6.1 is idle with the screen on for less of it than this
SCREEN, PLUG, ASLEEP = 1, 2, 8               # flags of a track entry, as in the recorder
LEAST, LEAST_IDLE, LEAST_DROP = 600, 1800, 3   # seconds for a number; for an idle one; percents where only those are known
# volts by level under the load of a phone in use, as measured on the OnePlus 7T
VOLTS = ((0, 3.45), (15, 3.62), (35, 3.71), (45, 3.76), (55, 3.80), (65, 3.85), (75, 3.93), (85, 4.01), (95, 4.14), (100, 4.25))


def volts(level):
    if level is None:
        return 3.85
    for (a, x), (b, y) in zip(VOLTS, VOLTS[1:], strict=False):
        if level <= b:
            return x + (y - x) * max(0, level - a) / (b - a)
    return VOLTS[-1][1]


def measure(w, a, b, on_a, on_b, awake, asleep):
    """The time between two readings of the gauge, off the cable, into window w. a, b: ua, uv, cn (counter, uAh)."""
    pw = w.setdefault("pw", {})
    pw.setdefault("mix", [0.0, 0.0, 0.0])                        # also when there is none: it says that it was looked for
    uv = [x["uv"] for x in (a, b) if x.get("uv")]
    v = sum(uv) / len(uv) / 1e6 if uv else None
    known = v is not None and a.get("ua") is not None and b.get("ua") is not None
    mwh = (abs(a["ua"]) + abs(b["ua"])) / 2000.0 * v * awake / 3600.0 if known else 0.0
    put(pw, "mix" if bool(on_a) != bool(on_b) else "on" if on_a else "off", awake, mwh, awake if known else 0.0)
    if asleep > 0:
        gone = (a["cn"] - b["cn"]) / 1000.0 if a.get("cn") and b.get("cn") else None
        # the counter is set anew now and then: then it says nothing about this time
        sure = known and gone is not None and -20 <= gone <= 60 + 2.0 * (awake + asleep) / 3.6
        put(pw, "sleep", asleep, gone * v - mwh if sure else 0.0, asleep if sure else 0.0)
    if v is not None:
        put(pw, "v", v * (awake + asleep), awake + asleep)


def put(pw, key, *x):
    e = pw.setdefault(key, [0.0] * len(x))
    for i, y in enumerate(x):
        e[i] += y


def merge(into, pw):
    for k, x in pw.items():
        put(into, k, *x)


class Sum:
    """Some time off the cable: seconds, mWh and measured seconds by state, and the percents that went."""

    def __init__(self):
        self.pw, self.drop, self.t0, self.t1 = {}, dict.fromkeys(STATES, 0), None, None

    def add(self, r, part):
        pw, drop = part
        merge(self.pw, pw)
        for k, x in drop.items():
            self.drop[k] += x
        self.t0 = r["t0"] if self.t0 is None else min(self.t0, r["t0"])
        self.t1 = r["t1"] if self.t1 is None else max(self.t1, r["t1"])

    def secs(self, states=STATES):
        return sum(self.pw[k][0] for k in states if k in self.pw)

    def watts(self, full, states=STATES, least=LEAST):
        """None: not enough measured. full: mAh that 100 % are."""
        got = [self.pw[k] for k in states if k in self.pw]
        secs, mwh, known = (sum(x[i] for x in got) for i in range(3))
        if secs < least:
            return None
        if known >= 0.9 * secs:
            return max(0.0, mwh / known * 3.6)
        # asleep without a counter. A share of the awake part alone would say too much
        drop, v = sum(self.drop[k] for k in states), self.pw.get("v")
        if not full or not v or not v[1] or drop < LEAST_DROP:
            return None
        return drop / 100.0 * full * v[0] / v[1] / secs * 3.6

    def out(self, full):
        return {k: {"W": num(self.watts(full, (k,))), "s": round(self.secs((k,)))} for k in STATES}


def num(x):
    return None if x is None else round(x, 3)


def off_cable(r):
    """(pw, percents by state, "is it off the cable at the end?") of a rollup"""
    pw, drop, last, level = {}, {}, r.get("plug_s", 0) <= 0, r.get("cap0")
    for _off, secs, cap, flags, ma in r.get("trk") or ():
        last = not flags & PLUG
        if last:
            k = "on" if flags & SCREEN else "sleep" if flags & ASLEEP else "off"
            v = volts(cap)
            measured = ma is not None and k != "sleep"           # a reading just after sleep isn't what sleep takes
            put(pw, k, secs, abs(ma) * v * secs / 3600.0 if measured else 0.0, secs if measured else 0.0)
            put(pw, "v", v * secs, secs)
            if cap is not None and level is not None and level > cap:
                drop[k] = drop.get(k, 0) + level - cap
        level = cap
    if not r.get("trk") and last:                                # from before 0.2.0
        scr, v = r.get("scr", {}), volts(None)
        if r.get("susp_s", 0) < 1:
            for k in ("on", "off"):
                if scr.get(k + "_s", 0) > 0:
                    put(pw, k, scr[k + "_s"], scr.get(k + "_mAh", 0) * v, scr[k + "_s"])
                    drop[k] = scr.get(k + "_drop", 0)
            put(pw, "v", v * r.get("awake_s", 0), r.get("awake_s", 0))
    pw = dict(r.get("pw") or pw)
    if "mix" not in pw and r.get("scr", {}).get("on_s", 0) > DARK * (r.get("awake_s", 0) + r.get("susp_s", 0)):
        for x in (pw, drop):
            if "off" in x:
                x["mix"] = x.pop("off")
    return pw, drop, last


def step(rows):
    """What the Battery page adds up for any stretch: {state: [seconds, mWh, seconds measured, percents], "v": [volts x seconds, seconds]}.
    Sums, not watts: an average of averages would be wrong. A state can have
    mWh without seconds: energy booked to another one before. {}: on the cable all the time."""
    x = Sum()
    for r in rows:
        pw, drop, _off = off_cable(r)
        x.add(r, (pw, drop))
    out = {k: [round(x.pw[k][0]), round(x.pw[k][1], 1), round(x.pw[k][2]), x.drop[k]] for k in STATES if any(x.pw.get(k, ())) or x.drop[k]}
    if out and x.pw.get("v"):
        out["v"] = [round(y, 1) for y in x.pw["v"]]
    return out


def releases(path):
    """[(time, "1.2.9")] from pacman's log: what the phone ran. The package only names the release."""
    out = []
    try:
        with open(path, errors="replace") as f:
            for line in f:
                m = "-release (" in line and re.match(
                    r"\[(\S+)\] \[ALPM\] (?:installed|upgraded|downgraded) omamobile-\S*release \((?:\S+ -> )?([0-9][0-9.]*)-", line)
                if m:
                    out.append((datetime.datetime.strptime(m[1], "%Y-%m-%dT%H:%M:%S%z").timestamp(), m[2]))
    except (OSError, ValueError):
        pass
    return out


def cost(rows):
    """The recorder's own processor time in rollups: [(state, release, self_cpu_s, awake seconds)].
    A row counts as "on" or "off" if the screen was that for nine tenths of its time awake, else as "mixed": its CPU time
    isn't split by the screen. release: None for a row that has none."""
    out = []
    for r in rows:
        awake, cpu = r.get("awake_s", 0), r.get("self_cpu_s")
        if awake <= 0 or cpu is None:
            continue
        on = r.get("scr", {}).get("on_s", 0) / awake
        out.append(("on" if on >= 0.9 else "off" if on <= 0.1 else "mixed", r.get("release"), cpu, awake))
    return out


def day_of(t):
    return int(datetime.datetime.combine(datetime.date.fromtimestamp(t), datetime.time()).timestamp())


def power(rows, now, full, names=(), days=30):
    """rows in order of time; full: mAh of 100 %; names: releases()"""
    runs, by_day, by_hour, fresh = [], {}, {}, True
    for r in rows:
        if not 1.7e9 < r.get("t1", 0) <= now + 300 or r["t1"] <= r.get("t0", 0):
            continue
        # a window that began before the clock was right
        r = dict(r, t0=max(r["t0"], int(r["t1"] - r.get("awake_s", 0) - r.get("susp_s", 0) - 60)))
        pw, drop, off = off_cable(r)
        if r.get("plug_s", 0) > 0:
            fresh = True                                         # what follows is another time on battery
        if any(k in pw for k in STATES):
            if fresh:
                runs.append(Sum())
                fresh = not off
            runs[-1].add(r, (pw, drop))
            for table, key in ((by_day, day_of(r["t1"] - 1)), (by_hour, (r["t1"] - 1) // 3600)):
                table.setdefault(key, Sum()).add(r, (pw, drop))
    def lasts(x, w):
        """hours that 100 % are at w watts"""
        v = x.pw["v"][0] / x.pw["v"][1] if x.pw.get("v") else volts(None)
        return round(full * v / 1000.0 / w, 1) if full and w else None

    since = next((x for x in reversed(runs) if x.secs() >= LEAST), None)
    out = {"schema": SCHEMA, "generated": int(now), "since": None, "idle": None, "best": None, "worst": None, "days": []}
    if since:
        out["since"] = dict(since.out(full), W=num(since.watts(full)), s=round(since.secs()), t0=since.t0, t1=since.t1,
                            running=since is runs[-1] and not fresh,
                            lasts_h=lasts(since, since.watts(full)))
    for kind, x in [("since", since)] * bool(since) + [("day", by_day[d]) for d in sorted(by_day, reverse=True)]:
        w = x.watts(full, IDLE, LEAST_IDLE)
        if w is not None:
            out["idle"] = {"W": num(w), "s": round(x.secs(IDLE)), "t0": x.t0, "t1": x.t1, "of": kind,
                           "lasts_h": lasts(x, w)}
            break
    hours = [(x.watts(full, IDLE, LEAST_IDLE), h * 3600, round(x.secs(IDLE))) for h, x in by_hour.items()]
    hours = sorted(x for x in hours if x[0] is not None)
    if len(hours) > 1:
        out["best"], out["worst"] = ({"W": num(w), "t0": t, "s": s} for w, t, s in (hours[0], hours[-1]))
    for d in sorted(by_day):
        if d < day_of(now) - (days - 1) * 86400 - 7200:
            continue
        x = by_day[d]
        end = day_of(d + 90000)
        ran = [n for i, (t, n) in enumerate(names) if t < end and (i + 1 == len(names) or names[i + 1][0] > d)]
        out["days"].append({"t0": d, "idle": num(x.watts(full, IDLE, LEAST_IDLE)), "avg": num(x.watts(full, least=LEAST_IDLE)),
                            "idle_s": round(x.secs(IDLE)), "s": round(x.secs()), "releases": list(dict.fromkeys(ran))})
    return out
