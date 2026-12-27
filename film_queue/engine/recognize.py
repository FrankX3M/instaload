"""Conservative local extraction or the user's existing Instaload installation."""

import asyncio
import re
import sys

from .core import Problem, Review, film, norm

YEAR = r"(?:18[89]\d|19\d{2}|20\d{2}|2100)"
FORM = re.compile(
    r'^(?:[\W_]*)(?:(?:название(?:\s+(?:фильма|сериала))?|фильм|сериал|трейлер|обзор)\s*[:=–—-]\s*)?[«"“]?([^\n()|#@<>]{1,125}?)[»"”]?\s*\(('
    + YEAR
    + r")\)\s*(.*)$",
    re.IGNORECASE,
)
BAD = re.compile(
    r"(?i)https?://|\b(?:подпис|смотр|топ|подборк|новинк|обзор|трейлер|тизер|лучши[ейх]|сезон|серия|фрагмент|отрывок|называется|кино на вечер|trailer|review|episode|season|official|часть\s*№)\w*\b"
)


def local(metadata):
    results = {}
    for s in (
        (metadata.get("title") or "")
        + "\n"
        + (metadata.get("description") or "")[:2000]
    ).splitlines():
        # A standalone title with a year, optionally followed by a trailer label.
        m = FORM.fullmatch(s.strip())
        if not m:
            continue
        name = m[1].strip(' «»"“”')
        tail = m[3].strip(" .!–-—|:🎬")
        if tail and not re.fullmatch(
            r"(?i)(?:официальный |русский |official )?(?:трейлер|тизер|обзор|teaser|trailer|review)(?:\s*\d+)?(?:\s*#.*)?",
            tail,
        ):
            continue
        if BAD.search(name) or not name or len(name) > 100:
            continue
        results[norm(name), m[2]] = film(name, m[2])
    if len(results) != 1:
        raise Review("Нет однозначной подписи с годом")
    return next(iter(results.values()))


def modules(c):
    if not c.get("DEEPSEEK_API_KEY") or not c.get("INSTALOAD_ROOT"):
        raise Problem("Заполните INSTALOAD_ROOT и DEEPSEEK_API_KEY")
    path = c.path("INSTALOAD_ROOT").resolve()
    if not (path / "instaload/film_ai.py").is_file():
        raise Problem("Не найден instaload/film_ai.py")
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
    try:
        from instaload import film_ai, film_catalog
    except Exception as e:
        raise Problem(
            "Не загружены модули Instaload. Проверьте зависимости в его venv ("
            + type(e).__name__
            + ")"
        ) from e
    return film_ai, film_catalog


async def by_frames(c, path, metadata):
    ai, catalog = modules(c)
    images = await ai.frames(path)
    if not images:
        raise Review("Не получены кадры")
    evidence = ai.context(metadata, [])
    data = await asyncio.wait_for(
        ai.identify(c.get("DEEPSEEK_API_KEY"), evidence, images, channel=True), 45
    )
    if data.get("kind") not in ("movie", "series") or data.get("basis") not in (
        "named",
        "screen",
        "guess",
    ):
        raise Review("Фильм не определён или это подборка")
    card = await asyncio.wait_for(catalog.lookup(data), 25)
    title = data.get("title") or data.get("original")
    original = data.get("original") or ""
    if data["basis"] == "guess" and not card:
        raise Review("Нет подтверждения по каталогу")
    if data["basis"] == "named" and not card:
        text = norm(
            (evidence.get("title") or "") + " " + (evidence.get("description") or "")
        )
        if not any(len(norm(n)) >= 3 and norm(n) in text for n in [title, original]):
            raise Review("Название не совпало с подписью")
    if data["basis"] == "screen" and not card and not catalog.screen_match(data):
        raise Review("Название не совпало с титрами")
    return film(
        title,
        data.get("year") or getattr(card, "year", None),
        original,
        getattr(card, "id", ""),
    )


def identify(c, path, metadata):
    if c.get("RECOGNIZER") == "deepseek":
        from .vision import recognize

        return recognize(c, path, metadata)
    if c.get("RECOGNIZER") == "instaload":
        return asyncio.run(by_frames(c, path, metadata))
    return local(metadata)
