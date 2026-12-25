"""Recognize the replacement rows that consume one lamp per operation."""

import re
from decimal import Decimal

from zakaz.article_match import normalize_article
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.repair_reason import without_part_articles

_LAMP_WORD = re.compile(r"\bламп[а-яё]*\b", re.I)
_SINGLE_LAMP = re.compile(r"(?:ламп[ауы]|лампочк[аиу])")
_STOCK_LAMP = re.compile(r"(?:лампа|лампочка)\b")
_CATALOG_WORK_LAMP = re.compile(r"(?:ламп|ламп[ауыи]|лампоч(?:ек|к[аиу]))")
_REPLACEMENT = re.compile(r"(?:работы по )?замен[ае] ")
_LOCATION = re.compile(
    r"(?:в|на|под|птф|стоп|номер[а-я]*|госномер[а-я]*|знак[а-я]*|"
    r"фар[а-я]*|фонар[а-я]*|свет[а-я]*|подсветк[а-я]*|поворотник[а-я]*|"
    r"ход[ауе]?|сигнал[а-я]*|передн[а-я]*|задн[а-я]*|лев[а-я]*|прав[а-я]*|"
    r"ближн[а-я]*|дальн[а-я]*|габарит[а-я]*|дневн[а-я]*|противотуманн[а-я]*|"
    r"галоген[а-я]*|светодиодн[а-я]*|ксенонов[а-я]*)"
)
_LAMP_TYPE = re.compile(r"(?:h(?:b|ir)?\d{1,2}|d\d[rs]|[pwt]\d{1,2}[wy]?|w\d{1,2}w)")
_LOOKALIKES = str.maketrans("нвх", "hbx")
_MODEL = re.compile(r"x(?:50|70|90)")
_PACKAGE = re.compile(
    r"\b(?:компл[а-я]*|набор[а-я]*|пар[аыеу]|упаковк[а-я]*|две|три|четыре)\b"
    r"|\b(?:переходник[а-я]*|патрон[а-я]*|разъ[её]м[а-я]*|провод[а-я]*)\b"
    r"|\bк\s*[-–/]\s*т\b|[+;/&]|\b(?:и|или)\b"
    r"|\d+\s*(?:шт|ед|ламп(?:ы|очек)?)\b|(?:[xх]\s*|×\s*)[2-9]\d*\b"
)


def mentions_lamp(work: WorkLine) -> bool:
    return bool(_LAMP_WORD.search(work.name) or _LAMP_WORD.search(work.one_c_name or ""))


def lamp_stock_matches(name: str) -> bool:
    name = name.casefold().strip()
    return bool(_STOCK_LAMP.match(name) and len(_LAMP_WORD.findall(name)) == 1 and not _PACKAGE.search(name))


def _lamp_types(name: str) -> set[str]:
    tokens = re.findall(r"\w+", name.casefold().translate(_LOOKALIKES))
    return {token for token in tokens if _LAMP_TYPE.fullmatch(token)}


def _replacement_text(name: str, codes: list[str], *, canonical: bool = False) -> str | None:
    name = " ".join(without_part_articles(name, codes).casefold().split()).removesuffix(".")
    action = _REPLACEMENT.match(name)
    if not action:
        return None
    details = name[action.end():]
    lamp_pattern = _CATALOG_WORK_LAMP if canonical else _SINGLE_LAMP
    words = details.replace("стоп-сигнал", "стоп сигнал").split()
    lamps = [word for word in words if lamp_pattern.fullmatch(word)]
    qualifiers = [word for word in words if not lamp_pattern.fullmatch(word)]
    if len(lamps) != 1 or any(
        not _LOCATION.fullmatch(word)
        and not _LAMP_TYPE.fullmatch(word.strip("()").translate(_LOOKALIKES))
        and not _MODEL.fullmatch(word.translate(_LOOKALIKES))
        for word in qualifiers
    ):
        return None
    return details


def lamp_quantity(draft: Draft, material: MaterialProposal, work: WorkLine,
                  stock_name: str, stock_article: str) -> Decimal | None:
    """Use the work count once the caller has resolved the selected stock card."""
    count = work.quantity
    if (count is None or not count.is_finite() or count <= 0 or count != count.to_integral_value()
            or material.unit not in (None, "шт") or not normalize_article(stock_article)
            or not lamp_stock_matches(stock_name)):
        return None
    if (not work.performed
            or (work.photo_reading and work.photo_reading.article_issue and not work.part_codes_reviewed)
            or not material.article or not normalize_article(material.article)
            or [normalize_article(code) for code in work.part_codes] != [normalize_article(material.article)]
            or any(row is not material and row.source_work == material.source_work for row in draft.materials)):
        return None
    source = _replacement_text(work.name, work.part_codes)
    if source is None:
        return None
    canonical = ""
    if work.one_c_name:
        canonical = _replacement_text(work.one_c_name, work.part_codes, canonical=True)
        if canonical is None:
            return None
    if len(_lamp_types(source) | _lamp_types(canonical) | _lamp_types(stock_name)) > 1:
        return None
    return count
