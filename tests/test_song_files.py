#!/usr/bin/env python3
"""Deleting or renaming a song must not touch other songs."""

import os
import sys
import tempfile
import unittest

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from lib.song_files import rename_plan, song_files  # noqa: E402

FILES = ["love_main.mid", "love_#ff0000.mid", "love_main.abc", "love_main.zip", "love.musicxml", "love.mid",
         "glove.mid", "lovely_day.mid", "lovely_day_main.mid"]


class SongFilesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = tmp.name
        for name in FILES:
            open(os.path.join(self.folder, name), "w").close()

    def test_grouped_song(self):
        self.assertEqual(song_files("love_main.mid", self.folder),
                         ["love_#ff0000.mid", "love_main.abc", "love_main.mid", "love_main.zip"])

    def test_single_song(self):
        self.assertEqual(song_files("glove.mid", self.folder), ["glove.mid"])

    def test_rename_keeps_the_suffixes(self):
        for new_name in ("new.mid", "new_main.mid"):
            self.assertEqual(rename_plan("love_main.mid", new_name, self.folder),
                             [("love_#ff0000.mid", "new_#ff0000.mid"),
                              ("love_main.abc", "new_main.abc"),
                              ("love_main.mid", "new_main.mid"),
                              ("love_main.zip", "new_main.zip")])

    def test_single_song_takes_the_name_as_typed(self):
        self.assertEqual(rename_plan("glove.mid", "take_main.mid", self.folder),
                         [("glove.mid", "take_main.mid")])


if __name__ == "__main__":
    unittest.main()
