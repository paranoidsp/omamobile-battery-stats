# SPDX-License-Identifier: MIT
# Android-style battery usage stats for phones: per-app and per-component energy
# from a power profile (converted from the stock Android power_profile.xml),
# fuel-gauge comparison, kernel wakeup sources. RAM-first, low overhead.
# Device-agnostic; per-device profiles in share/profiles keyed by DT compatible.
pkgname=omamobile-battery-stats
pkgver=$(cat "${startdir:-.}/version")
pkgrel=1
pkgdesc="Omamobile battery stats: per-app/per-component energy (Android BatteryStats model), wakeups, drain rates"
arch=(any)
url="https://github.com/paranoidsp/omamobile-battery-stats"
license=(MIT)
depends=(python sqlite systemd)
optdepends=('e2fsprogs: profile extract from stock Android partitions (debugfs, read-only)')
backup=(etc/omamobile/battery-stats.conf)
install=omamobile-battery-stats.install

check() {
  "$startdir/test/all"
}

package() {
  "$startdir/install" "$pkgdir"
}
