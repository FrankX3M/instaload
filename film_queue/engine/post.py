"""At most one API attempt per reserved slot, including crashes and lost replies."""

import html
import time

import requests

from .core import Problem, conflict, cooldown, enabled, lock, setting, setval, sources


def caption(row, kind):
    if "bot_caption" in row.keys() and row["bot_caption"]:  # noqa: SIM118 - sqlite3.Row tests values
        return row["bot_caption"]
    esc = lambda t: html.escape(" ".join(t.split()), quote=True)
    name = esc(row["title"])
    prefix = {"trailer": "Трейлер · ", "review": "Обзор · "}.get(kind, "")
    text = f"🎬 <b>{prefix}{name} ({row['year']})</b>"
    if row["original"] and row["original"].casefold() != row["title"].casefold():
        text += "\n" + esc(row["original"])
    if row["imdb"]:
        text += f"""\n<a href="https://www.imdb.com/title/{row["imdb"]}/">IMDb</a>"""
    if row["source"] == "unattributed":
        return text + '\n\n🔗 <a href="' + esc(row["url"]) + '">Источник</a>'
    author = row["source"].strip("/").split("/")[-1]
    return (
        text
        + f"""\n\n🔗 <a href="{esc(row["url"])}">Источник</a> · <a href="{esc(row["source"])}">{esc(author)}</a>"""
    )


def send(c, row, kind):
    if c.get("RECOGNIZER") == "bridge":
        from .client import call

        with c.video(row["id"]).open("rb") as f:
            r = call("send", c, file=f, caption=caption(row, kind))
        return r["state"], r["number"], r.get("wait", 0)
    token = c.get("TELEGRAM_BOT_TOKEN")
    data = {
        "chat_id": c.get("TELEGRAM_CHAT_ID"),
        "caption": caption(row, kind),
        "parse_mode": "HTML",
        "supports_streaming": "true",
    }
    if c.get("TELEGRAM_THREAD_ID"):
        data["message_thread_id"] = int(c.get("TELEGRAM_THREAD_ID"))
    with c.video(row["id"]).open("rb") as f:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendVideo",
            data=data,
            files={"video": ("video.mp4", f, "video/mp4")},
            timeout=(12, 180),
            allow_redirects=False,
        )
    r = resp.json()
    if (
        resp.status_code == 200
        and r.get("ok") is True
        and r["result"]["message_id"] > 0
    ):
        return "sent", int(r["result"]["message_id"]), 0
    if r.get("ok") is False and 400 <= resp.status_code < 500:
        if resp.status_code == 429:
            return "ready", 429, int(r.get("parameters", {}).get("retry_after", 120))
        return "review", resp.status_code, 0
    return "uncertain", 0, 0


def tick(c, db, now=None, sender=None, preview=False):
    now = now or c.now()
    day = now.date().isoformat()
    slot = c.slot(now)
    live = c.get("PUBLISH_ENABLED") == "1" and not preview
    active = sources(c)
    with lock(c, "publish"):
        if live:
            c.check_target()
            with db:
                db.execute(
                    "UPDATE items SET state='uncertain',note='Прошлый запуск прерван' WHERE state='sending'"
                )
        with db:
            db.execute("BEGIN IMMEDIATE")
            target = c.get("TELEGRAM_CHAT_ID") + "/" + c.get("TELEGRAM_THREAD_ID")
            if live and setting(db, "target") not in ("", target):
                raise Problem(
                    "У этой базы уже есть другая группа или тема. Проверьте конфигурацию"
                )
            if not preview and slot is None:
                return "вне интервала публикации"
            booked = [
                r[0] for r in db.execute("SELECT minute FROM slots WHERE day=?", (day,))
            ]
            if not preview and (slot in booked or len(booked) >= c.limit):
                return "интервал занят"
            if not preview and cooldown(db, "tg"):
                return "пауза Telegram"
            rows = db.execute("""SELECT i.* FROM items i LEFT JOIN
                (SELECT source,max(sent_at) AS recent FROM items WHERE state='sent' GROUP BY source) a
                ON a.source=i.source WHERE i.state='ready' ORDER BY (i.priority>0) DESC, i.priority, coalesce(a.recent,''),i.id""").fetchall()
            row = None
            for pick in rows:
                if not enabled(pick["source"], active):
                    continue
                i = pick["id"]
                if not c.video(i).is_file():
                    if live:
                        db.execute(
                            "UPDATE items SET state='new',note='Восстановить MP4' WHERE id=?",
                            (i,),
                        )
                    continue
                duplicate = conflict(db, i, pick, pick["digest"])
                if duplicate:
                    if live:
                        db.execute(
                            "UPDATE items SET state='duplicate',note=? WHERE id=?",
                            (f"Повтор №{duplicate[0]}", i),
                        )
                    continue
                row = pick
                break
            if row is None:
                return "очередь готовых пуста"
            if not live:
                return f"Пробный режим №{i} · " + caption(
                    row, active.get(row["source"], "mixed")
                )
            if c.get("RECOGNIZER") == "bridge":
                from .client import call

                try:
                    call("preflight", c, size=c.video(i).stat().st_size)
                except Problem as exc:
                    return str(exc)
                except OSError:
                    return "Не удалось проверить MP4 перед отправкой"
            db.execute("INSERT INTO slots VALUES(?,?,?)", (day, slot, i))
            setval(db, "target", target)
            db.execute("UPDATE items SET state='sending',note='' WHERE id=?", (i,))
        try:
            state, number, wait = (sender or send)(
                c, row, active.get(row["source"], "mixed")
            )
        except Exception:  # noqa: BLE001 - never retry an ambiguous upload automatically
            state, number, wait = "uncertain", 0, 0
        with db:
            if state == "sent":
                db.execute(
                    "UPDATE items SET state='sent',msg=?,sent_at=?,note='' WHERE id=?",
                    (number, now.isoformat(), i),
                )
            else:
                if wait:
                    setval(db, "pause_tg", time.time() + max(wait, 1))
                if number in (401, 403):
                    setval(db, "pause_tg", time.time() + 3600)
                db.execute(
                    "UPDATE items SET state=?,note=? WHERE id=?",
                    (
                        state,
                        "Telegram "
                        + (str(number) if number else "проверьте группу вручную"),
                        i,
                    ),
                )
        if state == "sent":
            c.video(i).unlink(missing_ok=True)
        return f"№{i} · {state} · Telegram {number or '?'}"


def check_chat(c):
    """Read-only check. No getUpdates, webhooks or posts."""
    c.check_target()
    if c.get("RECOGNIZER") == "bridge":
        from .client import report

        report(c)
        return

    def read(method, params):
        try:
            r = requests.post(
                "https://api.telegram.org/bot"
                + c.get("TELEGRAM_BOT_TOKEN")
                + "/"
                + method,
                data=params,
                timeout=(8, 20),
                allow_redirects=False,
            )
            result = r.json()
        except (requests.RequestException, ValueError) as exc:
            raise Problem("Telegram не ответил на " + method) from exc
        if not result.get("ok"):
            raise Problem(
                f"Ошибка Telegram в {method}, HTTP {r.status_code}. Проверьте токен и группу"
            )
        return result["result"]

    bot = read("getMe", {})
    chat = read("getChat", {"chat_id": c.get("TELEGRAM_CHAT_ID")})
    if chat.get("type") not in ("group", "supergroup") or str(chat["id"]) != c.get(
        "TELEGRAM_CHAT_ID"
    ):
        raise Problem("Получен другой тип или ID чата")
    user = read("getChatMember", {"chat_id": chat["id"], "user_id": bot["id"]})
    status = user["status"]
    if status in ("left", "kicked") or (
        status == "restricted" and not user.get("is_member")
    ):
        raise Problem("Бот не состоит в группе")
    perms = user if status == "restricted" else chat.get("permissions", {})
    if (
        status not in ("administrator", "creator")
        and perms.get("can_send_videos") is not True
    ):
        raise Problem("Право на отправку видео не подтверждено")
    print(f"@{bot['username']} · {chat.get('title')} · {chat['id']} · {status}")
    print(
        "Проверено без отправки. Доступность конкретной темы проверяется при публикации."
    )
