#!/usr/bin/env python3
"""FilmQueue. Python 3.11+. Run 'python queue_bot.py --help'."""

import argparse
import csv
import importlib.metadata
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from engine.core import (
    Config,
    Problem,
    channel,
    connect,
    film,
    link,
    lock,
    message,
    remember,
    savefilm,
    setting,
    sources,
)
from engine.feeds import collect, info
from engine.post import check_chat, tick
from engine.recognize import modules
from engine.work import prepare, space_info


def parser():
    p = argparse.ArgumentParser(
        description="Видео из Instagram и YouTube для одной Telegram-группы"
    )
    sub = p.add_subparsers(dest="command", required=True)
    for name, desc in [
        ("doctor", "проверить локальные настройки без сети"),
        ("check-disk", "проверить свободное место в каталоге очереди до начала работы"),
        ("check-chat", "проверить группу Telegram без отправки"),
        ("status", "счётчики и расписание"),
        ("export", "выгрузить найденные ссылки и статусы в data/"),
        ("preview", "показать следующую подпись без отправки"),
        ("tick", "проверить текущий интервал и отправить максимум один ролик"),
        ("run", "постоянный сбор, подготовка и отправка по расписанию"),
    ]:
        sub.add_parser(name, help=desc)
    x = sub.add_parser("add", help="добавить один или несколько профилей")
    x.add_argument("urls", nargs="+")
    x.add_argument("--kind", choices=["mixed", "trailer", "review"], default="mixed")
    x = sub.add_parser("collect", help="собрать ссылки со всех или части профилей")
    a = x.add_mutually_exclusive_group()
    a.add_argument("--limit", type=positive, help="глубина каждой ленты")
    a.add_argument(
        "--all",
        action="store_true",
        help="пройти ленты до конца, если площадки позволят",
    )
    x.add_argument(
        "--batch",
        type=positive,
        help="число профилей, начиная с давно не проверявшихся",
    )
    for name, desc in [
        ("prepare", "подготовить ролики в очередь"),
        ("backfill", "распознать прошлые фильмы из history.txt без отправки"),
    ]:
        x = sub.add_parser(name, help=desc)
        x.add_argument("--limit", type=positive, default=3)
    x = sub.add_parser("insert", help="добавить конкретную публикацию и источник")
    x.add_argument("url")
    x.add_argument("--source", required=True)
    for name, desc in [
        ("approve", "уточнить название и разрешить подготовку или заполнить архив"),
        ("seen", "добавить фильм в стоп-лист"),
    ]:
        x = sub.add_parser(name, help=desc)
        if name == "approve":
            x.add_argument("id", type=positive)
        x.add_argument("title")
        x.add_argument("year", type=int)
        x.add_argument("--original", default="")
        x.add_argument("--imdb", default="")
    for name in ("retry", "skip", "resolve"):
        x = sub.add_parser(
            name,
            help={
                "retry": "повторить обработку после проверки",
                "skip": "исключить из очереди",
                "resolve": "разобрать неопределённую отправку",
            }[name],
        )
        x.add_argument("id", type=positive)
        if name == "resolve":
            g = x.add_mutually_exclusive_group(required=True)
            g.add_argument("--sent", type=positive, metavar="MESSAGE_ID")
            g.add_argument("--not-sent", action="store_true")
    return p


def positive(v):
    if int(v) < 1:
        raise argparse.ArgumentTypeError("Нужно положительное число")
    return int(v)


def export(c, db):
    def safe(x):
        if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@")):
            return "'" + x
        return x

    def output(name, header, rows):
        tmp = c.work / (name + ".part")
        with tmp.open("w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(header)
            w.writerows([[safe(x) for x in r] for r in rows])
        tmp.replace(c.work / name)

    with lock(c, "export"):
        rows = db.execute(
            "SELECT id,state,url,source,title,year,original,imdb,note,attempts,msg,sent_at,raw,priority FROM items ORDER BY (priority>0) DESC,priority,id"
        ).fetchall()
        output(
            "videos.csv",
            [
                "ID",
                "Статус",
                "Видео",
                "Канал",
                "Фильм",
                "Год",
                "Оригинал",
                "IMDb",
                "Причина",
                "Попытки",
                "Сообщение",
                "Отправлено",
                "Исходная подпись",
                "Номер в первой сотне",
            ],
            rows,
        )
        output(
            "sources.csv",
            ["Канал", "Последняя попытка, UTC", "Результат"],
            db.execute(
                "SELECT source,datetime(checked,'unixepoch'),note FROM scans ORDER BY checked DESC"
            ),
        )
        urls = [r["url"] for r in rows if r["url"] and r["state"] != "history"]
        tmp = c.work / "links.part"
        tmp.write_text("".join(u + "\n" for u in urls), encoding="utf-8")
        tmp.replace(c.work / "links.txt")
        print(f"Найденных ссылок вне исходного архива {len(urls)}. Файлы в {c.work}")


def status(c, db):
    if c.get("RECOGNIZER") == "bridge":
        from engine.client import report

        try:
            report(c)
        except Problem as exc:
            print("Instaload ·", str(exc))
    src = sources(c)
    print(space_info(c))
    now = c.now()
    day = now.date().isoformat()
    print(
        f"Каналов {len(src)} · режим {c.get('RECOGNIZER', 'local')} · отправка "
        + ("ВКЛ" if c.get("PUBLISH_ENABLED") == "1" else "ВЫКЛ")
    )
    print(now.strftime("%d.%m.%Y %H:%M"), c.tz, "·", c.limit, "в день")
    print(" ".join(f"{m // 60:02d}:{m % 60:02d}" for m in c.slots))
    print(
        "Состояния", dict(db.execute("SELECT state,count(*) FROM items GROUP BY state"))
    )
    print(
        "Занято интервалов сегодня",
        db.execute("SELECT count(*) FROM slots WHERE day=?", (day,)).fetchone()[0],
    )
    print(
        "Попыток обработки сегодня",
        db.execute("SELECT count(*) FROM attempts WHERE day=?", (day,)).fetchone()[0],
    )
    print(
        "Архив без названия",
        db.execute(
            "SELECT count(*) FROM items WHERE state='history' AND title=''"
        ).fetchone()[0],
    )
    print(
        "Приоритетные ссылки",
        dict(
            db.execute(
                "SELECT state,count(*) FROM items WHERE priority>0 GROUP BY state"
            )
        ),
    )
    if c.get("RECOGNIZER") == "deepseek" and not c.get("DEEPSEEK_API_KEY"):
        print("Ожидается DEEPSEEK_API_KEY. Подготовка приостановлена.")
    for net in ("ig", "yt", "tg", "ai"):
        left = int(float(setting(db, "pause_" + net) or 0) - time.time())
        if left > 0:
            print(net, "пауза, секунд", left)
    for r in db.execute(
        "SELECT id,state,note FROM items WHERE state IN ('review','uncertain','sending') ORDER BY id DESC LIMIT 10"
    ):
        print(*r)


def doctor(c, db):
    status(c, db)
    for dep in ["yt-dlp", "instaloader", "requests", "python-dotenv"]:
        print(dep, importlib.metadata.version(dep))
    for tool in ("ffmpeg", "ffprobe", "node"):
        print(tool, shutil.which(tool) or "не найден")
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        raise Problem("Нужны ffmpeg и ffprobe")
    if c.get("RECOGNIZER") == "instaload":
        modules(c)
    if not c.get("IG_USERNAME"):
        print("Instagram без входа. Некоторые профили и Reels могут быть недоступны.")
    try:
        c.check_target()
    except Problem:
        if c.get("PUBLISH_ENABLED") == "1":
            raise
        print("Telegram ещё не настроен. Пробный режим доступен.")
    print("Локальные проверки завершены. Пробных отправок не было.")


def change(c, db, a):
    with lock(c, "prepare"), lock(c, "publish"), db:
        db.execute("BEGIN IMMEDIATE")
        if a.command == "seen":
            f = film(a.title, a.year, a.original, a.imdb)
            i = db.execute(
                "INSERT INTO items(state,source) VALUES('blocked','manual')"
            ).lastrowid
            savefilm(db, i, f, "blocked", "Стоп-лист")
            return
        i = a.id
        r = db.execute("SELECT * FROM items WHERE id=?", (i,)).fetchone()
        if not r:
            raise Problem("Неизвестный ID")
        state = r["state"]
        if a.command == "resolve":
            if state not in ("sending", "uncertain"):
                raise Problem("У записи нет неопределённой отправки")
            if a.sent:
                db.execute(
                    "UPDATE items SET state='sent',msg=?,sent_at=?,note='Подтверждено вручную' WHERE id=?",
                    (a.sent, c.now().isoformat(), i),
                )
            else:
                db.execute(
                    "UPDATE items SET state=?,note='' WHERE id=?",
                    ("ready" if c.video(i).is_file() else "new", i),
                )
        elif a.command == "approve":
            if state not in (
                "review",
                "new",
                "history",
                "duplicate",
                "ready",
                "skipped",
            ):
                raise Problem("Эту запись нельзя согласовать")
            savefilm(
                db,
                i,
                film(a.title, a.year, a.original, a.imdb),
                "history" if state == "history" else "new",
                "Вручную",
                r["digest"],
            )
            db.execute("UPDATE items SET manual=1,attempts=0 WHERE id=?", (i,))
        elif a.command == "skip" and state in ("review", "new", "ready", "duplicate"):
            db.execute("UPDATE items SET state='skipped' WHERE id=?", (i,))
        elif a.command == "retry" and state in (
            "review",
            "duplicate",
            "skipped",
            "history",
            "new",
        ):
            db.execute(
                "UPDATE items SET state=?,attempts=0,after_ts=0,note='',checked=0 WHERE id=?",
                ("history" if state == "history" else "new", i),
            )
        else:
            raise Problem("Проверьте статус записи")


def run(c, db):
    # Independent child processes prevent long media operations from holding up the clock.
    if c.get("PUBLISH_ENABLED") == "1":
        c.check_target()
    if c.get("RECOGNIZER") == "instaload":
        modules(c)
    jobs = {
        "collect": (["collect", "--batch", str(c.batch)], c.scan_interval * 60),
        "prepare": (["prepare", "--limit", str(c.prep)], c.prep_interval * 60),
    }
    if c.get("RECOGNIZER") == "deepseek" and not c.get("DEEPSEEK_API_KEY"):
        del jobs["prepare"]
        info("Нет ключа DeepSeek. Выполняется только сбор ссылок.")
    if c.get("RECOGNIZER") == "bridge" and c.get("PUBLISH_ENABLED") != "1":
        jobs.pop("prepare", None)
        info("Отправка и платные запросы отключены. Выполняется сбор ссылок.")
    children = {}
    next_run = {key: 0.0 for key in jobs}
    if (
        "prepare" in jobs
        and db.execute(
            "SELECT 1 FROM items WHERE priority>0 AND state='new'"
        ).fetchone()
    ):
        next_run["collect"] = time.monotonic() + 120
    previous = ""
    with lock(c, "run"):
        info("Сервис запущен. Для изменения .env перезапустите процесс.")
        try:
            while True:
                if (c.base / ".installing").exists():
                    time.sleep(1)
                    continue
                result = tick(c, db) if "prepare" in jobs else "только сбор ссылок"
                if result != previous:
                    info(result.split("\n")[0])
                previous = result
                for name, (args, delay) in jobs.items():
                    old = children.get(name)
                    if old is not None and old.poll() is None:
                        continue
                    if time.monotonic() < next_run[name]:
                        continue
                    children[name] = subprocess.Popen(
                        [sys.executable, "-u", str(Path(__file__).resolve()), *args],
                        cwd=c.base,
                    )
                    next_run[name] = time.monotonic() + delay
                time.sleep(20)
        finally:
            for proc in children.values():
                if proc.poll() is None:
                    proc.terminate()


def main():
    os.umask(0o077)
    a = parser().parse_args()
    c = Config()
    if a.command == "check-disk":
        print(space_info(c, enforce=True))
        return
    db = connect(c)
    try:
        dispatch(a, c, db)
    finally:
        db.close()


def dispatch(a, c, db):
    cmd = a.command
    if cmd == "collect":
        collect(c, db, None if a.all else a.limit or c.scan, a.batch)
    elif cmd in ("prepare", "backfill"):
        prepare(c, db, a.limit, cmd == "backfill")
    elif cmd == "status":
        status(c, db)
    elif cmd == "check-chat":
        check_chat(c)
    elif cmd == "doctor":
        doctor(c, db)
    elif cmd == "export":
        export(c, db)
    elif cmd == "run":
        run(c, db)
    elif cmd in ("tick", "preview"):
        print(tick(c, db, preview=cmd == "preview"))
    elif cmd == "add":
        urls = list(dict.fromkeys(channel(x) for x in a.urls))
        with lock(c, "channels"):
            old = sources(c)
            new = [s for s in urls if s not in old]
            if new:
                with c.channels.open("a", encoding="utf-8") as f:
                    f.write("\n" + "".join(s + " | " + a.kind + "\n" for s in new))
            print("Добавлено", len(new), "всего", len(old) + len(new))
    elif cmd == "insert":
        src = channel(a.source)
        if src not in sources(c):
            raise Problem("Сначала добавьте канал через add")
        if link(a.url)[0].startswith("ig:") != ("instagram.com/" in src):
            raise Problem("Разные площадки")
        print("Добавлено", remember(db, src, a.url))
    else:
        change(c, db, a)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # noqa: BLE001 - hide tokens in third-party exceptions
        print("Ошибка:", message(exc), file=sys.stderr)
        sys.exit(1)
