#!/usr/bin/env python3
"""Runs the LED auto-align against simulated pianos and strips."""

import sys
import os
import unittest
from types import SimpleNamespace

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# use the null GPIO driver, the tests must not touch the pins
sys.modules["RPi.GPIO"] = None

from lib.functions import get_note_position  # noqa: E402
from lib.led_calibration import LedCalibration, calibrate, plan_sweep  # noqa: E402

KEY_WIDTH = 164.0 / 12  # mm, back of the keys, where the strip sits


class FakePixels:
    def __init__(self, count):
        self.pixels = [0] * count

    def numPixels(self):
        return len(self.pixels)

    def setPixelColor(self, i, color):
        self.pixels[i] = color

    def show(self):
        pass


class FakeLedStrip:
    def __init__(self, led_count, leds_per_meter):
        self.led_number = led_count
        self.leds_per_meter = leds_per_meter
        self.shift = 0
        self.reverse = 0
        self.strip = FakePixels(led_count)

    def change_shift(self, value, fixed_number=False):
        self.shift = value

    def change_reverse(self, value, fixed_number=False):
        self.reverse = value


class FakeUserSettings:
    def __init__(self):
        self.values = {}

    def change_setting_value(self, name, value):
        self.values[name] = value


class Piano:
    """A keyboard with a strip on it; LED 0 sits `overhang` mm past the cable-side edge."""

    def __init__(self, lowest, highest, leds_per_meter, overhang=20, reverse=False, led_count=None):
        self.lowest, self.highest = lowest, highest
        self.width = (highest - lowest + 1) * KEY_WIDTH
        self.pitch = 1000 / leds_per_meter
        self.overhang = overhang
        self.reverse = reverse
        self.led_count = led_count or int((self.width + overhang + 10) / self.pitch) + 1

    def led_x(self, i):
        x = i * self.pitch - self.overhang
        return self.width - x if self.reverse else x

    def key_under(self, i):
        x = self.led_x(i)
        if not 0 <= x < self.width:
            return None
        return self.lowest + int(x // KEY_WIDTH)

    def key_center(self, note):
        return (note - self.lowest + 0.5) * KEY_WIDTH


def run_calibration(piano, leds_per_meter):
    ledstrip = FakeLedStrip(piano.led_count, leds_per_meter)
    ledsettings = SimpleNamespace(note_offsets=[], backlight_stopped=True)
    calibration = LedCalibration(ledstrip, ledsettings, FakeUserSettings())
    calibration.start()
    calibration.on_note(piano.lowest)
    calibration.on_note(piano.highest)
    while calibration.phase == "sweep":
        note = piano.key_under(calibration.queue[calibration.index])
        if note is None:
            calibration.skip()
        else:
            calibration.on_note(note)
    return calibration, ledstrip, ledsettings


class TestLedCalibration(unittest.TestCase):
    def assert_aligned(self, piano, ledstrip, ledsettings):
        for note in range(piano.lowest, piano.highest + 1):
            position = get_note_position(note, ledstrip, ledsettings)
            error = abs(piano.led_x(position) - piano.key_center(note))
            # the lit LED is over the key, at most one LED away from the best one
            self.assertLess(error, KEY_WIDTH / 2, f"note {note}")
            self.assertLess(error, piano.pitch * 1.5, f"note {note}")

    def test_aligns_different_pianos(self):
        for lowest, highest in ((21, 108), (36, 96), (48, 72)):
            for reverse in (False, True):
                with self.subTest(keys=highest - lowest + 1, reverse=reverse):
                    piano = Piano(lowest, highest, 144, overhang=25, reverse=reverse)
                    calibration, ledstrip, ledsettings = run_calibration(piano, 144)
                    self.assertIsNotNone(calibration.result)
                    self.assertEqual(calibration.result["reverse"], int(reverse))
                    self.assertTrue(calibration.apply())
                    self.assertFalse(calibration.active)
                    self.assert_aligned(piano, ledstrip, ledsettings)

    def test_strip_inside_keyboard_edge(self):
        piano = Piano(36, 96, 144, overhang=-5)
        calibration, ledstrip, ledsettings = run_calibration(piano, 144)
        calibration.apply()
        for note in range(40, 97):
            position = get_note_position(note, ledstrip, ledsettings)
            self.assertLess(abs(piano.led_x(position) - piano.key_center(note)), KEY_WIDTH / 2)

    def test_end_key_press_past_keyboard_is_left_out(self):
        piano = Piano(21, 108, 144)
        samples = [(i, piano.key_under(i)) for i in plan_sweep(piano.led_count, 144)
                   if piano.key_under(i) is not None]
        clean = calibrate(samples, 21, 108, piano.led_count, 144)
        # the user pressed the lowest key for an LED 2 cm left of the keyboard
        with_mistake = calibrate([(0, 21)] + samples, 21, 108, piano.led_count, 144)
        self.assertEqual(clean, with_mistake)

    def test_one_stray_skip_does_not_end_the_sweep(self):
        piano = Piano(21, 108, 144)
        calibration = LedCalibration(FakeLedStrip(piano.led_count, 144),
                                     SimpleNamespace(backlight_stopped=True), FakeUserSettings())
        calibration.start()
        calibration.on_note(21)
        calibration.on_note(108)
        while piano.key_under(calibration.queue[calibration.index]) is None:
            calibration.skip()
        calibration.on_note(piano.key_under(calibration.queue[calibration.index]))
        calibration.skip()
        self.assertEqual(calibration.phase, "sweep")
        calibration.skip()
        self.assertEqual(calibration.phase, "done")

    def test_far_end_key_finishes_the_sweep(self):
        piano = Piano(36, 96, 144)
        calibration, _, _ = run_calibration(piano, 144)
        last_led, last_note = calibration.samples[-1]
        self.assertEqual(last_note, 96)
        self.assertLess(last_led, piano.led_count - 1)

    def test_undo(self):
        calibration = LedCalibration(FakeLedStrip(176, 144),
                                     SimpleNamespace(backlight_stopped=True), FakeUserSettings())
        calibration.start()
        calibration.on_note(21)
        calibration.on_note(108)
        calibration.on_note(30)
        calibration.undo()
        self.assertEqual(calibration.samples, [])
        self.assertEqual(calibration.phase, "sweep")
        calibration.undo()
        self.assertEqual(calibration.phase, "highest")

    def test_too_few_presses(self):
        self.assertIsNone(calibrate([(10, 25), (20, 30)], 21, 108, 176, 144))


if __name__ == '__main__':
    unittest.main()
