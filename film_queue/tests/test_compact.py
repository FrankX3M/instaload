"""Small VPS thresholds and real media pipeline."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from engine.core import Config, Problem, connect, remember
from engine.feeds import Fetch
from engine.work import prepare, space_info
from test_bot import IG, SOURCE, Fake


class Compact(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c = Config(
            tmp.name,
            {
                "STORAGE_MODE": "compact",
                "READY_BUFFER": "15",
                "PREP_BATCH": "3",
                "MAX_INPUT_MB": "160",
                "IMPORT_HISTORY": "0",
                "RECOGNIZER": "local",
            },
        )
        self.c.channels.write_text(IG + "\n")
        self.db = connect(self.c)
        self.addCleanup(self.db.close)
        remember(self.db, IG, SOURCE)
        remember(self.db, IG, "https://instagram.com/p/second_0123/")

    def test_limit(self):
        self.assertEqual(self.c.buffer, 1)
        self.assertEqual(self.c.prep, 1)
        self.assertEqual(self.c.max_size, 160000000)
        with patch("engine.work.free_bytes", return_value=320000000):
            self.assertIn("нужно 320 МБ", space_info(self.c, enforce=True))

    @patch("engine.work.free_bytes", return_value=319999999)
    def test_pause(self, _):
        fetch = Mock()
        with self.assertRaisesRegex(Problem, "не хватает 1 МБ"):
            prepare(self.c, self.db, 1, fetch=fetch)
        fetch.download.assert_not_called()
        self.assertEqual(
            self.db.execute("select count(*) from attempts").fetchone()[0], 0
        )

    @patch("engine.work.free_bytes", return_value=504790000)
    def test_user_capacity_prepare_one(self, _):
        self.assertIn("504.79 МБ", space_info(self.c, enforce=True))
        fetch = Mock(wraps=Fake())
        prepare(self.c, self.db, 5, fetch=fetch)
        prepare(self.c, self.db, 5, fetch=fetch)
        fetch.download.assert_called_once()
        self.assertEqual(
            dict(self.db.execute("select state, count(*) from items group by state")),
            {"new": 1, "ready": 1},
        )
        self.assertEqual(len(list(self.c.work.glob("*.mp4"))), 1)

    @patch("engine.work.free_bytes", side_effect=[504790000, 100000000])
    def test_space_changed(self, _):
        with patch("engine.work.identify") as model:
            prepare(self.c, self.db, 1, fetch=Fake())
        model.assert_not_called()
        self.assertEqual(
            self.db.execute("select count(*) from items where state='new'").fetchone()[
                0
            ],
            2,
        )
        self.assertFalse(list(self.c.work.glob("tmpclip-*")))

    def test_one_format(self):
        row = {
            "code": "yt:0123456789A",
            "url": "https://www.youtube.com/watch?v=0123456789A",
        }
        with patch("engine.feeds.subprocess.run") as run:
            run.return_value.returncode = 0
            (self.c.work / "in.mp4").write_bytes(b"test")
            (self.c.work / "in.info.json").write_text("{}")
            Fetch(self.c).download(row, self.c.work)
            args = run.call_args.args[0]
            self.assertTrue(Path(args[2]).name == "bounded_ytdlp.py")
            self.assertEqual(args[3], "160000000")
            self.assertNotIn("+", args[args.index("-f") + 1])
            self.assertNotIn("--merge-output-format", args)
