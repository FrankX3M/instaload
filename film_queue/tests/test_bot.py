import datetime as dt
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import queue_bot
from engine.core import (
    Config,
    Limit,
    Problem,
    Review,
    channel,
    conflict,
    connect,
    film,
    link,
    lock,
    remember,
    savefilm,
    sources,
)
from engine.feeds import Fetch, collect
from engine.post import caption, tick
from engine.recognize import identify, local
from engine.work import prepare

IG = "https://www.instagram.com/fixture_films/"
YT = "https://www.youtube.com/@fixturetrailers"
SOURCE = "https://www.instagram.com/reel/Fixture_001/"


def seed_channels(c):
    names = [IG, YT] + [f"https://www.instagram.com/test_{n}/" for n in range(50)]
    c.channels.write_text("\n".join(names), encoding="utf-8")


def seed_data(c, priority=True):
    seed_channels(c)
    data = [(SOURCE, IG)]
    for i in range(2, 99):
        data.append(
            (f"https://www.instagram.com/reel/Fixture_{i:03d}/", IG if i < 95 else "")
        )
    for i in (101, 102):
        data.append((f"https://youtu.be/Fixture_{i}", YT))
    lines = [u for u, _ in data] + [
        "https://www.instagram.com/p/TestOld01/ | Пример | 2024 | Example"
    ]
    (c.base / "history.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if priority:
        (c.base / "priority.txt").write_text(
            "".join(f"{u} | {src}\n" for u, src in data), encoding="utf-8"
        )


class Fake:
    def __init__(self, title="Мой тест (2020)"):
        self.title = title

    def posts(self, src, feed, limit):
        yield (SOURCE if src == IG else "https://youtu.be/Fixture_101"), "Example", 0

    def download(self, row, tmp):
        file = tmp / "in.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=320x200:d=0.4",
                "-an",
                "-vcodec",
                "mpeg4",
                "-threads",
                "1",
                str(file),
            ],
            check=True,
        )
        return file, {"title": self.title}


class Tests(unittest.TestCase):
    def setUp(self):
        # The synthetic video lasts 0.4 seconds. Use a deterministic 96 MB volume
        # and a 1 MB input ceiling. Real disk thresholds are covered separately.
        space = patch("engine.work.free_bytes", return_value=96_000_000)
        space.start()
        self.addCleanup(space.stop)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = {
            "MAX_INPUT_MB": "1",
            "IMPORT_HISTORY": "0",
            "PUBLISH_ENABLED": "1",
            "TELEGRAM_CHAT_ID": "-100111",
            "TELEGRAM_BOT_TOKEN": "1111:" + "x" * 26,
            "SOURCE_PAUSE": "1",
            "DAILY_LIMIT": "10",
            "START": "10:00",
            "END": "22:00",
            "TIMEZONE": "Europe/Moscow",
            "GRACE_MIN": "12",
            "RECOGNIZER": "local",
            "REVIEW_ALL": "0",
            "IG_SESSION": "",
            "IG_USERNAME": "",
            "YT_COOKIES": "",
        }
        self.c = Config(self.temp.name, self.config)
        self.c.channels.write_text(IG + "\n" + YT + " | trailer\n", encoding="utf-8")
        self.db = connect(self.c)
        self.addCleanup(self.db.close)
        self.t = dt.datetime(2026, 12, 26, 10, 0, tzinfo=self.c.tz)
        self.post = Mock(return_value=("sent", 91, 0))

    def ready(self, n=1, src=IG):
        remember(self.db, src, f"https://instagram.com/p/test_{n}/")
        i = self.db.execute("SELECT max(id) FROM items").fetchone()[0]
        with self.db:
            savefilm(self.db, i, film(f"Фильм {n}", 2024), "ready")
        self.c.video(i).write_bytes(b"VIDEO")
        return i

    def row(self, i=1):
        return self.db.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone()

    def test_seed(self):
        c = Config(self.temp.name, {**self.config, "IMPORT_HISTORY": "1"})
        seed_data(c, priority=False)
        self.assertEqual(len(sources(c)), 52)
        with closing(connect(c)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(DISTINCT code) FROM items WHERE state='history'"
                ).fetchone()[0],
                101,
            )
            self.assertEqual(remember(db, IG, SOURCE), 0)
            self.assertIsNotNone(conflict(db, 0, film("Example", 2024)))
            self.assertIsNone(conflict(db, 0, film("Example", 1989)))

    def test_links(self):
        self.assertEqual(
            link(SOURCE)[0], link("https://instagram.com/p/Fixture_001/?igsh=abc")[0]
        )
        self.assertEqual(remember(self.db, IG, SOURCE), 1)
        self.assertEqual(
            remember(self.db, IG, "https://instagram.com/p/Fixture_001/"), 0
        )
        self.assertEqual(
            link("https://youtube.com/shorts/Fixture_101"),
            link("https://youtu.be/Fixture_101?x=3"),
        )
        self.assertEqual(channel("https://www.instagram.com/Fixture_FILMS/reels/"), IG)
        self.assertEqual(channel("https://www.youtube.com/@FixtureTrailers/shorts"), YT)
        with self.assertRaises(Problem):
            channel("https://www.instagram.com.evil.example/user")
        with self.assertRaises(Problem):
            link("https://example.com/p/abcdef/")

    def test_title(self):
        for title in (
            "🎬 Ёлки (2010)",
            "Трейлер: «Ёлки» (2010)",
            "Ёлки (2010) — Русский трейлер",
        ):
            self.assertEqual(local({"title": title})["title"], "Ёлки")
        for title in (
            "Без года",
            "Лучшие фильмы (2020)",
            "Фильм (2000)\nДругой (2001)",
            "Не знаю (2020) ссылка",
        ):
            with self.assertRaises(Review):
                local({"title": title})

    def test_conflict(self):
        with self.db:
            savefilm(
                self.db,
                self.ready(),
                film("Ёлки-2", 2011, "Yolki 2", "tt1234567"),
                "ready",
                digest="AA",
            )
        for f in [
            film("ЕЛКИ 2", 2011),
            film("Yolki 2", 2011),
            film("Другое", 2012, imdb="tt1234567"),
        ]:
            self.assertIsNotNone(conflict(self.db, 0, f))
        self.assertIsNone(conflict(self.db, 0, film("Ёлки-2", 2025)))
        self.assertIsNotNone(conflict(self.db, 0, film("X", 2023), "AA"))

    @patch("engine.feeds.time.sleep")
    def test_collect(self, _):
        self.assertEqual(collect(self.c, self.db, 2, fetch=Fake()), 2)
        self.assertEqual(collect(self.c, self.db, 2, fetch=Fake()), 0)
        queue_bot.export(self.c, self.db)
        self.assertEqual(len((self.c.work / "links.txt").read_text().splitlines()), 2)

    @patch("engine.feeds.time.sleep")
    def test_limit_isolated(self, _):
        class Fail(Fake):
            def posts(self, src, feed, limit):
                if src == IG:
                    raise Limit("Пауза")
                yield from super().posts(src, feed, limit)

        self.assertEqual(collect(self.c, self.db, 1, fetch=Fail()), 1)
        self.assertEqual(self.row()["source"], YT)

    def test_youtube_flat(self):
        with patch.object(
            Fetch,
            "youtube",
            return_value='{"id":"Fixture_101","title":"тест"}\n{"id":"Fixture_102","live_status":"is_live"}',
        ) as req:
            self.assertEqual(len(list(Fetch(self.c).posts(YT, "shorts", 5))), 1)
            self.assertEqual(req.call_args.args[0][-1], YT + "/shorts")

    def test_instagram_post(self):
        profile = Mock(is_private=False)
        profile.get_reels.return_value = [
            SimpleNamespace(
                is_video=True, shortcode="Fixture_001", caption="x", date_utc=self.t
            )
        ]
        with patch("instaloader.Profile.from_username", return_value=profile):
            self.assertEqual(next(iter(Fetch(self.c).posts(IG, "reels", 5)))[0], SOURCE)

    def test_daily_budget(self):
        for n in range(1, 21):
            self.ready(n)
        for limit in (10, 15):
            c = Config(self.temp.name, {**self.config, "DAILY_LIMIT": str(limit)})
            day = self.t + dt.timedelta(days=limit)
            for m in c.slots:
                now = day.replace(hour=m // 60, minute=m % 60)
                tick(c, self.db, now, self.post)
                tick(c, self.db, now + dt.timedelta(minutes=1), self.post)
            self.assertEqual(
                self.db.execute(
                    "SELECT count(*) FROM slots WHERE day=?", (day.date().isoformat(),)
                ).fetchone()[0],
                limit,
            )
            if limit == 10:
                for n in range(21, 27):
                    self.ready(n)
        self.assertEqual(self.post.call_count, 25)

    def test_silent_without_flag(self):
        self.ready()
        self.c.env["PUBLISH_ENABLED"] = "0"
        self.assertIn("Пробный", tick(self.c, self.db, self.t, self.post))
        self.post.assert_not_called()
        self.assertFalse(self.db.execute("SELECT * FROM slots").fetchall())

    def test_uncertain(self):
        self.ready()
        tick(self.c, self.db, self.t, Mock(side_effect=TimeoutError()))
        self.assertEqual(self.row()["state"], "uncertain")
        tick(self.c, self.db, self.t + dt.timedelta(minutes=72), self.post)
        self.post.assert_not_called()
        queue_bot.change(
            self.c, self.db, SimpleNamespace(command="resolve", id=1, sent=777)
        )
        self.assertEqual(self.row()["msg"], 777)

    def test_skip_catchup(self):
        self.ready()
        tick(self.c, self.db, self.t + dt.timedelta(minutes=26), self.post)
        self.post.assert_not_called()

    def test_tg_send(self):
        self.ready()
        self.c.env["TELEGRAM_THREAD_ID"] = "123"
        with patch("engine.post.requests.post") as call:
            call.return_value.status_code = 200
            call.return_value.json.return_value = {
                "ok": True,
                "result": {"message_id": 71},
            }
            tick(self.c, self.db, self.t)
            call.assert_called_once()
            self.assertEqual(call.call_args.kwargs["data"]["message_thread_id"], 123)
            self.assertEqual(self.row()["state"], "sent")
            self.assertFalse(self.c.video(1).exists())

    def test_429(self):
        self.ready()
        tick(self.c, self.db, self.t, Mock(return_value=("ready", 429, 180)))
        tick(self.c, self.db, self.t, self.post)
        self.assertEqual(self.row()["state"], "ready")
        self.post.assert_not_called()

    def test_disable(self):
        self.ready()
        self.c.channels.write_text(YT + "\n")
        tick(self.c, self.db, self.t, self.post)
        self.post.assert_not_called()

    def test_manual(self):
        remember(self.db, IG, SOURCE)
        prepare(self.c, self.db, 1, fetch=Fake("Неизвестный"))
        self.assertEqual(self.row()["state"], "review")
        queue_bot.change(
            self.c,
            self.db,
            SimpleNamespace(
                command="approve", id=1, title="Тест", year=2000, original="", imdb=""
            ),
        )
        prepare(self.c, self.db, 1, fetch=Fake("Неизвестный"))
        self.assertEqual(self.row()["state"], "ready")
        self.assertEqual(self.row()["title"], "Тест")

    def test_no_repeat_and_cleanup(self):
        remember(self.db, IG, SOURCE)
        prepare(self.c, self.db, 1, fetch=Fake())
        self.assertTrue(self.c.video(1).exists())
        tick(self.c, self.db, self.t, self.post)
        remember(self.db, YT, "https://youtu.be/Fixture_101")
        prepare(self.c, self.db, 1, fetch=Fake())
        self.assertEqual(self.row(2)["state"], "duplicate")
        self.assertFalse(self.c.video(2).exists())

    def test_archive(self):
        self.ready()
        with self.db:
            self.db.execute(
                "INSERT INTO items(source,url,code,state) VALUES('archive','test','ig:archive','history')"
            )
        prepare(self.c, self.db, 1, historical=True, fetch=Fake("Фильм 1 (2024)"))
        self.assertEqual(self.row(2)["state"], "history")
        self.assertEqual(self.row(1)["state"], "duplicate")

    def test_instaload(self):
        from unittest.mock import AsyncMock

        self.c.env["RECOGNIZER"] = "instaload"
        ai = SimpleNamespace(
            frames=AsyncMock(return_value=["frame"]),
            context=Mock(return_value={}),
            identify=AsyncMock(
                return_value={"kind": "movie", "title": "Тест", "basis": "screen"}
            ),
        )
        catalog = SimpleNamespace(
            lookup=AsyncMock(return_value=SimpleNamespace(id="tt1234567", year=2018))
        )
        with patch("engine.recognize.modules", return_value=(ai, catalog)):
            f = identify(self.c, Path("clip.mp4"), {})
            self.assertEqual((f["imdb"], f["year"]), ("tt1234567", 2018))

    def test_no_second_worker(self):
        with lock(self.c, "publish"), self.assertRaises(Problem):
            tick(self.c, self.db, self.t, self.post)

    def test_escaped_title(self):
        self.ready()
        self.assertIn("&lt;", caption(dict(self.row(), title="Тест <a>"), "trailer"))

    def test_checkchat(self):
        from engine.post import check_chat

        with patch("engine.post.requests.post") as call:
            call.return_value.json.side_effect = [
                {"ok": True, "result": {"id": 123, "username": "bot"}},
                {
                    "ok": True,
                    "result": {"id": -100111, "type": "supergroup", "title": "Тест"},
                },
                {"ok": True, "result": {"status": "administrator"}},
            ]
            check_chat(self.c)
            self.assertEqual(
                [x.args[0].split("/")[-1] for x in call.call_args_list],
                ["getMe", "getChat", "getChatMember"],
            )

    def test_blocked_title(self):
        self.ready()
        queue_bot.change(
            self.c,
            self.db,
            SimpleNamespace(
                command="seen", title="Фильм 1", year=2024, original="", imdb=""
            ),
        )
        tick(self.c, self.db, self.t, self.post)
        self.assertEqual(self.row()["state"], "duplicate")
        self.post.assert_not_called()

    def test_throttle_at_restart(self):
        self.ready()
        with self.db:
            self.db.execute("UPDATE items SET state='sending' WHERE id=1")
            self.db.execute("INSERT INTO slots VALUES('2026-12-26',600,1)")
        tick(self.c, self.db, self.t, self.post)
        self.assertEqual(self.row()["state"], "uncertain")
        self.post.assert_not_called()

    def test_generated_channel_list(self):
        c = Config(self.temp.name, {**self.config, "IG_FEEDS": "both"})
        seed_channels(c)

        class Pages:
            def __init__(self):
                self.feeds = set()

            def posts(self, src, feed, limit):
                self.feeds.add((src, feed))
                key = list(sources(c)).index(src)
                url = (
                    f"https://instagram.com/p/ABC_{key:04d}/"
                    if "instagram.com" in src
                    else f"https://youtu.be/Vid_{key:07d}"
                )
                yield url, "film", 0

        pages = Pages()
        with patch("engine.feeds.info"), patch("engine.feeds.time.sleep"):
            self.assertEqual(collect(c, self.db, 1, fetch=pages), 52)
        self.assertEqual(len(pages.feeds), 104)

    def test_ig_cookie_jar(self):
        p = self.c.work / "cookie.txt"
        p.write_text(
            "# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tcsrftoken\ttest\n.instagram.com\tTRUE\t/\tTRUE\t2147483647\tsessionid\tother\n.example.org\tTRUE\t/\tTRUE\t2147483647\twrong\tignored\n"
        )
        self.c.env.update(IG_USERNAME="test", IG_COOKIES=str(p))
        with patch("instaloader.Instaloader.load_session") as load:
            Fetch(self.c).ig()
            load.assert_called_once_with(
                "test", {"csrftoken": "test", "sessionid": "other"}
            )

    def test_forced_review(self):
        remember(self.db, IG, SOURCE)
        self.c.env["REVIEW_ALL"] = "1"
        prepare(self.c, self.db, 1, fetch=Fake())
        self.assertEqual(self.row()["state"], "review")
        self.assertEqual(self.row()["title"], "Мой тест")
        self.assertFalse(self.c.video(1).exists())
