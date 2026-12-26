#!/usr/bin/env python3
"""Checks that starting an idle animation does not block the caller."""

import sys
import os
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# use the null GPIO driver, the tests must not touch the pins
sys.modules["RPi.GPIO"] = None

from lib import functions  # noqa: E402
from lib.LED_drivers import PixelStrip_Emu  # noqa: E402
from lib.led_animations import get_registry  # noqa: E402


class IdleAnimationStartTest(unittest.TestCase):
    def setUp(self):
        self.menu = SimpleNamespace(
            led_animation_delay=1,
            led_animation="Rainbow",
            is_idle_animation_running=False,
            is_animation_running=False,
            idle_animation_thread=None,
            usersettings=MagicMock(),
        )
        self.menu.usersettings.get_setting_value.return_value = ""
        self.ledsettings = SimpleNamespace(usersettings=MagicMock())
        self.state_manager = MagicMock()
        self.state_manager.is_idle.return_value = True
        self.state_manager.get_state_info.return_value = {"time_since_user": 600}

        self.registry = MagicMock()

        def start_animation(**kwargs):
            # the real registry sets the running flag before it starts the thread
            kwargs["menu"].is_idle_animation_running = True
            return True

        self.registry.start_animation.side_effect = start_animation

    def run_manage_idle_animation(self):
        with patch("lib.led_animations.get_registry", return_value=self.registry), \
                patch.object(functions.time, "sleep") as sleep:
            functions.manage_idle_animation(
                MagicMock(), self.ledsettings, self.menu, MagicMock(), self.state_manager)
        return sleep

    def test_start_does_not_sleep(self):
        sleep = self.run_manage_idle_animation()
        self.registry.start_animation.assert_called_once()
        sleep.assert_not_called()

    def test_second_call_does_not_start_a_second_animation(self):
        self.run_manage_idle_animation()
        self.run_manage_idle_animation()
        self.registry.start_animation.assert_called_once()

    def test_animation_starts_once_while_it_clears_the_running_flag(self):
        # real registry and animation: stop_animations() clears the flag for 0.3s
        registry = get_registry()
        ledstrip = SimpleNamespace(strip=PixelStrip_Emu(10), led_number=10,
                                   keylist=[0] * 10, keylist_status=[0] * 10)
        ledsettings = SimpleNamespace(usersettings=self.menu.usersettings, backlight_stopped=True,
                                      adjacent_mode="Off", led_animation_brightness_percent=50)
        self.addCleanup(self.stop_new_threads, threading.enumerate())
        flag_was_cleared = False
        with patch.object(registry, "start_animation", wraps=registry.start_animation) as start:
            deadline = time.monotonic() + 0.6
            while time.monotonic() < deadline:
                functions.manage_idle_animation(
                    ledstrip, ledsettings, self.menu, MagicMock(), self.state_manager)
                time.sleep(0.02)
                flag_was_cleared |= not self.menu.is_idle_animation_running
        self.assertTrue(flag_was_cleared)
        start.assert_called_once()

    def stop_new_threads(self, threads_before):
        deadline = time.monotonic() + 5
        while set(threading.enumerate()) - set(threads_before) and time.monotonic() < deadline:
            # keep clearing, a starting animation restores the flag
            self.menu.is_idle_animation_running = False
            time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
