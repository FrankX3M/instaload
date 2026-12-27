"""Configuration, source identity, SQLite queue and film keys."""

from __future__ import annotations

import contextlib
import datetime as dt
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
YT = ("youtube.com", "www.youtube.com", "m.youtube.com")
IG = ("instagram.com", "www.instagram.com")
TAKEN = ("history", "ready", "sent", "sending", "uncertain", "blocked")


class Problem(Exception):
    """Only public, non-secret error messages go to logs."""


class Limit(Problem):
    pass


class Review(Problem):
    pass


def message(exc):
    return str(exc) if isinstance(exc, Problem) else type(exc).__name__


def clock(value):
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d|24:00", value):
        raise Problem("Время укажите в формате ЧЧ:ММ")
    h, m = map(int, value.split(":"))
    return h * 60 + m


class Config:
    def __init__(self, base=ROOT, overrides=None):
        self.base = Path(base)
        self.work = self.base / "data"
        self.work.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.db = self.work / "queue.db"
        self.channels = self.base / "channels.txt"
        self.env = {
            **dotenv_values(self.base / ".env", interpolate=False),
            **os.environ,
            **(overrides or {}),
        }
        get = self.get

        def num(key, default, low, high):
            x = get(key, str(default))
            if not x.isdigit() or not low <= int(x) <= high:
                raise Problem(f"{key} должен быть в пределах {low}–{high}")
            return int(x)

        for opt in ("PUBLISH_ENABLED", "IMPORT_HISTORY", "REVIEW_ALL"):
            if get(opt, "0") not in ("0", "1"):
                raise Problem(f"Значение {opt} должно быть 0 или 1")
        self.tz = ZoneInfo(get("TIMEZONE", "Europe/Moscow"))
        self.limit = num("DAILY_LIMIT", 10, 1, 100)
        self.start, self.end = clock(get("START", "10:00")), clock(get("END", "22:00"))
        if self.end - self.start < self.limit:
            raise Problem(
                "Нужно дневное окно от одной минуты на пост без перехода через полночь"
            )
        self.slots = [
            self.start + i * (self.end - self.start) // self.limit
            for i in range(self.limit)
        ]
        self.grace = num("GRACE_MIN", 12, 1, 1440)
        self.pause = num("SOURCE_PAUSE", 10, 1, 3600)
        self.batch = num("SCAN_BATCH", 2, 1, 1000)
        self.scan = num("SCAN_LIMIT", 5, 1, 100000)
        self.seconds = num("MAX_SECONDS", 300, 1, 3600)
        self.max_size = num("MAX_INPUT_MB", 160, 1, 1000) * 1000000
        self.buffer = num("READY_BUFFER", 15, 1, 500)
        self.budget = num("MAX_PREP_DAY", 30, 1, 5000)
        self.prep = num("PREP_BATCH", 3, 1, 100)
        # Only one combined source and one bounded output in compact mode.
        self.compact = get("STORAGE_MODE", "standard") == "compact"
        if self.compact:
            self.buffer = self.prep = 1
        self.scan_interval = num("SCAN_EVERY_MIN", 20, 1, 1440)
        self.prep_interval = num("PREP_EVERY_MIN", 5, 1, 1440)
        if get("IG_FEEDS", "auto") not in ("auto", "both", "reels", "posts"):
            raise Problem("Проверьте IG_FEEDS")
        if get("RECOGNIZER", "local") not in (
            "local",
            "instaload",
            "deepseek",
            "bridge",
        ):
            raise Problem("Проверьте RECOGNIZER")
        if get("IG_SESSION") and get("IG_COOKIES"):
            raise Problem("Выберите либо IG_SESSION, либо IG_COOKIES")
        if bool(get("IG_USERNAME")) != bool(get("IG_SESSION") or get("IG_COOKIES")):
            raise Problem("Задайте IG_USERNAME и один из IG_SESSION, IG_COOKIES")
        for key in ["IG_SESSION", "IG_COOKIES", "YT_COOKIES"]:
            if get(key) and not self.path(key).is_file():
                raise Problem(f"Файл {key} не найден")

    def get(self, k, default=""):
        return str(self.env.get(k) or default).strip()

    def path(self, k):
        return self.base / Path(self.get(k)).expanduser()

    def now(self):
        return dt.datetime.now(self.tz)

    def slot(self, now):
        m = now.hour * 60 + now.minute
        return next(
            (t for t in reversed(self.slots) if t <= m < min(t + self.grace, self.end)),
            None,
        )

    def video(self, n):
        return self.work / f"{n}.mp4"

    def check_target(self):
        if self.get("RECOGNIZER") != "bridge" and not re.fullmatch(
            r"[0-9]+:[A-Za-z0-9_-]{20,}", self.get("TELEGRAM_BOT_TOKEN")
        ):
            raise Problem("Проверьте TELEGRAM_BOT_TOKEN")
        if not re.fullmatch(r"-[1-9]\d+", self.get("TELEGRAM_CHAT_ID")):
            raise Problem(
                "TELEGRAM_CHAT_ID должен быть отрицательным числовым ID группы"
            )
        if self.get("TELEGRAM_THREAD_ID") and not re.fullmatch(
            "[1-9][0-9]*", self.get("TELEGRAM_THREAD_ID")
        ):
            raise Problem("Проверьте TELEGRAM_THREAD_ID")


def split_url(s):
    u = urlsplit(s.strip())
    if u.scheme not in ("https", "http") or u.username or u.password or u.port:
        raise Problem("Нужна обычная ссылка https на Instagram или YouTube")
    return u.hostname, u.path.strip("/").split("/"), u.query


def channel(s):
    host, p, _ = split_url(s)
    if (
        host in IG
        and (len(p) == 1 or len(p) == 2 and p[1] == "reels")
        and re.fullmatch(r"[\w.]{1,30}", p[0], re.ASCII)
        and p[0].lower()
        not in ("p", "reel", "reels", "explore", "stories", "accounts", "tv")
    ):
        return "https://www.instagram.com/" + p[0].lower() + "/"
    if host in YT:
        if p[-1] in ("shorts", "videos", "featured"):
            p.pop()
        if len(p) == 1 and re.fullmatch(r"@[\w.\-]{1,60}", p[0]):
            return "https://www.youtube.com/" + p[0].lower()
        if (
            len(p) == 2
            and p[0] == "channel"
            and re.fullmatch(r"UC[\w-]{22}", p[1], re.ASCII)
        ):
            return "https://www.youtube.com/channel/" + p[1]
    raise Problem("Ожидается URL профиля Instagram либо YouTube /@имя или /channel/UC…")


def link(s):
    host, p, q = split_url(s)
    if (
        host in IG
        and len(p) >= 2
        and p[-2] in ("reel", "reels", "p", "tv")
        and re.fullmatch("[a-zA-Z0-9_-]{5,32}", p[-1])
    ):
        return "ig:" + p[-1], "https://www.instagram.com/" + (
            "p" if p[-2] == "p" else "reel"
        ) + "/" + p[-1] + "/"
    y = ""
    if host == "youtu.be" and len(p) == 1:
        y = p[0]
    elif host in YT:
        if len(p) == 2 and p[0] in ("shorts", "embed", "live"):
            y = p[1]
        if p == ["watch"]:
            y = parse_qs(q).get("v", [""])[0]
    if re.fullmatch("[a-zA-Z0-9_-]{11}", y):
        return "yt:" + y, "https://www.youtube.com/watch?v=" + y
    raise Problem("Ссылка на публикацию не распознана")


def sources(c):
    result = {}
    if not c.channels.exists():
        return result
    for i, line in enumerate(
        c.channels.read_text(encoding="utf-8-sig").splitlines(), 1
    ):
        s = line.split("#")[0].strip()
        if not s:
            continue
        url, _, kind = s.partition("|")
        kind = kind.strip() or "mixed"
        if kind not in ("mixed", "trailer", "review"):
            raise Problem(f"Проверьте категорию в channels.txt, строка {i}")
        try:
            result[channel(url)] = kind
        except (Problem, ValueError):
            raise Problem(f"Проверьте URL в channels.txt, строка {i}")
    return result


@contextlib.contextmanager
def lock(c, name):
    f = (c.work / (name + ".lock")).open("a+b")
    try:
        try:
            if os.name == "nt":
                import msvcrt

                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise Problem(f"{name} уже выполняется") from e
        yield
    finally:
        f.close()


def norm(s):
    s = unicodedata.normalize("NFKC", s or "").casefold().replace("ё", "е")
    return "".join(ch for ch in s if ch.isalnum())


def film(title, year, original="", imdb=""):
    name = " ".join(str(title or "").split())[:150]
    orig = " ".join(str(original or "").split())[:150]
    if (
        not norm(name)
        or not re.fullmatch("[0-9]{4}", str(year))
        or not 1888 <= int(year) <= 2100
    ):
        raise Review("Нужны название и год")
    if imdb and not re.fullmatch(r"tt\d{7,12}", imdb):
        raise Review("Некорректный IMDb ID")
    return {"title": name, "year": int(year), "original": orig, "imdb": imdb or ""}


def connect(c):
    db = sqlite3.connect(c.db, timeout=30)
    try:
        _initialize(c, db)
    except BaseException:
        db.close()
        raise
    return db


def _initialize(c, db):
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    PRAGMA synchronous=FULL;
    CREATE TABLE IF NOT EXISTS items(
      id INTEGER PRIMARY KEY, code TEXT UNIQUE, url TEXT, source TEXT,
      state TEXT NOT NULL, raw TEXT DEFAULT '', stamp INTEGER DEFAULT 0,
      title TEXT DEFAULT '', year INTEGER, original TEXT DEFAULT '', imdb TEXT DEFAULT '',
      digest TEXT DEFAULT '', note TEXT DEFAULT '', manual INTEGER DEFAULT 0,
      attempts INTEGER DEFAULT 0, after_ts INTEGER DEFAULT 0, msg INTEGER,
      sent_at TEXT, checked INTEGER DEFAULT 0);
    CREATE INDEX IF NOT EXISTS queue_state ON items(state,after_ts);
    CREATE TABLE IF NOT EXISTS scans(source TEXT PRIMARY KEY, checked INTEGER, note TEXT);
    CREATE TABLE IF NOT EXISTS slots(day TEXT,minute INTEGER,id INTEGER,PRIMARY KEY(day,minute));
    CREATE TABLE IF NOT EXISTS attempts(day TEXT,source TEXT,id INTEGER,t INTEGER PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT);
    """)
    history = c.base / "history.txt"
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "priority" not in {
            r["name"] for r in db.execute("PRAGMA table_info(items)")
        }:
            db.execute(
                "ALTER TABLE items ADD COLUMN priority INTEGER NOT NULL DEFAULT 0"
            )
        if "bot_caption" not in {
            r["name"] for r in db.execute("PRAGMA table_info(items)")
        }:
            db.execute(
                "ALTER TABLE items ADD COLUMN bot_caption TEXT NOT NULL DEFAULT ''"
            )
        if (
            history.is_file()
            and c.get("IMPORT_HISTORY", "1") == "1"
            and not db.execute("SELECT 1 FROM settings WHERE k='imported'").fetchone()
        ):
            for line in history.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                args = [v.strip() for v in line.split("|")]
                code, url = link(args[0])
                db.execute(
                    "INSERT OR IGNORE INTO items(code,url,state,source) VALUES(?,?,'history','archive')",
                    (code, url),
                )
                if len(args) > 1:
                    f = film(*args[1:])
                    db.execute(
                        "UPDATE items SET title=:title,year=:year,original=:original,imdb=:imdb,checked=1 WHERE code=:code AND state='history'",
                        dict(f, code=code),
                    )
            db.execute("INSERT INTO settings VALUES('imported','1')")
        promote_first_batch(c, db)


def promote_first_batch(c, db):
    # Keep the 1.2.2 marker so an upgrade cannot replay processed videos.
    # Only explicitly listed, never-sent archive entries may be promoted.
    path = c.base / "priority.txt"
    if not path.is_file() or setting(db, "initial_100_v1") == "done":
        return
    codes = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        pos = len(codes) + 1
        addr, _, profile = line.partition("|")
        code, url = link(addr.strip())
        if code in codes:
            raise Problem("Повтор URL в priority.txt")
        codes.add(code)
        src = channel(profile.strip()) if profile.strip() else "unattributed"
        db.execute(
            "INSERT OR IGNORE INTO items(code,url,source,state,priority) VALUES(?,?,?,'new',?)",
            (code, url, src, pos),
        )
        db.execute(
            """UPDATE items SET state='new',source=?,priority=?,title='',year=NULL,
                original='',imdb='',digest='',manual=0,attempts=0,after_ts=0,note='',checked=0
                WHERE code=? AND state='history' AND source='archive' AND msg IS NULL AND sent_at IS NULL""",
            (src, pos, code),
        )
        # Never reset human decisions, pending sends, or sent messages.
        db.execute(
            "UPDATE items SET priority=? WHERE code=? AND state IN ('new','ready')",
            (pos, code),
        )
    if codes:
        setval(db, "initial_100_v1", "done")


def enabled(src, active):
    return src == "unattributed" or src in active


def setting(db, k):
    r = db.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    return r[0] if r else ""


def setval(db, k, v):
    db.execute("INSERT OR REPLACE INTO settings VALUES(?,?)", (k, str(v)))


def cooldown(db, net):
    return float(setting(db, "pause_" + net) or 0) > time.time()


def remember(db, src, url, raw="", stamp=0):
    code, url = link(url)
    with db:
        return db.execute(
            """INSERT OR IGNORE INTO items(code,url,source,state,raw,stamp)
                           VALUES(?,?,?,'new',?,?)""",
            (code, url, src, str(raw or "")[:2200], stamp or 0),
        ).rowcount


def conflict(db, i, f, digest=""):
    titles = {norm(f["title"]), norm(f["original"])} - {""}
    q = (
        "SELECT * FROM items WHERE id<>? AND state IN ("
        + ",".join("?" * len(TAKEN))
        + ") AND (year=? OR (imdb<>'' AND imdb=?) OR (digest<>'' AND digest=?)) ORDER BY id"
    )
    for r in db.execute(q, (i, *TAKEN, f["year"], f["imdb"], digest)):
        if digest and digest == r["digest"]:
            return r["id"], "файл"
        if f["imdb"] and r["imdb"] == f["imdb"]:
            return r["id"], "IMDb"
        if r["year"] == f["year"] and titles.intersection(
            (norm(r["title"]), norm(r["original"]))
        ):
            if f["imdb"] and r["imdb"] and f["imdb"] != r["imdb"]:
                continue
            return r["id"], "название и год"
    return None


def savefilm(db, i, f, state, note="", digest=""):
    db.execute(
        """UPDATE items SET title=:title,year=:year,original=:original,imdb=:imdb,
                    state=:state,note=:note,digest=:digest,bot_caption=:bot_caption,checked=1,after_ts=0 WHERE id=:i""",
        dict(
            f,
            i=i,
            state=state,
            note=note,
            digest=digest,
            bot_caption=dict(f).get("bot_caption", ""),
        ),
    )
