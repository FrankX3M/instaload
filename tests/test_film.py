"""Проверка без ключа, платных вызовов и подключения к Telegram."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from instaload import config, film, film_ai, media
from instaload.bot import InstaloadBot
from instaload.state import State

KEY = "sk-" + "test" * 8
run = asyncio.run


def msg(uid=7, chat=7, typ="private", text=KEY):
    return NS(chat_id=chat, chat=NS(type=typ), from_user=NS(id=uid) if uid else None,
              forward_origin=None, sender_chat=None, text=text,
              reply_text=AsyncMock(), delete=AsyncMock(return_value=True), reply_video=AsyncMock())


def client(typ="supergroup", role="administrator"):
    return NS(username="TestBot", send_message=AsyncMock(),
              get_chat=AsyncMock(return_value=NS(id=-123, title="Коллекция", type=typ)),
              get_chat_member=AsyncMock(return_value=NS(status=role)))


@pytest.mark.parametrize("typ,args,scope", [
    ("supergroup", ["-123"], "me"), ("supergroup", ["-123", "all"], "all"),
    ("channel", ["@testchannel"], "channel")])
def test_connect_and_revoke(tmp_path, monkeypatch, typ, args, scope):
    profiles, m, tg = film.Profiles(tmp_path), msg(), client(typ)
    monkeypatch.setattr(film_ai, "valid_key", AsyncMock(return_value=True))
    run(profiles.command(m, tg, args))
    run(profiles.secret(m, tg))
    m.delete.assert_awaited_once()
    p = film.Profiles(tmp_path).read(-123)
    assert (p.owner, p.scope, p.key) == (7, scope, KEY)
    assert KEY not in repr(p) + str(tg.send_message.await_args_list)
    assert profiles.read(-124) is None
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes()
            assert path.stat().st_mode & 0o077 == 0
    run(profiles.command(msg(8, 8), tg, ["-123", "all"]))
    assert 8 not in profiles.pending
    tg.get_chat_member.return_value.status = "left"
    run(profiles.command(m, tg, ["-123", "off"]))
    assert profiles.read(-123) is None


def test_reject_public_and_non_admin(tmp_path, monkeypatch):
    profiles, tg = film.Profiles(tmp_path), client(role="member")
    validate = AsyncMock(return_value=True)
    monkeypatch.setattr(film_ai, "valid_key", validate)
    group = msg(7, -123, "supergroup")
    run(profiles.command(group, tg, []))
    buttons = group.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
    assert buttons[0][0].url.endswith("?start=film_-123_me")
    assert buttons[1][0].url.endswith("?start=film_-123_all")
    run(profiles.secret(group, tg))
    group.delete.assert_awaited_once()
    run(profiles.command(msg(), tg, ["-123"]))
    run(profiles.secret(msg(), tg))
    validate.assert_not_awaited()
    assert not profiles.pending and not list(tmp_path.iterdir())


@pytest.mark.parametrize("case", ["other", "expired", "delete", "key", "cancel", "role", "forward"])
def test_failed_setup_never_replaces_key(tmp_path, monkeypatch, case):
    profiles, tg, m = film.Profiles(tmp_path), client(), msg()
    profiles.write(film.Profile(-123, 7, "me", KEY + "old"))
    run(profiles.command(m, tg, ["-123", "all"]))
    monkeypatch.setattr(film_ai, "valid_key", AsyncMock(return_value=case != "key"))
    if case == "other":
        m = msg(8, 8)
    if case == "expired":
        profiles.pending[7] = (-123, "all", 0, None)
    if case == "delete":
        m.delete.side_effect = RuntimeError()
    if case == "cancel":
        profiles.cancel(7)
    if case == "role":
        tg.get_chat_member.return_value.status = "member"
    if case == "forward":
        m.forward_origin = True
    run(profiles.secret(m, tg))
    assert profiles.read(-123).key == KEY + "old"


def test_reservations(tmp_path, monkeypatch):
    monkeypatch.setattr(film, "LIMIT", 1)
    profiles = film.Profiles(tmp_path)
    p = film.Profile(-123, 7, "all", KEY)
    profiles.write(p)
    assert profiles.reserve(-123, "other") is None
    assert profiles.reserve(-123, p.version).used == 1
    assert film.Profiles(tmp_path).reserve(-123, p.version) is None
    monkeypatch.setattr(film, "day", lambda: "tomorrow")
    assert profiles.reserve(-123, p.version).used == 1
    profiles.revoke(-123)
    assert not profiles.note(-123, p.version, "old") and profiles.read(-123) is None


def test_fan_and_uncertain_titles():
    data = {"kind": "fan", "basis": "guess", "title": "Один дома", "year": 2026,
            "summary": "Рождество <35 лет спустя>", "tags": ["семейная комедия", "Рождество", "лет"]}
    evidence = {"title": "", "description": "Новое Рождество"}
    out = film_ai.render(data, evidence, "Моя & твоя", "<a>source</a>", "#потом")
    assert "Один дома" in out and "монтаж" in out and "2026" not in out
    assert "#один_дома" in out and "#семейная_комедия" in out and "#лет" not in out
    assert "#потом" in out and "Моя &amp; твоя" in out and "&lt;35" in out and out.endswith("</a>")
    data.update(kind="movie", basis="named")
    assert "Вероятно" in film_ai.render(data, evidence, None, None, "")
    data.update(kind="unknown")
    assert "Один дома" not in film_ai.render(data, evidence, None, None, "")


def test_api_request(monkeypatch):
    def handle(req):
        assert req.headers["authorization"] == "Bearer " + KEY
        assert req.url.host == "api.deepseek.com"
        if req.url.path == "/models":
            return httpx.Response(200, json={"data": [{"id": film_ai.MODEL}]})
        assert req.url.path == "/chat/completions"
        body = json.loads(req.content)
        assert not any(b in req.content for b in [b"private-user", b"secret-id", b"example.org", KEY.encode()])
        assert body["messages"][1]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop",
            "message": {"content": '{"kind":"unknown"}'}}]})
    cls = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: cls(transport=httpx.MockTransport(handle), **kw))
    assert run(film_ai.valid_key(KEY))
    ev = film_ai.context({"title": "Video by private-user", "description": "test https://example.org"},
                         [{"author_id": "secret-id", "text": "test @private-user " + KEY}])
    assert run(film_ai.identify(KEY, ev, ["abc"])) == {"kind": "unknown"}


@pytest.mark.parametrize("scope,uid,typ,case,expected", [
    ("me", 7, "supergroup", "ok", True), ("me", 8, "supergroup", "ok", False),
    ("all", 8, "supergroup", "ok", True), ("channel", None, "channel", "ok", True),
    ("channel", None, "channel", "timeout", True),
    ("me", 7, "supergroup", "off", False), ("all", 7, "supergroup", "demote", False),
    ("me", 7, "supergroup", "timeout", True), ("me", 7, "supergroup", "rotate", False),
])
def test_worker(tmp_path, monkeypatch, scope, uid, typ, case, expected):
    monkeypatch.setattr(config, "TMP_DIR", tmp_path)
    monkeypatch.setattr(config, "SOURCE_LINK", True)
    b = InstaloadBot.__new__(InstaloadBot)
    b.state = State(tmp_path / "state.json")
    b.state.set_caption("Скачано через бота")
    b.app = NS(bot=client(typ, "left" if case == "demote" else "administrator"))
    b.films.write(film.Profile(-123, 7, scope, KEY))
    b.pending, b.active, b.queue = {}, {}, asyncio.Queue()
    b._resolve_cookies = lambda job: (None, "")
    video = tmp_path / "post.mp4"
    video.write_bytes(b"fixture")
    fake = media.DownloadResult(files=[video], metadata={"title": "Тайна"})
    monkeypatch.setattr(media, "download_ytdlp", AsyncMock(return_value=fake))
    monkeypatch.setattr(film_ai, "frames", AsyncMock(return_value=["jpeg"]))
    ai = AsyncMock(return_value={"kind": "movie", "title": "Тайна", "basis": "named", "tags": ["детектив"]})
    if case == "timeout":
        ai.side_effect = asyncio.TimeoutError()
    monkeypatch.setattr(film_ai, "identify", ai)
    url = "https://instagram.com/reel/123/"
    m = msg(uid, -123, typ, url + " #мои")
    m.chat.username = "test_channel"
    run(b.enqueue(m, "instagram", url, uid, False))
    job = b.queue.get_nowait()
    assert KEY not in repr(job)
    if case == "off":
        b.films.revoke(-123)
    if case == "rotate":
        b.films.write(film.Profile(-123, 7, scope, KEY + "new"))
    run(b.process(job))
    assert ai.await_count == int(expected)
    if expected:
        assert ai.await_args.args[0] == KEY
    m.reply_video.assert_awaited_once()
    caption = m.reply_video.await_args.kwargs["caption"]
    assert ("#детектив" in caption) == (expected and case == "ok")
    assert "Источник" in caption and KEY not in caption
    if typ == "channel":
        assert m.reply_video.await_args.kwargs["do_quote"] is False
        assert "Скачано через" not in caption and "#мои" in caption
        assert 'href="https://t.me/test_channel">Подписаться</a>' in caption
    else:
        assert m.reply_video.await_args.kwargs.get("do_quote") is None
        assert "Скачано через" in caption and "Подписаться" not in caption
    assert b.state.caption == "Скачано через бота"


def test_off_during_verification(tmp_path, monkeypatch):
    profiles, m, tg = film.Profiles(tmp_path), msg(), client()
    run(profiles.command(m, tg, ["-123"]))

    async def revoke_during_request(key):
        profiles.revoke(-123)
        return True

    monkeypatch.setattr(film_ai, "valid_key", revoke_during_request)
    run(profiles.secret(m, tg))
    assert profiles.read(-123) is None


def test_caption_size_and_raw_source():
    data = {"kind": "series", "basis": "guess", "title": "Тайна", "summary": "🧭" * 150,
            "tags": ["детектив", "остров"]}
    source = '<a href="https://example.org">Источник</a>'
    caption = film_ai.render(data, {"title": "", "description": ""}, "🎬" * 450, source, "")
    assert caption.endswith(source) and len(caption.encode("utf-16-le")) <= 2048
