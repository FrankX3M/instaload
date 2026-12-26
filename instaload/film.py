"""Профили DeepSeek. У каждого чата один владелец, смена области требует нового ввода ключа."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cryptography.fernet import Fernet
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ChatType

from . import config, film_ai
from .state import atomic_write_text

SECRET = re.compile(r"(?<!\S)sk-[a-zA-Z0-9_-]{12,}")
LIMIT = max(1, config._env_int("FILM_DAILY_LIMIT", 30))
ADMIN = {"administrator", "creator"}


def day() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


@dataclass
class Profile:
    chat: int
    owner: int
    scope: str
    key: str = field(repr=False)
    version: str = field(default_factory=lambda: secrets.token_hex(12))
    date: str = field(default_factory=day)
    used: int = 0
    last: str = "ещё нет запросов"
    comments: bool = False

    def matches(self, uid: int | None, channel: bool) -> bool:
        if channel:
            return self.scope == "channel"
        return self.scope == "all" or (self.scope == "me" and uid == self.owner)

    def usage(self) -> int:
        return self.used if self.date == day() else 0


@dataclass(frozen=True)
class ReelGrant:
    version: str
    code: str
    expires: float
    inode: int
    modified: int


class Profiles:
    """Синхронные операции над маленькими файлами выполняет один event loop."""

    def __init__(self, base: Path):
        self.base = base
        self.pending = {}
        # Разрешение только на один код Reels в заданном канале. Не переживает рестарт.
        self.reels: dict[int, ReelGrant] = {}

    def _cipher(self, create=False):
        master = self.base / ".film-master"
        if create and not master.exists():
            self.base.mkdir(mode=0o700, parents=True, exist_ok=True)
            with os.fdopen(os.open(master, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as fh:
                fh.write(Fernet.generate_key())
        return Fernet(master.read_bytes())

    def _path(self, chat: int):
        return self.base / "film-keys" / f"{int(chat)}.enc"

    def read(self, chat: int):
        path = self._path(chat)
        if not path.exists():
            return None
        p = Profile(**json.loads(self._cipher().decrypt(path.read_bytes())))
        if p.chat != chat:
            raise ValueError("chat mismatch")
        return p

    def write(self, profile):
        data = json.dumps(asdict(profile)).encode()
        cipher = self._cipher(create=True)
        path = self._path(profile.chat)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        atomic_write_text(path, cipher.encrypt(data).decode())

    def revoke(self, chat):
        self.reels.pop(chat, None)
        self._path(chat).unlink(missing_ok=True)
        for uid, item in list(self.pending.items()):
            if item[0] == chat:
                self.pending.pop(uid, None)

    def cancel(self, uid):
        return self.pending.pop(uid, None) is not None

    def reserve(self, chat, version):
        # Между проверкой и записью нет await. Учитываем и неуспешные попытки.
        p = self.read(chat)
        if not p or p.version != version or p.usage() >= LIMIT:
            return None
        p.used, p.date, p.last = p.usage() + 1, day(), "запрос отправлен"
        self.write(p)
        return p

    def note(self, chat, version, result):
        p = self.read(chat)
        if p and p.version == version:
            p.last = result
            self.write(p)
            return True
        return False

    async def take_reel(self, bot, chat, version, code, cookies):
        grant = self.reels.get(chat)
        if not grant or (grant.version, grant.code) != (version, code):
            return None
        self.reels.pop(chat, None)
        if time.monotonic() >= grant.expires:
            return None
        profile = self.read(chat)
        if not profile or profile.version != version or profile.scope != "channel":
            return None
        member = await asyncio.wait_for(bot.get_chat_member(chat, profile.owner), timeout=6)
        current = self.read(chat)
        if (member.status not in ADMIN or not current or current.version != version
                or time.monotonic() >= grant.expires):
            return None
        path = cookies.path_for(profile.owner)
        if path:
            stat = path.stat()
            if (stat.st_ino, stat.st_mtime_ns) == (grant.inode, grant.modified):
                return path
        return None

    async def command(self, message, bot, args, *, cookies=None):
        """В группе доступны навигация и отключение. Подключение только в ЛС."""
        if message.chat.type != ChatType.PRIVATE:
            chat = message.chat_id
            p = self.read(chat)
            if args == ["off"] and message.chat.type != ChatType.CHANNEL:
                if message.from_user and not message.sender_chat:
                    uid = message.from_user.id
                    if (await bot.get_chat_member(chat, uid)).status in ADMIN:
                        self.revoke(chat)
                        await message.reply_text("Фильм отключён. Ключ удалён с сервера.")
                        return
                await message.reply_text("Отключить Фильм может администратор от личного аккаунта.")
                return
            rows = []
            if message.chat.type != ChatType.CHANNEL:
                rows.append([InlineKeyboardButton("Только мои ссылки",
                            url=f"https://t.me/{bot.username}?start=film_{chat}_me")])
            title = "Для канала" if message.chat.type == ChatType.CHANNEL else "Для всей группы"
            rows.append([InlineKeyboardButton(title, url=f"https://t.me/{bot.username}?start=film_{chat}_all")])
            await message.reply_text(
                f"🎬 Фильм · {status(p)}\nID чата {chat}\n"
                "Настройка для администратора в личке бота. Не публикуйте ключ здесь.\n"
                f"Отключение в личке — /film {chat} off", reply_markup=InlineKeyboardMarkup(rows))
            return

        uid = message.from_user.id
        self.cancel(uid)
        single = (len(args) == 3 and args[1] == "ig"
                  and bool(re.fullmatch(r"[a-zA-Z0-9_-]{5,32}", args[2])))
        if ((len(args) not in (1, 2) and not single) or not re.fullmatch(r"-[1-9]\d{0,18}|@[a-zA-Z0-9_]{4,32}", args[0])
                or (len(args) == 2 and args[1] not in ("me", "all", "off", "status", "comments", "no_comments"))):
            await message.reply_text(
                "🎬 В группе отправь /film и выбери режим. Для канала отправь мне /film @имя_канала "
                "или /film -1001234567890. Проверь права администратора у себя и бота.\n"
                "/film ID comments или /film ID no_comments — включить или отключить комментарии канала\n"
                "/film ID ig КОД — разово разрешить мои cookies для одного Reels в канале\n"
                "/film ID status — состояние\n/film ID off — удалить ключ\n/cancel — отменить ввод")
            return
        target = int(args[0]) if args[0].startswith("-") else args[0]
        action = args[1] if len(args) >= 2 else "me"
        # По числовому ID владелец может отозвать свой ключ даже после выхода из группы.
        if action == "off" and isinstance(target, int):
            existing = self.read(target)
            if existing and existing.owner == uid:
                self.revoke(target)
                await message.reply_text(f"Фильм отключён для {target}. Ключ удалён с сервера.")
                return
        dest = await bot.get_chat(target)
        if dest.type not in (ChatType.GROUP, ChatType.SUPERGROUP, ChatType.CHANNEL):
            await message.reply_text("Нужна группа или канал.")
            return
        chat = dest.id
        role = (await bot.get_chat_member(chat, uid)).status
        if role not in ADMIN:
            await message.reply_text("Нужны права администратора этого чата.")
            return
        p = self.read(chat)
        if single:
            if (not p or p.scope != "channel" or p.owner != uid or dest.type != ChatType.CHANNEL
                    or not cookies or getattr(message, "forward_origin", None)):
                await message.reply_text("Нужны права владельца ключа подключённого канала.")
                return
            path = cookies.path_for(uid)
            if not path:
                await message.reply_text("Сначала добавьте cookies Instagram в личке через /cookies.")
                return
            stat = path.stat()
            code = args[2]
            self.reels[chat] = ReelGrant(p.version, code, time.monotonic() + 300, stat.st_ino, stat.st_mtime_ns)
            await message.reply_text(
                f"Для канала {dest.title} ({chat}) разрешена одна загрузка с вашими cookies. "
                f"В течение 5 минут опубликуйте в нём https://www.instagram.com/reel/{code}/ "
                "только если видео можно показывать всем подписчикам.")
            return
        if action in ("comments", "no_comments"):
            if not p or dest.type != ChatType.CHANNEL or p.scope != "channel" or p.owner != uid:
                await message.reply_text("Эту настройку меняет владелец ключа в подключённом канале.")
                return
            p.comments = action == "comments"
            self.write(p)
            note = ("Комментарии включены. В DeepSeek уйдут до 12 фрагментов из Instagram и YouTube."
                    if p.comments else "Комментарии для распознавания в канале отключены.")
            await message.reply_text(f"{dest.title} ({chat}) · {note}")
            return
        if action == "status":
            details = f"\nПоследняя проверка · {p.last}" if p else ""
            if p and p.scope == "channel":
                details += "\nКомментарии · " + ("вкл" if p.comments else "выкл")
            await message.reply_text(f"{dest.title} ({chat}) · {status(p)}" + details)
            return
        if action == "off":
            self.revoke(chat)
            await message.reply_text(f"Фильм отключён для {chat}. Привязка удалена.")
            return
        if p and p.owner != uid:
            await message.reply_text("Подключён другой администратор. Сначала отключите прежнюю привязку.")
            return
        scope = "channel" if dest.type == ChatType.CHANNEL else action
        # Нельзя принять ключ до доставки приглашения или после /cancel во время отправки.
        ticket = (chat, scope, 0, p.version if p else None)
        self.pending[uid] = ticket
        await message.reply_text(
            f"🎬 {dest.title} ({chat}) · {SCOPES[scope]}\n"
            f"На ваш ключ спишется стоимость до {LIMIT} запросов в сутки. "
            "DeepSeek получит до 5 кадров, текст, теги и при включении комментариев — фрагменты обсуждения. "
            "Для сверки рейтинга бот отправит название в Cinemeta и при необходимости в IMDbAPI.dev. "
            "Установится режим для этого чата. Владелец сервера может получить доступ к ключу.\n\n"
            "В течение 5 минут пришлите отдельным сообщением только ключ DeepSeek (sk-…). "
            "Бот попробует удалить сообщение до проверки ключа. /cancel — отменить.")

        if self.pending.get(uid) is ticket:
            self.pending[uid] = (chat, scope, time.monotonic() + 300, ticket[3])

    async def secret(self, message, bot):
        """Не отвечаем цитатой на сообщение с ключом, не выводим ключ или полный текст ошибки."""
        uid = message.from_user.id if message.from_user else None
        item = self.pending.get(uid)
        removed = False
        try:
            removed = await message.delete()
        except Exception:
            pass
        if message.chat.type != ChatType.PRIVATE:
            await bot.send_message(message.chat_id,
                "⚠️ Похоже, опубликован ключ. Отзовите его в DeepSeek. Новый вводите только в личке бота.")
            return

        async def tell(text):
            await bot.send_message(uid, text)

        if not removed:
            await tell("Не удалось удалить сообщение. Ключ не сохранён. Удалите сообщение и замените ключ.")
            return
        key = message.text.strip()
        if not item or self.pending.get(uid) is not item or item[2] <= time.monotonic():
            await tell("Нет активной настройки. Выберите группу или канал через /film.")
            return
        if not SECRET.fullmatch(key) or len(key) > 256 or message.forward_origin:
            await tell("Пришлите ключ отдельным текстом без команд и пересылки.")
            return
        chat, scope, expires, expected = item
        if not await film_ai.valid_key(key):
            await tell("Не удалось подтвердить ключ через DeepSeek /models. Проверьте ключ и доступность API.")
            return
        role = (await bot.get_chat_member(chat, uid)).status
        p = self.read(chat)
        if (role not in ADMIN or self.pending.get(uid) is not item or time.monotonic() >= expires
                or (p.version if p else None) != expected or (p and p.owner != uid)):
            await tell("Настройка изменилась или истекла. Начните заново через /film.")
            return
        self.write(Profile(chat, uid, scope, key, used=p.usage() if p else 0,
                           comments=bool(p and p.comments and scope == "channel")))
        self.cancel(uid)
        await tell(f"✅ Фильм включён для {chat} · {SCOPES[scope]}\n"
                   f"/film {chat} status — проверить\n/film {chat} off — отключить и удалить ключ")


SCOPES = {"me": "только ссылки владельца ключа", "all": "ссылки всей группы", "channel": "посты канала"}


def status(p):
    return f"{SCOPES[p.scope]} · {p.usage()}/{LIMIT} сегодня (UTC)" if p else "выключен"
