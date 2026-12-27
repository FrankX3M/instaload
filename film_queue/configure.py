"""Instaload-only setup. Never request a key or read the bot's environment."""

import json
import os
import re
import sys
import time
from pathlib import Path

from dotenv import dotenv_values
from engine.client import call
from engine.core import Config, Problem, connect, setting


def choose(values):
    for attempt in range(46):
        try:
            available = call("list")
            break
        except Problem:
            if attempt == 45:
                raise Problem(
                    "Instaload не подключился за 45 секунд. Проверьте journalctl -u instaload"
                )
            time.sleep(1)
    while True:
        ids = [str(p["id"]) for p in available["chats"]]
        print(
            "Бот @" + available["bot"] + ". Доступные ID профилей /film",
            ", ".join(ids) or "нет",
        )
        if ids:
            break
        print(
            "Проверьте /film в группе. Нужен режим «Для всей группы» или «Для канала»."
        )
        print(
            "Если владелец ключа отличается от ADMIN_ID или ADMIN_ID не задан, владелец может отправить боту в личку /queue ID allow, подставив числовой ID чата."
        )
        if (
            input(
                "Enter — проверить ещё раз, q — отменить и восстановить прежнюю установку > "
            )
            .strip()
            .lower()
            == "q"
        ):
            raise Problem("Установка отменена")
        available = call("list")
    target = values.get("TELEGRAM_CHAT_ID") or ""
    if target and target not in ids:
        raise Problem(
            "У прежней очереди другой чат. Проверьте его профиль /film и команду /queue ID allow"
        )
    if len(ids) == 1:
        target = ids[0]
    else:
        for number, chat in enumerate(ids, 1):
            try:
                info = call("inspect", chat=int(chat))
                name = "".join(ch for ch in info["title"] if ch.isprintable())
            except Problem:
                name = "Проверьте доступ бота и владельца профиля"
            print(f"{number}. {name} ({chat})")
        while True:
            raw = input(f"Номер или ID чата [{target}] > ").strip()
            choice = raw or target
            if choice in ids:
                target = choice
                break
            if choice.isascii() and choice.isdigit() and len(choice) <= 19:
                if "-" + choice in ids:
                    target = "-" + choice
                    break
                if 1 <= int(choice) <= len(ids):
                    target = ids[int(choice) - 1]
                    break
            print("Введите номер строки или ID из списка.")
    r = call("inspect", chat=int(target))
    title = "".join(ch for ch in r["title"] if ch.isprintable())
    print(f"Instaload @{r['username']} · {title} ({target}) · {r['kind']}")
    print(
        f"Распознаваний /film сегодня {r['used']}/{r['limit']} по UTC. Лимит общий с ручными запросами."
    )
    return r


def configure(base):
    path = base / ".env"
    values = {
        k: str(v or "") for k, v in dotenv_values(path, interpolate=False).items()
    }
    for key in (
        "DEEPSEEK_API_KEY",
        "BOT_TOKEN",
        "TELEGRAM_BOT_TOKEN",
        "INSTALOAD_ROOT",
    ):
        values.pop(key, None)
    r = choose(values)
    values.update(
        RECOGNIZER="bridge", TELEGRAM_CHAT_ID=str(r["chat"]), PUBLISH_ENABLED="0"
    )
    topic = values.get("TELEGRAM_THREAD_ID", "")
    if r["forum"]:
        raw = input(f"ID темы [{topic or 'общая'}], минус для общей > ").strip()
        topic = "" if raw == "-" else (raw or topic)
    if topic and not r["forum"]:
        raise Problem("Прежняя тема не найдена. Проверьте чат и ID темы")
    values["TELEGRAM_THREAD_ID"] = topic
    default = values.get("DAILY_LIMIT") or "10"
    values["DAILY_LIMIT"] = (
        input(f"Сколько видео в день, например 10 или 15 [{default}] > ").strip()
        or default
    )
    if (base / "data/ig-upload.txt").exists():
        user = values.get("IG_USERNAME", "")
        if not user:
            user = input(
                "Имя пользователя для переданного Instagram cookies.txt без @ > "
            ).strip()
        if not re.fullmatch(r"[a-zA-Z0-9_.]{1,30}", user):
            raise Problem("Проверьте имя Instagram")
        values.update(IG_USERNAME=user, IG_COOKIES="data/ig-upload.txt", IG_SESSION="")
    cfg = Config(base, values)
    cfg.check_target()
    db = connect(cfg)
    try:
        if setting(db, "target") not in ("", cfg.get("TELEGRAM_CHAT_ID") + "/" + topic):
            raise Problem("База уже привязана к другой группе или теме")
        with db:
            db.execute("DELETE FROM settings WHERE k='pause_ai'")
    finally:
        db.close()
    print(
        f"Назначение {r['chat']} · тема {topic or 'общая'} · до {cfg.limit} публикаций в сутки · {cfg.tz}"
    )
    print(
        f"Окно {cfg.start // 60:02d}:{cfg.start % 60:02d}–{cfg.end // 60:02d}:{cfg.end % 60:02d}. Ссылки из priority.txt получают приоритет."
    )
    print(
        "При включении бот начнёт платное распознавание в рамках лимита /film и публикации по расписанию."
    )
    live = input(
        "Для включения введите ДА или YES. Enter — только сбор ссылок > "
    ).strip().casefold() in ("да", "yes")
    if live:
        call("verify", chat=r["chat"], version=r["version"])
        print("Instaload подтвердил доступ к модели DeepSeek.")
    values["PUBLISH_ENABLED"] = "1" if live else "0"

    def quote(v):
        return "'" + v.replace(chr(92), chr(92) * 2).replace("'", chr(92) + "'") + "'"

    payload = "".join(
        k + "=" + quote(v) + "\n"
        for k, v in values.items()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k)
    )
    with path.open("w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())
    path.chmod(0o600)
    print("Публикации включены" if live else "Только сбор ссылок")
    return {
        "chat": r["chat"],
        "bot": r["bot"],
        "topic": int(topic or 0),
        "version": r["version"],
        "live": live,
    }


if __name__ == "__main__":
    os.umask(0o077)
    try:
        if not sys.stdin.isatty():
            raise Problem("Нужен интерактивный терминал")
        # stdout is captured by the installer, stderr stays on the SSH terminal.
        out = sys.stdout
        sys.stdout = sys.stderr
        target = configure(Path(__file__).resolve().parent)
        print(json.dumps(target), file=out)
    except Problem as exc:
        sys.exit(str(exc))
    except (KeyboardInterrupt, EOFError):
        sys.exit("Установка отменена")
    except Exception as exc:  # noqa: BLE001 - keep stderr free of secrets
        sys.exit("Ошибка настройки " + type(exc).__name__)
