#!/usr/bin/env python3
"""Checks the Rainbow color mode falls back to a valid colormap."""

import sys
import os
import unittest
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# use the null GPIO driver, the tests must not touch the pins
sys.modules["RPi.GPIO"] = None

import lib.colormaps as cmap  # noqa: E402
from lib.color_mode import ColorMode  # noqa: E402


def rainbow_settings(colormap):
    return SimpleNamespace(
        rainbow_offset=0,
        rainbow_scale=100,
        rainbow_timeshift=0,
        rainbow_colormap=colormap,
    )


class RainbowColormapTest(unittest.TestCase):
    def setUp(self):
        # the app generates colormaps at startup, generate the one the fallback needs
        cmap.update_colormap("Rainbow", 1.0)

    def test_unknown_colormap_falls_back_to_rainbow(self):
        mode = ColorMode("Rainbow", rainbow_settings("NoSuchColormap"))
        self.assertEqual(mode.colormap, "Rainbow")

    def test_unknown_colormap_still_gives_a_color(self):
        mode = ColorMode("Rainbow", rainbow_settings("NoSuchColormap"))
        self.assertEqual(mode.NoteOn(None, None, None, 10), cmap.colormaps["Rainbow"][10])

    def test_known_colormap_is_kept(self):
        mode = ColorMode("Rainbow", rainbow_settings("Rainbow"))
        self.assertEqual(mode.colormap, "Rainbow")


if __name__ == "__main__":
    unittest.main()
