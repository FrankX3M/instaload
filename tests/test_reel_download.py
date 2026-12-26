"""Резервная загрузка и разовые разрешения без обращения к Instagram."""
import asyncio
import json
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest

from instaload import config, film, ig_fetch, media
from instaload.bot import InstaloadBot
from instaload.cookies import CookieStore
from instaload.state import State

run = asyncio.run
CODE = "Example_123"
URL = f"https://www.instagram.com/reel/{CODE}/"
MP4 = b"\x00\x00\x00 ftypisom" + b"x" * 50


class Response:
    def __init__(self, data, length):
        self.data = data
        self.headers = {"Content-Length": str(length)} if length else {}

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def iter_content(self, chunk_size):
        yield self.data[:10]
        yield self.data[10:]


def test_real_helper_branch(tmp_path, monkeypatch, capsys):
    post = NS(is_video=True, typename="GraphVideo", video_url="stub", caption="Обзор")
    context = NS(get_raw=lambda url: Response(MP4, len(MP4)))
    stub = NS(Instaloader=lambda **kw: NS(context=context), Post=NS(from_shortcode=lambda *_: post))
    monkeypatch.setitem(sys.modules, "instaloader", stub)
    monkeypatch.setattr(sys, "argv", ["helper", "--shortcode", CODE, "--out", str(tmp_path)])
    assert ig_fetch.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] and result["description"] == "Обзор"
    assert result["files"] == [str(tmp_path / "reel.mp4")]
    assert (tmp_path / "reel.mp4").read_bytes() == MP4


@pytest.mark.parametrize("data,length,limit", [
    (b"<html>login required", 0, 100), (MP4, 0, 40), (MP4, 200, 80), (MP4, 70, 100),
])
def test_bad_stream_not_published(tmp_path, data, length, limit):
    ctx = NS(get_raw=lambda url: Response(data, length))
    with pytest.raises(ValueError):
        ig_fetch.save_video(ctx, NS(video_url="stub"), tmp_path, limit)
    assert not list(tmp_path.iterdir())


def make_bot(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "TMP_DIR", tmp_path)
    monkeypatch.setattr(config, "IG_COOKIES_SHARED", "")
    bot = InstaloadBot.__new__(InstaloadBot)
    bot.state = State(tmp_path / "state.json")
    bot.pending, bot.active, bot.queue = {}, {}, asyncio.Queue()
    bot.cookies = CookieStore(tmp_path / "cookies")
    bot.cookies.save(7, "sessionid=abc; ds_user_id=7; csrftoken=def")
    bot.films.write(film.Profile(-123, 7, "channel", "dummy"))
    tg = NS(get_chat=AsyncMock(return_value=NS(id=-123, type="channel", title="Кино")),
            get_chat_member=AsyncMock(return_value=NS(status="administrator")))
    bot.app = NS(bot=tg)
    return bot


def allow(bot, uid=7):
    m = NS(chat=NS(type="private"), from_user=NS(id=uid), reply_text=AsyncMock())
    run(bot.films.command(m, bot.app.bot, ["@mychannel", "ig", CODE], cookies=bot.cookies))


def test_code_once(tmp_path, monkeypatch):
    b = make_bot(tmp_path, monkeypatch)
    version = b.films.read(-123).version

    def take(chat, code):
        return run(b.films.take_reel(b.app.bot, chat, version, code, b.cookies))

    allow(b, 8)
    assert take(-123, CODE) is None
    allow(b)
    assert take(-999, CODE) is None and take(-123, CODE.lower()) is None
    assert take(-123, CODE) == b.cookies.path_for(7)
    assert take(-123, CODE) is None


@pytest.mark.parametrize("reason", ["demote", "expire", "revoke", "replace"])
def test_no_stale_authorization(tmp_path, monkeypatch, reason):
    b = make_bot(tmp_path, monkeypatch)
    allow(b)
    p = b.films.read(-123)
    if reason == "demote":
        b.app.bot.get_chat_member.return_value = NS(status="member")
    elif reason == "expire":
        from dataclasses import replace
        b.films.reels[-123] = replace(b.films.reels[-123], expires=0)
    elif reason == "replace":
        b.cookies.save(7, "sessionid=changed; ds_user_id=111; csrftoken=def")
    else:
        b.films.revoke(-123)
    assert run(b.films.take_reel(b.app.bot, -123, p.version, CODE, b.cookies)) is None


@pytest.mark.parametrize("outcome", ["fallback", "no_login", "limit", "primary"])
def test_channel_worker(tmp_path, monkeypatch, outcome):
    b = make_bot(tmp_path, monkeypatch)
    if outcome == "fallback":
        allow(b)
    m = NS(chat_id=-123, chat=NS(type="channel", username="mychannel"), text=URL,
           reply_video=AsyncMock(), reply_text=AsyncMock(), delete=AsyncMock(), reply_to_message=None)
    video = tmp_path / "clip.mp4"
    video.write_bytes(MP4)
    seen = []

    async def download(url, platform, directory, quality, cookies, *args):
        seen.append(cookies)
        if cookies:
            assert cookies != b.cookies.path_for(7) and cookies.read_bytes() == b.cookies.path_for(7).read_bytes()
        if outcome == "primary":
            return media.DownloadResult(files=[video])
        problem = "HTTP 429" if outcome == "limit" else "login required"
        return media.DownloadResult(detail=problem + " https://example.com/secret-token")

    monkeypatch.setattr(media, "download_ytdlp", download)
    alt = AsyncMock(return_value=media.HelperResult(ok=True, files=[video], description="Обзор")
                    if outcome == "fallback" else media.HelperResult(ok=False, error="login required"))
    monkeypatch.setattr(media, "download_instaloader", alt)
    b._film_caption = AsyncMock(return_value="Карточка")
    run(b.enqueue(m, "instagram", URL, None, True))
    run(b.process(b.queue.get_nowait()))
    assert alt.await_count == int(outcome in ("fallback", "no_login"))
    assert bool(seen[0]) == (outcome == "fallback")
    assert b._film_caption.await_count == int(outcome in ("fallback", "primary"))
    if outcome == "fallback":
        assert not seen[0].exists()
        assert b._film_caption.await_args.args[2]["description"] == "Обзор"
        assert m.reply_video.await_args.kwargs["caption"] == "Карточка"
    elif outcome in ("no_login", "limit"):
        status = b.films.read(-123).last
        assert "без cookies" in status and "secret-token" not in status
        assert ("лимит" if outcome == "limit" else "требуется вход") in status
        assert "/cookies" not in m.reply_text.return_value.edit_text.await_args.args[0]


def test_ambiguous_instagram_error_is_not_a_confirmed_rate_limit():
    text = "Requested content is not available, rate-limit reached or login required"
    assert media.ig_problem(text) == "доступ не подтверждён"
    assert media.ig_problem("HTTP 429 " + text) == "лимит запросов Instagram"


def test_reel_helper_isolated(tmp_path, monkeypatch):
    (tmp_path / "interrupted.mp4").write_bytes(b"broken")
    helper = AsyncMock(return_value=media.HelperResult(ok=False))
    monkeypatch.setattr(media, "_run_helper", helper)
    run(media.download_instaloader(URL, tmp_path, None, None))
    args = helper.await_args.args[0]
    assert args[args.index("--shortcode") + 1] == CODE
    assert args[args.index("--max-mb") + 1] == str(config.MAX_DOWNLOAD_MB)
    assert helper.await_args.kwargs["cwd"] == tmp_path / "instaloader"
    assert not list((tmp_path / "instaloader").iterdir())
