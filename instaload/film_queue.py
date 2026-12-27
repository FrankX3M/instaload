"""FilmQueue extension for FrankX3M/instaload. Loaded in its only polling process."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import pwd
import re
import shutil
import socket
import struct
import tempfile
from pathlib import Path

import httpx
import telegram as tg
from telegram.ext import CommandHandler, filters

from . import config, film, links
from . import film_ai as ai
from . import film_catalog as catalog

SOCKET = Path("/run/instaload-filmqueue/queue.sock")
BINDING = Path("/opt/instaload/filmqueue/target.json")
log = logging.getLogger("instaload.queue")


class Refuse(Exception):
    """Only these fixed messages may cross the local socket."""


def require(flag, message):
    if not flag:
        raise Refuse(message)


class Gateway:
    def __init__(self, instance, uid, gid):
        self.instance = instance
        self.bot = instance.app.bot
        self.profiles = instance.films
        self.uid = uid
        self.gid = gid
        self.tasks = set()
        self.busy = set()

    def grant_path(self, chat):
        return self.profiles.base / "filmqueue-access" / (str(int(chat)) + ".txt")

    def profile(self, chat, version=None):
        p = self.profiles.read(chat)
        require(
            p and p.scope in ("all", "channel") and p.key,
            "Нужен профиль /film для всей группы или канала",
        )
        require(
            version is None or p.version == version,
            "Привязка /film изменилась. Повторите настройку очереди",
        )
        grant = self.grant_path(chat)
        require(
            p.owner == config.ADMIN_ID
            or (grant.is_file() and grant.read_text().strip() == p.version),
            "Владелец профиля должен разрешить очередь в личке бота командой /queue ID allow",
        )
        return p

    async def command(self, update, context):
        msg = update.effective_message
        if (
            not msg
            or msg.chat.type != "private"
            or not msg.from_user
            or msg.forward_origin
        ):
            return
        args = context.args or []
        if (
            len(args) != 2
            or not re.fullmatch(r"-[1-9]\d{0,18}", args[0])
            or args[1] not in ("allow", "off", "status")
        ):
            await msg.reply_text(
                "Очередь · /queue ID status, /queue ID allow или /queue ID off. "
                "Разрешение включает платные распознавания в рамках лимита /film и отправку по расписанию сервера."
            )
            return
        try:
            chat = int(args[0])
            p = self.profiles.read(chat)
            require(
                p and p.owner == msg.from_user.id and p.scope in ("all", "channel"),
                "Нужен владелец профиля всей группы или канала.",
            )
            grant = self.grant_path(chat)
            if args[1] == "off":
                grant.parent.mkdir(mode=0o700, exist_ok=True)
                film.atomic_write_text(grant, "off:" + p.version)
                await msg.reply_text("Очередь отключена. Ручной /film сохранён.")
                return
            member = await self.bot.get_chat_member(chat, p.owner)
            require(
                member.status in film.ADMIN
                and getattr(self.profiles.read(chat), "version", None) == p.version,
                "Проверьте права и привязку /film.",
            )
            if args[1] == "allow":
                grant.parent.mkdir(mode=0o700, exist_ok=True)
                film.atomic_write_text(grant, p.version)
            self.check(chat, p.version)
            selected = self.binding() if BINDING.is_file() else {}
            enabled = (
                selected.get("chat") == chat
                and selected.get("version") == p.version
                and selected.get("live")
            )
            await msg.reply_text(
                f"Разрешение есть. Расписание на сервере {'включено' if enabled else 'выключено'}. "
                f"Сегодня использовано {p.usage()}/{film.LIMIT} запросов /film по UTC."
            )
        except Refuse as exc:
            await msg.reply_text(str(exc))
        except Exception as exc:  # noqa: BLE001 - prevent library errors from exposing secrets
            log.warning("filmqueue command: %s", type(exc).__name__)
            await msg.reply_text("Не удалось проверить настройки очереди.")

    def check(self, chat, version=None):
        p = self.profile(chat, version)
        grant = self.grant_path(chat)
        require(
            not grant.is_file() or grant.read_text().strip() != "off:" + p.version,
            "Очередь остановлена владельцем /film",
        )
        return p

    def binding(self):
        require(BINDING.is_file(), "Группа не привязана к FilmQueue")
        return json.loads(BINDING.read_text())

    def available(self):
        chats = []
        for path in sorted((self.profiles.base / "film-keys").glob("-*.enc")):
            if not re.fullmatch(r"-[1-9]\d{0,18}", path.stem):
                continue
            try:
                p = self.check(int(path.stem))
                chats.append({"id": p.chat, "scope": p.scope})
            except Exception as exc:  # noqa: BLE001 - prevent library errors from exposing secrets
                log.debug("filmqueue profile unavailable: %s", type(exc).__name__)
                continue
        return {"chats": chats, "bot": self.bot.username}

    async def rights(self, chat, version=None):
        p = self.check(chat, version)
        dest, owner, member = await asyncio.wait_for(
            asyncio.gather(
                self.bot.get_chat(chat),
                self.bot.get_chat_member(chat, p.owner),
                self.bot.get_chat_member(chat, self.bot.id),
            ),
            timeout=15,
        )
        require(
            dest.id == chat
            and dest.type
            in (("channel",) if p.scope == "channel" else ("group", "supergroup")),
            "Проверьте тип чата и область /film",
        )
        require(owner.status in film.ADMIN, "Владелец ключа больше не администратор")
        require(
            member.status in film.ADMIN
            and (
                dest.type != "channel"
                or member.status == "creator"
                or member.can_post_messages
            ),
            "Боту нужны права администратора и публикации",
        )
        return self.check(chat, p.version), dest

    def locked(self, req, live=True):
        target = self.binding()
        require(
            target["chat"] == req["chat"]
            and target["topic"] == req["topic"]
            and target["bot"] == self.bot.id,
            "Настройки группы или темы расходятся с привязкой",
        )
        require(not live or target["live"], "Расписание отключено при установке")
        return self.check(target["chat"], target["version"])

    def describe(self, p, dest):
        return {
            "chat": p.chat,
            "title": dest.title,
            "kind": str(dest.type),
            "version": p.version,
            "bot": self.bot.id,
            "username": self.bot.username,
            "used": p.usage(),
            "limit": film.LIMIT,
            "forum": bool(getattr(dest, "is_forum", False)),
        }

    async def identify(self, req, p):
        images = req["images"]
        require(
            isinstance(images, list)
            and 1 <= len(images) <= 5
            and all(
                isinstance(s, str)
                and len(s) <= 800000
                and base64.b64decode(s, validate=True).startswith(b"\xff\xd8")
                for s in images
            ),
            "Некорректные кадры",
        )
        evidence = ai.context(req["meta"], [])
        url = req["url"]
        platform = "instagram" if "instagram.com/" in url else "youtube"
        require(
            len(url) <= 256 and links.extract_urls(url) == [(platform, url)],
            "Некорректный источник",
        )
        p, dest = await self.rights(p.chat, p.version)
        self.locked(req)
        current = self.profiles.reserve(p.chat, p.version)
        require(current, "Исчерпан дневной лимит /film или изменён профиль")
        channel = p.scope == "channel"
        try:
            data = await asyncio.wait_for(
                ai.identify(current.key, evidence, images, channel=channel), 25
            )
            card = None
            if data.get("kind") in ("movie", "series"):
                with contextlib.suppress(Exception):
                    card = await asyncio.wait_for(catalog.lookup(data), 9)
            self.locked(req)
            result = self.render(
                data, card, evidence, url, platform, dest, channel, req.get("kind")
            )
            require(
                self.profiles.note(
                    p.chat,
                    p.version,
                    "Очередь · "
                    + ("готово" if "title" in result else "проверить название"),
                ),
                "Привязка /film изменилась",
            )
            return result
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            self.profiles.note(p.chat, p.version, f"Очередь · DeepSeek HTTP {status}")
            raise Refuse(f"DeepSeek HTTP {status}. Проверьте /film") from None
        except Exception:
            self.profiles.note(p.chat, p.version, "Очередь · ошибка распознавания")
            raise

    def render(self, data, card, evidence, url, platform, dest, channel, kind):
        title = str(data.get("title") or data.get("original") or "").strip()
        orig = str(data.get("original") or "").strip()
        year = catalog.release_year(data.get("year")) or getattr(card, "year", None)
        basis = data.get("basis")
        visible = catalog.normalize(evidence["title"] + " " + evidence["description"])
        named = any(
            len(n) >= 3 and n in visible for n in map(catalog.normalize, (title, orig))
        )
        if (
            not title
            or not year
            or data.get("kind") not in ("movie", "series")
            or basis not in ("named", "screen", "guess")
            or not card
            and not ((basis == "named" and named) or catalog.screen_match(data))
        ):
            return {"review": "Нет подтверждённого названия и года"}
        source = (
            links.source_line(links.clean_url(url, platform), platform)
            if config.SOURCE_LINK
            else None
        )
        if channel:
            source = ai.channel_footer(source, getattr(dest, "username", None))
        tag = {"review": "#обзор", "trailer": "#трейлер"}.get(kind, "")
        caption = ai.render(
            dict(data, year=year),
            evidence,
            self.instance.state.caption,
            source,
            tag,
            card,
            channel=channel,
        )
        require(caption, "Не удалось подготовить подпись")
        return {
            "title": title,
            "year": year,
            "original": orig,
            "imdb": getattr(card, "id", ""),
            "caption": caption,
        }

    async def send(self, req, p, reader):
        size = req["size"]
        require(
            type(size) is int
            and 0 < size < 48_000_000
            and 0 < len(req["caption"]) <= 2048,
            "Неверный размер MP4 или подписи",
        )
        require(
            shutil.disk_usage(config.TMP_DIR).free >= size + 20_000_000,
            "Недостаточно места в INSTALOAD_TMP_DIR",
        )
        with tempfile.TemporaryFile(dir=config.TMP_DIR) as f:
            while size:
                part = await reader.readexactly(min(size, 131072))
                f.write(part)
                size -= len(part)
            f.seek(0)
            require(f.read(12)[4:8] == b"ftyp", "Требуется MP4")
            f.seek(0)
            await self.rights(p.chat, p.version)
            self.locked(req)
            try:
                result = await self.bot.send_video(
                    chat_id=p.chat,
                    message_thread_id=req["topic"] or None,
                    video=tg.InputFile(f, filename="film.mp4", read_file_handle=False),
                    caption=req["caption"],
                    parse_mode="HTML",
                    supports_streaming=True,
                )
                if result.message_id > 0:
                    return {"state": "sent", "number": result.message_id}
            except tg.error.RetryAfter as exc:
                delay = exc.retry_after
                return {
                    "state": "ready",
                    "number": 429,
                    "wait": int(
                        delay.total_seconds()
                        if hasattr(delay, "total_seconds")
                        else delay
                    ),
                }
            except (tg.error.BadRequest, tg.error.Forbidden) as exc:
                return {
                    "state": "review",
                    "number": 403 if isinstance(exc, tg.error.Forbidden) else 400,
                }
            except Exception as exc:  # noqa: BLE001 - prevent library errors from exposing secrets
                log.warning("filmqueue delivery unknown: %s", type(exc).__name__)
            return {"state": "uncertain", "number": 0}

    async def handle(self, req, reader):
        action = req["op"]
        if action == "list":
            return self.available()
        if action == "verify":
            p, _ = await self.rights(req["chat"], req["version"])
            try:
                valid = await ai.valid_key(p.key)
            except Exception as exc:
                raise Refuse(
                    "Instaload не смог проверить доступ к модели DeepSeek. Проверьте /film"
                ) from exc
            self.check(p.chat, p.version)
            require(
                valid, "DeepSeek не подтвердил доступ к модели. Проверьте профиль /film"
            )
            return {"valid": True}
        if action == "inspect":
            return self.describe(*await self.rights(req["chat"]))
        p = self.locked(req, live=action != "status")
        if action == "status":
            return self.describe(*await self.rights(p.chat, p.version))
        if action == "preflight":
            size = req.get("size", 48_000_000)
            require(
                type(size) is int and 0 < size <= 48_000_000, "Неизвестный размер MP4"
            )
            require(
                shutil.disk_usage(config.TMP_DIR).free >= size + 20_000_000,
                "Недостаточно места у Instaload. MP4 остаётся в очереди",
            )
            await self.rights(p.chat, p.version)
            return {"ready": True}
        if action == "ready":
            require(p.usage() < film.LIMIT, "Исчерпан дневной лимит /film")
            return {"ready": True}
        require(
            action in ("send", "identify") and action not in self.busy,
            "Задача уже выполняется",
        )
        self.busy.add(action)
        try:
            if action == "identify":
                return await self.identify(req, p)
            return await self.send(req, p, reader)
        finally:
            self.busy.discard(action)

    async def client(self, reader, writer):
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            cred = writer.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, 12
            )
            if struct.unpack("3i", cred)[1] != self.uid or len(self.tasks) > 5:
                return
            try:
                async with asyncio.timeout(15):
                    size = int.from_bytes(await reader.readexactly(4), "big")
                    if not 0 < size <= 4_300_000:
                        return
                    req = json.loads(await reader.readexactly(size))
                async with asyncio.timeout(260 if req["op"] == "send" else 60):
                    answer = await self.handle(req, reader)
            except Refuse as exc:
                answer = {"error": str(exc)}
            except Exception as exc:  # noqa: BLE001 - prevent library errors from exposing secrets
                log.warning("filmqueue: %s", type(exc).__name__)
                answer = {"error": "Ошибка связи с Instaload или Telegram"}
            writer.write(json.dumps(answer).encode() + b"\n")
            await writer.drain()
        except (OSError, ConnectionError):
            pass
        finally:
            self.tasks.discard(task)
            writer.close()

    async def open(self):
        self.server = await asyncio.start_unix_server(self.client, path=str(SOCKET))
        try:
            # The systemd drop-in adds only the worker group. Still verify
            # SO_PEERCRED on each connection, in addition to the file mode.
            os.chown(SOCKET, -1, self.gid)
            SOCKET.chmod(0o660)
        except BaseException:
            await self.close()
            raise

    async def close(self):
        self.server.close()
        await self.server.wait_closed()
        tasks = list(self.tasks)
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def open_gateway(instance):
    account = pwd.getpwnam("filmqueue")
    gateway = Gateway(instance, account.pw_uid, account.pw_gid)
    await gateway.open()
    try:
        instance.app.add_handler(
            CommandHandler("queue", gateway.command, filters=filters.ChatType.PRIVATE)
        )
    except BaseException:
        await gateway.close()
        raise
    log.info("FilmQueue connected")
    return gateway
