#!/usr/bin/env python3
"""Checks that fades take the configured time, however short the loop passes are."""

import sys
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# only Color is needed, the tests must not touch the LED strip
with patch.dict(sys.modules, {"rpi_ws281x": SimpleNamespace(Color=lambda red, green, blue: 0)}):
    from lib.led_effects_processor import LEDEffectsProcessor


class FadeDurationTest(unittest.TestCase):
    def fade_duration(self, mode, speed_ms, pass_seconds):
        """Fade one LED and return the seconds until it is off."""
        # plain objects, mocks are slow over thousands of passes on a Pi Zero
        ledstrip = SimpleNamespace(
            keylist=[1000],
            keylist_color=[[255, 255, 255]],
            # released in Fading mode, still held in the modes that fade while held
            keylist_status=[0 if mode == "Fading" else 1],
            keylist_sustained=[0],
            keylist_external_software=[0],
            keylist_guide=[0],
            strip=SimpleNamespace(setPixelColor=lambda n, color: None),
            set_adjacent_colors=lambda *args: None,
        )
        ledsettings = SimpleNamespace(mode=mode, fadingspeed=speed_ms, velocity_speed=speed_ms,
                                      pedal_speed=speed_ms, backlight_brightness_percent=0,
                                      get_backlight_color=lambda color: 0)
        color_mode = SimpleNamespace(ColorUpdate=lambda *args: None)
        menu = SimpleNamespace(screensaver_is_running=False)
        processor = LEDEffectsProcessor(ledstrip, ledsettings, menu, color_mode, 0, 10)

        limit = int(2 * speed_ms / 1000 / pass_seconds)
        for n in range(1, limit + 1):
            processor.process_fade_effects(pass_seconds)
            if ledstrip.keylist[0] <= 0:
                return n * pass_seconds
        self.fail(f"{mode} fade of {speed_ms} ms not finished after twice that time")

    def test_fade_takes_the_configured_time(self):
        for mode in ("Fading", "Velocity", "Pedal"):
            for speed_ms in (1000, 10000):
                for pass_seconds in (0.004, 0.012):
                    with self.subTest(mode=mode, speed_ms=speed_ms, pass_seconds=pass_seconds):
                        duration = self.fade_duration(mode, speed_ms, pass_seconds)
                        self.assertAlmostEqual(duration, speed_ms / 1000, delta=0.03)


if __name__ == "__main__":
    unittest.main()
