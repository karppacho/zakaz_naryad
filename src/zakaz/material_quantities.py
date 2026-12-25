"""Quantity review for materials generated from a line of work."""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from zakaz.article_match import (
    exact_article_matches,
    literal_article_in_name,
    normalize_article,
    visual_article_matches,
)
from zakaz.domain import Draft, Issue, MaterialProposal, WorkLine
from zakaz.lamp_quantities import lamp_quantity, lamp_stock_matches, mentions_lamp
from zakaz.material_aliases import SERVICE_WORK, MaterialAlias, effective_part_codes
from zakaz.repair_reason import (
    GEARBOX_SERVICE,
    GEARBOX_UNIT,
    gearbox_material_line,
    without_engine_service_article_separators,
    without_engine_service_note,
    without_part_articles,
)

if TYPE_CHECKING:
    from zakaz.catalog import CatalogItem, CatalogSnapshot

_REVIEW = "quantity_requires_review"
_DEFAULT = "default_quantity_1"
_APPROVED_PIECE = "approved_piece_quantity"
_APPROVED_LAMP = "approved_lamp_quantity"
WORK_QUANTITY = "quantity_from_work"
_PIECES_PER_SERVICE_LINE = Decimal(1)
_CONFIRMED_WITHOUT_WORK_COUNT = "quantity_confirmed_without_work_count"
_KIT = re.compile(r"\b(?:комплект|набор|колодки)\b", re.I)
_REPLACEMENT = re.compile(
    r"(?:(?:работ[аы]? по )?(?:замен[аеуы]|зам\.?(?=\s)|заменить|поменять|"
    r"установк[аеуы]|установить|монтаж))\s+", re.I,
)
_PIECE_SEPARATOR = re.compile(r"\s+[и&]\s+|\s*[,]\s*|\s+\+\s+")
_UNCERTAIN_PIECES = re.compile(
    r"[?;/]|\b(?:или|либо|если|без|вместо|не|кроме|вариант[а-яё]*|"
    r"рекоменд[а-яё]*|требуется|при необходимости)\b", re.I,
)
_NON_SINGLE_PIECE = re.compile(
    r"\b(?:компл[а-яё]*|набор[а-яё]*|пар[аыеу]|парой|упаков[а-яё]*|фасов[а-яё]*|"
    r"канистр[а-яё]*|свеч[а-яё]*|"
    r"двух|две|два|тр[ие]х|три|четыр[её]х|четыре|об[ае]|обоих)\b|"
    r"\bк\s*[-–/]\s*т\b|\d+(?:[.,]\d+)?\s*(?:л|мл|г|кг|м|литр[а-яё]*|шт|ед)\b|"
    r"(?:\b[xх]\s+|×\s*)[2-9]\d*\b", re.I,
)
_BULK_OR_GENERIC_STOCK = re.compile(
    r"^\s*(?:(?:тормозн[а-яё]+|охлаждающ[а-яё]+|стеклоомывающ[а-яё]+)\s+)?"
    r"(?:фреон[а-яё]*|хладагент[а-яё]*|омывайк[а-яё]*|стеклоомывател[а-яё]*|"
    r"жидкост[а-яё]*|антифриз[а-яё]*|тосол[а-яё]*|смазк[а-яё]*|герметик[а-яё]*|"
    r"расходн[а-яё]+ материал[а-яё]*|материал[а-яё]*|запчасть|разное|прочее)\b", re.I,
)
_CROSS_REFERENCE = re.compile(r"\b(?:аналог[а-яё]*|кросс[а-яё]*|вместо|заменител[а-яё]*)\b", re.I)
_OTHER_STOCK_CODE = re.compile(
    r"(?<![\w/.-])(?:[a-zа-яё]{2,}[.-]?\d{2,}|\d{5,})[a-zа-яё0-9./_-]*(?![\w/.-])", re.I,
)
_BRAKE_PADS = r"колод(?:ок|к[аиу])"
_BRAKE_AXLES = {
    "front": r"пер(?:ед(?:н[а-яё]+)?)?|спереди",
    "rear": r"зад(?:н[а-яё]+)?|сзади",
}
_BRAKE_DESCRIPTORS = "|".join((*_BRAKE_AXLES.values(), r"тормозн[а-яё]+|компл(?:ект[а-яё]*)?|к[-–]т"))
_BRAKE_ACTION = r"(?:работы по )?(?:замен[аеу]|заменить|поменять|зам\.?)"
_BRAKE_WORK = re.compile(
    rf"{_BRAKE_ACTION} (?:(?:{_BRAKE_DESCRIPTORS})\.? )*{_BRAKE_PADS}"
    rf"(?: (?:{_BRAKE_DESCRIPTORS})\.?)*(?: на (?:передней|задней) оси)?"
    r"(?: (?:[a-zа-я]{1,3}[-.]?)?\d{2,3})?"
)
_STOCK_BRAKES = re.compile(rf"^(?:(?:{_BRAKE_DESCRIPTORS})\.? )*колод(?:ок|ки)\b", re.I)
_OTHER_PAD_TYPE = re.compile(
    r"\b(?:клемм|[а-яё]*контакт|провод|раз[ъь][её]м|стояночн|ручник|электр|"
    r"лев|прав|внутренн|наружн)[а-яё]*\b",
    re.I,
)
_GEARBOX_FILTERS = re.compile(r"то акпп|(?:работы по )?замен[ае] (?:масла|фильтра) акпп")
_BRAKE_MENTION = re.compile(r"\bколод(?:ок|к[а-яё]*)\b", re.I)
_BRAKE_ACTION_MENTION = re.compile(rf"\b{_BRAKE_ACTION}(?=\W|$)", re.I)
_GEARBOX_MENTION = re.compile(rf"\b(?:{GEARBOX_UNIT}|трансмисси\w*|коробк\w*)\b", re.I)
_ENGINE_SERVICE = re.compile(r"\bто\s*двс\b", re.I)
_ENGINE_FILTER = re.compile(
    r"^\s*(?:фильтр\s+(масляный|воздушный|салонный|салона)|(масляный|воздушный|салонный)\s+фильтр)\b",
    re.I,
)
_GEARBOX_CONSUMABLE = re.compile(
    r"^\s*(?:(?:масляный|сетчатый)\s+)?(?P<kind>фильтр|прокладка|сальник|кольцо|пробка)\b", re.I,
)
_FILTER_GRADE = re.compile(r"\b(тонкой|грубой)\s+очистки\b", re.I)
_GEARBOX_TYPES = tuple(re.compile(rf"\b(?:{kind})\b", re.I) for kind in (
    "акпп", "мкпп", r"ркпп|робот\w*|dct|dsg", r"вариатор\w*|cvt",
))
_TIMING_KIT_TARGET = re.compile(r"грм|комплект[ау]? (?:(?:ремня|цепи) )?грм")
_TIMING_KIT_STOCK = re.compile(r"^\s*комплект\s+(?:(?:ремня|цепи)\s+)?грм\b", re.I)


@dataclass(frozen=True)
class _StockPiece:
    article: str
    brand: str
    stock_words: frozenset[str]

    def matches_stock_name(self, name: str) -> bool:
        label, _, article = " ".join(name.casefold().split()).rpartition(" ")
        return (normalize_article(article) == self.article
                and label.endswith(" " + self.brand)
                and self.stock_words.issubset(re.findall(r"\w+", label)))


_FILTER_WORDS = frozenset({"фильтр", "акпп"})
_FINE_FILTER = _StockPiece("DFT425CF", "double force", _FILTER_WORDS)
_SANGSIN_REAR_PADS = _StockPiece("SP2545", "sangsin", frozenset({"колодки", "задние"}))
_FILTER_RULES = {
    "DFT425": _FINE_FILTER,
    "DFT425CF": _FINE_FILTER,
    "QF11B00093": _StockPiece("QF11B00093", "quattro freni", _FILTER_WORDS),
}


def _article(material: MaterialProposal) -> str:
    return normalize_article(material.article or "")


def _references_brakes(row: MaterialProposal, work: WorkLine) -> bool:
    return (_STOCK_BRAKES.match(row.name) is not None
            or any(_BRAKE_MENTION.search(name) and not _OTHER_PAD_TYPE.search(name)
                   for name in (work.name, work.one_c_name or "")))


def _references_lamps(row: MaterialProposal, work: WorkLine) -> bool:
    return mentions_lamp(work) or lamp_stock_matches(row.name)


def _service_piece_rule(work: WorkLine) -> re.Pattern[str] | None:
    if _ENGINE_SERVICE.search(work.name):
        return _ENGINE_SERVICE
    if GEARBOX_SERVICE.search(gearbox_material_line(work.name)):
        return GEARBOX_SERVICE
    return None


def _automatic_piece_quantity(row: MaterialProposal, work: WorkLine) -> bool:
    if row.one_c_ref or row.quantity_confirmed_for_work is not None:
        return False
    rules = row.source.split("; ")
    if _CONFIRMED_WITHOUT_WORK_COUNT in rules:
        return False
    if _APPROVED_LAMP in rules:
        return True
    if _article(row) in _FILTER_RULES and _service_piece_rule(work) is GEARBOX_SERVICE:
        return False
    if _APPROVED_PIECE in rules:
        return row.quantity in (None, Decimal(1))
    return (_article(row) in _FILTER_RULES or _references_brakes(row, work) or _references_lamps(row, work)) and (
        (_DEFAULT in rules and row.quantity in (None, Decimal(1)))
        or (row.quantity is None and (row.source == "document" or _REVIEW in rules))
    )


def _automatic_work_piece_quantity(row: MaterialProposal, work: WorkLine) -> bool:
    if (row.one_c_ref or row.quantity_confirmed_for_work is not None
            or row.price is not None or row.amount is not None or not row.article
            or row.unit not in (None, "шт") or row.photo_oil_kind):
        return False
    rules = row.source.split("; ")
    if _CONFIRMED_WITHOUT_WORK_COUNT in rules or rules[0] != "document":
        return False
    if WORK_QUANTITY in rules:
        return True
    service = _service_piece_rule(work)
    if service is GEARBOX_SERVICE and _APPROVED_PIECE in rules:
        return row.quantity in (None, Decimal(1))
    if (_references_brakes(row, work) or _references_lamps(row, work)
            or (_article(row) in _FILTER_RULES and service is not GEARBOX_SERVICE
                and _GEARBOX_MENTION.search(work.name + " " + (work.one_c_name or "")))
            or not (service or _REPLACEMENT.match(_work_text(work.name, work.part_codes)))):
        return False
    if row.quantity is not None:
        return row.quantity == 1 and _DEFAULT in rules
    return all(rule in ("document", _DEFAULT, _REVIEW, "confirmed_article") for rule in rules)


def _worked_materials(draft: Draft) -> Iterable[tuple[MaterialProposal, WorkLine]]:
    for row in draft.materials:
        index = row.source_work
        if index is not None and 0 <= index < len(draft.works) and draft.works[index].performed:
            yield row, draft.works[index]


def has_automatic_piece_quantities(draft: Draft) -> bool:
    return (not draft.is_supplier_pdf and draft.ocr_engine != "manual"
            and any(_automatic_piece_quantity(row, work) or _automatic_work_piece_quantity(row, work)
                    for row, work in _worked_materials(draft)))


def has_work_piece_quantities(draft: Draft) -> bool:
    return (not draft.is_supplier_pdf and draft.ocr_engine != "manual"
            and any(_automatic_work_piece_quantity(row, work) for row, work in _worked_materials(draft)))


def confirm_quantity_without_work_count(material: MaterialProposal) -> str:
    """Keep an entered quantity while its related operation count is still unknown."""
    rules = material.source.split("; ")
    if ((any(rule in rules for rule in (_APPROVED_PIECE, _APPROVED_LAMP, WORK_QUANTITY, _DEFAULT, _REVIEW))
         or _article(material) in _FILTER_RULES
         or _STOCK_BRAKES.match(material.name) or lamp_stock_matches(material.name))
            and _CONFIRMED_WITHOUT_WORK_COUNT not in rules):
        rules.insert(1, _CONFIRMED_WITHOUT_WORK_COUNT)
    return "; ".join(rules)


def _work_text(name: str, codes: Iterable[str] = ()) -> str:
    text = without_engine_service_note(name)
    text = re.sub(r"\)\s*\+\s*\(", ")(", text)
    text = " ".join(without_part_articles(text, codes).casefold().split())
    return text.removesuffix(".").rstrip()


def _piece_work_count(work: WorkLine) -> Decimal | None:
    count = work.quantity
    if (count is None or not count.is_finite() or count <= 0 or count != count.to_integral_value()
            or (work.photo_reading and work.photo_reading.article_issue and not work.part_codes_reviewed)):
        return None
    return count


def _piece_work_text(work: WorkLine) -> str:
    codes = {normalize_article(code) for code in work.part_codes}
    name = re.sub(r"\(([^()]*)\)", lambda match: " " if (
        {normalize_article(value) for value in match[1].split(",")} <= codes
    ) else match[0], work.name)
    return _work_text(name, work.part_codes)


def _timing_kit_work(work: WorkLine) -> bool:
    text = _piece_work_text(work)
    action = _REPLACEMENT.match(text)
    return bool(action and _TIMING_KIT_TARGET.fullmatch(text[action.end():]) and _piece_work_count(work) is not None)


def _work_piece_targets(work: WorkLine) -> list[str]:
    from zakaz.catalog import _is_oil

    text = _piece_work_text(work)
    action = _REPLACEMENT.match(text)
    if (not action or _piece_work_count(work) is None
            or any(pattern.search(text) for pattern in (_UNCERTAIN_PIECES, _NON_SINGLE_PIECE))
            or _is_oil(text)):
        return []
    return [target.strip() for target in _PIECE_SEPARATOR.split(text[action.end():]) if target.strip()]


def needs_stock_measure(name: str) -> bool:
    return bool(_BULK_OR_GENERIC_STOCK.match(name))


def _work_piece_target_assignment(work: WorkLine, parts: list[tuple[str, str]]) -> bool:
    from zakaz.catalog import _is_oil, orientation_conflicts
    from zakaz.work_material_match import (
        stock_matches_replacement_target,
        stock_replacement_conflicts,
    )

    if _timing_kit_work(work):
        if len(parts) != 1:
            return False
        _, name = parts[0]
        kit = _TIMING_KIT_STOCK.match(name)
        return bool(kit and not _NON_SINGLE_PIECE.search(name[kit.end():]))
    targets = _work_piece_targets(work)
    if not targets or len(targets) != len(parts):
        return False
    if any(_is_oil(name) or _NON_SINGLE_PIECE.search(name) or needs_stock_measure(name)
           for _, name in parts):
        return False
    if len(parts) == 1:
        article, name = parts[0]
        # A single printed article identifies the stock part when the work uses a
        # generic label, as long as it does not name a conflicting component.
        return not (orientation_conflicts(targets[0], name)
                    or stock_replacement_conflicts(targets[0], name, article))
    matched_indices = []
    for article, name in parts:
        matches = [index for index, target in enumerate(targets)
                   if stock_matches_replacement_target(target, name, article)]
        if len(matches) != 1:
            return False
        matched_indices.extend(matches)
    return len(set(matched_indices)) == len(parts)


def _work_piece_rows_match(work: WorkLine, rows: list[MaterialProposal]) -> bool:
    article_keys = [_article(row) for row in rows]
    return ("" not in article_keys and len(set(article_keys)) == len(rows)
            and set(article_keys) == {normalize_article(code) for code in effective_part_codes(work)})


def _article_identifies_stock(card: "CatalogItem", article: str) -> bool:
    if card.article.strip():
        return normalize_article(article) == normalize_article(card.article)
    literal = literal_article_in_name(card.name, article)
    if not literal or _CROSS_REFERENCE.search(card.name):
        return False
    rest = re.sub(rf"(?<![\w/.-]){re.escape(literal)}(?![\w/-]|\.\w)", " ", card.name, flags=re.I)
    return not _OTHER_STOCK_CODE.search(rest)


def _is_clear_service(work: WorkLine, service: re.Pattern[str]) -> bool:
    articles = effective_part_codes(work)
    codes = {normalize_article(article) for article in articles}
    mentioned: Counter[str] = Counter()

    def remove_known_articles(match: re.Match[str]) -> str:
        code = normalize_article(match[1])
        group = [code] if code in codes else [normalize_article(part) for part in match[1].split(",")]
        if not codes.issuperset(group):
            return match[0]
        mentioned.update(group)
        return " "

    text = without_engine_service_article_separators(without_engine_service_note(work.name))
    if service is GEARBOX_SERVICE:
        text = re.sub(r"\)\s*[/+]\s*\(", ")(", gearbox_material_line(text))
    name = re.sub(r"\(([^()]*)\)", remove_known_articles, text)
    if (len(codes) != len(articles) or any(count > 1 for count in mentioned.values())
            or not service.fullmatch(_work_text(name, articles))
            or (work.one_c_name and not service.fullmatch(_work_text(work.one_c_name)))):
        return False
    return _piece_work_count(work) is not None


def _engine_filter_kind(name: str) -> str | None:
    match = _ENGINE_FILTER.match(name)
    if not match or _GEARBOX_MENTION.search(name):
        return None
    kind = (match[1] or match[2]).casefold()
    return "салонный" if kind == "салона" else kind


def _service_consumable_kind(name: str, work: WorkLine, service: re.Pattern[str]) -> str | None:
    if service is _ENGINE_SERVICE:
        return _engine_filter_kind(name)
    match = _GEARBOX_CONSUMABLE.match(name)
    if not match or not _GEARBOX_MENTION.search(name):
        return None
    work_types = {pattern for pattern in _GEARBOX_TYPES if pattern.search(work.name)}
    stock_types = {pattern for pattern in _GEARBOX_TYPES if pattern.search(name)}
    if work_types and stock_types and work_types.isdisjoint(stock_types):
        return None
    kind = match["kind"].casefold()
    grade = _FILTER_GRADE.search(name) if kind == "фильтр" else None
    return f"{kind} {grade[1].casefold()}" if grade else kind


def _listed_work_parts(work: WorkLine, rows: list[MaterialProposal]) -> list[MaterialProposal]:
    codes = {normalize_article(article) for article in effective_part_codes(work)}
    return [row for row in rows if _article(row) in codes]


def _leave_work_quantity_pending(row: MaterialProposal) -> None:
    from zakaz.catalog import CONFIRMED_ARTICLE_SUFFIX

    suffix = CONFIRMED_ARTICLE_SUFFIX if row.source.endswith(CONFIRMED_ARTICLE_SUFFIX) else ""
    row.source = f"document; {WORK_QUANTITY}" + suffix
    row.quantity = None


def _apply_service_piece_quantities(draft: Draft, work: WorkLine, service: re.Pattern[str],
                                    rows: list[MaterialProposal], pending: list[MaterialProposal],
                                    catalog: "CatalogSnapshot | None", aliases: dict[str, MaterialAlias]) -> None:
    from zakaz.catalog import CONFIRMED_ARTICLE_SUFFIX, lookup_materials, select_material_match

    listed = _listed_work_parts(work, rows)
    draft_kinds = Counter(kind for row in rows if (kind := _service_consumable_kind(row.name, work, service)))
    waiting = {id(row): row for row in pending
               if service is GEARBOX_SERVICE or _engine_filter_kind(row.name) or WORK_QUANTITY in row.source.split("; ")}
    if not catalog or not _work_piece_rows_match(work, listed):
        for row in waiting.values():
            _leave_work_quantity_pending(row)
        return

    pending_ids = {id(row) for row in pending}
    stock_kinds: Counter[str] = Counter()
    unknown_part = False
    verified = []
    for row in listed:
        key = _article(row)
        source = row.article or ""
        alias = aliases.get(key)
        matches = lookup_materials(catalog, source, alias=alias,
                                   exact_photo=draft.photo_header_first is not None)
        selected = select_material_match(row, matches)
        names = [selected[0].name] if selected else [candidate.name for candidate, _ in matches]
        if not names and service is GEARBOX_SERVICE and (rule := _FILTER_RULES.get(key)):
            # A known filter code can identify the type before its exact stock card is confirmed.
            names = [card.name for card in catalog.items if rule.matches_stock_name(card.name)]
        # A conflicting article can leave one kind pending while other kinds
        # remain independently identified. A nameless part could belong to any kind.
        known_kinds = {kind for name in names or [row.name]
                       if (kind := _service_consumable_kind(name, work, service))}
        stock_kinds.update(known_kinds)
        unknown_part = unknown_part or (not names and row.name.startswith("Материал ("))
        if id(row) not in pending_ids or not known_kinds:
            continue
        waiting[id(row)] = row
        if not selected:
            continue
        card, article = selected
        if (_NON_SINGLE_PIECE.search(card.name) or not _article_identifies_stock(card, article)
                or (not alias and normalize_article(article) != key
                    and (card, article) not in exact_article_matches((card,), source))):
            continue
        suffix = CONFIRMED_ARTICLE_SUFFIX if alias else ""
        verified.append((row, card, matches, suffix, _service_consumable_kind(card.name, work, service)))

    if not unknown_part and _is_clear_service(work, service):
        for row, card, matches, suffix, kind in verified:
            if stock_kinds[kind] != 1 or draft_kinds[kind] > 1:
                continue
            _set_automatic_quantity(row, card, matches, _PIECES_PER_SERVICE_LINE, WORK_QUANTITY, suffix)
            del waiting[id(row)]
    for row in waiting.values():
        _leave_work_quantity_pending(row)


def apply_work_piece_quantities(draft: Draft, catalog: "CatalogSnapshot | None",
                                aliases: dict[str, MaterialAlias]) -> None:
    """Apply the operation count to the uniquely identified pieces on that source line."""
    if not has_work_piece_quantities(draft):
        return
    from zakaz.catalog import CONFIRMED_ARTICLE_SUFFIX, lookup_materials, select_material_match

    by_work: dict[int, list[MaterialProposal]] = defaultdict(list)
    for row in draft.stock_materials:
        if row.source_work is not None:
            by_work[row.source_work].append(row)
    for index, rows in by_work.items():
        if not 0 <= index < len(draft.works):
            continue
        work = draft.works[index]
        if not work.performed:
            continue
        pending = [row for row in rows if _automatic_work_piece_quantity(row, work)]
        if not pending:
            continue
        service = _service_piece_rule(work)
        if service:
            _apply_service_piece_quantities(draft, work, service, rows, pending, catalog, aliases)
            continue
        for row in pending:
            _leave_work_quantity_pending(row)
        if (not catalog or not _work_piece_rows_match(work, rows)
                or not (_timing_kit_work(work) or _work_piece_targets(work))):
            continue
        cards = []
        for row in rows:
            alias = aliases.get(_article(row))
            matches = lookup_materials(
                catalog, row.article or "", alias=alias, exact_photo=draft.photo_header_first is not None,
            )
            selected = select_material_match(row, matches)
            if not selected:
                break
            card, article = selected
            # Only the existing photo lookup can establish this relation. Do not
            # normalize other stock keys or accept a fuzzy article for a kit.
            linked_visual_kit = (
                draft.photo_header_first is not None
                and row.catalog_id == card.id
                and _timing_kit_work(work)
                and (card, article) in visual_article_matches((card,), row.article or "")
            )
            if (not _article_identifies_stock(card, article)
                    or (not alias and normalize_article(article) != _article(row) and not linked_visual_kit)
                    or (row.unit not in (None, "шт"))
                    or _references_brakes(row, work) or _references_lamps(row, work)):
                break
            cards.append((row, card, article, matches, CONFIRMED_ARTICLE_SUFFIX if alias else ""))
        if (len(cards) != len(rows) or len({card.id for _, card, _, _, _ in cards}) != len(rows)
                or not _work_piece_target_assignment(work, [(article, card.name) for _, card, article, _, _ in cards])):
            continue
        assert work.quantity is not None
        pending_ids = {id(row) for row in pending}
        for row, card, _, matches, suffix in cards:
            if id(row) in pending_ids:
                _set_automatic_quantity(row, card, matches, work.quantity, WORK_QUANTITY, suffix)


def _brake_axles(name: str) -> set[str]:
    return {axle for axle, pattern in _BRAKE_AXLES.items() if re.search(rf"\b(?:{pattern})\b", name, re.I)}


def _stock_brake_axles(name: str, article: str) -> set[str] | None:
    description = " ".join(re.split(r"\s+[-–—]\s+", name, maxsplit=1)[0].split())
    if not _STOCK_BRAKES.match(description) or _OTHER_PAD_TYPE.search(description):
        return None
    if article == _SANGSIN_REAR_PADS.article and not _SANGSIN_REAR_PADS.matches_stock_name(name):
        return None
    return _brake_axles(description)


def _brake_work_text(name: str, codes: list[str], key: str) -> str:
    # A short numeric article in parentheses is a part code if the work names that code.
    name = re.sub(r"\(([^()]*)\)", lambda match: " " if normalize_article(match[1]) == key else match[0], name)
    return _work_text(name, codes)


def _brake_quantity_matches(draft: Draft, material: MaterialProposal, work: WorkLine,
                            stock_axles: dict[int | None, set[str]]) -> bool:
    codes = effective_part_codes(work)
    key = _article(material)
    if (work.quantity != 1 or [normalize_article(code) for code in codes] != [key]
            or (work.photo_reading and work.photo_reading.article_issue and not work.part_codes_reviewed)):
        return False
    names = [_brake_work_text(name, codes, key) for name in (work.name, work.one_c_name) if name]
    axles = stock_axles.get(material.source_work, set()) | {axle for name in names for axle in _brake_axles(name)}
    if len(axles) != 1 or any(not _BRAKE_WORK.fullmatch(name) for name in names):
        return False
    axle, = axles
    for index, other in enumerate(draft.works):
        if other is work or not other.performed:
            continue
        if any(normalize_article(code) == key for code in effective_part_codes(other)):
            return False
        related = [name for name in (other.name, other.one_c_name or "")
                   if _BRAKE_MENTION.search(name) and _BRAKE_ACTION_MENTION.search(name)]
        if related:
            axles = stock_axles.get(index, set()) | set().union(*map(_brake_axles, related))
            if not axles or axle in axles:
                return False
    return not any(
        row is not material and row.source_work == material.source_work
        and (_article(row) == key or _STOCK_BRAKES.match(row.name))
        for row in draft.materials
    )


def _filter_work(name: str, codes: Iterable[str] = ()) -> bool:
    return _GEARBOX_FILTERS.fullmatch(_work_text(name, codes)) is not None


def _filter_quantity_matches(draft: Draft, material: MaterialProposal, work: WorkLine, rule: _StockPiece) -> bool:
    codes = effective_part_codes(work)
    keys = [normalize_article(code) for code in codes]
    if (work.quantity != 1 or keys.count(_article(material)) != 1
            or (work.photo_reading and work.photo_reading.article_issue and not work.part_codes_reviewed)
            or not _filter_work(work.name, codes)
            or (work.one_c_name and not _filter_work(work.one_c_name))):
        return False
    for other in draft.works:
        if other is work or not other.performed:
            continue
        other_codes = effective_part_codes(other)
        if (_filter_work(other.name, other_codes)
                or (other.one_c_name and _filter_work(other.one_c_name))
                or any(_FILTER_RULES.get(normalize_article(code)) is rule for code in other_codes)):
            return False
    return not any(
        row is not material and row.source_work == material.source_work and _FILTER_RULES.get(_article(row)) is rule
        for row in draft.materials
    )


def _stored_brake_axles(draft: Draft) -> dict[int | None, set[str]]:
    axles: dict[int | None, set[str]] = {}
    for row, _ in _worked_materials(draft):
        if row.catalog_id or row.one_c_ref:
            found = _stock_brake_axles(row.name, _article(row))
            if found:
                axles.setdefault(row.source_work, set()).update(found)
    return axles


def apply_approved_piece_quantities(draft: Draft, catalog: "CatalogSnapshot | None",
                                    aliases: dict[str, MaterialAlias]) -> None:
    """Apply the agreed piece quantities to current, identified stock cards."""
    if not has_automatic_piece_quantities(draft):
        return
    from zakaz.catalog import CONFIRMED_ARTICLE_SUFFIX, lookup_materials, select_material_match

    stock_brake_axles: dict[int | None, set[str]] = {}
    pending_brakes = []
    for material, work in _worked_materials(draft):
        key = _article(material)
        rule = _FILTER_RULES.get(key)
        rules = material.source.split("; ")
        filters = rule is not None and bool(_GEARBOX_MENTION.search(work.name + " " + (work.one_c_name or "")))
        brakes = _references_brakes(material, work) and not filters
        lamps = _references_lamps(material, work) and not (filters or brakes)
        eligible = _automatic_piece_quantity(material, work) and (
            brakes or filters or lamps or _APPROVED_PIECE in rules or _APPROVED_LAMP in rules
        )
        if not (eligible or brakes):
            continue
        alias = aliases.get(key)
        alias_suffix = CONFIRMED_ARTICLE_SUFFIX if material.source.endswith(CONFIRMED_ARTICLE_SUFFIX) else ""
        lamp_marker = lamps or (not (brakes or filters) and _APPROVED_LAMP in rules)
        marker = _APPROVED_LAMP if lamp_marker else _APPROVED_PIECE
        if eligible:
            material.source = f"document; {marker}" + alias_suffix
            material.quantity = None
        if not catalog or not key:
            continue
        matches = lookup_materials(catalog, material.article or "", work.name, alias=alias,
                                   exact_photo=draft.photo_header_first is not None)
        selected = select_material_match(material, matches)
        if not selected:
            continue
        card, article = selected
        suffix = CONFIRMED_ARTICLE_SUFFIX if alias else ""
        stock_key = normalize_article(article)
        exact_source = alias is not None or stock_key == key
        exact_stock = bool(card.article.strip())
        if not exact_stock:
            literal = literal_article_in_name(card.name, article)
            exact_stock = bool(literal and card.name.rstrip().endswith(literal))
        if lamps:
            if (exact_stock and exact_source and eligible
                    and (quantity := lamp_quantity(draft, material, work, card.name, article))):
                _set_automatic_quantity(material, card, matches, quantity, marker, suffix)
            continue
        if brakes:
            axles = _stock_brake_axles(card.name, stock_key)
            legacy_article_agrees = key != _SANGSIN_REAR_PADS.article or stock_key == key
            if exact_stock and exact_source and legacy_article_agrees and axles is not None:
                stock_brake_axles.setdefault(material.source_work, set()).update(axles)
                if eligible and material.unit in (None, "шт"):
                    pending_brakes.append((material, work, card, matches, suffix))
            continue
        if (eligible and material.unit in (None, "шт") and filters
                and (key == rule.article or alias is not None)
                and normalize_article(article) == rule.article and rule.matches_stock_name(card.name)
                and _filter_quantity_matches(draft, material, work, rule)):
            _set_automatic_quantity(material, card, matches, Decimal(1), marker, suffix)

    for material, work, card, matches, suffix in pending_brakes:
        if _brake_quantity_matches(draft, material, work, stock_brake_axles):
            _set_automatic_quantity(material, card, matches, Decimal(1), _APPROVED_PIECE, suffix)
    apply_work_piece_quantities(draft, catalog, aliases)


def _set_automatic_quantity(material: MaterialProposal, card: "CatalogItem",
                            matches: "list[tuple[CatalogItem, str]]", quantity: Decimal,
                            marker: str, suffix: str) -> None:
    material.name = card.name
    material.catalog_id = card.id
    material.candidates = [candidate.id for candidate, _ in matches]
    material.quantity, material.unit = quantity, "шт"
    material.source = f"document; {marker}" + suffix


def _quantity_needs_review(draft: Draft, material: MaterialProposal, work: WorkLine) -> bool:
    rules = material.source.split("; ")
    if not any(rule in rules for rule in (_DEFAULT, _REVIEW, _APPROVED_PIECE, _APPROVED_LAMP, WORK_QUANTITY,
                                          _CONFIRMED_WITHOUT_WORK_COUNT)):
        return False
    if material.quantity_confirmed_for_work is not None:
        return material.quantity_confirmed_for_work != work.quantity
    if _CONFIRMED_WITHOUT_WORK_COUNT in rules:
        return material.quantity is None or work.quantity is not None
    if WORK_QUANTITY in rules:
        rows = [row for row in draft.stock_materials if row.source_work == material.source_work]
        service = _service_piece_rule(work)
        if service:
            kind = _service_consumable_kind(material.name, work, service)
            listed = _listed_work_parts(work, rows)
            return (kind is None or material.quantity != _PIECES_PER_SERVICE_LINE
                    or material.unit != "шт" or not material.catalog_id or not _is_clear_service(work, service)
                    or bool(_NON_SINGLE_PIECE.search(material.name))
                    or material not in listed or not _work_piece_rows_match(work, listed)
                    or sum(_service_consumable_kind(row.name, work, service) == kind for row in rows) != 1)
        return (material.quantity is None or material.unit != "шт" or material.quantity != work.quantity
                or not _work_piece_rows_match(work, rows)
                or any(not row.catalog_id for row in rows)
                or not _work_piece_target_assignment(work, [(row.article or "", row.name) for row in rows]))
    if _APPROVED_LAMP in rules:
        return (material.quantity is None or material.unit != "шт" or not material.catalog_id
                or material.quantity != lamp_quantity(draft, material, work, material.name, _article(material)))
    if _APPROVED_PIECE in rules:
        if material.quantity is not None and material.quantity != 1:
            return False
        if material.quantity != 1 or material.unit != "шт" or not material.catalog_id:
            return True
        rule = _FILTER_RULES.get(_article(material))
        if _references_brakes(material, work):
            return (_stock_brake_axles(material.name, _article(material)) is None
                    or not _brake_quantity_matches(draft, material, work, _stored_brake_axles(draft)))
        return not (rule and rule.matches_stock_name(material.name)
                    and _filter_quantity_matches(draft, material, work, rule))
    if material.quantity is not None and (material.quantity != 1 or _REVIEW in rules):
        # Older drafts allowed manual quantities before recording confirmation.
        return False
    return bool(
        _REVIEW in rules or _KIT.search(material.name)
        or _references_brakes(material, work) or _references_lamps(material, work)
        or (work.quantity is not None and work.quantity > 1)
        or (len(work.part_codes) > 1 and not SERVICE_WORK.search(work.name))
    )


def review_material_quantities(draft: Draft) -> None:
    if draft.is_supplier_pdf or draft.ocr_engine == "manual":
        return
    for row in draft.materials:
        index = row.source_work
        if index is None or not 0 <= index < len(draft.works):
            continue
        work = draft.works[index]
        if work.performed and _quantity_needs_review(draft, row, work):
            row.quantity = None


def material_quantity_problem(draft: Draft, index: int, material: MaterialProposal) -> Issue | None:
    if draft.is_supplier_pdf or draft.ocr_engine == "manual" or material.source_work is None:
        return None
    if not 0 <= material.source_work < len(draft.works):
        return None
    work = draft.works[material.source_work]
    if not work.performed or not _quantity_needs_review(draft, material, work):
        return None
    return Issue(
        field=f"materials.{index}",
        code="material_quantity_review",
        message=f"Подтвердите расход материала №{index + 1} ({material.name}) "
                f"для работы «{work.name}».",
    )
