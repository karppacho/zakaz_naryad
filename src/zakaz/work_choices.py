"""The list of work buttons of a question: never empty, the likeliest works first.

The list is deterministic (no model): the works the bot has a reason for come first (rule, model
hint, material match, earlier answers), then up to five works whose words are the most like the
line and its parts (word stems, fuzzy comparison, the side: front/rear, left/right, top/bottom),
and "Слесарные работы" always closes the list.  A work of the opposite side never stands above a
fitting one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from difflib import SequenceMatcher

from zakaz.catalog import CatalogItem
from zakaz.onec_snapshot import _item_key
from zakaz.work_memory import POSITION_STEMS, line_meaning

SERVICE_WORK = "Слесарные работы"
SIMILAR_COUNT = 5
# The words of every work name that name no part: the operation and the filler of the 1C wording.
_FILLER = frozenset(line_meaning(
    "замена замены ремонт снятие установка диагностика работа работы по на в с у к т кт компл комплект ко и").words)
_AXES = (("передн", "задн"), ("лев", "прав"), ("верхн", "нижн"))
_PART_WEIGHT = 0.8
_DIGIT = re.compile(r"\d")
_DISTINCT_COMPONENTS = tuple(re.compile(pattern, re.I) for pattern in (
    r"\bкулак[а-яё]*\b",
    r"\bрычаг[а-яё]*\b",
    r"\b(?:тормозн[а-яё]*\s+скоб[а-яё]*|скоб[а-яё]*\s+(?:тормозн[а-яё]*|суппорт[а-яё]*)"
    r"|замен[а-яё]*\s+скоб[а-яё]*(?=\s*[.!]?\s*$))\b",
    r"\b(?:тормозн[а-яё]*\s+диск[а-яё]*|диск[а-яё]*\s+тормозн[а-яё]*)\b",
))


def is_part_substitution(source: str, selected: str) -> bool:
    """Distinguish a known, explicit change of component from wording or unspecified work."""
    original = {part for part in _DISTINCT_COMPONENTS if part.search(source)}
    target = {part for part in _DISTINCT_COMPONENTS if part.search(selected)}
    return bool(original and target and original != target)


def ordered_words(text: str) -> list[str]:
    """The stemmed words of a text that name something (not the operation and the filler), in order."""
    return [word for word in line_meaning(text).words if word not in _FILLER and word != "+"]


def content_words(text: str) -> frozenset[str]:
    return frozenset(ordered_words(text))


def word_similarity(a: str, b: str) -> float:
    """How alike two stemmed words are, 0..1: equal, close in spelling, or a typed abbreviation."""
    if a == b:
        return 1.0
    if a in POSITION_STEMS or b in POSITION_STEMS or _DIGIT.search(a) or _DIGIT.search(b):
        return 0.0
    shorter, longer = sorted((a, b), key=len)
    if len(shorter) >= 3 and longer.startswith(shorter) and len(shorter) < 5:
        return 0.6  # "мас насос": an abbreviation of the first letters
    if len(shorter) >= 4:
        prefix = 0
        for x, y in zip(a, b, strict=False):
            if x != y:
                break
            prefix += 1
        if prefix >= 5 and prefix >= 0.75 * len(shorter):
            return 0.85  # "колодки" / "колодок", "ступицы" / "ступичный"
        if SequenceMatcher(None, a, b).ratio() >= 0.8:
            return 0.8  # a typo: "шаравой" / "шаровой"
    return 0.0


def _best(word: str, words: Iterable[str]) -> float:
    return max((word_similarity(word, other) for other in words), default=0.0)


def _side(words: Iterable[str], axis: tuple[str, str]) -> str | None:
    found = {word for word in words if word in axis}
    return next(iter(found)) if len(found) == 1 else None


def side_conflict(work_words: frozenset[str], line_words: frozenset[str], part_words: frozenset[str] = frozenset()) -> bool:
    """The work names the other side than the line (or, when the line names none, than the part)."""
    for axis in _AXES:
        wanted = _side(line_words, axis) or _side(part_words, axis)
        offered = _side(work_words, axis)
        if wanted and offered and wanted != offered:
            return True
    return False


def side_agrees(work_words: frozenset[str], line_words: frozenset[str], part_words: frozenset[str] = frozenset()) -> bool:
    for axis in _AXES:
        wanted = _side(line_words, axis) or _side(part_words, axis)
        if wanted and wanted == _side(work_words, axis):
            return True
    return False


def work_score(work: str, line: str, part_names: Iterable[str] = ()) -> float:
    """How well a 1C work fits the line and its confirmed parts: about -1 (opposite side) .. 1.2."""
    work_words = content_words(work)
    line_words = content_words(line)
    part_words = frozenset(word for name in part_names for word in content_words(name))
    if not work_words:
        return -1.0
    explained = [max(_best(word, line_words), _PART_WEIGHT * _best(word, part_words)) for word in work_words]
    found = [_best(word, work_words) for word in line_words]
    score = 0.6 * sum(explained) / len(work_words)
    if line_words:
        score += 0.4 * sum(found) / len(line_words)
    if side_conflict(work_words, line_words, part_words):
        score -= 1.0
    elif side_agrees(work_words, line_words, part_words):
        score += 0.2
    return score


def rank_by_fit(items: Iterable[CatalogItem], line: str, part_names: Iterable[str] = ()) -> list[CatalogItem]:
    """The works best fitting the line first; works that fit equally keep their order."""
    part_names = list(part_names)
    return sorted(items, key=lambda item: -work_score(item.name, line, part_names))


def similar_works(items: list[CatalogItem], line: str, part_names: Iterable[str] = (), *,
                  exclude: Iterable[CatalogItem] = (), limit: int = SIMILAR_COUNT) -> list[CatalogItem]:
    """The works most like the line, best first.  A work that shares no word with the line is
    taken only to fill the list, by the likeness of the whole text."""
    part_names = list(part_names)
    skip = {item.id for item in exclude}
    text = " ".join([line, *part_names]).casefold().replace("ё", "е")
    scored = []
    for position, item in enumerate(items):
        if item.id in skip:
            continue
        score = work_score(item.name, line, part_names)
        shape = SequenceMatcher(None, item.name.casefold().replace("ё", "е"), text).quick_ratio()
        related = score > 0.2
        # Works that share words rank by fit, equal fits keep the catalogue order; the rest by the whole text.
        scored.append((related, round(score, 2) if related else 0.0, 0.0 if related else shape, -position, item))
    scored.sort(key=lambda entry: entry[:4], reverse=True)
    return [entry[-1] for entry in scored[:limit]]


def service_work(items: list[CatalogItem]) -> CatalogItem | None:
    cards = [item for item in items if _item_key(item.name) == _item_key(SERVICE_WORK)]
    return cards[0] if len(cards) == 1 else None


def build_choices(items: list[CatalogItem], strong: Iterable[CatalogItem], line: str,
                  part_names: Iterable[str] = ()) -> list[CatalogItem]:
    """Works with a reason first, then the likeliest others up to five, and "Слесарные работы" last."""
    part_names = list(part_names)
    fallback = service_work(items)
    ordered: list[CatalogItem] = []
    for item in strong:
        if item.id not in {other.id for other in ordered}:
            ordered.append(item)
    ordered = ordered[:SIMILAR_COUNT]
    others = [item for item in items if fallback is None or item.id != fallback.id]
    room = SIMILAR_COUNT - sum(fallback is None or item.id != fallback.id for item in ordered)
    ordered += similar_works(others, line, part_names, exclude=ordered, limit=room)
    if fallback and fallback.id not in {item.id for item in ordered}:
        ordered.append(fallback)
    return ordered
