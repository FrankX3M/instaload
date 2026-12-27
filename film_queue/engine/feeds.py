"""Public video discovery. No bot polling or outgoing Telegram requests."""

import datetime as dt
import itertools
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from http.cookiejar import MozillaCookieJar
from pathlib import Path

from .core import (
    Limit,
    Problem,
    Review,
    cooldown,
    lock,
    message,
    remember,
    setval,
    sources,
)


def info(s):
    print(dt.datetime.now().strftime("%H:%M:%S"), s, flush=True)


def classify(exc):
    if isinstance(exc, Problem):
        return exc
    t = str(exc).lower()
    if re.search(r"(?<![A-Za-z0-9])429(?![A-Za-z0-9])", t):
        return Limit("HTTP 429. Пауза 6 ч")
    if "certificate_verify_failed" in t:
        return Problem("Не пройдена проверка TLS. Проверьте системные сертификаты")
    if "timed out" in t:
        return Problem("Таймаут подключения")
    if any(
        v in t
        for v in (
            "too many requests",
            "please wait",
            "rate limit",
            "feedback_required",
            "challenge_required",
            "checkpoint_required",
        )
    ):
        return Limit("Ограничение запросов или проверка аккаунта. Пауза 6 ч")
    if any(
        v in t
        for v in (
            "login",
            "log in",
            "sign in",
            "cookie",
            "401",
            "403",
            "private profile",
            "authentication",
        )
    ):
        return Problem("Нет доступа. Проверьте сессию и доступ к публикации")
    if "not available" in t or "not found" in t or "404" in t:
        return Problem("Страница или вкладка недоступна")
    if "javascript" in t:
        return Problem("Проверьте Node.js и yt-dlp-ejs")
    if isinstance(exc, subprocess.TimeoutExpired):
        return Problem("Таймаут")
    return Problem("Ошибка загрузки (" + type(exc).__name__ + ")")


class Fetch:
    def __init__(self, c):
        self.c = c
        self.loader = None

    def ig(self):
        if self.loader is None:
            import instaloader

            obj = instaloader.Instaloader(
                quiet=True,
                download_comments=False,
                save_metadata=False,
                max_connection_attempts=1,
                request_timeout=25,
                iphone_support=False,
            )
            if self.c.get("IG_SESSION"):
                obj.load_session_from_file(
                    self.c.get("IG_USERNAME"), str(self.c.path("IG_SESSION"))
                )
            if self.c.get("IG_COOKIES"):
                jar = MozillaCookieJar(str(self.c.path("IG_COOKIES")))
                jar.load(ignore_discard=True, ignore_expires=False)
                values = {
                    x.name: x.value
                    for x in jar
                    if x.domain.lstrip(".") in ("www.instagram.com", "instagram.com")
                }
                if not values.get("sessionid") or not values.get("csrftoken"):
                    raise Problem("Нет действующей сессии Instagram в файле cookies")
                obj.load_session(self.c.get("IG_USERNAME"), values)
            self.loader = obj
        return self.loader

    def youtube(self, args, folder, timeout):
        # yt-dlp updates the cookie jar. Give the worker its own temporary copy.
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--ignore-config",
            "--compat-options",
            "no-certifi",
            "--no-cache-dir",
            "--no-progress",
            "--socket-timeout",
            "20",
            "--retries",
            "1",
            "--extractor-retries",
            "1",
            "--fragment-retries",
            "1",
            "--js-runtimes",
            "node",
            "--no-warnings",
        ]
        if self.c.compact and "--skip-download" not in args:
            # One muxed download. Bound the writer even if the server doesn't report size.
            cmd[:3] = [
                sys.executable,
                "-I",
                str(Path(__file__).with_name("bounded_ytdlp.py")),
                str(self.c.max_size),
            ]
        if self.c.get("YT_COOKIES"):
            cookie = folder / "session.txt"
            shutil.copyfile(self.c.path("YT_COOKIES"), cookie)
            cmd += ["--cookies", str(cookie)]
        r = subprocess.run(
            cmd + args,
            cwd=folder,
            timeout=timeout,
            capture_output=True,
            check=False,
        )
        if r.returncode:
            err = r.stderr.decode(errors="replace")
            if "does not have a " in err and " tab" in err:
                raise Problem("У канала нет этой вкладки")
            if self.c.compact and "requested format is not available" in err.lower():
                raise Review(
                    "YouTube не предлагает единый файл со звуком для экономного режима"
                )
            raise classify(RuntimeError(err))
        return r.stdout.decode("utf-8", errors="replace")

    def posts(self, src, feed, limit):
        if feed in ("videos", "shorts"):
            with tempfile.TemporaryDirectory(dir=self.c.work) as tmp:
                args = ["--flat-playlist", "--dump-json", "--skip-download"]
                if limit:
                    args += ["--playlist-end", str(limit)]
                data = self.youtube(
                    args + ["--", src + "/" + feed], Path(tmp), 180 if limit else 3600
                )
                for line in data.splitlines():
                    if not line.strip():
                        continue
                    item = json.loads(line)
                    ident = item.get("id", "")
                    if not re.fullmatch("[a-zA-Z0-9_-]{11}", ident):
                        continue
                    if item.get("live_status") in (
                        "is_live",
                        "is_upcoming",
                        "post_live",
                    ):
                        continue
                    if item.get("availability") in (
                        "private",
                        "premium_only",
                        "subscriber_only",
                    ):
                        continue
                    # Keep links to long videos too. Subject to the duration check at preparation.
                    yield (
                        "https://youtu.be/" + ident,
                        item.get("title", ""),
                        item.get("timestamp") or 0,
                    )
            return
        import instaloader

        profile = instaloader.Profile.from_username(
            self.ig().context, src.rstrip("/").split("/")[-1]
        )
        if profile.is_private:
            raise Problem("Закрытый профиль пропущен")
        posts = profile.get_reels() if feed == "reels" else profile.get_posts()
        for post in itertools.islice(posts, limit):
            if not post.is_video and (
                post.typename != "GraphSidecar"
                or not any(n.is_video for n in post.get_sidecar_nodes())
            ):
                continue
            yield (
                "https://www.instagram.com/"
                + ("reel" if feed == "reels" else "p")
                + "/"
                + post.shortcode
                + "/",
                post.caption or "",
                int(post.date_utc.replace(tzinfo=dt.UTC).timestamp()),
            )

    def download(self, row, tmp):
        if row["code"].startswith("yt:"):
            query = [
                "--no-playlist",
                "--match-filter",
                f"!is_live & duration <=? {self.c.seconds}",
                "--max-filesize",
                str(self.c.max_size),
                "--write-info-json",
                *(
                    [
                        "--fixup",
                        "never",
                        "-f",
                        "b[protocol=https][ext=mp4][height<=1080]/b[protocol=https][height<=1080]/b[protocol=https]",
                    ]
                    if self.c.compact
                    else [
                        "--merge-output-format",
                        "mp4",
                        "-f",
                        "bv*[height<=1080]+ba/b[height<=1080]/b",
                    ]
                ),
                "-o",
                "in.%(ext)s",
                "--",
                row["url"],
            ]
            self.youtube(query, tmp, 480)
            files = [
                p
                for p in tmp.glob("in.*")
                if p.suffix in (".mp4", ".webm", ".mov", ".mkv", ".m4v", ".3gp")
            ]
            if len(files) != 1:
                raise Review("Нет одного видео в пределах ограничений")
            meta = json.loads((tmp / "in.info.json").read_text(encoding="utf-8"))
            return files[0], {k: meta.get(k) for k in ("title", "description", "tags")}
        import instaloader

        loader = self.ig()
        post = instaloader.Post.from_shortcode(loader.context, row["code"][3:])
        if post.is_video:
            if post.video_duration and post.video_duration > self.c.seconds:
                raise Review("Слишком длинное видео")
            url = post.video_url
        elif post.typename == "GraphSidecar":
            urls = [n.video_url for n in post.get_sidecar_nodes() if n.is_video]
            if len(urls) != 1:
                raise Review("Карусель с несколькими видео")
            url = urls[0]
        else:
            raise Review("Видео не найдено")
        if not url or not url.startswith("https://"):
            raise Review("Нет видеопотока")
        path = tmp / "in.mp4"
        with loader.context.get_raw(url) as stream, path.open("wb") as f:
            if int(stream.headers.get("Content-Length") or 0) > self.c.max_size:
                raise Review("Слишком большой файл")
            for chunk in stream.iter_content(262144):
                if f.tell() + len(chunk) > self.c.max_size:
                    raise Review("Слишком большой файл")
                f.write(chunk)
        return path, {
            "description": post.caption or row["raw"],
            "title": "",
            "tags": list(post.caption_hashtags or []),
        }


def collect(c, db, limit, batch=None, fetch=None):
    with lock(c, "scan"):
        fetch = fetch or Fetch(c)
        known = {x["source"]: x["checked"] for x in db.execute("SELECT * FROM scans")}
        urls = sorted(sources(c), key=lambda s: known.get(s, 0))
        done = total = 0
        for src in urls:
            net = "ig" if "instagram.com/" in src else "yt"
            if cooldown(db, net):
                continue
            if batch and done >= batch:
                break
            if done:
                time.sleep(c.pause)
            done += 1
            feeds = ["shorts", "videos"] if net == "yt" else ["posts", "reels"]
            if net == "ig":
                mode = c.get("IG_FEEDS", "auto")
                if mode == "auto":
                    mode = "both" if c.get("IG_USERNAME") else "posts"
                if mode != "both":
                    feeds = [mode]
            note = []
            count = added = 0
            for feed in feeds:
                try:
                    for url, raw, stamp in fetch.posts(src, feed, limit):
                        count += 1
                        added += remember(db, src, url, raw, stamp)
                except Exception as exc:  # noqa: BLE001 - isolate failures per upstream feed
                    err = classify(exc)
                    note.append(feed + " " + message(err))
                    if isinstance(err, Limit):
                        with db:
                            setval(db, "pause_" + net, time.time() + 21600)
                        break
            total += added
            memo = f"Найдено {count}, новых {added} " + " / ".join(note)
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO scans VALUES(?,?,?)",
                    (src, int(time.time()), memo),
                )
            info(src + " " + memo)
        info(f"Проверено каналов {done} из {len(urls)}, добавлено {total}")
        return total
