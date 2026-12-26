"""Проверки без доступа к Telegram, Instagram или YouTube."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from instaload import config, media, sender, tagging
from instaload.links import source_line
from instaload.bot import InstaloadBot, Job
from instaload.state import State


def test_searchable_text_and_tags():
    result = tagging.caption("Мои видео #Кино", {
        "title": "Video by private_user",
        "description": "Станция на Марсе!\n#Кино #кино #Космос #reels @user https://example.com/x #FYP",
        "tags": ["красная планета", "Космос", None],
    }, [], "https://youtu.be/abcd?x=#лишнее #На_вечер")
    assert result.startswith("Мои видео #Кино\n\nСтанция на Марсе!")
    assert "#на_вечер #космос #красная_планета" in result
    assert "на вечер" in result and "красная планета" in result
    assert result.lower().count("#кино") == 1
    assert result.count("#космос") == 1
    assert not any(bad in result for bad in ["private_user", "@user", "example", "лишнее", "reels", "fyp"])


def test_comment_phrases_and_distinct_authors():
    comments = [
        {"author_id": "a", "text": "Подскажите, путешествие во времени? @test"},
        {"author_id": "a", "text": "Путешествие во времени"},
        {"text": "Путешествие во времени"},
    ]
    assert tagging.caption(None, {}, comments) is None
    comments.append({"author_id": "b", "text": "Путешествие во времени! Очень круто"})
    assert tagging.caption(None, {}, comments) == (
        "Обсуждают · путешествие во времени\n\n#путешествие_во_времени")


def test_no_duplicates_or_empty_caption():
    assert tagging.caption(None, {"tags": 123, "description": [], "title": None}, [None]) is None
    assert tagging.caption("Моя подпись", {}, []) == "Моя подпись"
    assert tagging.caption(None, {}, [], "текст #в_дорогу") == "Темы · в дорогу\n\n#в_дорогу"
    result = tagging.caption(None, {"title": "Лунная база", "description": "Лунная база #космос"}, [])
    assert result.count("Лунная база") == 1


def test_limits_keep_user_caption_and_whole_tags():
    base = "🎥" * 430
    data = {"description": "🌍" * 600 + " #наука", "tags": ["тема_" + str(i) for i in range(50)]}
    result = tagging.caption(base, data, [], "#вечер")
    assert result.startswith(base) and "#вечер #наука" in result
    assert len(result.encode("utf-16-le")) <= 2048
    assert result.count("#") == 8
    assert tagging.caption("я" * 1024, data, []) == "я" * 1024


def test_modes_persist_per_chat_with_legacy_state(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"caption":"old","quality":{"11":"480"}}')
    state = State(path)
    assert state.tag_modes == {}
    state.set_tag_mode(-1, "comments")
    state.set_tag_mode(2, "on")
    state.set_tag_mode(-1, "off")
    reloaded = State(path)
    assert reloaded.tag_modes == {2: "on"}
    assert reloaded.caption == "old" and reloaded.quality == {11: "480"}


def test_command_admin_only(monkeypatch, tmp_path):
    bot = InstaloadBot.__new__(InstaloadBot)
    bot.state = State(tmp_path / "state.json")
    monkeypatch.setattr(config, "ADMIN_ID", 11)
    message = SimpleNamespace(chat_id=-5, from_user=SimpleNamespace(id=22), reply_text=AsyncMock())
    update = SimpleNamespace(message=message)
    context = SimpleNamespace(args=["comments"])
    asyncio.run(bot.cmd_tags(update, context))
    assert not bot.state.tag_modes
    message.from_user.id = 11
    asyncio.run(bot.cmd_tags(update, context))
    assert bot.state.tag_modes == {-5: "comments"}


def test_metadata_is_separate_from_paths(monkeypatch, tmp_path):
    video = tmp_path / "1.mp4"
    video.write_bytes(b"fixture")
    data = {"title": "Зима", "description": "Снежная буря\n#зима"}
    output = "\n".join([str(video), "INSTALOAD_META:{bad", "INSTALOAD_META:" + json.dumps(data),
                        'INSTALOAD_PREVIEW:[{"text":"зима","author_id":"1"}]'])
    run = AsyncMock(return_value=media.ProcResult(0, output, ""))
    monkeypatch.setattr(media, "run", run)
    res = asyncio.run(media.download_ytdlp("url", "instagram", tmp_path, "720", None, tag_mode="comments"))
    cmd = run.await_args.args[0]
    assert "--write-comments" not in cmd and "--yes-playlist" in cmd
    assert res.files == [video] and res.metadata == data and res.preview[0]["text"] == "зима"
    off = media.build_ytdlp_cmd("url", "instagram", tmp_path, "720", None)
    assert off.count("--print") == 1 and not any("comments" in x for x in off)


def test_comment_fetch_is_bounded(monkeypatch, tmp_path):
    run = AsyncMock(return_value=media.ProcResult(0, json.dumps([{"text": "abc"}] * 25), ""))
    monkeypatch.setattr(media, "run", run)
    result = asyncio.run(media.fetch_comments("url", "youtube", tmp_path, tmp_path / "cookies"))
    cmd = run.await_args.args[0]
    assert len(result) == 20 and "--simulate" in cmd and "--cookies" in cmd
    assert any("max_comments=20" in arg for arg in cmd)
    assert run.await_args.kwargs["timeout"] == 10
    run.return_value = media.ProcResult(None, "", "", timed_out=True)
    assert asyncio.run(media.fetch_comments("url", "instagram", tmp_path, None)) == []


@pytest.mark.parametrize("mode,ext,preview,called", [
    ("off", "mp4", [], False), ("on", "mp4", [], False),
    ("comments", "mp4", [], True), ("comments", "jpg", [], False),
    ("comments", "mp4", [{"author_id": 1, "text": "космос"}, {"author_id": 2, "text": "космос"}], False),
])
def test_worker_delivers_even_when_comments_fail(tmp_path, monkeypatch, mode, ext, preview, called):
    monkeypatch.setattr(config, "TMP_DIR", tmp_path)
    bot = InstaloadBot.__new__(InstaloadBot)
    bot.state = State(tmp_path / "state.json")
    bot.state.set_tag_mode(-1, mode)
    bot._resolve_cookies = lambda job: (None, "")
    path = tmp_path / ("post." + ext)
    path.write_bytes(b"test")
    result = media.DownloadResult(files=[path], metadata={"description": "Полярная ночь"}, preview=preview)
    monkeypatch.setattr(media, "download_ytdlp", AsyncMock(return_value=result))
    fetch = AsyncMock(side_effect=OSError("test"))
    monkeypatch.setattr(media, "fetch_comments", fetch)
    message = AsyncMock()
    message.text = "https://instagram.com/reel/abc/ #избранное"
    url = "https://instagram.com/reel/abc/"
    source = source_line(url, "instagram")
    job = Job("id", url, "instagram", message, AsyncMock(), -1, 1, "720", "Архив", source, False)
    asyncio.run(bot.process(job))
    assert fetch.await_count == int(called)
    send = message.reply_video if ext == "mp4" else message.reply_photo
    send.assert_awaited_once()
    caption = send.await_args.kwargs["caption"]
    assert caption.endswith(source) and caption.count("Источник") == 1
    if mode == "off" or ext == "jpg":
        assert caption == "Архив\n\n" + source
    else:
        assert "Полярная ночь" in caption and "#избранное" in caption
        assert ("#космос" in caption) == bool(preview)
    assert bot.state.stats["done"] == 1


@pytest.mark.parametrize("parts", [True, False])
def test_album_or_split_caption_only_once(tmp_path, parts):
    paths = [tmp_path / f"{n}.mp4" for n in range(2)]
    for path in paths:
        path.write_bytes(b"fixture")
    message = AsyncMock()
    source = source_line("https://instagram.com/reel/abc/", "instagram")
    full = "#поиск\n\n" + source
    asyncio.run(sender.send_files(message, paths, full, source, parts=parts))
    if parts:
        assert [c.kwargs["caption"] for c in message.reply_video.await_args_list] == [full, "Часть 2/2\n" + source]
    else:
        group = message.reply_media_group.await_args.kwargs["media"]
        assert [item.caption for item in group] == [full, None]


def test_html_keeps_link_and_escapes_text_once():
    source = source_line("https://youtube.com/watch?v=abc&t=5", "youtube")
    output = tagging.html_caption("A & B", source, {"description": "<b>Дождь</b> #зима"}, [])
    assert output.startswith("A &amp; B\n\n&lt;b&gt;Дождь&lt;/b&gt;")
    assert "#зима" in output and output.endswith(source)
    assert output.count("<a ") == 1 and "&amp;t=5" in output
    assert tagging.html_caption("<тест>", None, {}, []) == "&lt;тест&gt;"
    assert tagging.html_caption(None, source, {}, []) == source


def test_long_caption_keeps_html_and_tags_intact():
    source = source_line("https://instagram.com/reel/test/", "instagram")
    result = tagging.html_caption("🎬" * 412, source, {"description": "💡" * 200}, [], "#потом")
    assert result.endswith("#потом\n\n" + source)
    assert len(result.encode("utf-16-le")) <= 2048


@pytest.mark.parametrize("with_source", [True, False])
def test_enqueue_and_process_with_branch_settings(tmp_path, monkeypatch, with_source):
    monkeypatch.setattr(config, "TMP_DIR", tmp_path)
    monkeypatch.setattr(config, "SOURCE_LINK", with_source)
    bot = InstaloadBot.__new__(InstaloadBot)
    bot.state = State(tmp_path / "state.json")
    bot.state.set_caption("Моя & твоя")
    bot.state.set_tag_mode(-5, "on")
    bot._resolve_cookies = lambda job: (None, "")
    bot.queue, bot.pending, bot.active = asyncio.Queue(), {}, {}
    path = tmp_path / "post.mp4"
    path.write_bytes(b"fixture")
    result = media.DownloadResult(files=[path], metadata={"title": "Свет <луны>"})
    monkeypatch.setattr(media, "download_ytdlp", AsyncMock(return_value=result))
    message = AsyncMock()
    message.chat_id = -5
    url = "https://instagram.com/reel/abc/?igsh=drop"
    message.text = url + " #посмотреть"
    asyncio.run(bot.enqueue(message, "instagram", url, 1, False))
    asyncio.run(bot.process(bot.queue.get_nowait()))
    text = message.reply_video.await_args.kwargs["caption"]
    assert text.startswith("Моя &amp; твоя\n\nСвет &lt;луны&gt;") and "#посмотреть" in text
    assert "igsh" not in text and ("Источник" in text) == with_source


@pytest.mark.parametrize("mode", ["off", "on", "comments"])
def test_bare_reels_goes_into_queue(tmp_path, mode):
    bot = InstaloadBot.__new__(InstaloadBot)
    bot.state = State(tmp_path / "state.json")
    bot.state.set_tag_mode(-5, mode)
    bot.queue, bot.pending, bot.active, bot.waiting_caption = asyncio.Queue(), {}, {}, set()
    message = SimpleNamespace(text="instagram.com/reels/DhX5fZpJR5R/", chat_id=-5,
                              chat=SimpleNamespace(type="supergroup"),
                              from_user=SimpleNamespace(id=1), reply_text=AsyncMock())
    asyncio.run(bot.on_text(SimpleNamespace(message=message), None))
    job = bot.queue.get_nowait()
    assert job.link_only and job.url == "https://" + message.text
    assert job.platform == "instagram"
    assert "Скачиваю" in message.reply_text.await_args.args[0]
