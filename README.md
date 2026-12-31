<!-- SPDX-License-Identifier: MIT -->
# omamobile-battery-stats

Android-style battery usage for a Linux phone. It shows which apps and which parts of the phone used the battery, how fast it drains with the screen on and off, and which kernel wakeup sources woke it. Android's `BatteryStats` and `power_profile.xml` are the model, and the stock Android power profile can be reused as-is.

It is device-agnostic. Per-device power profiles live in `share/profiles/<dt-compatible>.json`. Device packages can drop their own in `/usr/lib/omamobile/battery-stats.d/<dt-compatible>.json`, and `/etc/omamobile/battery-stats/profile.json` overrides both.

**Status: testing, community package (paranoidsp).** Written for the OnePlus 7 (`oneplus,guacamoleb`) and 7T (`oneplus,hotdogb`), SM8150. The offline tests pass on x86. The sampler was timed read-only on both phones. The package itself is not installed on a phone yet. Written with an AI assistant; a human `Signed-off-by` from the owner is pending. Design notes and accuracy limits are in `docs/decisions/2026-12-19-battery-stats.md` in [paranoidsp/mobile-os](https://github.com/paranoidsp/mobile-os).

## What it measures

| Part | Source | Energy model (mA from the power profile) |
| --- | --- | --- |
| CPU, per app | `/proc/<pid>/stat` CPU ticks, and the CPU each process last ran on; `/proc/stat` busy time per core; cpufreq `stats/time_in_state` per policy | busy core-seconds per cluster x the mean `cpu.core_power.clusterN` at that cluster's frequency mix, plus `cpu.cluster_power`/`cpu.active` where the profile has them. Each cluster's energy is split over processes by their ticks on it. What is left over (irq time, processes that exited between samples) is `kernel (irq, exited)`. |
| Apps | cgroup v2 path: `app-<launcher>-<id>@<x>.service` / `app-...-<n>.scope` (uwsm, systemd-run) -> the app id; system and user services by unit name; kernel threads -> `kernel`. Chromium `--app=URL` -> `web:<host>` for every process in that app's cgroup. Hyprland clients (socket `j/clients`, once per rollup) name processes that sit in a generic session cgroup. | |
| GPU, per app | devfreq `trans_stat` (frequency mix) and GPU runtime-PM `runtime_active_time`. Per process: DRM fdinfo `drm-engine-*` ns, read only for processes found holding `/dev/dri/*`. | GPU active s x `omamobile.gpu.active` scaled by frequency (or `omamobile.gpu.speeds`/`.power` arrays). Android 11 profiles have no GPU entry, so the shipped number is an estimate. |
| Screen | backlight `bl_power`, `actual_brightness`/`max_brightness` | on-time x (`screen.on` + `screen.full` x brightness) |
| Wi-Fi, mobile network | `/sys/class/net/<if>/statistics` (`wlan*`; `rmnet_data*`, `qmapmux*`, `wwan*`, `rmnet_ipa*`), operstate, modem remoteproc state | `wifi.on` / `radio.on` (middle signal bin) while up, plus `*.active` x (tail + bytes / throughput) after traffic |
| Bluetooth, GPS, audio, flashlight | rfkill + `hci*`; a `geoclue`/`gpsd` process running; `/proc/asound/*/pcm*p/sub*/status` RUNNING; `leds/*flash*|*torch*` brightness | `bluetooth.on`, `gps.on`, `dsp.audio`, `camera.flashlight` x on-time |
| Awake / suspended | `CLOCK_BOOTTIME` - `CLOCK_MONOTONIC` = time suspended | awake x `cpu.awake` (legacy) / `cpu.idle`; suspended x `cpu.idle` (legacy) / `cpu.suspend` |
| Network, per app | two small eBPF programs on the root cgroup (`cgroup_skb`, in and out) add up `skb->len` per cgroup and interface, so app names are those of the CPU row | the radio's `*.active` mA are shared out by bytes |
| Wake-ups, per app | an eBPF program on the `sched_switch` tracepoint counts, per cgroup, how often its task was the first to run on a core that was idle | none: a count, not an energy |
| Kernel wakelocks | `/sys/class/wakeup/*` (`wakeup_count`, `active_count`, `total_time_ms`, `prevent_suspend_time_ms`), `/sys/power/suspend_stats` | deltas per rollup |
| Measured | fuel gauge `charge_counter` if present, else `current_now` integrated while awake (the suspended part uses the profile), and capacity % x `battery.capacity` over longer windows | "unaccounted" = measured - estimated |

## Overhead and disk writes

- **RAM-first.** Each sample updates an in-memory window. A copy of the window goes to `/run/omamobile-battery-stats/current.json` (tmpfs), so the CLI sees the last minutes. The disk gets **one compact JSON line** (under 1-2 KB) in `/var/lib/mobile-os/battery-stats/rollups.jsonl` every `ROLLUP_INTERVAL` (900 s; `ROLLUP_INTERVAL_SCREEN_ON`, 300 s, while the screen is on). It also writes one on plug/unplug, before suspend (at most once per `SUSPEND_FLUSH_MIN_GAP`, 300 s, via the `system-sleep` hook), and at shutdown. That is about 150-300 KB a day. After 7 days it is merged into steps of an hour in `history.jsonl`, and those into days in `days.jsonl`, which makes a year quick to read. Every time on the cable is one line in `charges.jsonl` with its whole curve. Everything is kept until all files together reach 50 MB (`HISTORY_MAX_MB`); then the oldest 10 MB (`HISTORY_PRUNE_MB`) of hours and days go, and nothing else is ever deleted (a made-up year is about 28 MB with network use and wake-ups per app, 24 MB without). Never by date: one row recorded with a wrong clock would make everything else look too old. Files are appended to or replaced whole, and hours on their way into the history are in `moving.json`, so a power cut costs at most the last few minutes (15 minutes of a running charge); on a full disk the daemon goes on and writes when there is room.
- **Predictions are checked.** The daemon notes what it says about time left and time to full (`predictions.jsonl`, every 10 minutes at most), and `omamobile-battery accuracy` compares that with what happened.
- **CPU.** One sample costs about 28-31 ms of CPU on the phones (~360 processes, timed read-only on both on 2026-12-19). That is about **0.10-0.11% of one core** at 30 s with the screen on, and **0.03%** at 120 s with it off. The daemon also records its own CPU time in each rollup (`omamobile-battery status`).
- **No wakelock.** The daemon sleeps on `CLOCK_MONOTONIC`, so it never wakes a suspended phone. After resume it accounts the suspended time from the clocks.

## Network use and wake-ups per app

**What is counted.** Per app: bytes in and out, apart for Wi-Fi, mobile data and "other" (VPN, cable), and how often it took a processor core out of idle, apart for the screen being off. `omamobile-battery network` and `omamobile-battery wakeups` show it.

**What is not.** No contents, no addresses, no times of single packets: the kernel programs keep only sums. Pages of the web count for the browser, never by their address. Of a service with an instance (`name@instance.service`) only the name is kept (and a desktop file's, as in `wayland-wm@hyprland.desktop`), because systemd can put addresses there. The recorder sends nothing anywhere; the counts lie next to the rest of the history on this phone. A computer of your own can fetch the history, if the phone's profile names one (`TO=` and `SEND=on` in `/etc/omamobile/history-export.conf`); the switch for it is Settings > Power & Battery > "Send history to your computer", or `sudo omamobile-battery config send off`. Whatever fetches it must ask `omamobile-battery config send` or read both files first.

- What stays inside the phone (`lo`) doesn't count.
- Data through a VPN shows twice on purpose: as "other" for the app, and as Wi-Fi or mobile for the VPN's own service (`tailscaled`), which is what really left the phone. Only the latter uses the radio's power.
- Android apps (Waydroid) have a network of their own; they count for the way out the phone uses at that moment, as `Android app <uid>`. Forwarded packets that belong to no process aren't counted.
- What lived and ended between two samples is `(ended)`. A row keeps the 20 largest (11 in rows older than 7 days), the rest is `(other)`.
- A core that wakes to handle an interrupt and goes back to sleep without running a task isn't in the count, and a wake-up is not an exit from suspend: for those see the wakelocks below it.

**Switching it off.** Settings > Power & Battery > "Data use per app" and "Wake-ups per app", or `sudo omamobile-battery config set network_per_app off` (`wakeups_per_app`). The recorder then takes its programs out of the kernel within one sample. They are also gone whenever it isn't running, however it ended.

**What it costs.** The network programs run once per packet, the other one at every task switch. Neither ever wakes the phone. To measure it: `sudo sysctl kernel.bpf_stats_enabled=1`, use the phone, `omamobile-battery status` (runs and ns each), then set it back to 0. `sudo python3 -I /path/to/test/kernel.py` tests the counters on a real kernel. Needs `CONFIG_CGROUP_BPF` and `CONFIG_BPF_EVENTS`; without them the recorder runs on and `status` says so. A fault in one of the counters switches that one off, is written to the journal once, and touches nothing else; off and on in Settings starts it again.

## Why it drains (two weeks)

`lib/detail.py` records what the rest of the history doesn't say, from the first start for two weeks; then it ends by itself. Switch: Settings > Power & Battery > "Find what drains the battery", `DRAIN_DETAIL=` in the config, or `sudo omamobile-battery config set detail off`; switching it on again after the end gives two more weeks. `omamobile-battery status` says until when. It reads only while the recorder samples, so only while the phone is awake, and never wakes it. The rows go to `history.db` only:

| metric | what |
|---|---|
| `why.awake_s` | screen off and awake, by the reason `omamobile-sleepd` logged |
| `why.woke` | what ended a sleep (interrupt name) |
| `why.failed` | failed sleeps: driver, step, error (the kernel keeps only the last one's name) |
| `chip.count`, `chip.s` | `aosd`, `cxsd`, `ddr` and the subprocessors from `qcom_stats`, and the processor clusters powered down; left out where the kernel doesn't have them |
| `dev.on_s`, `dev.seen_s` | devices powered while dark and awake (runtime PM), and the seconds looked at |
| `lit.level_s`, `route.s`, `wifi.ps_s`, `mobile.tech_s`, `clock.MHz` | brightness in quarters, the default route, Wi-Fi power saving, mobile network kind, mean clock |

Not recorded because the kernel offers no number: which rail or clock is on over time (debugfs lists them, but not for how long).

## Commands

```
omamobile-battery                       summary since the last full charge (or all data)
omamobile-battery -H 6                  the last 6 hours
omamobile-battery --since unplug|boot   since unplugged / since this boot
omamobile-battery apps|components|network|wakeups [-n 20]
omamobile-battery sessions              plug / unplug / full events
omamobile-battery now                   reading right now
omamobile-battery <any of the above> --json
omamobile-battery timeline [-H 24] [--bucket 3600] [--before 24] [--use]   JSON for the battery page
omamobile-battery status                daemon, profile, measured overhead
omamobile-battery cost                  the recorder's own CPU, 24 h; exit 1 above 0.4 % of a core, screen on
omamobile-battery accuracy              what it said about time left and time to full, and what happened
omamobile-battery history day           screen time, battery and data by hour and app, as JSON (or week, month: by day)
sudo omamobile-battery history delete --yes   delete everything recorded on this phone, for good
omamobile-battery tune --dry-run        what it would learn from the history now, with the error before and after
sudo omamobile-battery tune [--reset]   learn now; --reset: the package's values again, learning starts anew
omamobile-battery profile               profile in use and where it came from
sudo omamobile-battery profile extract --device -o /etc/omamobile/battery-stats/profile.json
```

`mobile-os-battery` is installed as an alias. Its `now`, `summary`, `sessions` and `procs` subcommands still work.

### JSON (`--json`, schema `omamobile-battery-stats/1`)

This is meant for a quickshell / Omarchy system-monitor page. Every field is plain numbers or strings:

```
{ "schema": "omamobile-battery-stats/1", "version", "generated",
  "window":   { "label", "from", "to", "hours", "rollups" },
  "battery":  { "now": { "capacity", "status", "current_mA", "voltage_V", "temp_C", "plugged", "screen_on", "brightness" },
                "capacity_mAh" },
  "drain":    { "measured_mAh", "measured_how", "estimated_mAh", "unaccounted_mAh", "capacity_drop_pct",
                "pct_per_h": { "screen_on", "screen_off", "all" }, "mA_avg": { "screen_on", "screen_off" },
                "screen_on_s", "screen_off_s", "awake_s", "suspended_s", "plugged_s", "avg_brightness" },
  "components": [ { "id", "label", "mAh", "pct", "active_s" } ],
  "apps":       [ { "id", "label", "kind", "mAh", "pct", "cpu_s", "gpu_s" } ],
  "network":    [ { "id", "kind", "wifi_in_kB", "wifi_out_kB", "mobile_in_kB", "mobile_out_kB", "other_in_kB", "other_out_kB" } ],
  "cpu_wakeups": [ { "id", "kind", "times", "screen_off" } ],
  "wakeups":    [ { "name", "wakeups", "activations", "active_s", "prevent_suspend_s" } ],
  "suspend":  { "success", "fail" }, "events": [ { "event", "time", "capacity" } ],
  "profile":  { "name", "path", "how", "basis": { component: "measured" | "published" | "estimate" } (not in it: the maker's table) }, "collector": { "self_cpu_s", "cpu_pct", "running" } }
```

`pct` is the share of the larger of measured and estimated energy. A rate is `null` until there is enough data for it (30 min for %/h, 10 min for mA).

### Timeline (`omamobile-battery timeline`, schema `omamobile-battery-timeline/1`)

What the Battery tab of the system monitor draws. `-H` is the range, `--bucket` merges rollups into steps of that many seconds, `--before` adds totals for that many hours in front of the range.

```
{ "from", "to", "capacity_mAh", "running", "now": { as in --json, plus "discharging", "flow_mA" (+ = charging) },
  "basis":  as in --json under "profile",
  "level":  [[time, %, sure]],            sure = 0: worked out from plug events (rollups older than 0.2.0)
  "bands":  { "screen" | "sleep" | "charge": [[from, to, sure]] },
  "parts": [id], "apps": [[id, kind]], "wakes": [name], "users": [[id, kind]],      with --use
  "buckets": [ { "t0", "t1", "bat" (share of time on battery), "mAh", "drop", "in" (mAh charged), "on", "awake", "susp", "sok", "sfail",
                 "p": [[part, mAh, s]], "a": [[app, mAh, cpu s, gpu s, cpu s with the screen off]], "w": [[wake, wakeups, activations, ms]],
                 "n": [[user, kB Wi-Fi, kB mobile, kB other]], "c": [[user, wake-ups, with the screen off]],
                 "seen": [s with network counted, s with wake-ups counted],
                 "pw": { "on" | "off" | "sleep" | "mix": [s, mWh, s measured, percents that went], "v": [volts x s, s] } } ],      off the cable, by the gauge; sums, so steps can be added up
  "full_mAh",                             what a full battery gives, as learned
  with --use: no seconds means not measured, not none
  "per_app": [network, wake-ups],         "on", "off", or why it can't; "" = the recorder isn't running
  "before": [[t0, t1, mAh, drop, screen on s]], "events": [[event, time, %]] }
```

Time on the charger isn't battery use: `p` and `a` leave it out; `n` and `c` have it all. The direction comes from the sign of the current, not from the gauge's status, which some kernels get wrong; the driver's sign is learned while no cable is in.

## Power profiles

`share/profiles/oneplus,hotdogb.json` (OnePlus 7T, 3800 mAh) and `oneplus,guacamoleb.json` (OnePlus 7, 3700 mAh) are the stock **OxygenOS 11 `power_profile.xml`**, converted 1:1, with Android's key names kept. Each comes from `/odm/overlay/OdmOverlay-framework-res.apk`, the highest-priority static overlay (1004) that targets `android`, which is the file Android itself used. The two differ only in capacity and in the 7T's extra 2.96 GHz prime-core step (540.04 mA). The only key we added is `omamobile.gpu.active` (450 mA at the top GPU step), and it is an **estimate**. `default.json` is a rough generic fallback.

To extract the profile for another phone:

```sh
# on the phone, read-only (debugfs -c; nothing is mounted or written). Handles physical
# system/vendor/odm partitions and dynamic partitions inside super (LP metadata).
sudo omamobile-battery profile extract --device -o /etc/omamobile/battery-stats/profile.json
# or on a PC, from stock images (payload.bin already unpacked)
omamobile-battery profile extract --image-dir path/to/img --compatible vendor,board -o vendor,board.json
# or from APKs you already have
omamobile-battery profile extract --apk framework-res.apk *Overlay*framework-res*.apk -o out.json
```

## Learning (`tune`)

`omamobile-battery-tune.timer` starts `tune --scheduled` every day; it works every two days, and only with a cable in or above
30 %. It never wakes the phone, and has no network. It learns from the last 90 days:

- `cap_in`, `taper`: what a charge takes, and the most the battery takes from 80, 85, 90, 95 and 98 % on (mA).
- `cap_out`: what the battery gives, against the profile's capacity.
- `usual`, `recent`: the usual drain (% an hour, sleep and screen together), and how much the last three hours count against it.

A third of the charges, and of the days on battery, is never learned from, in no run: those are the test. New values must be at least 5 % less
wrong there, on average and in at least half of the cases. One run moves a value by a fifth at most. If the package's own values
do better, they come back. The usual use can make time left at most 1.5 times what the last three hours alone say, and a heavy last
half hour counts alone. The capacities are kept with the profile's: when that is corrected, they are converted. Too little data (six cases to learn from and three to test; for the drain on battery also at least five and two days), a broken file or another battery gauge: the
package's values. `tuning.json` has the values in use and the ones before, `tuning.jsonl` every run with its error before and after.

## Install (a phone running omamobile)

```sh
# build (arch any: on the phone or any Arch machine; check() runs the offline tests)
makepkg -f
sudo pacman -U omamobile-battery-stats-0.1.0-1-any.pkg.tar.zst   # enables + starts the service
omamobile-battery status        # daemon running, profile oneplus,<board> picked by DT compatible
omamobile-battery now
# after 15+ minutes
omamobile-battery -H 1
```

Older trackers (`battery-care.service` with `mobile-os-battery`, or `omamobile-sm8150-battery.service`) can keep running next to it: they write to `/var/lib/mobile-os/battery/`, and this package writes to `/var/lib/mobile-os/battery-stats/`. Once this one is checked on a phone, disable the old one and point conformance's `battery_tracker.unit` at `omamobile-battery-stats.service`.

## Checking it on a phone

1. Charge to 100%, unplug, and use the phone normally for a few hours, including at least 1 h with the screen off.
2. Run `omamobile-battery --since full`. With `charge_counter` missing (as on SM8150 `qcom-battery`), `measured` comes from capacity % x 3800/3700 mAh once the drop is 3% or more.
3. `unaccounted` should be a modest share of measured, as on Android. If it is large and the screen was off most of the time, check `wakeups` and `suspended_s`: time awake that no process explains points at a wakeup source. If it is large with the screen on, the screen, GPU or modem numbers need measuring. Use `current_now` at a fixed brightness to check the screen, and a GPU load (a WebGL page) with the screen fixed to check `omamobile.gpu.active`.

## Files

```
/usr/bin/omamobile-battery (+ mobile-os-battery alias)
/usr/lib/systemd/system/omamobile-battery-stats.service (enabled by a vendor wants link)
/usr/lib/systemd/system-sleep/omamobile-battery-stats   flush before suspend (rate-limited)
/usr/share/omamobile-battery-stats/profiles/*.json      power profiles by DT compatible
/etc/omamobile/battery-stats.conf                        settings (all optional)
/etc/omamobile/battery-stats.settings.conf               what the Settings app changed (omamobile-battery config get, set, reset)
/etc/omamobile/history-export.conf, history-export.settings.conf  whether a computer of yours may fetch the history: from the profile, and from Settings, which wins
/var/lib/mobile-os/battery-stats/rollups.jsonl          the last 7 days in full detail (0644)
/var/lib/mobile-os/battery-stats/history.jsonl, days.jsonl  a year by the hour, and by the day
/var/lib/mobile-os/battery-stats/history.db               all of it once more, with what lib/modules.py measures and the time each app was in front
/var/lib/mobile-os/battery-stats/charges.jsonl, charge-now.json  every charge, and the running one
/var/lib/mobile-os/battery-stats/predictions.jsonl      what it said about time left and time to full
/var/lib/mobile-os/battery-stats/tuning.json, tuning.jsonl  what it learned, and every run with its error
/usr/lib/systemd/system/omamobile-battery-tune.{service,timer}  learning, every two days
/run/omamobile-battery-stats/current.json               the live RAM window (0644)
```
