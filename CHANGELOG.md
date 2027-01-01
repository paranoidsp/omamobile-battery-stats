# Changelog: battery stats

What changes for someone using the phone, newest first. A version is what `pacman -Q` shows (without the
final `-1`). Features raise the middle number, fixes the last.

## 0.8.4 (unreleased)

- The README no longer points to a repository nobody else can open.

## 0.8.3 (unreleased)

- For two weeks the recorder also notes why the battery drains: the time the phone was awake with its screen off, by the
  reason it did not sleep; what woke it; sleeps that failed, with the driver; how long the chip reached its deepest states;
  the parts that stayed powered; screen time by brightness, the connection used, Wi-Fi power saving, the kind of mobile
  network and the processor's clocks. No names of networks, places or people. Settings > Power & Battery > "Find what
  drains the battery" switches it off, and after two weeks it ends by itself.

## 0.7.3 (unreleased)

- `omamobile-battery timeline` has the measured watts in every step, with the screen on, off and asleep, so that the Battery
  page can show them for any stretch you choose, not only since the last charge.
- Steps of an hour follow the clock of the time zone, also where it is half an hour off: no hour belongs to two days.

## 0.6.9 (unreleased)

- `omamobile-battery cost` says how much processor time the recorder itself took in the last 24 hours, with the screen on
  and off and by release, and fails above 0.4 % of one core with the screen on. Each recorded row names the release.

## 0.6.8 (unreleased)

- The history, which says which apps were used when, is no longer readable by every program account on the phone: its folders
  are open to the system and to the owner only. Settings and the battery pages show it as before.

## 0.6.7 (unreleased)

- The recorder takes less processor time: at each write it read its whole old text history again once that was eight days old.
  It now reads it once and then only what is new.

## 0.6.6 (unreleased)

- A battery notice that no longer holds also leaves the lock screen: the shell is told to forget it, not only to take it away.

## 0.6.5 (unreleased)

- Nothing changes on the phone: a tidy-up in the battery notices that the checks asked for.

## 0.6.4 (unreleased)

- The battery notices are taken off the screen and the lock screen once the fault is gone (they stayed there before). Each fault has its own title.

## 0.6.3 (unreleased)

- A desktop notice appears when the battery level or voltage can't be read, when the battery temperature can't be read (or the charger falls back to slow charging without a temperature), or when the phone keeps charging past its charge limit while plugged in. Notices wait through quiet hours (03:30 to 08:00), repeat at most once an hour, and are dismissed when the condition clears.

## 0.6.2 (unreleased)

- The recorder looks as soon as the screen goes on or off, within 5 seconds instead of up to two minutes. So more of the time counts as clearly idle or clearly in use, and what an app takes while in use no longer counts as background.
- "GPS / location" counts only while the GPS receiver runs. A position from cell towers or Wi-Fi was counted as GPS, for as long as the location service stayed open.

## 0.6.1 (unreleased)

- The idle number no longer contains time in which the screen went on or off. It came out about twice too high that way. Such time still counts for the average. From rows recorded before this version only the ones with the screen off nearly all the time count as idle.
- How long a full battery would last is also there for the average.

## 0.6.0 (unreleased)

- `omamobile-battery power`: how many watts the phone takes, as the battery's gauge measured it: idle (screen off), on average since the last charge, now, and with the screen on, off or asleep; also by day, and the best and worst idle hour. For the Battery page. Time on the cable doesn't count, and where too little was measured it says so instead of a number.
- What sleep takes can only be told from the battery's level: there is a number once 3% went while asleep.
- Wi-Fi, mobile data, Bluetooth and sound count again: the parts stayed at zero when the recorder had started before them, which was nearly always.
- OnePlus 7T: "awake, doing nothing" counts what the phone really takes (210 mA), not the 8 mA of the maker's table. Only new time counts so. The data says for each part whether its number is measured, estimated or the maker's.

## 0.5.4 (unreleased)

- Rows from before 0.4.1 could still show the address of a web app's window in the lists of the Battery and History pages. They count as the browser now, and an old login over SSH shows as "sshd", without addresses. Every number stays.

## 0.5.3 (unreleased)

- Settings > Power & Battery > "Send history to your computer": there only when the phone's profile names a computer that fetches the history. Off, nothing leaves the phone. Apps go by name, a web page always counts as the browser.

## 0.5.2 (unreleased)

- After a fault of the history's database nothing is missing in it any more, also when the phone was restarted meanwhile: what is only in the files is added at the next start. One row that can't be stored no longer holds up the ones after it.
- Deleting the history always stops the recorder first, also one that is about to start again after a crash.

## 0.5.1 (unreleased)

- Screen time per app: how long each app was in front with the screen on. Only its name, never a window's title; nothing at the lock.
- Also kept from now on: memory per app, temperatures, storage, mobile signal.
- `omamobile-battery history day|week|month`: all of it by hour or by day, for the History tab in the system monitor.
- The history is also written to a database, `history.db`, which starts with everything recorded so far. The files stay as they are for now; the database has the same size limit, on its own.
- `omamobile-battery history delete --yes` deletes all of it on this phone; Settings > Power & Battery has a row for it that asks first. What was learned about the battery stays.
- A web app's window counts as the browser in Brave, Edge, Vivaldi and other browsers too, never by its address.

## 0.4.1 (unreleased)

- Web pages opened as an app count as the browser, never by their address; also in what was recorded before. A web app you installed goes by its own name.

## 0.4.0 (unreleased)

- Data use per app: how much each app sent and received over Wi-Fi, mobile data and the VPN (`omamobile-battery network`). Only sums; never what or with whom.
- Wake-ups per app: which apps keep taking the processor out of idle, also with the screen off (`omamobile-battery wakeups`).
- Each has a switch in Settings > Power & Battery. Nothing leaves the phone.

## 0.3.0 (unreleased)

- Time left and time to full learn from this phone: how much its battery really holds, how fast it takes the last part of a charge, and how you usually use it. It looks every two days, on the phone itself. New values are only used if they would have been better on charges and days it did not learn from; otherwise the old ones stay.
- `omamobile-battery tune --dry-run` shows what it would change and how far off the estimates are; `sudo omamobile-battery tune --reset` starts again.
- A raised history limit with a typo in it no longer falls back to 50 MB and deletes the rest.

## 0.2.1 (unreleased)

- Time left follows a sudden heavy load, such as maps after a quiet day, within half an hour instead of several hours. Before, it could promise more than twice the time that was left.

## 0.2.0 (unreleased)

- Keeps the battery level over time, with when the screen was on, when the phone slept and when it charged: this is what the new Battery tab in the system monitor draws.
- Finer steps while the screen is on: every 5 minutes instead of 15. The last 7 days stay in full detail, the rest by the hour.
- Every charge is kept with its whole curve: level, current and voltage over time, the charger and the charge limit. `omamobile-battery charges` lists them.
- Notes what it said about time left and time to full, and `omamobile-battery accuracy` compares that with what really happened.
- Charging is no longer counted as use. The kernel sometimes says "Discharging" on the charger; the current now decides.
- History and charges survive a battery that ran flat, a full disk, and a clock that is wrong, however far. Everything is kept until it takes 50 MB; then the oldest 10 MB go. Both sizes, and how often it measures, can be changed (`omamobile-battery config`); a typo can't delete history.
- Shows how long an app used the processor with the screen off.

## 0.1.1 (unreleased)

- New version numbering.
- Background scripts are charged for the short commands they run. Before, that time was shown as "kernel (irq, exited)".

## 0.1.0-2 (2026-12-21)

- Rebuilt from its own repository; nothing changes on the phone.

## 0.1.0-1 (2026-12-19)

- Shows how much battery each app and each part of the phone used, what woke the phone, and how fast it drained.
