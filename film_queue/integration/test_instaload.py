"""Integration with the local Instaload package. No remote services."""

import asyncio
import datetime as dt
import json
import os
import socket
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import configure
from engine import client
from engine.core import Config, Problem, connect, remember
from engine.post import tick
from engine.work import prepare
from instaload import film_queue as bridge
from instaload.bot import InstaloadBot
from test_bot import IG, SOURCE, Fake

CHAT = -100112
OWNER = 71
KEY = "synthetic-key-for-tests"


class Integration(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.profile = bridge.film.Profile(CHAT, OWNER, "all", KEY)
        self.profiles = bridge.film.Profiles(self.root / "instaload")
        self.profiles.write(self.profile)
        self.dest = NS(
            id=CHAT,
            type="supergroup",
            title="Studio",
            username="studio",
            is_forum=False,
        )
        self.bot = NS(
            id=45,
            username="mockbot",
            get_chat=AsyncMock(return_value=self.dest),
            get_chat_member=AsyncMock(
                return_value=NS(status="administrator", can_post_messages=True)
            ),
            send_video=AsyncMock(return_value=NS(message_id=212)),
        )
        self.app = NS(
            app=NS(bot=self.bot), films=self.profiles, state=NS(caption="MyCaption")
        )
        self.g = bridge.Gateway(self.app, os.getuid(), os.getgid())
        self.cfg = Config(
            self.root / "queue",
            {
                "RECOGNIZER": "bridge",
                "TELEGRAM_CHAT_ID": str(CHAT),
                "PUBLISH_ENABLED": "1",
                "MAX_INPUT_MB": "1",
                "IMPORT_HISTORY": "0",
                "SOURCE_PAUSE": "1",
            },
        )
        self.cfg.channels.write_text(IG + " | trailer\n")
        self.cfg.base.joinpath(".env").write_text("DAILY_LIMIT=10\nIMPORT_HISTORY=0\n")
        self.inspect_path = self.root / "target.json"
        self.sock = self.root / "bridge.sock"
        for obj, key, value in [
            (bridge, "SOCKET", self.sock),
            (client, "SOCKET", str(self.sock)),
            (bridge, "BINDING", self.inspect_path),
            (bridge.config, "TMP_DIR", self.root),
            (bridge.config, "ADMIN_ID", OWNER),
            (bridge.config, "SOURCE_LINK", True),
            (bridge.film, "LIMIT", 30),
            (bridge.ai, "valid_key", AsyncMock(return_value=True)),
            (
                client.pwd,
                "getpwnam",
                lambda _: NS(pw_uid=os.getuid(), pw_gid=os.getgid()),
            ),
            (
                bridge.catalog,
                "lookup",
                AsyncMock(
                    return_value=bridge.catalog.Card(
                        "tt1234567", "8.9", (), (), (), 2020
                    )
                ),
            ),
            (
                bridge.ai,
                "identify",
                AsyncMock(
                    return_value={
                        "title": "Мой тест",
                        "year": 2020,
                        "basis": "named",
                        "kind": "movie",
                        "original": "Test",
                        "summary": "Demo",
                    }
                ),
            ),
        ]:
            stack.enter_context(patch.object(obj, key, value))
        self.target = {
            "chat": CHAT,
            "version": self.profile.version,
            "live": True,
            "topic": 0,
            "bot": self.bot.id,
        }
        self.bind()
        # On restricted CI hosts use real connected Unix socket pairs while
        # replacing only the listener and dial. Protocol, peer checks and streams stay real.
        if os.environ.get("TEST_SOCKETPAIR"):
            loop = asyncio.get_running_loop()
            self.current = self.g

            async def accept(srv):
                r, w = await asyncio.open_connection(sock=srv)
                await self.current.client(r, w)

            async def listen(gateway):
                self.current = gateway
                gateway.server = NS(close=lambda: None, wait_closed=AsyncMock())

            def dial():
                srv, cli = socket.socketpair()
                asyncio.run_coroutine_threadsafe(accept(srv), loop)
                return cli

            stack.enter_context(patch.object(bridge.Gateway, "open", listen))
            stack.enter_context(patch.object(client, "dial", dial))
        await self.g.open()
        self.addAsyncCleanup(self.g.close)
        self.now = dt.datetime(2026, 12, 26, 10, 0, tzinfo=self.cfg.tz)
        with closing(connect(self.cfg)) as db:
            remember(db, IG, SOURCE)

    def bind(self):
        self.inspect_path.write_text(json.dumps(self.target))

    async def rpc(self, op):
        return await asyncio.to_thread(client.call, op, self.cfg)

    def process(self):
        with closing(connect(self.cfg)) as db:
            prepare(self.cfg, db, 1, fetch=Fake())
            return dict(db.execute("select * from items where id=1").fetchone())

    def send(self):
        with closing(connect(self.cfg)) as db:
            return tick(self.cfg, db, self.now)

    async def test_native_flow(self):
        data = await self.rpc("status")
        self.assertNotIn(KEY, str(data))
        row = await asyncio.to_thread(self.process)
        self.assertEqual(row["state"], "ready")
        self.assertIn("8.9", row["bot_caption"])
        self.assertIn("Источник", row["bot_caption"])
        self.assertIn("MyCaption", row["bot_caption"])
        self.assertEqual(self.profiles.read(CHAT).usage(), 1)
        self.assertEqual(bridge.ai.identify.await_args.args[0], KEY)
        self.assertIn("sent", await asyncio.to_thread(self.send))
        self.assertIn("занят", await asyncio.to_thread(self.send))
        self.bot.send_video.assert_awaited_once()
        self.assertEqual(self.bot.send_video.await_args.kwargs["chat_id"], CHAT)
        self.assertEqual(
            self.bot.send_video.await_args.kwargs["caption"], row["bot_caption"]
        )
        self.assertFalse(self.cfg.video(1).exists())
        self.assertNotIn(KEY.encode(), self.cfg.db.read_bytes())

    async def test_no_secret_setup(self):
        self.inspect_path.unlink()
        with patch("builtins.input", side_effect=["15", "ДА"]):
            result = await asyncio.to_thread(configure.configure, self.cfg.base)
        self.assertEqual(result, self.target)
        body = self.cfg.base.joinpath(".env").read_text()
        self.assertNotIn(KEY, body)
        self.assertNotIn("TOKEN", body)
        self.assertIn("DAILY_LIMIT='15'", body)

    async def test_bad_key_no_change(self):
        before = (self.cfg.base / ".env").read_bytes()
        bridge.ai.valid_key.return_value = False
        with (
            patch("builtins.input", side_effect=["10", "YES"]),
            self.assertRaisesRegex(Problem, "DeepSeek"),
        ):
            await asyncio.to_thread(configure.configure, self.cfg.base)
        self.assertEqual((self.cfg.base / ".env").read_bytes(), before)
        self.assertEqual(self.profiles.read(CHAT).usage(), 0)
        bridge.ai.identify.assert_not_called()

    async def test_no_me(self):
        self.profile.scope = "me"
        self.profiles.write(self.profile)
        self.assertFalse(self.g.available()["chats"])
        with self.assertRaises(Problem):
            await self.rpc("ready")

    async def test_no_cross_chat(self):
        for key in ["topic", "bot", "chat"]:
            self.target[key] += 1
            self.bind()
            with self.assertRaises(Problem):
                await self.rpc("ready")
            self.target[key] -= 1

    async def test_limited(self):
        self.profile.used = 30
        self.profiles.write(self.profile)
        with self.assertRaisesRegex(Problem, "лимит"):
            await asyncio.to_thread(self.process)
        with closing(sqlite3.connect(self.cfg.db)) as db:
            self.assertEqual(
                db.execute("select count(*) from attempts").fetchone()[0], 0
            )
        bridge.ai.identify.assert_not_called()

    async def test_no_live(self):
        self.target["live"] = False
        self.bind()
        with self.assertRaises(Problem):
            await self.rpc("ready")
        self.assertEqual((await self.rpc("status"))["chat"], CHAT)

    async def test_no_rights(self):
        self.bot.get_chat_member.return_value.status = "member"
        with self.assertRaisesRegex(Problem, "администратор"):
            await self.rpc("status")

    async def test_revocation(self):
        row = await asyncio.to_thread(self.process)
        self.assertEqual(row["state"], "ready")
        self.profiles.revoke(CHAT)
        self.assertIn("/film", await asyncio.to_thread(self.send))
        self.bot.send_video.assert_not_called()
        with closing(sqlite3.connect(self.cfg.db)) as db:
            self.assertEqual(db.execute("select count(*) from slots").fetchone()[0], 0)
        self.profiles.write(bridge.film.Profile(CHAT, OWNER, "all", "replacement"))
        with self.assertRaisesRegex(Problem, "изменилась"):
            await self.rpc("ready")

    async def test_channel(self):
        self.profile.scope = self.dest.type = "channel"
        self.profiles.write(self.profile)
        row = await asyncio.to_thread(self.process)
        self.assertEqual(row["state"], "ready")
        self.assertIn("Подписаться", row["bot_caption"])
        self.assertTrue(bridge.ai.identify.await_args.kwargs["channel"])

    async def test_owner_consent(self):
        msg = NS(
            chat=NS(type="private"),
            from_user=NS(id=OWNER),
            forward_origin=None,
            reply_text=AsyncMock(),
        )
        with patch.object(bridge.config, "ADMIN_ID", None):
            self.assertFalse(self.g.available()["chats"])
            for state, ok in (("allow", True), ("off", False), ("allow", True)):
                await self.g.command(
                    NS(effective_message=msg), NS(args=[str(CHAT), state])
                )
                self.assertEqual(bool(self.g.available()["chats"]), ok)
        await self.g.command(NS(effective_message=msg), NS(args=[str(CHAT), "off"]))
        with self.assertRaises(Problem):
            await self.rpc("ready")

    async def test_uncertain(self):
        await asyncio.to_thread(self.process)
        self.bot.send_video.side_effect = TimeoutError
        self.assertIn("uncertain", await asyncio.to_thread(self.send))
        self.assertIn("занят", await asyncio.to_thread(self.send))
        self.bot.send_video.assert_awaited_once()

    async def test_untrusted_uid(self):
        self.g.uid += 1
        with self.assertRaises(Problem):
            await self.rpc("status")

    async def test_registration(self):
        await self.g.close()
        handlers = []
        self.app.app.add_handler = handlers.append
        gateway = await bridge.open_gateway(self.app)
        try:
            self.assertEqual(len(handlers), 1)
            self.assertIn("queue", handlers[0].commands)
            self.assertEqual((await self.rpc("status"))["chat"], CHAT)
            if not os.environ.get("TEST_SOCKETPAIR"):
                self.assertEqual(self.sock.stat().st_mode & 0o777, 0o660)
        finally:
            await gateway.close()

    async def test_bot_hooks(self):
        bot = object.__new__(InstaloadBot)
        bot.app = self.app.app
        bot.film_queue = None
        bot.app.bot.get_me = AsyncMock(return_value=NS(username="mockbot"))
        bot.app.bot.set_my_commands = AsyncMock()

        async def idle():
            await asyncio.sleep(10)

        bot.background_cleanup = idle
        for enabled in (False, True):
            gateway = NS(close=AsyncMock())
            with (
                patch.object(bridge.config, "WORKERS", 0),
                patch.object(bridge.config, "FILM_QUEUE", enabled),
                patch("instaload.bot.cleanup_stale_tmp", return_value=(0, 0)),
                patch.object(
                    bridge, "open_gateway", AsyncMock(return_value=gateway)
                ) as create,
            ):
                await bot._post_init(bot.app)
                await bot._post_stop(bot.app)
                self.assertEqual(create.await_count, int(enabled))
                self.assertEqual(gateway.close.await_count, int(enabled))
                self.assertIsNone(bot.film_queue)


class GatewaySetup(unittest.IsolatedAsyncioTestCase):
    async def test_restrict_listener_before_use(self):
        with tempfile.TemporaryDirectory() as tmp:
            node = Path(tmp, "socket")
            node.touch(mode=0o600)
            gateway = bridge.Gateway(
                NS(app=NS(bot=NS()), films=NS()), os.getuid(), os.getgid()
            )
            listener = NS(close=lambda: None, wait_closed=AsyncMock())
            with (
                patch.object(bridge, "SOCKET", node),
                patch.object(
                    asyncio, "start_unix_server", AsyncMock(return_value=listener)
                ),
            ):
                await gateway.open()
                self.assertEqual(node.stat().st_mode & 0o777, 0o660)
                await gateway.close()
            listener.wait_closed.assert_awaited_once()

    async def test_close_when_group_assignment_fails(self):
        gateway = bridge.Gateway(
            NS(app=NS(bot=NS()), films=NS()), os.getuid(), os.getgid()
        )
        listener = NS(close=lambda: None, wait_closed=AsyncMock())
        with (
            patch.object(
                asyncio, "start_unix_server", AsyncMock(return_value=listener)
            ),
            patch.object(bridge.os, "chown", side_effect=PermissionError),
            self.assertRaises(PermissionError),
        ):
            await gateway.open()
        listener.wait_closed.assert_awaited_once()

    async def test_optional_extension_failure_does_not_stop_bot(self):
        bot = object.__new__(InstaloadBot)
        bot.app = NS(
            bot=NS(
                get_me=AsyncMock(return_value=NS(username="test")),
                set_my_commands=AsyncMock(),
            )
        )
        bot.film_queue = None
        bot.background_cleanup = AsyncMock()
        with (
            patch.object(bridge.config, "WORKERS", 0),
            patch.object(bridge.config, "FILM_QUEUE", True),
            patch("instaload.bot.cleanup_stale_tmp", return_value=(0, 0)),
            patch.object(bridge, "open_gateway", side_effect=OSError("internal")),
            self.assertLogs(level="WARNING") as logs,
        ):
            await bot._post_init(bot.app)
            self.assertIsNone(bot.film_queue)
            self.assertTrue(bot.tasks)
            await bot._post_stop(bot.app)
        self.assertNotIn("internal", " ".join(logs.output))
