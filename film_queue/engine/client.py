"""Private local transport. Worker never needs either API key."""

import base64
import json
import os
import pwd
import shutil
import socket
import struct

from .core import Problem, Review, film

SOCKET = "/run/instaload-filmqueue/queue.sock"


def dial():
    conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        conn.settimeout(10)
        conn.connect(SOCKET)
        return conn
    except BaseException:
        conn.close()
        raise


def call(op, c=None, *, file=None, **params):
    if c is not None:
        c.check_target()
        params.update(
            chat=int(c.get("TELEGRAM_CHAT_ID")),
            topic=int(c.get("TELEGRAM_THREAD_ID") or 0),
        )
    if file is not None:
        params["size"] = os.fstat(file.fileno()).st_size
    data = json.dumps(dict(params, op=op), ensure_ascii=False).encode()
    if len(data) > 4_300_000:
        raise Review("Размер данных для Instaload превышен")
    try:
        with dial() as conn:
            conn.settimeout(285 if op == "send" else 70)
            cred = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            if struct.unpack("3i", cred)[1] != pwd.getpwnam("instaload").pw_uid:
                raise Problem("Неизвестный владелец сокета Instaload")
            conn.sendall(len(data).to_bytes(4, "big") + data)
            with conn.makefile("rwb", buffering=0) as remote:
                if file is not None:
                    with conn.makefile("wb") as stream:
                        shutil.copyfileobj(file, stream, 131072)
                answer = json.loads(remote.readline(128000))
            if "error" in answer:
                raise Problem(answer["error"])
            return answer
    except (OSError, ValueError, KeyError) as exc:
        raise Problem(
            "Нет ответа Instaload. Проверьте instaload.service и /film"
        ) from exc


def recognition(c, path, meta, row, kind):
    from .vision import ApiPause, frames

    images = [base64.b64encode(b).decode("ascii") for b in frames(path)]
    meta = {
        "title": str(meta.get("title") or "")[:300],
        "description": str(meta.get("description") or "")[:3000],
        "tags": [str(v)[:70] for v in (meta.get("tags") or [])[:16]],
    }
    try:
        answer = call(
            "identify", c, url=row["url"], kind=kind, meta=meta, images=images
        )
    except Problem as exc:
        raise ApiPause(str(exc), 1800) from exc
    if "review" in answer:
        raise Review(answer["review"])
    f = film(answer["title"], answer["year"], answer["original"], answer["imdb"])
    f["bot_caption"] = answer["caption"]
    return f


def report(c):
    r = call("status", c)
    print(
        f"Instaload @{r['username']} · {r['title']} ({r['chat']}) · /film {r['used']}/{r['limit']} сегодня UTC"
    )
    return r
