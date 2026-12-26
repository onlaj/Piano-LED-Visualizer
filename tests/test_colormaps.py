#!/usr/bin/env python3
"""Checks colormaps that were not generated at startup can be looked up."""

import sys
import os
import threading
import unittest
from unittest import mock
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# use the null GPIO driver, the tests must not touch the pins
sys.modules["RPi.GPIO"] = None

import lib.colormaps as cmap  # noqa: E402
from lib.color_mode import ColorMode  # noqa: E402

TIMEOUT_SECONDS = 5


def call_with_timeout(function, *args):
    """Run function in a thread, a deadlock fails the test instead of hanging it."""
    result = []
    thread = threading.Thread(target=lambda: result.append(function(*args)), daemon=True)
    thread.start()
    thread.join(TIMEOUT_SECONDS)
    if thread.is_alive():
        raise AssertionError(f"{function.__name__} did not return within {TIMEOUT_SECONDS}s (deadlock)")
    return result[0]


class LazyColormapTest(unittest.TestCase):
    def setUp(self):
        # a deadlocked thread keeps its lock forever, give every test a fresh one
        lock_patch = mock.patch.object(cmap, "_colormaps_lock", type(cmap._colormaps_lock)())
        lock_patch.start()
        self.addCleanup(lock_patch.stop)
        # like the app at startup in Rainbow mode: only the selected colormap is generated
        dict.clear(cmap.colormaps)
        cmap.generate_colormaps(cmap.gradients, 1.0, ["Rainbow"])

    def test_not_generated_colormap_is_generated_on_lookup(self):
        lut = call_with_timeout(cmap.colormaps.__getitem__, "Pastel")
        self.assertEqual(len(lut), 256)

    def test_gamma_change_regenerates_colormap(self):
        before = list(cmap.colormaps["Rainbow"])
        call_with_timeout(cmap.ensure_colormap_generated, "Rainbow", 2.0)
        self.assertNotEqual(list(cmap.colormaps["Rainbow"]), before)

    def test_multicolor_update_keeps_gamma_for_other_colormaps(self):
        cmap.generate_colormaps(cmap.gradients, 2.2, ["Rainbow"])
        self.addCleanup(cmap.generate_colormaps, cmap.gradients, 1.0, ["Rainbow"])
        cmap.update_multicolor([[20, 108]], [[255, 0, 0]])
        lut = call_with_timeout(cmap.colormaps.__getitem__, "Pastel")
        self.assertEqual(lut, cmap.gradient_to_cmaplut(cmap.gradients["Pastel"], 2.2))

    def test_rainbow_mode_note_on_with_not_generated_colormap(self):
        settings = SimpleNamespace(rainbow_offset=0, rainbow_scale=100, rainbow_timeshift=0,
                                   rainbow_colormap="Pastel")
        mode = ColorMode("Rainbow", settings)
        color = call_with_timeout(mode.NoteOn, None, None, None, 10)
        self.assertEqual(color, cmap.colormaps["Pastel"][10])


if __name__ == "__main__":
    unittest.main()
