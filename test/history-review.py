#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""Review tests for the part of the recorder that writes to the store. Made-up data."""
import importlib.machinery
import importlib.util
import pathlib
import unittest

BIN = pathlib.Path(__file__).resolve().parent.parent / "bin/omamobile-battery"
loader = importlib.machinery.SourceFileLoader("omb", str(BIN))
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", loader))
loader.exec_module(omb)


class Front(unittest.TestCase):
    def front(self, klass, kind):
        class Labeler:
            def label(self, *_):
                return kind, "login session"
        omb.glob.glob = lambda *_: ["a.sock"]
        omb.hyprctl = lambda _s, ask: {"pid": 7, "class": klass} if b"active" in ask else {"locked": False}
        return omb.in_front(Labeler(), {7: (1, 0, "browser", 0, 1)})

    def test_no_web_address_from_any_browser(self):
        for browser in ("chrome", "chromium", "brave", "msedge", "vivaldi", "thorium"):
            with self.subTest(browser):
                self.assertNotIn("secret.example", self.front(browser + "-secret.example__-Default", "session"))


    def test_ordinary_windows_keep_their_names(self):
        for klass in ("org.chromium.Chromium", "brave-browser", "vivaldi-stable", "google-chrome", "org.gnome.Maps", "foot", "omamobile-settings", "waydroid.org.fdroid.fdroid"):
            with self.subTest(klass):
                self.assertEqual(self.front(klass, "session"), klass)


class Limits(unittest.TestCase):
    def test_a_typo_in_a_raised_limit_deletes_nothing(self):
        """as thin() does for the files: the highest limit until it is put right"""
        got = []

        class Store:
            def rollup(self, r): pass
            def due(self): return True
            def thin(self, limit, remove): got.append(limit)

        class Mods:
            def values(self): return []
            def clear(self): pass
        h = omb.History(dict(omb.DEFAULTS, HISTORY_MAX_MB="400MB"), None)
        h.store, h.mods = Store(), Mods()
        h.rollup({"front": {}})
        self.assertEqual((h.fault, got), ("", [omb.RANGES["HISTORY_MAX_MB"][2] * 1_000_000]))


if __name__ == "__main__":
    unittest.main()
