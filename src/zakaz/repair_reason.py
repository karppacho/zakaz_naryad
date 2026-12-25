"""Render performed work in the concise style of the 1C repair register."""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zakaz.domain import WorkLine


_CORRECTIONS = tuple((re.compile(rf"\b(?:{pattern})\b", re.I), replacement) for pattern, replacement in (
    (r"замена\s+термостат\s+крышка", "замена крышки термостата"),
    (r"замена\s+крышка\s+термостат(?:а)?", "замена крышки термостата"),
    (r"замена\s+ванс", "замена ваноса"),
    (r"замена\s+вануса", "замена ваноса"),
    (r"замена\s+печка\s+ра(?:ди|[йи])атор", "замена радиатора отопителя"),
    (r"замена\s+свеча\s+зажигания", "замена свечи зажигания"),
    (r"кр[иы]шка\s+б[оа]чо?ка", "крышка бачка"),
    (r"електромагнитн([а-яё]*)", r"электромагнитн\1"),
    (r"ра[йи]атор([а-яё]*)", r"радиатор\1"),
    (r"т[еи]рмастат([а-яё]*)", r"термостат\1"),
    (r"вентелятор([а-яё]*)", r"вентилятор\1"),
    (r"бочок", "бачок"),
))
_SERVICE = re.compile(r"\b(?:то|т[./]о\.?)\s*(?=двс\b|акпп\b|мкпп\b)", re.I)
GEARBOX_UNIT = (
    r"(?:[амр]?кпп|вариатор(?:а|е)?|робот(?:а|е)?|cvt|dct|dsg|"
    r"(?:роботизированн(?:ая|ой)\s+)?коробк(?:а|и|е)\s+передач)"
)
GEARBOX_OIL_CHANGE = (
    r"(?:работы\s+по\s+)?(?:замен(?:а|е|у|ы|ить)|поменять)\s+"
    r"(?:трансмиссионного\s+)?масл[ао]\s+(?:в\s+)?"
)
GEARBOX_MAINTENANCE = rf"[тt]\.?\s*[оo]\.?\s*[-:]?\s*{GEARBOX_UNIT}"
GEARBOX_SERVICE = re.compile(rf"\b(?:{GEARBOX_MAINTENANCE}|{GEARBOX_OIL_CHANGE}{GEARBOX_UNIT})\b", re.I)
_DEMO_SERVICE_MAINTENANCE = r"(?:работы\s+по\s+)?(?:т[./]?\s*о\.?|техническое\s+обслуживание)\s+"
_DEMO_SERVICE_ENGINE_SERVICE = re.compile(rf"{_DEMO_SERVICE_MAINTENANCE}(?:джили|geely|двс)", re.I)
_DEMO_SERVICE_GEARBOX_SERVICE = re.compile(
    rf"(?:{_DEMO_SERVICE_MAINTENANCE}|(?:работы\s+по\s+замене|замена)\s+"
    r"(?:трансмиссионного\s+)?масла\s+(?:в\s+)?)[ам]?кпп",
    re.I,
)
_TOKENS = re.compile(r"\w+(?:[.,/-]\w+)*|[+\-−/%°×<>＝=]", re.UNICODE)
_OIL_GRADE = re.compile(r"\d{1,2}w\s*[-–]\s*\d{1,2}", re.I)
_ORDINARY_NUMBER = re.compile(r"\d{1,4}(?:[.,]\d+)?")
_PROTECTED_WORD_STARTS = (
    "лев", "прав", "перед", "зад", "верх", "ниж", "наруж", "внутр",
    "вход", "выход", "впуск", "выпуск", "литр", "килограмм", "миллиметр",
    "замен", "ремонт", "демонт", "монтаж", "сняти", "установ",
)


# Marks the shop writes after the parts list of an engine service line. They are
# not part codes and never take part in matching the line to a 1C work.
SERVICE_NOTES = ("5050", "7777", "LAR", "TNT", "7P.M")
# The user does not need any of these notes (LAR on 03.12; TNT and 7P.M on 04.12; 5050 and
# 7777 on 04.12 after the first wave), so they are left out of the card, the question about
# the work and the reason for the visit. The source line keeps the note.
_HIDDEN_SERVICE_NOTES = frozenset(SERVICE_NOTES)
# GAC on this specific row shape is a shop note, not a vehicle/stock-card choice.
_SERVICE_NOTE = "|".join(re.escape(note) for note in (*SERVICE_NOTES, "GAC"))
# A comma may stand in for a dot in codes saved before OCR punctuation was normalised.
_ARTICLE = r"\(\s*(?=[\w./,-]*[0-9])[\w./,-]+\s*\)"
_ENGINE_SERVICE_ARTICLES = re.compile(
    rf"\s*ТО\s+ДВС\s*(?P<parts>{_ARTICLE}(?:\s*(?:/\s*)?{_ARTICLE})*)\s*(?P<note>{_SERVICE_NOTE})?\s*",
    re.I,
)
_ARTICLE_GROUP = re.compile(r"\(([^()]*)\)")
_ARTICLE_SEPARATOR = re.compile(r"\)\s*/\s*\(")
_DRIVE_QUALIFIER = re.compile(r"\d?[A-Z]?WD", re.I)
_GEARBOX_SHORTHAND = re.compile(r"[^\S\r\n]*АКПП[^\S\r\n]*\(\s*([A-Z]+[0-9][A-Z0-9.-]*)\s*\)\s*", re.I)


def gearbox_service_shorthand_article(name: str) -> str | None:
    """The shop's standalone АКПП plus one literal part, not a repair or oil instruction."""
    if len(name.splitlines()) != 1:
        return None
    match = _GEARBOX_SHORTHAND.fullmatch(name)
    if not match or _OIL_GRADE.fullmatch(match[1]):
        return None
    return match[1]


_GEARBOX_MATERIAL_LINE = re.compile(
    rf"\s*(?:ТО\s*)?АКПП\s*(?P<parts>{_ARTICLE}(?:\s*(?:[/+]\s*)?{_ARTICLE})*)\s*(?:0707)?\s*",
    re.I,
)


def gearbox_material_line(name: str) -> str:
    """Expand a parts-only АКПП line for counting, not for selecting a work or oil."""
    match = _GEARBOX_MATERIAL_LINE.fullmatch(name)
    if not match or len(name.splitlines()) != 1:
        return name
    for group in _ARTICLE_GROUP.findall(match["parts"]):
        code = group.strip()
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", code)
                or any(pattern.fullmatch(code) for pattern in (_DRIVE_QUALIFIER, _OIL_GRADE, _ORDINARY_NUMBER))):
            return name
    # 0707 after the list is a shop mark, never a part number or a quantity.
    return f"ТО АКПП {match['parts']}"


def _engine_service_article_line(name: str) -> re.Match[str] | None:
    if len(name.splitlines()) != 1:
        return None
    match = _ENGINE_SERVICE_ARTICLES.fullmatch(name)
    if match and _ARTICLE_SEPARATOR.search(match["parts"]):
        for group in _ARTICLE_GROUP.findall(match["parts"]):
            value = group.strip()
            if any(pattern.fullmatch(value) for pattern in (_DRIVE_QUALIFIER, _OIL_GRADE, _ORDINARY_NUMBER)):
                return None
    return match


def engine_service_article_groups(name: str) -> list[str]:
    """Return the bracketed designations from a plain engine service."""
    match = _engine_service_article_line(name)
    groups = _ARTICLE_GROUP.findall(match["parts"]) if match else []
    return [] if any(_DRIVE_QUALIFIER.fullmatch(group.strip()) for group in groups) else groups


def without_engine_service_article_separators(name: str) -> str:
    """Interpret a slash between article groups on a line containing only an engine service."""
    if _ARTICLE_SEPARATOR.search(name) and _engine_service_article_line(name):
        return _ARTICLE_SEPARATOR.sub(")(", name)
    return name


def engine_service_note(name: str) -> str | None:
    """Return a known shop notation following the parts list on an engine service line."""
    match = _engine_service_article_line(name)
    return match["note"].upper() if match and match["note"] else None


def without_lar_engine_service_note(name: str) -> str:
    """Remove a trailing shop note (5050, 7777, LAR, TNT, 7P.M) while retaining the source parts list."""
    note = engine_service_note(name)
    return name.rstrip()[:-len(note)].rstrip() if note in _HIDDEN_SERVICE_NOTES else name


def without_engine_service_note(name: str) -> str:
    """Remove a known trailing shop note only on a plain service row with articles."""
    note = engine_service_note(name)
    return name.rstrip()[:-len(note)].rstrip() if note else name


def without_part_articles(name: str, articles: Iterable[str], *, suffix_only: bool = False) -> str:
    codes = {
        " ".join(article.casefold().split())
        for article in articles
        if re.search(r"\d", article) and not _OIL_GRADE.fullmatch(article.strip())
        and not _ORDINARY_NUMBER.fullmatch(article.strip())
    }
    if not codes:
        return name
    # The same code can be part of a longer code. On the other hand, the brackets
    # of an exact match contain no independent information once the code is removed.
    alternatives = "|".join(map(re.escape, sorted(codes, key=lambda code: (-len(code), code))))
    group = rf"\(\s*(?:{alternatives})\s*\)"
    if suffix_only:
        return re.sub(rf"(?:\s*{group})+\Z", "", name, flags=re.I)
    name = re.sub(group, " ", name, flags=re.I)
    bare = [code for code in codes if not code.isdecimal() and re.search(r"[a-zа-яё]", code)]
    for code in sorted(bare, key=lambda code: (-len(code), code)):
        name = re.sub(rf"(?<![\w./-]){re.escape(code)}(?![\w/-]|\.\w)", " ", name, flags=re.I)
    return re.sub(r"\(\s*\)", " ", name)


def _normalise(name: str, articles: Iterable[str]) -> str:
    text = " ".join(without_part_articles(name, articles).split())
    text = _SERVICE.sub("то ", text)
    for pattern, replacement in _CORRECTIONS:
        text = pattern.sub(replacement, text)
    return text.strip(" ;,+").upper()


def format_source_reason(text: str) -> str:
    """Keep the customer's wording, applying the same known spelling corrections as works."""
    return _normalise(text, ())


def _signature(text: str) -> list[str]:
    # Preserve token order, the wording of the operation, quantities and codes
    # that did not come from known part articles. Ё and Е are interchangeable
    # here so a model can restore Ё without introducing a different operation.
    return _TOKENS.findall(text.casefold().replace("ё", "е"))


def _single_typo(original: str, corrected: str) -> bool:
    if (
        not re.fullmatch(r"[а-я]{6,}", original)
        or not re.fullmatch(r"[а-я]{6,}", corrected)
        or original[-2:] != corrected[-2:]
        or original.startswith(_PROTECTED_WORD_STARTS)
        or corrected.startswith(_PROTECTED_WORD_STARTS)
        or abs(len(original) - len(corrected)) > 1
    ):
        return False
    # The tokens already differ. Locate the first edit and compare the tails.
    first_edit = next((i for i, (left, right) in enumerate(zip(original, corrected)) if left != right),
                      min(len(original), len(corrected)))
    if first_edit == min(len(original), len(corrected)):
        return False
    original, corrected = original[first_edit:], corrected[first_edit:]
    if len(original) != len(corrected):
        shorter, longer = sorted((original, corrected), key=len)
        return shorter == longer[1:]
    return original[1:] == corrected[1:] or (
        original[:2] == corrected[:2][::-1] and original[2:] == corrected[2:]
    )


def _same_work(source: str, hint: str) -> bool:
    original, proposed = _signature(source), _signature(hint)
    if not original or len(original) != len(proposed):
        return False
    changed = [(a, b) for a, b in zip(original, proposed, strict=True) if a != b]
    return not changed or (len(changed) == 1 and _single_typo(*changed[0]))


def demo_service_service_name(name: str) -> str | None:
    """Classify a complete work name from a Демосервис PDF."""
    name = name.strip()
    if _DEMO_SERVICE_ENGINE_SERVICE.fullmatch(name):
        return "ТО ДВС"
    if _DEMO_SERVICE_GEARBOX_SERVICE.fullmatch(name):
        return "ТО КПП"
    return None


def format_1c_reason(works: Iterable[WorkLine], *, demo_service: bool = False) -> str:
    phrases = []
    for work in works:
        if not work.performed:
            continue
        service = demo_service_service_name(work.name) if demo_service else None
        if service:
            if service not in phrases:
                phrases.append(service)
            continue
        name = without_engine_service_article_separators(without_lar_engine_service_note(work.name))
        source = _normalise(name, work.part_codes)
        hint = _normalise(getattr(work, "reason_name", None) or "", work.part_codes)
        if source:
            phrases.append(hint if hint and _same_work(source, hint) else source)
    return " + ".join(phrases)
