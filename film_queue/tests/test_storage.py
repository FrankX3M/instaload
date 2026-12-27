"""Disk policy is tested separately from media fixtures and the host's /tmp."""

import tempfile
import unittest
from unittest.mock import Mock, patch

from engine.core import Config, Problem, connect, remember
from engine.work import prepare, space_info


class StorageTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.cfg = Config(
            folder.name,
            {
                "MAX_INPUT_MB": "160",
                "IMPORT_HISTORY": "0",
                "IG_SESSION": "",
                "IG_USERNAME": "",
                "IG_COOKIES": "",
                "YT_COOKIES": "",
                "RECOGNIZER": "local",
            },
        )
        self.src = "https://www.instagram.com/fixture_films/"
        self.cfg.channels.write_text(self.src + "\n", encoding="utf-8")
        self.db = connect(self.cfg)
        self.addCleanup(self.db.close)
        self.fetch = Mock()

    @patch("engine.work.free_bytes", return_value=559_999_999)
    def test_short_one_byte(self, free):
        remember(self.db, self.src, "https://www.instagram.com/reel/Fixture_001/")
        with self.assertRaisesRegex(Problem, "нужно 560 МБ"):
            prepare(self.cfg, self.db, 1, fetch=self.fetch)
        free.assert_called_once_with(self.cfg.work)
        self.fetch.download.assert_not_called()
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM attempts").fetchone()[0], 0
        )
        self.assertEqual(
            self.db.execute("SELECT state FROM items").fetchone()[0], "new"
        )

    @patch("engine.work.free_bytes", return_value=560_000_000)
    def test_exact_capacity(self, free):
        self.assertIn("нужно 560 МБ", space_info(self.cfg, enforce=True))
        free.assert_called_once_with(self.cfg.work)

    @patch("engine.work.free_bytes", return_value=64_000_000)
    def test_path_and_numbers_in_diagnostic(self, _):
        text = space_info(self.cfg)
        for word in (str(self.cfg.work), "64.00 МБ", "560 МБ", "496 МБ"):
            self.assertIn(word, text)

    @patch("engine.work.free_bytes", return_value=0)
    def test_empty_queue_does_not_need_video_space(self, free):
        prepare(self.cfg, self.db, 1, fetch=self.fetch)
        free.assert_not_called()

    @patch("engine.work.free_bytes", return_value=200_000_000)
    def test_custom_capacity(self, _):
        self.cfg.max_size = 40_000_000
        self.assertIn("нужно 200 МБ", space_info(self.cfg, enforce=True))

    def test_real_path(self):
        self.assertIn(str(self.cfg.work), space_info(self.cfg))
