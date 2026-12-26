"""Локальная сборка поисковой подписи. Без внешнего ИИ и хранения обсуждений."""

from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter

from .links import CAPTION_LIMIT

MAX_TAGS = 8
_HASHTAG = re.compile(r"(?<!\w)#(\w{2,48})(?!\w)")
_WORD = re.compile(r"[^\W_]+")
_CONTACT = re.compile(
    r"(?<!\w)(?:https?://|www\.|(?:[\w-]+\.)+[a-zа-я]{2,}\b)\S*|(?<!\S)\S*@\S+|\+?\d[\d ()-]{6,24}\d", re.I)
_STOP = set("""
это этот эта эти тот его она они мне как для что где когда или про так уже еще
ещё вот было будет быть если только такой очень просто кто там тоже тут всем
можно какой какое какая какие него наш на все всё себе вас нас под над вам даже
который без при чтобы есть меня тебя чем из после через мой того
две два сделать свои своими название называется подскажите скажите пожалуйста спасибо класс супер круто смотреть
смотрите ссылка профиле подписка подпишись подписывайтесь лайк лайки комментариях
the and for you your with what this from that are was how can name please like video
reels reel shorts short tiktok instagram youtube fyp viral trending рекомендации рек топ
""".split())


def _clean(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = unicodedata.normalize("NFC", value[:6000])
    text = "".join(" " if unicodedata.category(c).startswith("C") else c for c in text)
    return " ".join(_CONTACT.sub(" ", text).split())


def _units(value: str) -> int:
    return len(value.encode("utf-16-le")) // 2


def _clip(value: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if _units(value) <= limit:
        return value
    head = value.encode("utf-16-le")[:2 * (limit - 1)].decode("utf-16-le", "ignore")
    return head.rstrip() + "…"


def _useful(word: str) -> bool:
    return 3 <= len(word) <= 32 and word.isalpha() and word not in _STOP


def _discussion(comments: list) -> list[str]:
    """Учитываем одно упоминание на автора, отдаём приоритет сочетаниям слов."""
    counts: Counter[str] = Counter()
    authors = {}
    for item in comments[:20]:
        if not isinstance(item, dict):
            continue
        author = item.get("author_id")
        if not isinstance(author, (str, int)) or not author:
            continue
        terms = authors.setdefault(str(author), {})
        for part in re.split(r"[^\w\s]+", _clean(item.get("text"))[:400].lower()):
            words = _WORD.findall(part)
            for i, word in enumerate(words):
                if _useful(word):
                    terms[word] = 1
                    if i and _useful(words[i - 1]):
                        terms[words[i - 1] + " " + word] = 1
                    elif (i >= 2 and words[i - 1] in {"в", "во", "на", "из", "с", "о", "of", "in"}
                          and _useful(words[i - 2])):
                        terms[" ".join(words[i - 2:i + 1])] = 1
    for terms in authors.values():
        counts.update(terms)

    results = []
    for term in sorted(counts, key=lambda x: (" " in x, counts[x]), reverse=True):
        if counts[term] >= 2 and not any(set(term.split()) & set(r.split()) for r in results):
            results.append(term)
            if len(results) == 2:
                break
    return results


def html_caption(base: str | None, source: str | None, metadata: dict, comments: list,
                 manual: str = "") -> str | None:
    """Источник уже в HTML. Весь остальной текст экранируем после ограничения длины."""
    room = CAPTION_LIMIT - (_units(source) + 2 if source else 0)
    text = caption(base, metadata, comments, manual, limit=max(0, room))
    return "\n\n".join(filter(None, (html.escape(text or ""), source))) or None


def caption(base: str | None, metadata: dict, comments: list, manual: str = "",
            *, limit: int = CAPTION_LIMIT) -> str | None:
    title = _clean(metadata.get("title"))
    if re.match(r"^(?:video|post|reel|story) by\b", title, re.I):
        title = ""
    description = _clean(metadata.get("description"))
    source = title + " " + description
    title, description = (" ".join(_HASHTAG.sub(" ", s).split()) for s in (title, description))
    if description.casefold().startswith(title.casefold().rstrip("…")):
        title = ""
    elif title.casefold().startswith(description.casefold()):
        description = ""

    tags = []
    known = {s.casefold() for s in _HASHTAG.findall(base or "")}

    def add_tag(value: str, explicit: bool = False) -> None:
        token = "_".join(_WORD.findall(value.lower()))
        if (len(tags) < MAX_TAGS and 2 <= len(token) <= 48 and token.casefold() not in known
                and any(c.isalpha() for c in token) and (explicit or token not in _STOP)):
            tags.append("#" + token)
            known.add(token.casefold())

    for tag in _HASHTAG.findall(_clean(manual)):
        add_tag(tag, explicit=True)
    discussions = _discussion(comments)
    for phrase in discussions:
        add_tag(phrase)
    for tag in _HASHTAG.findall(source):
        add_tag(tag)
    keywords = metadata.get("tags")
    if isinstance(keywords, list):
        for keyword in keywords[:30]:
            add_tag(_clean(keyword))
    words = Counter(w for w in _WORD.findall((title + " " + description).lower()) if _useful(w))
    # Не заполняем подпись случайными словами, если автор уже дал несколько тегов.
    for word, count in words.most_common(3):
        if count > 1 or len(tags) < 3:
            add_tag(word)

    # Сначала резервируем место для /caption и целых хештегов.
    parts = [_clip(base, limit)] if base else []
    remaining = limit - sum(_units(p) + 2 for p in parts)
    while tags and _units(" ".join(tags)) > remaining:
        tags.pop()
    if tags:
        remaining -= _units(" ".join(tags)) + 2
    hint = "Обсуждают · " + ", ".join(discussions) if discussions else ""
    if hint and _units(hint) + 2 <= remaining:
        remaining -= _units(hint) + 2
    else:
        hint = ""
    excerpt = "\n".join(filter(None, (_clip(title, 140), _clip(description, 300))))
    if excerpt and remaining >= 12:
        parts.append(_clip(excerpt, remaining))
        remaining -= _units(parts[-1]) + 2

    # Обычный поиск фразы с пробелами и переход по хештегу работают по-разному.
    visible = " ".join([*parts, hint]).casefold()
    phrases = []
    for tag in tags:
        phrase = tag[1:].replace("_", " ")
        if " " in phrase and phrase.casefold() not in visible:
            phrases.append(phrase)
    topics = "Темы · " + ", ".join(phrases[:3])
    if phrases and _units(topics) <= remaining:
        parts.append(topics)
    return "\n\n".join(filter(None, [*parts, hint, " ".join(tags)])) or None
