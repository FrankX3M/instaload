import datetime as dt
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock, patch

from engine.core import (
    Config,
    Problem,
    Review,
    connect,
    film,
    remember,
    savefilm,
    sources,
)
from engine.post import caption, tick
from engine.vision import validate
from engine.work import prepare, select
from test_bot import IG, Fake, seed_data


class PriorityTests(unittest.TestCase):
    def setUp(self):
        # The synthetic video lasts 0.4 seconds. Use a deterministic 96 MB volume
        # and a 1 MB input ceiling. Real disk thresholds are covered separately.
        space = patch("engine.work.free_bytes", return_value=96_000_000)
        space.start()
        self.addCleanup(space.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.c = Config(
            tmp.name,
            {
                "TELEGRAM_CHAT_ID": "-100111",
                "TELEGRAM_BOT_TOKEN": "1234:" + "x" * 28,
                "PUBLISH_ENABLED": "0",
                "MAX_INPUT_MB": "1",
                "IMPORT_HISTORY": "1",
                "RECOGNIZER": "deepseek",
                "DEEPSEEK_API_KEY": "example",
                "IG_USERNAME": "",
                "IG_COOKIES": "",
                "IG_SESSION": "",
                "YT_COOKIES": "",
                "REVIEW_ALL": "0",
                "TIMEZONE": "Europe/Moscow",
            },
        )
        seed_data(self.c)

    def open(self):
        db = connect(self.c)
        self.addCleanup(db.close)
        return db

    def test_initial(self):
        db = self.open()
        self.assertEqual(
            dict(db.execute("select state,count(*) from items group by state")),
            {"new": 100, "history": 1},
        )
        self.assertEqual(
            db.execute("select title from items where state='history'").fetchone()[0],
            "Пример",
        )
        self.assertEqual(
            [
                x[0]
                for x in db.execute(
                    "select priority from items where priority>0 order by priority"
                )
            ],
            list(range(1, 101)),
        )
        self.assertEqual(
            db.execute(
                "select count(*) from items where source='unattributed'"
            ).fetchone()[0],
            4,
        )
        self.assertEqual(
            db.execute(
                "select count(*) from items where priority>0 and code like 'yt:%'"
            ).fetchone()[0],
            2,
        )

    def test_migrate_old_schema(self):
        (self.c.base / "priority.txt").unlink()
        db = self.open()
        self.assertEqual(
            db.execute("select count(*) from items where state='history'").fetchone()[
                0
            ],
            101,
        )
        with db:
            db.execute("UPDATE items SET state='sent',msg=999 WHERE id=2")
            db.execute("UPDATE items SET state='uncertain' WHERE id=3")
            db.execute("ALTER TABLE items DROP COLUMN priority")
        db.close()
        seed_data(self.c)
        db = self.open()
        self.assertEqual(
            dict(db.execute("select state,count(*) from items group by state")),
            {"new": 98, "history": 1, "sent": 1, "uncertain": 1},
        )
        with db:
            db.execute("update items set state='review', note='hold' where id=1")
        db = self.open()
        self.assertEqual(
            db.execute("select note from items where id=1").fetchone()[0], "hold"
        )
        self.assertEqual(db.execute("select count(*) from items").fetchone()[0], 101)

    def test_precedence(self):
        db = self.open()
        remember(db, IG, "https://instagram.com/p/ABC_12345/", stamp=999)
        first = select(db, self.c, False, sources(self.c))
        self.assertEqual(first["priority"], 1)
        other = db.execute(
            "select id from items where state='new' and priority=0"
        ).fetchone()[0]
        self.c.video(other).write_bytes(b"other")
        self.c.video(first["id"]).write_bytes(b"one")
        with db:
            savefilm(db, other, film("Фильм Б", 2020), "ready")
            savefilm(db, first["id"], film("Фильм А", 2020), "ready")
        self.assertIn("Фильм А", tick(self.c, db, preview=True))
        self.c.env["PUBLISH_ENABLED"] = "1"
        sender = Mock(return_value=("sent", 55, 0))
        tick(self.c, db, dt.datetime(2026, 12, 26, 10, 0, tzinfo=self.c.tz), sender)
        self.assertEqual(sender.call_args.args[1]["priority"], 1)
        db = self.open()
        self.assertEqual(
            db.execute("select msg from items where priority=1").fetchone()[0], 55
        )

    def test_unattributed(self):
        db = self.open()
        with db:
            db.execute(
                "update items set state='skipped' where source!='unattributed' and state='new'"
            )
        row = select(db, self.c, False, sources(self.c))
        self.assertEqual(row["source"], "unattributed")
        self.assertNotIn(
            "unattributed", caption(dict(row, title="Фильм", year=2020), "mixed")
        )

    def test_no_deepseek_no_consumption(self):
        db = self.open()
        self.c.env["DEEPSEEK_API_KEY"] = ""
        mock = Mock()
        prepare(self.c, db, 3, fetch=mock)
        mock.download.assert_not_called()
        self.assertEqual(
            db.execute("select count(*) from items where state='new'").fetchone()[0],
            100,
        )

    @patch("engine.vision.requests.post")
    def test_visual(self, request):
        db = self.open()
        request.return_value.status_code = 200
        request.return_value.json.return_value = {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {
                        "content": '{"title":"Тест","kind":"movie","original":"Test","year":2024,"basis":"visual","confidence":0.99}'
                    },
                }
            ]
        }
        prepare(self.c, db, 1, fetch=Fake())
        self.assertEqual(
            db.execute("select state from items where priority=1").fetchone()[0],
            "ready",
        )
        parts = request.call_args.kwargs["json"]["messages"][1]["content"]
        self.assertTrue(
            parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        )
        self.assertTrue(2 <= len(parts) <= 6)
        self.assertEqual(request.call_args.kwargs["json"]["model"], "deepseek-flash")

    @patch("engine.vision.requests.post")
    def test_billing_fault(self, request):
        db = self.open()
        request.return_value.status_code = 402
        prepare(self.c, db, 2, fetch=Fake())
        self.assertEqual(request.call_count, 1)
        self.assertEqual(
            db.execute("select count(*) from items where state='new'").fetchone()[0],
            100,
        )

    def test_no_weak_guesses(self):
        with self.assertRaises(Review):
            validate(
                {
                    "kind": "movie",
                    "basis": "visual",
                    "confidence": 0.4,
                    "title": "Test",
                    "year": 2000,
                },
                {},
            )

    def test_broken_seed(self):
        (self.c.base / "priority.txt").write_text(
            "https://www.instagram.com/reel/Fixture_001/ |\n"
            "https://www.instagram.com/p/Fixture_001/ |\n"
        )
        with self.assertRaises(Problem):
            self.open()
        db = sqlite3.connect(self.c.db)
        self.addCleanup(db.close)
        self.assertEqual(db.execute("select count(*) from items").fetchone()[0], 0)

    def test_empty_install(self):
        for name in ("channels.txt", "priority.txt", "history.txt"):
            (self.c.base / name).unlink()
        db = self.open()
        self.assertEqual(sources(self.c), {})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM items").fetchone()[0], 0)
        db.close()
        (self.c.base / "priority.txt").write_text(
            "# test\n\nhttps://youtu.be/Fixture_103\n"
        )
        db = self.open()
        self.assertEqual(
            tuple(db.execute("select state, priority from items").fetchone()),
            ("new", 1),
        )

    def test_existing_queue_is_not_replayed(self):
        db = self.open()
        with db:
            db.execute(
                "UPDATE items SET state='ready',bot_caption='ready text' WHERE priority=1"
            )
            db.execute("UPDATE items SET state='sent',msg=555 WHERE priority=2")
        db.close()
        (self.c.base / "priority.txt").write_text("https://youtu.be/Fixture_999\n")
        db = self.open()
        self.assertEqual(
            tuple(
                db.execute(
                    "SELECT state,bot_caption FROM items WHERE priority=1"
                ).fetchone()
            ),
            ("ready", "ready text"),
        )
        self.assertEqual(
            tuple(
                db.execute("SELECT state,msg FROM items WHERE priority=2").fetchone()
            ),
            ("sent", 555),
        )
        self.assertEqual(db.execute("SELECT COUNT(*) FROM items").fetchone()[0], 101)
