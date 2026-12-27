"""One preparation worker. Only the ready queue holds MP4 files."""

import hashlib
import json
import math
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .core import (
    Limit,
    Problem,
    Review,
    conflict,
    cooldown,
    enabled,
    film,
    lock,
    message,
    savefilm,
    setval,
    sources,
)
from .feeds import Fetch, classify, info
from .recognize import identify, modules

MP4_CAP = 48_000_000
# Reserve includes OS/database headroom and the short-lived send copy.
COMPACT_RESERVE = 112_000_000


def probe(path):
    r = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration:stream=codec_type,codec_name,width,height,pix_fmt",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        check=False,
        timeout=25,
    )
    if r.returncode:
        raise Review("ffprobe не прочитал файл")
    d = json.loads(r.stdout)
    video = next(
        (v for v in d.get("streams", []) if v.get("codec_type") == "video"), None
    )
    seconds = float(d.get("format", {}).get("duration") or 0)
    if not video or not math.isfinite(seconds) or seconds <= 0:
        raise Review("Нет видеопотока или длительности")
    return (
        seconds,
        video,
        [s["codec_name"] for s in d["streams"] if s.get("codec_type") == "audio"],
    )


def for_telegram(c, path):
    seconds, stream, audio = probe(path)
    if seconds > c.seconds:
        raise Review("Превышена длительность")
    dest = path.parent / "out.mp4"
    common = [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-y",
        "-threads",
        "1",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0?",
        "-map_metadata",
        "-1",
        "-map_chapters",
        "-1",
    ]
    modes = []
    if (
        path.stat().st_size < 47000000
        and stream.get("codec_name") == "h264"
        and stream.get("pix_fmt") == "yuv420p"
        and (not audio or audio[0] == "aac")
    ):
        modes.append(["-c", "copy"])
    rate = max(160, min(2900, int(44000000 * 8 / seconds / 1000) - 128))
    modes.append(
        [
            "-vf",
            "scale=w='min(1080,iw)':h='min(1280,ih)':force_original_aspect_ratio=decrease:force_divisible_by=2",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-threads",
            "1",
            "-pix_fmt",
            "yuv420p",
            "-b:v",
            f"{rate}k",
            "-maxrate",
            f"{rate}k",
            "-bufsize",
            f"{rate * 2}k",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
        ]
    )
    for mode in modes:
        r = subprocess.run(
            common + mode + ["-fs", str(MP4_CAP), "-movflags", "+faststart", str(dest)],
            capture_output=True,
            check=False,
            timeout=1800,
        )
        if r.returncode == 0 and dest.exists() and 0 < dest.stat().st_size < MP4_CAP:
            length, _, _ = probe(dest)
            if abs(length - seconds) < max(1, seconds * 0.02):
                return dest
    raise Review("Не удалось сделать MP4 до 48 МБ")


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def select(db, c, historical, active):
    if historical:
        rows = db.execute(
            "SELECT * FROM items WHERE state='history' AND checked=0 AND after_ts<=? ORDER BY attempts,id",
            (time.time(),),
        )
    else:
        rows = db.execute(
            """SELECT i.* FROM items i LEFT JOIN
                 (SELECT source,max(t) last FROM attempts GROUP BY source) a ON a.source=i.source
                 WHERE i.state='new' AND i.after_ts<=?
                 ORDER BY (i.priority>0) DESC, i.priority, i.manual DESC,coalesce(a.last,0),i.stamp DESC,i.id""",
            (time.time(),),
        )
    for r in rows:
        if not historical and not enabled(r["source"], active):
            continue
        if (
            r["priority"]
            and not r["manual"]
            and c.get("RECOGNIZER", "local") == "local"
        ):
            continue
        if not cooldown(db, r["code"][:2]):
            return r


def cleanup(c, db):
    for p in c.work.glob("*.mp4"):
        if p.stem.isdigit():
            state = db.execute(
                "SELECT state FROM items WHERE id=?", (int(p.stem),)
            ).fetchone()
            if state and state[0] not in ("ready", "sending", "uncertain"):
                p.unlink(missing_ok=True)
    for p in c.work.glob("tmpclip-*"):
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)


def free_bytes(path):
    return shutil.disk_usage(path).free


def space_info(c, *, enforce=False):
    """Check the filesystem where the service writes files, under the service UID."""
    required = (
        c.max_size + MP4_CAP + COMPACT_RESERVE
        if c.compact
        else c.max_size * 3 + 80_000_000
    )
    free = free_bytes(c.work)
    details = (
        f"{c.work} · свободно {free // 10_000 / 100:.2f} МБ · нужно {required / 1e6:g} МБ "
        f"при MAX_INPUT_MB={c.max_size // 1_000_000}"
    )
    if c.compact:
        details += " · экономный режим, один готовый MP4"
    if free < required:
        details += f" · не хватает {(required - free + 999_999) // 1_000_000} МБ"
        if enforce:
            raise Problem("Недостаточно места для временных файлов. " + details)
    return details


def prepare(c, db, count, historical=False, fetch=None):
    if c.get("RECOGNIZER") == "instaload":
        modules(c)
    if c.get("RECOGNIZER") == "deepseek" and not c.get("DEEPSEEK_API_KEY"):
        info("Нет ключа DeepSeek. Ссылки остаются в очереди.")
        return
    if cooldown(db, "ai"):
        return
    fetch = fetch or Fetch(c)
    active = sources(c)
    with lock(c, "prepare"):
        cleanup(c, db)
        for k in range(count):
            if (
                c.compact
                and db.execute(
                    "SELECT 1 FROM items WHERE state='sending' LIMIT 1"
                ).fetchone()
            ):
                break
            if (
                not historical
                and sum(
                    enabled(r[0], active)
                    for r in db.execute("SELECT source FROM items WHERE state='ready'")
                )
                >= c.buffer
            ):
                break
            day = c.now().date().isoformat()
            if (
                db.execute(
                    "SELECT count(*) FROM attempts WHERE day=?", (day,)
                ).fetchone()[0]
                >= c.budget
            ):
                info("Достигнут лимит подготовки за день")
                break
            if k:
                time.sleep(c.pause)
            row = select(db, c, historical, active)
            if not row:
                break
            # Fail before consuming a daily attempt, fetching a file or contacting the model.
            space_info(c, enforce=True)
            if c.get("RECOGNIZER") == "bridge":
                from .client import call

                call("ready", c)
            i = row["id"]
            with db:
                db.execute(
                    "INSERT INTO attempts(day,source,id) VALUES(?,?,?)",
                    (day, row["source"], i),
                )
            f = None
            try:
                with tempfile.TemporaryDirectory(dir=c.work, prefix="tmpclip-") as name:
                    path, meta = fetch.download(row, Path(name))
                    if not path.is_file() or path.stat().st_size > c.max_size:
                        raise Review("Превышен размер файла")
                    if c.compact and free_bytes(c.work) < MP4_CAP + COMPACT_RESERVE:
                        from .vision import ApiPause

                        raise ApiPause(
                            "Свободное место уменьшилось. Подготовка приостановлена до обработки кадров",
                            300,
                        )
                    seconds, _, _ = probe(path)
                    if seconds > c.seconds:
                        raise Review("Слишком длинное видео")
                    sha = digest(path)
                    same = db.execute(
                        """SELECT id FROM items WHERE digest=? AND id<>?
                        AND state IN ('history','sent','ready','sending','uncertain','blocked')""",
                        (sha, i),
                    ).fetchone()
                    if same and not historical:
                        with db:
                            db.execute(
                                "UPDATE items SET state='duplicate',note=? WHERE id=?",
                                (f"файл №{same[0]}", i),
                            )
                        info(f"№{i} повтор файла")
                        continue
                    if row["manual"]:
                        f = film(
                            row["title"], row["year"], row["original"], row["imdb"]
                        )
                    elif c.get("RECOGNIZER") == "bridge":
                        from .client import recognition

                        f = recognition(
                            c, path, meta, row, active.get(row["source"], "mixed")
                        )
                    else:
                        f = identify(c, path, meta)
                    if historical:
                        with db:
                            db.execute("BEGIN IMMEDIATE")
                            savefilm(db, i, f, "history", "Архив", sha)
                            # Cancel queued films also found in the archive. Never retract a sent post.
                            for q in db.execute(
                                "SELECT * FROM items WHERE state='ready'"
                            ).fetchall():
                                match = conflict(db, q["id"], q, q["digest"])
                                if match and match[0] == i:
                                    db.execute(
                                        "UPDATE items SET state='duplicate',note=? WHERE id=?",
                                        (f"Архив №{i}", q["id"]),
                                    )
                        info(f"№{i} архив обработан")
                        continue
                    dupe = conflict(db, i, f, sha)
                    if not dupe and c.get("REVIEW_ALL") == "1" and not row["manual"]:
                        raise Review("Ручное согласование")
                    if not dupe:
                        if c.compact and free_bytes(c.work) < MP4_CAP + COMPACT_RESERVE:
                            raise Review(
                                "Недостаточно места после распознавания. Проверьте название перед повтором"
                            )
                        out = for_telegram(c, path)
                    with db:
                        db.execute("BEGIN IMMEDIATE")
                        if dupe or (dupe := conflict(db, i, f, sha)):
                            savefilm(
                                db, i, f, "duplicate", f"{dupe[1]} №{dupe[0]}", sha
                            )
                        else:
                            os.replace(out, c.video(i))
                            savefilm(db, i, f, "ready", "", sha)
                    info(f"№{i} " + ("дубль" if dupe else "готово"))
            except Exception as e:  # noqa: BLE001 - bound retries per item without leaking credentials
                from .vision import ApiPause

                if isinstance(e, ApiPause):
                    with db:
                        setval(db, "pause_ai", time.time() + e.seconds)
                        db.execute(
                            "UPDATE items SET note=? WHERE id=?", (message(e), i)
                        )
                    info(message(e))
                    break
                err = classify(e)
                attempts = row["attempts"] + 1
                wait = 21600 if isinstance(err, Limit) else 1800 * attempts
                final = isinstance(err, Review) or (
                    attempts >= 3 and not isinstance(err, Limit)
                )
                with db:
                    if f and not historical:
                        savefilm(db, i, f, "review", message(err))
                    if isinstance(err, Limit):
                        setval(db, "pause_" + row["code"][:2], time.time() + wait)
                    state = "history" if historical else ("review" if final else "new")
                    db.execute(
                        "UPDATE items SET state=?,attempts=?,note=?,after_ts=?,checked=? WHERE id=?",
                        (
                            state,
                            attempts,
                            message(err),
                            int(time.time() + wait),
                            int(final),
                            i,
                        ),
                    )
                info(f"№{i} {state} · {message(err)}")
