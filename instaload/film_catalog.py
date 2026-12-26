"""Проверка названия, года и типа в кинокаталоге. Только публичный поиск, без ключей."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import unicodedata
from dataclasses import dataclass
from urllib.parse import quote

import httpx

log = logging.getLogger("instaload.catalog")
CINEMETA = "https://v3-cinemeta.strem.io"
IMDBAPI = "https://api.imdbapi.dev"
IMDB_ID = re.compile(r"tt\d{7,10}", re.ASCII)


@dataclass(frozen=True)
class Card:
    id: str
    rating: str
    genres: tuple[str, ...]
    countries: tuple[str, ...]
    directors: tuple[str, ...]
    year: int | None = None


_cache: dict[tuple, tuple[float, Card]] = {}


def release_year(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}", value.strip()):
        value = int(value)
    return value if type(value) is int and 1888 <= value <= 2100 else None


def normalize(s):
    if not isinstance(s, str):
        return ""
    return "".join(c for c in unicodedata.normalize("NFKC", s).casefold() if c.isalnum())


def screen_match(data):
    """Транскрипция титра совпадает с одним из названий. Это ещё не проверка каталога."""
    title = normalize(data.get("screen_title"))
    return (data.get("basis") == "screen" and len(title) >= 3
            and title in {normalize(data.get("title")), normalize(data.get("original"))})


def _year(record):
    raw = record.get("startYear") or record.get("year") or record.get("releaseInfo") or ""
    found = re.match(r"^([0-9]{4})(?:$|[-–— ])", str(raw))
    return release_year(found[1]) if found else None


def _match(record, target):
    name, year, kind = target
    if not isinstance(record, dict):
        return ""
    ident = record.get("imdb_id") or record.get("id")
    if not isinstance(ident, str) or not IMDB_ID.fullmatch(ident):
        return ""
    names = (record.get("name"), record.get("primaryTitle"), record.get("originalTitle"))
    if name not in map(normalize, names):
        return ""
    if year is not None and _year(record) != year:
        return ""
    types = ("movie", "tvmovie") if kind == "movie" else ("series", "tvseries", "tvminiseries")
    if normalize(record.get("type")) not in types:
        return ""
    return ident


def _values(raw, *fields):
    if isinstance(raw, str):
        raw = raw.split(",")
    if not isinstance(raw, list):
        return ()
    values = []
    for item in raw[:8]:
        if isinstance(item, dict):
            item = next((item.get(key) for key in fields if item.get(key)), "")
        if isinstance(item, str) and item.strip():
            values.append(" ".join(item.split())[:70])
    return tuple(dict.fromkeys(values))


def _card(ident, record):
    rating = record.get("rating")
    raw = record.get("imdbRating") or (rating.get("aggregateRating") if isinstance(rating, dict) else None)
    try:
        score = float(str(raw))
    except ValueError:
        score = 0
    return Card(ident, f"{score:.1f}" if 1 <= score <= 10 else "",
                _values(record.get("genres") or record.get("genre"), "name"),
                _values(record.get("originCountries") or record.get("country"), "name", "code"),
                _values(record.get("directors") or record.get("director"), "displayName", "primaryName", "name"),
                _year(record))


async def _get(client, url, **kwargs):
    async with client.stream("GET", url, **kwargs) as response:
        response.raise_for_status()
        body = bytearray()
        async for part in response.aiter_bytes():
            if len(body) + len(part) > 2_000_000:
                raise ValueError("catalog size")
            body.extend(part)
    result = json.loads(body)
    if not isinstance(result, dict):
        raise ValueError("catalog format")
    return result


async def _search(client, provider, query, target):
    kind = target[2]
    if provider == CINEMETA:
        payload = await _get(client, f"{provider}/catalog/{kind}/top/search={quote(query, safe='')}.json")
        rows = payload.get("metas")
    else:
        payload = await _get(client, provider + "/search/titles", params={"query": query, "limit": 20})
        rows = payload.get("titles") or payload.get("results")
    if not isinstance(rows, list):
        return None
    matches = {key: row for row in rows if (key := _match(row, target))}
    if len(matches) > 1:
        raise Ambiguous
    if not matches:
        return None
    ident, row = next(iter(matches.items()))
    card = _card(ident, row)
    if card.year and card.rating and card.genres and card.countries and card.directors:
        return card
    try:
        if provider == CINEMETA:
            detail = (await _get(client, f"{provider}/meta/{kind}/{ident}.json")).get("meta")
        else:
            detail = await _get(client, provider + "/titles/" + ident)
            detail = detail.get("title", detail)
        if _match(detail, target) == ident:
            if card.year and _year(detail) and card.year != _year(detail):
                raise Ambiguous
            card = _card(ident, {**row, **{k: v for k, v in detail.items() if v}})
    except (httpx.HTTPError, ValueError):
        pass
    return card


class Ambiguous(Exception):
    pass


async def lookup(data) -> Card | None:
    kind, year = data.get("kind"), release_year(data.get("year"))
    if (kind not in ("movie", "series") or data.get("basis") not in ("guess", "named", "screen")
            or (not year and not screen_match(data))):
        return None
    query = data.get("original") or data.get("title")
    if (not isinstance(query, str) or not normalize(query) or len(query) > 120
            or re.search(r"(?i)://|@|sk-[a-z0-9_-]{10,}|[\x00-\x1f]", query)):
        return None
    query = query.strip()
    if not year and normalize(query) != normalize(data.get("screen_title")):
        return None
    target = normalize(query), year, kind
    cached = _cache.get(target)
    if cached and time.monotonic() < cached[0]:
        return cached[1]

    best = None
    confirmed = 0
    async with httpx.AsyncClient(timeout=2.5, trust_env=False) as client:
        for host in (CINEMETA, IMDBAPI):
            try:
                card = await asyncio.wait_for(_search(client, host, query, target), timeout=3)
            except Ambiguous:
                return None
            except (httpx.HTTPError, ValueError, asyncio.TimeoutError) as exc:
                log.info("film catalog %s: %s", host, type(exc).__name__)
                continue
            if not card:
                continue
            if best and (card.id != best.id or card.year != best.year):
                return None
            if card.year:
                confirmed += 1
            if not best or not best.rating:
                best = card
            if year and card.rating:
                break
    # Для прочитанного титра без года требуем один и тот же ID и год из двух каталогов.
    if not year and confirmed != 2:
        return None
    if best and best.rating:
        if len(_cache) >= 256:
            _cache.pop(next(iter(_cache)))
        _cache[target] = (time.monotonic() + 86400, best)
    return best
