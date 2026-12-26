"""Данные в примерах синтетические. Запросов к внешним сервисам нет."""
import asyncio

import httpx
import pytest

from instaload import film_ai, film_catalog as catalog

FILM = dict(kind="movie", basis="named", title="Интерстеллар", original="Interstellar", year=2014,
            genres=["научная фантастика", "драма", "приключения"], countries=["США", "Великобритания"],
            directors=[{"name": "Christopher Nolan", "ru": "Кристофер Нолан"}],
            tags=["драма", "Научная фантастика", "космос", "путешествия во времени"])
EVIDENCE = {"title": "Интерстеллар", "description": ""}
ROW = dict(id="tt0816692", type="movie", name="Interstellar", releaseInfo="2014",
           imdbRating="8.7", genres=["Sci-Fi", "Drama", "Adventure"], country="USA, UK",
           director=["Christopher Nolan"])


@pytest.fixture(autouse=True)
def reset_cache():
    catalog._cache.clear()
    yield
    catalog._cache.clear()


def transport(monkeypatch, fn):
    cls = httpx.AsyncClient
    monkeypatch.setattr(catalog.httpx, "AsyncClient", lambda **kw: cls(transport=httpx.MockTransport(fn), **kw))


def test_metadata_localized_and_searchable(monkeypatch):
    calls = []

    def respond(req):
        calls.append(req.url.path)
        assert req.headers.get("authorization") is None
        assert req.url.host == "v3-cinemeta.strem.io"
        assert not req.content
        if "/catalog/" in req.url.path:
            return httpx.Response(200, json={"metas": [{**ROW, "director": []}]})
        return httpx.Response(200, json={"meta": ROW})

    transport(monkeypatch, respond)
    card = asyncio.run(catalog.lookup(FILM))
    assert asyncio.run(catalog.lookup(FILM)) == card
    assert len(calls) == 2
    caption = film_ai.render(FILM, EVIDENCE, "Моя подборка", "<a>Источник</a>", "#вечер", card)
    assert "<b>Интерстеллар (2014)</b>\nInterstellar" in caption
    assert 'href="https://www.imdb.com/title/tt0816692/">IMDb</a>: 8.7' in caption
    assert "🎭 Фантастика, драма, приключения" in caption
    assert "🌍 США, Великобритания" in caption and "🎥 Кристофер Нолан" in caption
    assert "#год_2014 #фантастика #драма #приключения" in caption
    assert caption.count("#драма") == 1 and "#научная_фантастика" not in caption
    assert "#вечер" in caption and caption.endswith("<a>Источник</a>")


def test_remake_and_fallback(monkeypatch):
    def respond(req):
        if req.url.host == "v3-cinemeta.strem.io":
            return httpx.Response(503)
        assert req.url.params["query"] == "Road House"
        new = {"primaryTitle": "Road House", "type": "MOVIE", "id": "tt3359350", "startYear": 2024,
               "rating": {"aggregateRating": 6.2}, "originCountries": [{"name": "United States"}],
               "genres": ["Action", "Thriller"], "directors": [{"displayName": "Doug Liman"}]}
        old = {**new, "startYear": 1989, "id": "tt0098206", "rating": {"aggregateRating": 7.0}}
        return httpx.Response(200, json={"titles": [old, new]})

    transport(monkeypatch, respond)
    data = dict(FILM, title="Дом у дороги", original="Road House", year=2024,
                directors=[dict(name="Doug Liman", ru="Даг Лайман")], tags=[])
    card = asyncio.run(catalog.lookup(data))
    assert card.id == "tt3359350" and card.rating == "6.2"
    caption = film_ai.render(data, EVIDENCE, None, None, "", card)
    assert "#год_2024 #боевик #триллер" in caption and "🎥 Даг Лайман" in caption
    assert "1989" not in caption and "Вероятно" in caption


@pytest.mark.parametrize("changes", [dict(year=1989), dict(name="Interstellar 2"), dict(type="series"),
                                     dict(id="tt0123456?oops"), dict(id=None)])
def test_wrong_entry_never_gets_rating(changes):
    assert not catalog._match({**ROW, **changes}, ("interstellar", 2014, "movie"))


def test_ambiguous(monkeypatch):
    transport(monkeypatch, lambda req: httpx.Response(200, json={"metas": [ROW, {**ROW, "id": "tt1234567"}]}))
    assert asyncio.run(catalog.lookup(FILM)) is None


def test_outage_and_no_model_rating(monkeypatch):
    def fail(req):
        raise httpx.ReadTimeout("offline")
    transport(monkeypatch, fail)
    data = dict(FILM, imdbRating="9.9", rating="9.9")
    assert asyncio.run(catalog.lookup(data)) is None
    caption = film_ai.render(data, EVIDENCE, None, None, "")
    assert "9.9" not in caption and "IMDb" not in caption
    assert "по версии ИИ" in caption and "#год_2014 #фантастика #драма #приключения" in caption


@pytest.mark.parametrize("kind", ["fan", "unknown", "other"])
def test_no_false_year_for_edits(kind):
    data = dict(FILM, kind=kind, tags=[])
    assert asyncio.run(catalog.lookup(data)) is None
    caption = film_ai.render(data, dict(EVIDENCE, description="Зима"), None, None, "")
    assert "#год_" not in caption and "⭐" not in caption and "🎥" not in caption


def test_long_caption_keeps_search_tags_and_links():
    source = '<a href="https://example.com/">Источник</a>'
    caption = film_ai.render(FILM, EVIDENCE, "🎬 & " * 450, source, "#отложено", catalog._card(ROW["id"], ROW))
    assert len(caption.encode("utf-16-le")) <= 2048
    assert "⭐" in caption and "🎥" in caption and "#отложено" in caption
    assert "#год_2014 #фантастика #драма #приключения" in caption
    assert caption.endswith(source)


def test_series_start_year():
    assert catalog._match(dict(ROW, type="series", releaseInfo="2014–2017"), ("interstellar", 2014, "series"))
    assert not catalog._match(dict(ROW, type="series", releaseInfo="2014–2017"), ("interstellar", 2017, "series"))


def test_genre_without_year_and_year_as_string():
    data = dict(FILM, year=None, tags=["год_2050"])
    result = film_ai.render(data, EVIDENCE, "", None, "")
    assert "#год_" not in result and "#драма" in result
    assert "#год_2014" in film_ai.render(dict(data, year="2014"), EVIDENCE, "", None, "")


def test_channel_series_layout():
    data = dict(kind="series", basis="named", title="Сестра Джеки", original="Nurse Jackie",
                year=2009, tags=["медицинская драма", "больница", "Джеки Пейтон"],
                summary="Коллеги спорят о диагнозе. #реклама")
    card = catalog.Card("tt1234567", "7.9", ("Comedy", "Drama"), ("USA",), ("Режиссёр",))
    source = '<a href="https://example.com/">Источник</a>'
    footer = film_ai.channel_footer(source, "film_example")
    result = film_ai.render(data, {"title": "Сестра Джеки", "description": ""}, "Скачано через бота",
                            footer, "#драма #моё", card, channel=True)
    assert result == (
        '📺 <b>Сестра Джеки (2009)</b>\n<i>Nurse Jackie</i> · Сериал\n\n'
        '⭐ <a href="https://www.imdb.com/title/tt1234567/">IMDb</a> <b>7.9</b>  ·  США\n'
        '🎭 Комедия, драма\n🎥 Режиссёр\n\n'
        'Коллеги спорят о диагнозе.\n\n'
        '#год_2009 #комедия #драма #моё #сестра_джеки\n\n'
        + source + '  ·  🍿 <a href="https://t.me/film_example">Подписаться</a>'
    )


def test_channel_missing_data_and_private_link():
    data = dict(FILM, basis="guess", original="", summary="Тест <&>", year=None)
    caption = film_ai.render(data, EVIDENCE, "", None, "", channel=True)
    assert "Вероятно" in caption and "по версии ИИ" in caption and " · Фильм" not in caption
    assert "Тест &lt;&amp;&gt;" in caption and "#год_" not in caption
    assert "IMDb" not in caption and "#космос" not in caption
    for username in (None, "", 'bad">', "spoof/name"):
        assert film_ai.channel_footer("source", username) == "source"
        assert film_ai.channel_footer(None, username) is None
    assert film_ai.channel_footer(None, "test_channel").startswith("🍿")


def test_channel_limit_and_complete_links():
    source = '<a href="https://example.org/">Источник</a>'
    footer = film_ai.channel_footer(source, "test_channel")
    data = dict(FILM, summary="😀 &" * 100, countries=["🇺🇸" * 18] * 4,
                directors=[dict(ru="&" * 64)], tags=["лишнее"])
    caption = film_ai.render(data, EVIDENCE, "", footer, "#потом", channel=True)
    assert len(caption.encode("utf-16-le")) <= 2048
    assert caption.endswith(footer) and "#год_2014 #фантастика" in caption
    assert "#потом" in caption and "#лишнее" not in caption
    assert caption.startswith("🎬 <b>Интерстеллар (2014)</b>\n<i>Interstellar</i> · Фильм")
