"""Финальные титры, обзоры, каналы. Все ответы внешних сервисов имитируются."""
import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import httpx
import pytest

from instaload import config, film, film_ai, film_catalog as catalog, media
from instaload.bot import InstaloadBot
from instaload.state import State

run = asyncio.run


def test_reel_sample_locations_and_order(monkeypatch, tmp_path):
    seen = []

    async def command(cmd, **kwargs):
        if "-show_entries" in cmd:
            data = {"format": {"duration": "45.322494"}, "streams": [{"width": 720, "height": 1280}]}
            return media.ProcResult(0, json.dumps(data), "")
        stamp = cmd[cmd.index("-ss") + 1]
        seen.append((stamp, cmd[cmd.index("-vf") + 1]))
        Path(cmd[-1]).write_bytes(stamp.encode())
        return media.ProcResult(0, "", "")

    monkeypatch.setattr(media, "run", command)
    frames = run(film_ai.frames(tmp_path / "clip.mp4"))
    stamps = [float(base64.b64decode(frame)) for frame in frames]
    assert len(stamps) == 5 and stamps == sorted(stamps)
    assert 43.1 < stamps[-2] < 43.5 and 44 < stamps[-1] < 44.8
    assert "vstack" in seen[1][1] and "crop" not in seen[2][1]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("duration", [.8, 3, 10, 25, 300])
def test_short_and_horizontal(duration):
    picks = list(film_ai._samples(duration, False))
    assert len(picks) <= 5
    assert all(0 <= stamp < duration and "crop" not in vf for stamp, vf in picks)


def test_keyword_hints_and_comment_priority():
    comments = [{"text": f"👍 {i}"} for i in range(14)]
    comments.append({"author_id": "private", "text": 'Посмотрела "Пылепад", спасибо! @private'})
    ctx = film_ai.context({"tags": ["сериал Пылепат", "сериал Пылепат", "@private", None]}, comments)
    assert ctx["keywords"] == ["сериал Пылепат"]
    assert len(ctx["comments"]) == 12 and 'Пылепад' in ctx["comments"][0]
    assert "private" not in str(ctx)


@pytest.mark.parametrize("case", ["match", "id", "year", "multiple", "offline", "wrong_screen"])
def test_screen_without_year(monkeypatch, case):
    catalog._cache.clear()
    data = dict(kind="series", basis="screen", screen_title="DUSTFALL", title="Пылепад",
                original="Dustfall", year=None, rating=9)
    if case == "wrong_screen":
        data["screen_title"] = "Реклама"
    first = dict(name="Dustfall", type="series", id="tt1234567", releaseInfo="2026–",
                 imdbRating="7.5", genres=["Crime"], country="Australia", director=["Example"])
    second = dict(primaryTitle="Dustfall", type="TV_SERIES", id="tt1234567", startYear=2026,
                  rating={"aggregateRating": 7.5}, genres=["Crime"], originCountries=["AU"],
                  directors=["Example"])
    calls = []

    def respond(req):
        calls.append(req.url.host)
        if req.url.host == "v3-cinemeta.strem.io":
            rows = [first]
            if case == "multiple":
                rows.append(dict(first, id="tt7654321", releaseInfo="2017"))
            return httpx.Response(200, json={"metas": rows})
        if case == "offline":
            raise httpx.ReadTimeout("offline")
        if case == "id":
            second["id"] = "tt7654321"
        if case == "year":
            second["startYear"] = 2025
        return httpx.Response(200, json={"titles": [second]})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    card = run(catalog.lookup(data))
    caption = film_ai.render(data, {"title": "", "description": ""}, "", None, "", card, channel=True)
    if case == "match":
        assert len(calls) == 2 and card.year == 2026
        assert "<b>Пылепад (2026)</b>" in caption and "Вероятно" not in caption
        assert "#год_2026 #криминал #пылепад" in caption and "<b>7.5</b>" in caption
    else:
        assert card is None and "Вероятно" in caption
        assert "IMDb" not in caption and "#год_" not in caption
        if case == "wrong_screen":
            assert not calls
    catalog._cache.clear()


def test_channel_comment_authorization(tmp_path):
    store = film.Profiles(tmp_path)
    store.write(film.Profile(-123, 7, "channel", "dummy", used=3))
    tg = NS(get_chat=AsyncMock(return_value=NS(id=-123, type="channel", title="Кино")),
            get_chat_member=AsyncMock(return_value=NS(status="administrator")))
    m = NS(chat=NS(type="private"), from_user=NS(id=8), reply_text=AsyncMock())
    run(store.command(m, tg, ["@mychannel", "comments"]))
    assert not store.read(-123).comments
    m.from_user.id = 7
    run(store.command(m, tg, ["@mychannel", "comments"]))
    assert store.read(-123).comments
    run(store.command(m, tg, ["-123", "no_comments"]))
    assert not store.read(-123).comments and store.read(-123).used == 3


@pytest.mark.parametrize("mode", ["on", "off", "disabled_during_frames"])
def test_channel_processing(tmp_path, monkeypatch, mode):
    monkeypatch.setattr(config, "TMP_DIR", tmp_path)
    monkeypatch.setattr(config, "SOURCE_LINK", True)
    b = InstaloadBot.__new__(InstaloadBot)
    b.state = State(tmp_path / "state.json")
    b.app = NS(bot=NS(get_chat_member=AsyncMock(return_value=NS(status="administrator"))))
    profile = film.Profile(-123, 7, "channel", "dummy", comments=mode != "off")
    b.films.write(profile)
    b.pending, b.active, b.queue = {}, {}, asyncio.Queue()
    b._resolve_cookies = lambda job: (None, "")
    path = tmp_path / "reel.mp4"
    path.write_bytes(b"fixture")
    fake = media.DownloadResult(files=[path], preview=[{"text": 'Обзор "Пылепад"'}])
    monkeypatch.setattr(media, "download_ytdlp", AsyncMock(return_value=fake))
    fetch = AsyncMock(return_value=[])
    monkeypatch.setattr(media, "fetch_comments", fetch)

    async def frames(_):
        if mode == "disabled_during_frames":
            profile.comments = False
            b.films.write(profile)
        return ["one", "two"]

    monkeypatch.setattr(film_ai, "frames", frames)
    identify = AsyncMock(return_value={"kind": "unknown", "basis": "none"})
    monkeypatch.setattr(film_ai, "identify", identify)
    url = "https://instagram.com/reel/123/"
    msg = NS(chat_id=-123, chat=NS(type="channel", username="example"), text=url,
             reply_video=AsyncMock(), reply_text=AsyncMock(), delete=AsyncMock(), reply_to_message=None)
    run(b.enqueue(msg, "instagram", url, None, True))
    run(b.process(b.queue.get_nowait()))
    assert fetch.await_count == int(mode != "off")
    assert identify.await_count == 1
    assert bool(identify.await_args.args[1]["comments"]) == (mode == "on")
    caption = msg.reply_video.await_args.kwargs["caption"]
    assert "Название определить не удалось" in caption and "Источник" in caption and "Подписаться" in caption
    assert "кадров 2" in b.films.read(-123).last
