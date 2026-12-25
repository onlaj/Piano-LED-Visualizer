#!/usr/bin/env python3
"""Checks that starting an idle animation does not block the caller."""

import sys
import os
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

# use the null GPIO driver, the tests must not touch the pins
sys.modules["RPi.GPIO"] = None

from lib import functions  # noqa: E402


class IdleAnimationStartTest(unittest.TestCase):
    def setUp(self):
        self.menu = SimpleNamespace(
            led_animation_delay=1,
            led_animation="Rainbow",
            is_idle_animation_running=False,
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


if __name__ == "__main__":
    unittest.main()
