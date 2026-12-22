# Changelog: battery stats

What changes for someone using the phone, newest first. A version is what `pacman -Q` shows (without the
final `-1`). Features raise the middle number, fixes the last.

## 0.2.0 (unreleased)

- Keeps the battery level over time, with when the screen was on, when the phone slept and when it charged: this is what the new Battery tab in the system monitor draws.
- Finer steps while the screen is on: every 5 minutes instead of 15. A year of history stays on the phone, the last 7 days in full detail and the rest by the hour.
- Every charge is kept for a year with its whole curve: level, current and voltage over time, the charger and the charge limit. `omamobile-battery charges` lists them.
- Notes what it said about time left and time to full, and `omamobile-battery accuracy` compares that with what really happened.
- Charging is no longer counted as use. The kernel sometimes says "Discharging" on the charger; the current now decides.
- History and charges survive a battery that ran flat, a full disk, and a clock that is wrong, however far. A year stays at least; only a size limit removes the oldest.
- Shows how long an app used the processor with the screen off.

## 0.1.1 (unreleased)

- New version numbering.
- Background scripts are charged for the short commands they run. Before, that time was shown as "kernel (irq, exited)".

## 0.1.0-2 (2026-12-21)

- Rebuilt from its own repository; nothing changes on the phone.

## 0.1.0-1 (2026-12-19)

- Shows how much battery each app and each part of the phone used, what woke the phone, and how fast it drained.
