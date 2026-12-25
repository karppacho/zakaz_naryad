"""The meaning of a work line, the key under which the bot remembers a worker's choice of a 1C work.

The key is what the line says, not which car it was written for or which parts it lists:
case, spelling variants, word forms, bracketed part codes, the shop's marks and the car model
(X50, X70) are not part of it. The side (front/rear, left/right, top/bottom) and refinements
such as "АКПП" stay. Part codes are kept apart as a detail key, so that a remembered choice
can be checked against the part separately.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from zakaz.article_match import normalize_article
from zakaz.repair_reason import (
    SERVICE_NOTES,
    without_engine_service_article_separators,
    without_engine_service_note,
    without_part_articles,
)

# A bracketed group that is a part code: latin letters and digits with a digit or a separator, and a latin
# letter (or at least five characters).
# "(4WD)" is a variant of the service and "(x50)" a car model, not a part.
_BRACKETED = re.compile(r"\(\s*([^()\s]+)\s*\)")
_CODE_SHAPE = re.compile(r"[a-z0-9./,_-]+", re.I)
_DRIVE_TYPE = re.compile(r"\d?[a-z]?wd", re.I)
_MODEL = re.compile(r"(?<![\w.])[xх]\s?\d{2}(?![\w.])", re.I)
_TRAILING_MODEL_NUMBER = re.compile(r"(?<![\w.])(?:50|70)\s*\Z")
# The shop writes "7P.M" (also "п 7 pm") after some lines: a mark of the shop, not part of the meaning.
_SHOP_MARK = re.compile(r"(?<![\w.])(?:п\.?\s*)?7\s*[pр]\.?\s*[mм]\.?(?!\w)", re.I)
_BETWEEN_GROUPS = re.compile(r"\)\s*\+\s*\(")
_WORD = re.compile(r"[a-zа-я0-9]+|\+")
_ENDINGS = re.compile(
    r"(?:ыми|ими|ого|его|ому|ему|ую|юю|ая|яя|ое|ее|ый|ий|ой|ые|ие|ых|их|ым|им|"
    r"ами|ями|ов|ев|ей|ом|ем|ам|ям|ах|ях|а|я|ы|и|у|ю|е|ь|о)\Z")
# Sides: a short wording ("перед") and a full one ("передних") are the same side.
_POSITIONS = {
    "передн": re.compile(r"пер(?:ед|едн\w*)?"),
    "задн": re.compile(r"зад(?:н\w*)?"),
    "лев": re.compile(r"лев(?:ый|ая|ое|ые|ых|ого|ой|ую|ым)?"),
    "прав": re.compile(r"прав(?:ый|ая|ое|ые|ых|ого|ой|ую|ым)?"),
    "верхн": re.compile(r"верх(?:н\w*)?"),
    "нижн": re.compile(r"низ|нижн\w*"),
}
POSITION_STEMS = frozenset(_POSITIONS)


def _stem(word: str) -> str:
    for stem, pattern in _POSITIONS.items():
        if pattern.fullmatch(word):
            return stem
    if len(word) >= 5:
        stripped = _ENDINGS.sub("", word)
        if len(stripped) >= 4:
            word = stripped
    return word


@dataclass(frozen=True)
class LineMeaning:
    text: str  # the stemmed words of the line, without codes, marks and model
    codes: tuple[str, ...]  # normalised part codes of the line, sorted

    @property
    def words(self) -> tuple[str, ...]:
        return tuple(self.text.split())

    @property
    def key(self) -> str:
        return _hash("meaning", self.text)

    @property
    def detail(self) -> str:
        return _hash("detail", list(self.codes))


def _hash(*values) -> str:
    return hashlib.sha256(json.dumps(values, ensure_ascii=False).encode()).hexdigest()


def line_meaning(name: str, part_codes: Iterable[str] = ()) -> LineMeaning:
    codes_in = [code for code in part_codes if code and code.strip()]
    text = without_engine_service_article_separators(without_engine_service_note(name))
    known = {normalize_article(code) for code in codes_in} - {""}
    # Two bracket groups with a plus between them are one list of parts, not a refinement.
    text = _BETWEEN_GROUPS.sub(") (", text)
    text = without_part_articles(text, codes_in)
    found = set()

    def drop_bracketed(match: re.Match[str]) -> str:
        value = match[1]
        if (not _CODE_SHAPE.fullmatch(value) or not re.search(r"[\d./,_-]", value)
                or _DRIVE_TYPE.fullmatch(value) or _MODEL.fullmatch(value)
                or not (re.search(r"[a-z]", value, re.I) or len(value) >= 5)):
            return match[0]
        found.add(normalize_article(value))
        return " "

    text = _BRACKETED.sub(drop_bracketed, text.casefold().replace("ё", "е"))
    text = _SHOP_MARK.sub(" ", text)
    text = _TRAILING_MODEL_NUMBER.sub("", _MODEL.sub(" ", text).rstrip())
    words = [_stem(word) for word in _WORD.findall(text)]
    codes = sorted((known | found) - {""} - {normalize_article(note) for note in ("5050", "7777", "LAR", "TNT", "7P.M")})
    return LineMeaning(" ".join(words), tuple(codes))


LEGACY_ENGINE_NOTE_MEANINGS = frozenset(line_meaning(f"ТО ДВС {note}").text for note in SERVICE_NOTES) - {
    line_meaning("ТО ДВС").text
}


def position_words(text: str) -> frozenset[str]:
    return frozenset(word for word in text.split() if word in POSITION_STEMS)


def similar(a: str, b: str) -> bool:
    """The same words, except one word of five letters or more that differs in one letter."""
    left, right = a.split(), b.split()
    if len(left) != len(right):
        return False
    differing = [(x, y) for x, y in zip(left, right, strict=True) if x != y]
    if len(differing) != 1:
        return False
    x, y = differing[0]
    return (len(x) == len(y) >= 5 and sum(p != q for p, q in zip(x, y, strict=True)) == 1
            and x not in POSITION_STEMS and y not in POSITION_STEMS)


@dataclass(frozen=True)
class OwnerChoice:
    """One confirmed answer of the order's owner, remembered for other lines of the same meaning."""

    meaning: str | None  # None: an old answer whose line text could not be recovered
    detail: str | None
    legacy_key: str | None  # the context key of the release before the meaning key
    name: str
    code: str
    at: datetime
    event_id: str


@dataclass(frozen=True)
class LineMemory:
    target: tuple[str, str] | None  # None: the earlier answers do not settle this line
    specific: bool  # the answer was given for the same part codes
    targets: frozenset[tuple[str, str]] = frozenset()  # every distinct answer of this meaning
    corroborated: bool = False  # answers for two or more different part lists agree: the part does not matter


EMPTY_DETAIL = LineMeaning("", ()).detail


def recall(meaning: LineMeaning, legacy_keys: Iterable[str], choices: Iterable[OwnerChoice]) -> LineMemory | None:
    """What the worker answered for this line before. The last confirmed answer wins.

    For the same part codes the last answer is used. For other part codes an answer is general: it is
    used only if the answers for lines of this meaning with or without part codes (as this line) all
    name one work. Whether the part may change the answer is then checked by the caller.
    """
    legacy = set(legacy_keys)
    ordered = sorted(choices, key=lambda choice: (choice.at, choice.event_id))
    matched = [c for c in ordered if (c.meaning is not None and c.meaning == meaning.text)
               or (c.legacy_key is not None and c.legacy_key in legacy)]
    if not matched:
        close = {c.meaning for c in ordered if c.meaning is not None and similar(meaning.text, c.meaning)}
        if len(close) == 1:
            matched = [c for c in ordered if c.meaning in close]
    if not matched:
        return None
    targets = frozenset((c.name, c.code) for c in matched)
    same_part = [c for c in matched if c.detail == meaning.detail
                 or (c.legacy_key is not None and c.legacy_key in legacy)]
    if same_part:
        last = same_part[-1]
        return LineMemory((last.name, last.code), True, targets)
    # A line with part codes and one without them are different situations ("замена масла акпп" with and
    # without the transmission filters), so only answers of the same kind are general.
    comparable = [c for c in matched if c.detail is not None and (c.detail != EMPTY_DETAIL) == bool(meaning.codes)]
    answers = {(c.name, c.code) for c in comparable}
    if len(answers) != 1:
        return LineMemory(None, False, targets)
    return LineMemory(next(iter(answers)), False, targets, len({c.detail for c in comparable}) >= 2)
