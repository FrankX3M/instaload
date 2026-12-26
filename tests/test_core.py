"""
Тесты чистых функций (без сети и Telegram). Запуск:
    BOT_TOKEN=x INSTALOAD_DATA_DIR=/tmp/instaload-test python -m pytest -q
"""

import json
import os
import time

import pytest

os.environ.setdefault("BOT_TOKEN", "test")
os.environ.setdefault("INSTALOAD_DATA_DIR", "/tmp/instaload-test")

from instaload import config, cookies, kinescope, links, media  # noqa: E402
from instaload.links import build_caption, clean_url, extract_urls  # noqa: E402
from instaload.state import State  # noqa: E402

NETSCAPE = """# Netscape HTTP Cookie File
.instagram.com\tTRUE\t/\tTRUE\t1790000000\tsessionid\t123%3Aabc%3A1
.instagram.com\tTRUE\t/\tTRUE\t1790000000\tcsrftoken\tXYZ
#HttpOnly_.instagram.com\tTRUE\t/\tTRUE\t1790000000\tds_user_id\t123
.google.com\tTRUE\t/\tTRUE\t1790000000\tNID\tshould-be-dropped
.facebook.com\tTRUE\t/\tTRUE\t1790000000\tc_user\tdropped-too
"""

JSON_EXPORT = json.dumps([
    {"domain": ".instagram.com", "name": "sessionid", "value": "s1", "path": "/", "secure": True,
     "expirationDate": 1790000000.5},
    {"domain": ".instagram.com", "name": "csrftoken", "value": "c1", "path": "/", "secure": True},
    {"domain": ".youtube.com", "name": "VISITOR", "value": "x", "path": "/"},
])


def test_parse_netscape_filters_to_instagram_only():
    cs = cookies.parse_cookies(NETSCAPE.encode())
    names = {c.name for c in cs}
    assert names == {"sessionid", "csrftoken", "ds_user_id"}
    assert all(c.domain.endswith("instagram.com") for c in cs)
    text = cookies.to_netscape_text(cs)
    assert text.startswith("# Netscape HTTP Cookie File")
    assert "google" not in text and "facebook" not in text
    # результат снова парсится (round-trip)
    assert {c.name for c in cookies.parse_cookies(text)} == names


def test_parse_json_export():
    cs = cookies.parse_cookies(JSON_EXPORT)
    assert {c.name for c in cs} == {"sessionid", "csrftoken"}
    assert next(c for c in cs if c.name == "sessionid").expires == 1790000000


def test_parse_header_string():
    raw = "sessionid=abc%3A1; csrftoken=XYZ; ds_user_id=42"
    assert cookies.looks_like_header_string(raw)
    cs = cookies.parse_cookies(raw)
    assert {c.name for c in cs} == {"sessionid", "csrftoken", "ds_user_id"}
    assert all(c.domain == ".instagram.com" for c in cs)
    assert all(c.expires > time.time() for c in cs)


@pytest.mark.parametrize("raw,fragment", [
    ("", "пустой"),
    (".google.com\tTRUE\t/\tTRUE\t0\tNID\tx\n", "нет cookies для instagram"),
    (".instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\tx\n", "sessionid"),
    ("{not json", "JSON"),
    ("просто текст", "instagram"),
])
def test_parse_rejects_garbage(raw, fragment):
    with pytest.raises(cookies.CookieError, match=fragment):
        cookies.parse_cookies(raw)


def test_store_is_per_user_and_private(tmp_path):
    store = cookies.CookieStore(tmp_path / "cookies")
    store.save(111, NETSCAPE)
    assert store.has(111) and not store.has(222) and store.path_for(222) is None
    p = store.path_for(111)
    assert p is not None and oct(p.stat().st_mode & 0o777) == "0o600"
    assert oct((tmp_path / "cookies").stat().st_mode & 0o777) == "0o700"
    assert store.count() == 1
    assert store.delete(111) and not store.has(111) and not store.delete(111)


def test_store_write_back_keeps_old_on_invalid(tmp_path):
    store = cookies.CookieStore(tmp_path / "cookies")
    store.save(5, NETSCAPE)
    upd = tmp_path / "upd.txt"
    upd.write_text(NETSCAPE.replace("XYZ", "ROTATED"))
    assert store.write_back(5, upd)
    assert "ROTATED" in store.path_for(5).read_text()
    upd.write_text("# Netscape HTTP Cookie File\n.instagram.com\tTRUE\t/\tTRUE\t0\tcsrftoken\tonly\n")
    assert not store.write_back(5, upd)
    assert "sessionid" in store.path_for(5).read_text()


def test_state_roundtrip(tmp_path):
    path = tmp_path / "state.json"
    st = State(path)
    st.set_caption("hello")
    st.set_quality(-100123, "480")
    st2 = State(path)
    assert st2.caption == "hello" and st2.quality[-100123] == "480"
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_extract_urls_in_order():
    text = ("смотри https://youtu.be/jNQXAC9IVRw и https://www.instagram.com/reel/Cabc_12/?igsh=1 "
            "а ещё https://vm.tiktok.com/ZMabc/ и https://www.instagram.com/user.name/p/XyZ/ "
            "https://www.youtube.com/shorts/abcDEF123")
    got = extract_urls(text)
    assert [p for p, _ in got] == ["youtube", "instagram", "tiktok", "instagram", "youtube"]
    assert got[3][1] == "https://www.instagram.com/user.name/p/XyZ/"


def test_shortcode_and_natural_sort():
    assert media.shortcode_from_url("https://www.instagram.com/reel/Cabc_12/?x=1") == "Cabc_12"
    assert media.shortcode_from_url("https://www.instagram.com/p/XyZ-9/") == "XyZ-9"
    names = ["a_10.jpg", "a_2.jpg", "a_1.jpg"]
    assert sorted(names, key=media.natural_key) == ["a_1.jpg", "a_2.jpg", "a_10.jpg"]


def test_yt_format_size_ladder_then_fallback():
    f = media.yt_format("720")
    parts = f.split("/")
    assert parts[0].startswith("bv*[height<=720][ext=mp4][filesize<")
    assert any("height<=480" in p and "filesize<" in p for p in parts)
    assert any("height<=360" in p and "filesize<" in p for p in parts)
    assert parts[-1] == "b"
    f360 = media.yt_format("360")
    assert "height<=720" not in f360 and "height<=480" not in f360


def test_build_ytdlp_cmd(tmp_path):
    cmd = media.build_ytdlp_cmd("https://www.instagram.com/p/X/", "instagram", tmp_path, "720",
                                tmp_path / "c.txt")
    assert cmd[0] == config.YTDLP_BIN
    assert "--yes-playlist" in cmd and "--cookies" in cmd and cmd[-1] == "https://www.instagram.com/p/X/"
    assert f"{config.MAX_DOWNLOAD_MB}M" in cmd
    cmd_yt = media.build_ytdlp_cmd("https://youtu.be/x", "youtube", tmp_path, "480", None)
    assert "--no-playlist" in cmd_yt and "--cookies" not in cmd_yt


def test_explain_ytdlp_error():
    assert "cookies" in media.explain_ytdlp_error("ERROR: [Instagram] X: login required").lower()
    assert "приватное" in media.explain_ytdlp_error("ERROR: Private video").lower()
    assert media.explain_ytdlp_error("something odd") == ""


def test_extract_urls_deduplicates():
    t = "https://youtu.be/jNQXAC9IVRw https://youtu.be/jNQXAC9IVRw"
    assert len(extract_urls(t)) == 1


def test_clean_url_strips_tracking():
    assert clean_url("https://www.instagram.com/reel/Cabc_12/?igsh=abc&utm_source=x", "instagram") \
        == "https://www.instagram.com/reel/Cabc_12/"
    assert clean_url("https://www.youtube.com/watch?v=jNQXAC9IVRw&si=zzz&t=10", "youtube") \
        == "https://www.youtube.com/watch?v=jNQXAC9IVRw&t=10"
    assert clean_url("https://youtu.be/jNQXAC9IVRw?si=zzz", "youtube") == "https://youtu.be/jNQXAC9IVRw"
    assert clean_url("https://vm.tiktok.com/ZMabc/?_r=1", "tiktok") == "https://vm.tiktok.com/ZMabc/"


def test_caption_always_contains_source():
    url = "https://www.instagram.com/reel/Cabc_12/?igsh=1"
    only = build_caption(url, "instagram")
    assert 'href="https://www.instagram.com/reel/Cabc_12/"' in only and "igsh" not in only
    with_text = build_caption(url, "instagram", "<b>hi</b> & co")
    assert with_text.startswith("&lt;b&gt;hi&lt;/b&gt; &amp; co") and with_text.endswith("</a>")
    # длинный текст обрезается, ссылка остаётся целой
    long = build_caption(url, "instagram", "x" * 5000)
    assert len(long) <= links.CAPTION_LIMIT and "Cabc_12" in long and long.endswith("</a>")
    # источник выключен
    assert build_caption(url, "instagram", with_source=False) is None
    assert build_caption(url, "instagram", "text", with_source=False) == "text"


# ─── Kinescope ────────────────────────────────────────────────────────────────

KS_URL = "https://kinescope.io/sh/eMondffL3VusdJCRu4JLMC/v/4d7c8f79-4c71-46b8-a241-3beb52da412a"


def test_extract_urls_kinescope():
    got = extract_urls(f"вот лекция {KS_URL}?t=10 и ещё https://youtu.be/jNQXAC9IVRw")
    assert [p for p, _ in got] == ["kinescope", "youtube"]
    assert got[0][1] == f"{KS_URL}?t=10"
    assert clean_url(got[0][1], "kinescope") == KS_URL
    assert extract_urls("https://kinescope.io/about") == []


def test_kinescope_parse_url():
    assert kinescope.parse_url(KS_URL) == ("eMondffL3VusdJCRu4JLMC", "4d7c8f79-4c71-46b8-a241-3beb52da412a")
    with pytest.raises(kinescope.KinescopeError):
        kinescope.parse_url("https://kinescope.io/embed/abc")


def test_kinescope_extract_hls():
    assert kinescope.extract_hls({"data": {"hls": "https://cdn.example/x/master.m3u8"}}) \
        == "https://cdn.example/x/master.m3u8"
    for bad in ({}, {"data": None}, {"data": {"hls": ""}}, {"data": {"hls": "http://insecure/x.m3u8"}},
                {"data": {"hls": "file:///etc/passwd"}}, [], None):
        with pytest.raises(kinescope.KinescopeError):
            kinescope.extract_hls(bad)


def test_build_ytdlp_cmd_kinescope(tmp_path):
    m3u8 = "https://cdn.example/x/master.m3u8"
    cmd = media.build_ytdlp_cmd(m3u8, "kinescope", tmp_path, "720", None, referer=KS_URL)
    assert "--referer" in cmd and cmd[cmd.index("--referer") + 1] == KS_URL
    assert cmd[cmd.index("--format") + 1] == "bv*+ba/b"
    assert "--cookies" not in cmd and cmd[-1] == m3u8
    # у остальных платформ Referer не добавляется
    assert "--referer" not in media.build_ytdlp_cmd("https://youtu.be/x", "youtube", tmp_path, "480", None)


def test_bare_instagram_reels_normalized_before_deduplication():
    raw = "instagram.com/reels/DhX5fZpJR5R/"
    full = "https://" + raw
    assert extract_urls(raw) == [("instagram", full)]
    assert links.parse_message_links(raw + "\n" + full) == ([("instagram", full)], True)
    assert links.parse_message_links(raw + " #на_вечер") == ([("instagram", full)], False)
    assert links.parse_message_links("Смотри " + raw)[1] is False
    assert extract_urls("www.instagram.com/reel/Ab_c/?igsh=abc") == [
        ("instagram", "https://www.instagram.com/reel/Ab_c/?igsh=abc")]
    assert extract_urls("user@instagram.com/reels/abc/ evilinstagram.com/reel/abc/") == []
    assert extract_urls("https://example.com/instagram.com/reels/abc/") == []
