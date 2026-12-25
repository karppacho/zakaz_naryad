from __future__ import annotations

import re
from dataclasses import dataclass, field

from zakaz.article_match import exact_article_matches, normalize_article
from zakaz.catalog import (
    CatalogItem,
    CatalogSnapshot,
    has_catalog_placeholder,
    select_material_match,
)
from zakaz.domain import Draft, MaterialProposal
from zakaz.material_aliases import MaterialAlias, resolve_alias
from zakaz.repair_reason import (
    without_engine_service_article_separators,
    without_lar_engine_service_note,
)
from zakaz.work_choices import word_similarity
from zakaz.work_match import work_names_match

_ACTIONS = {
    "замена": r"замен(?:а|е|у|ы|ой|ить|ен|ена|ено|или|яли)|поменять",
    "ремонт": r"ремонт(?:а|у|е|ом|ировать)?",
    "диагностика": r"диагностик(?:а|е|у|и|ой)|диагностировать|осмотр|провер(?:ка|ить)",
    "промывка": r"промыв(?:ка|ке|ку|ки|кой)|промыть",
    "обслуживание": r"обслуживани(?:е|я|ю|ем|и)|обслужить",
    "заправка": r"заправ(?:ка|ке|ку|ки|кой|ить)",
    "снятие": r"сняти(?:е|я|ю|ем|и)|снять",
    "установка": r"установ(?:ка|ке|ку|ки|кой|ить)",
    "шиномонтаж": r"шиномонтаж(?:а|у|е|ом)?",
}
_ACTION_RE = re.compile(r"\b(?:" + "|".join(f"(?P<{action}>{forms})" for action, forms in _ACTIONS.items()) + r")\b")
_SERVICE = re.compile(r"\b(?:то|техническое\s+обслуживание)\s+(?=(?:двс|акпп|мкпп|кпп|вариатор)\b)")
_UNCERTAIN = re.compile(
    r"\b(?:не|нет|без|нельзя|вместо|или|после|до|кроме|отказ\w*|"
    r"рекоменд\w*|требуется|нужно|надо|при\s+необходимости|если)\b|[?+;/]"
)
_PARENTHESES = re.compile(r"\(([^()]*)\)")
_TOKEN = re.compile(r"[a-zа-я0-9]+")
_RUSSIAN = re.compile(r"[а-я]+")
_LATIN = re.compile(r"[a-z]+")
_QUALIFIER = re.compile(r"(?:[a-zа-я]+[0-9][a-zа-я0-9]*|[0-9]+[a-zа-я][a-zа-я0-9]*)")
_QUALIFIER_SEPARATOR = re.compile(r"(?<=[a-zа-я])[.-](?=[0-9])|(?<=[0-9])[.-](?=[a-zа-я])")
_DIGITS = re.compile(r"[0-9]+")
_QUALIFIER_LOOKALIKES = str.maketrans("авекмнорстух", "abekmhopctyx")
_ADJECTIVE_END = re.compile(r"(?:ыми|ими|ого|его|ому|ему|ую|юю|ая|яя|ое|ее|ый|ий|ой|ые|ие|ых|их|ым|им)$")
_NOUN_FORM = re.compile(r"(?:ение|ание|ятие|ытие)$")
_NOUN_END = re.compile(r"(?:ами|ями|ов|ев|ей|ом|ем|ам|ям|ах|ях|а|я|у|ю|е|ы|и|о)$")
_FORMS = {
    "колодок": "колодк",
    "лампочек": "ламп",
    "лампочка": "ламп",
    "лампочки": "ламп",
    "лампочку": "ламп",
    "ремень": "ремен",
    "ремня": "ремен",
    "ремни": "ремен",
    "ремней": "ремен",
    "стойка": "стойк",
    "стоек": "стойк",
    "рул": "рулев",
    "перед": "передн",
    "пер": "передн",
    "зад": "задн",
    "внутреннего": "внутренн",
    "внутренего": "внутренн",
    "внутрений": "внутренн",
    "элктромагнитных": "электромагнитн",
    "приводого": "приводн",
    "ванос": "ванус",
    "ваносе": "ванус",
    "ваноса": "ванус",
    "абсорбера": "адсорбер",
    "абсорбер": "адсорбер",
    "cvt": "вариатор",
    "реле": "реле",
}
_IGNORED = frozenset({
    "в", "на", "из", "за", "по", "под", "для", "с", "со", "и", "а", "к", "у", "от", "шт",
    "работа", "работы", "работ", "работу", "комплект", "комплекта", "комплектом", "компл", "кт",
    "детали", "деталь", "деталей", "запчасть", "запчасти", "запчастей",
})
_POSITIONS = (
    frozenset({"передн", "задн"}),
    frozenset({"лев", "прав"}),
    frozenset({"внутренн", "наружн"}),
    frozenset({"верхн", "нижн"}),
)
_TRANSMISSIONS = frozenset({"акпп", "мкпп", "вариатор"})
_UNSPECIFIED_PART_HEADS = frozenset({"расходник", "элемент", "позици", "материал"})
# The parts fit several works and the text does not tell which: nothing contradicts any of them.
AMBIGUOUS_REASON = "Исходную строку и подтверждённые материалы нужно сопоставить вручную."


@dataclass(frozen=True)
class WorkMaterialMatch:
    candidates: list[CatalogItem] = field(default_factory=list)
    auto: CatalogItem | None = None
    reason: str = ""


@dataclass(frozen=True)
class _Description:
    actions: frozenset[str]
    words: frozenset[str]
    head: str | None
    qualifiers: frozenset[str]


def _clean(text: str, codes: list[str] | None = None, *, source_annotations: bool = False) -> str:
    code_keys = {normalize_article(code) for code in codes or () if code}

    def remove_article(match: re.Match[str]) -> str:
        value = match[1].strip()
        if normalize_article(value) in code_keys:
            return " "
        if source_annotations and re.fullmatch(r"[a-zа-я0-9./-]+", value) and _DIGITS.search(value):
            return " "
        return match[0]

    text = _PARENTHESES.sub(remove_article, text.casefold().replace("ё", "е").replace("суппорт", "супорт"))
    text = _QUALIFIER_SEPARATOR.sub("", text)
    if code_keys:
        text = _TOKEN.sub(lambda match: " " if normalize_article(match[0]) in code_keys else match[0], text)
    text = re.sub(r"\b(?:с\s*/\s*у|к\s*[-–]\s*т)\b", " ", text)
    text = re.sub(r"\bрул\.?\s+(?=тяг)", "рулевой ", text)
    return re.sub(r"\bпомп(?:а|у|ы|ой)\b", "водяной насос", text)


def _describe(text: str) -> _Description:
    text, service_count = _SERVICE.subn(" ", text)
    actions = frozenset(match.lastgroup for match in _ACTION_RE.finditer(text) if match.lastgroup is not None)
    if service_count:
        actions = actions | {"то"}
    text = _ACTION_RE.sub(" ", text)
    stems = set()
    qualifiers = set()
    head = None
    for word in _TOKEN.findall(text):
        if word in _IGNORED:
            continue
        if word not in _FORMS and not _RUSSIAN.fullmatch(word):
            if _LATIN.fullmatch(word):
                stems.add(word)
            elif _QUALIFIER.fullmatch(word):
                qualifiers.add(word)
            continue
        adjective = _ADJECTIVE_END.search(word) if len(word) >= 5 and not _NOUN_FORM.search(word) else None
        if word in _FORMS:
            stem = _FORMS[word]
        elif adjective:
            stem = word[:adjective.start()]
        elif len(word) >= 4 and word not in _TRANSMISSIONS:
            stem = _NOUN_END.sub("", word)
        else:
            stem = word
        if stem == "внешн":
            stem = "наружн"
        stems.add(stem)
        if head is None and not adjective and not any(stem in positions for positions in _POSITIONS):
            head = stem
    return _Description(actions, frozenset(stems), head, frozenset(qualifiers))


def _confirmed_name(row: MaterialProposal, snapshot: CatalogSnapshot | None,
                    aliases: dict[str, MaterialAlias]) -> tuple[str, list[str]] | None:
    """The warehouse name of a material row the warehouse list confirms, with the codes that name it."""
    codes = [row.article or ""]
    if row.one_c_ref and not has_catalog_placeholder(row):
        name = row.name
    elif snapshot and row.article:
        alias = aliases.get(normalize_article(row.article))
        if alias:
            result = resolve_alias(snapshot, alias)
        else:
            matches = exact_article_matches(snapshot.items, row.article)
            result = select_material_match(row, matches)
        if not result:
            return None
        item, article = result
        name = item.name
        codes.extend([item.article, article])
    else:
        return None
    return name, codes


def _stock_description(name: str, codes: list[str]) -> _Description:
    return _describe(_clean(re.split(r"\s+[-–—]\s+", name, maxsplit=1)[0], codes))


def _confirmed_part(row: MaterialProposal, snapshot: CatalogSnapshot | None,
                    aliases: dict[str, MaterialAlias]) -> _Description | None:
    confirmed = _confirmed_name(row, snapshot, aliases)
    if confirmed is None:
        return None
    name, codes = confirmed
    return _stock_description(name, codes)


def _position_conflict(a: frozenset[str], b: frozenset[str]) -> bool:
    return any(a & positions and b & positions and a & positions != b & positions for positions in _POSITIONS)


def _qualifier_conflict(a: frozenset[str], b: frozenset[str]) -> bool:
    # X50 and X70 share a model prefix, while X70 and H7 describe different features.
    normalized_a = {value.translate(_QUALIFIER_LOOKALIKES) for value in a}
    normalized_b = {value.translate(_QUALIFIER_LOOKALIKES) for value in b}
    groups_a = {_DIGITS.sub("", value) for value in normalized_a}
    groups_b = {_DIGITS.sub("", value) for value in normalized_b}
    agreed = {_DIGITS.sub("", value) for value in normalized_a & normalized_b}
    return bool((groups_a & groups_b) - agreed)


def stock_matches_replacement_target(target: str, stock_name: str, article: str) -> bool:
    """Recognize the same named component within a replacement that lists several components."""
    source = _describe(_clean(target))
    stock = _stock_description(stock_name, [article])
    return bool(source.head and source.head == stock.head and not source.actions
                and not _position_conflict(source.words, stock.words)
                and not _qualifier_conflict(source.qualifiers, stock.qualifiers))


def stock_replacement_conflicts(target: str, stock_name: str, article: str) -> bool:
    """Flag a competing named component while accepting an unspecified or abbreviated object."""
    source = _describe(_clean(target))
    stock = _stock_description(stock_name, [article])
    if _position_conflict(source.words, stock.words) or _qualifier_conflict(source.qualifiers, stock.qualifiers):
        return True
    source_head, stock_head = source.head, stock.head
    if (not source_head or not stock_head or source_head in _UNSPECIFIED_PART_HEADS
            or stock_head in _UNSPECIFIED_PART_HEADS or min(len(source_head), len(stock_head)) < 4):
        return False
    return word_similarity(source_head, stock_head) == 0


def _source_candidates(source: _Description, works: list[tuple[CatalogItem, _Description]]) -> list[CatalogItem]:
    compatible = [(item, work) for item, work in works if source.words & work.words
                  and (source.head is None or source.head == work.head)
                  and not _position_conflict(source.words, work.words)]
    full = [(item, work) for item, work in compatible if work.words <= source.words]
    return [item for item, work in full if not any(work.words < other.words for _, other in full)] or [
        item for item, _ in compatible
    ]


def _linked_candidates(
    material: _Description, works: list[tuple[CatalogItem, _Description]],
) -> list[tuple[CatalogItem, _Description, _Description]]:
    matching = [(item, work, work.words & material.words) for item, work in works
                if material.head == work.head and not _position_conflict(work.words, material.words)]
    return [(item, work, material) for item, work, words in matching
            if not any(words < other_words for _, _, other_words in matching)]


def _line_parts(draft: Draft, index: int, material_catalog: CatalogSnapshot | None,
                aliases: dict[str, MaterialAlias] | None):
    """Codes named by the line, the stock rows attached to it, and those rows the warehouse list confirms."""
    declared = {normalize_article(code) for code in draft.works[index].part_codes} - {""}
    attached = [(row, normalize_article(row.article or "")) for row in draft.stock_materials
                if row.source_work == index]
    confirmed = [(code, part) for row, code in attached if not declared or code in declared
                 if (part := _confirmed_part(row, material_catalog, aliases or {})) is not None]
    return declared, attached, confirmed


def line_part_names(draft: Draft, index: int, material_catalog: CatalogSnapshot | None,
                    aliases: dict[str, MaterialAlias] | None) -> list[str]:
    """Warehouse names (without the supplier's article suffix) of the parts of this line the list confirms."""
    declared = {normalize_article(code) for code in draft.works[index].part_codes} - {""}
    names = []
    for row in draft.stock_materials:
        if row.source_work != index or (declared and normalize_article(row.article or "") not in declared):
            continue
        confirmed = _confirmed_name(row, material_catalog, aliases or {})
        if confirmed is not None:
            names.append(re.split(r"\s+[-–—]\s+", confirmed[0], maxsplit=1)[0].strip())
    return list(dict.fromkeys(name for name in names if name))


def line_has_filter(draft: Draft, index: int, material_catalog: CatalogSnapshot | None,
                    aliases: dict[str, MaterialAlias] | None, words: str) -> bool:
    """A part of this line is confirmed in the materials list as a filter whose name has all these words."""
    wanted = _describe(_clean(words)).words
    return bool(wanted) and any(part.head == "фильтр" and wanted <= part.words
                                for _, part in _line_parts(draft, index, material_catalog, aliases)[2])


def match_material_work(draft: Draft, index: int, items: list[CatalogItem],
                        material_catalog: CatalogSnapshot | None,
                        aliases: dict[str, MaterialAlias] | None = None) -> WorkMaterialMatch:
    """Use the source action and current warehouse identities for this one work line."""
    line = draft.works[index]
    raw_source = without_engine_service_article_separators(without_lar_engine_service_note(line.name))
    source_text = _clean(raw_source, line.part_codes, source_annotations=True)
    source = _describe(source_text)
    if not line.performed or draft.is_supplier_pdf or not source.actions:
        return WorkMaterialMatch()
    if len(source.actions) > 1 or len(_ACTION_RE.findall(source_text)) > 1 or _UNCERTAIN.search(source_text):
        return WorkMaterialMatch(reason="Уточните действие по исходной строке.")
    if source.actions == {"то"}:
        return WorkMaterialMatch()

    declared, attached, confirmed = _line_parts(draft, index, material_catalog, aliases)
    article_codes = declared | {code for _, code in attached if code}
    # An unclassified bracketed designation may warn of a conflict, but cannot prove a variant.
    parenthesized = frozenset(token for group in _PARENTHESES.findall(raw_source.casefold())
                              if _QUALIFIER.fullmatch(token := _QUALIFIER_SEPARATOR.sub("", group.strip()))
                              and normalize_article(token) not in article_codes)
    materials = [part for _, part in confirmed]
    if not materials:
        return WorkMaterialMatch()

    catalogue = [(item, _describe(_clean(item.name))) for item in items]
    works = [(item, work) for item, work in catalogue if work.actions == source.actions and work.head]
    text_choices = _source_candidates(source, works)

    transmission = source.words & _TRANSMISSIONS
    if source.actions == {"замена"} and "масл" in source.words and transmission and any(
        material.head == "фильтр" and transmission & material.words for material in materials
    ):
        service = [item for item, work in catalogue if work.actions == {"то"}
                   and work.words & _TRANSMISSIONS == transmission]
        oil = [item for item, work in works if work.head == "масл"
               and work.words & _TRANSMISSIONS == transmission]
        only_exact_oil = len(oil) == 1 and work_names_match(raw_source, oil[0].name, line.part_codes)
        if service or (oil and not only_exact_oil):
            return WorkMaterialMatch([*oil, *service], reason="По строке и фильтрам возможны замена масла и ТО коробки.")

    linked = [match for material in materials for match in _linked_candidates(material, works)]
    material_choices = {item.id: item for item, _, _ in linked}
    candidates = list({item.id: item for item in [*text_choices, *material_choices.values()]}.values())
    if candidates and len(article_codes) > 1 and article_codes - {code for code, _ in confirmed}:
        return WorkMaterialMatch(candidates, reason="Подтвердите остальные материалы в этой строке.")
    if any((source.head == material.head or source.words & material.words)
           and _position_conflict(source.words, material.words) for material in materials):
        return WorkMaterialMatch(candidates, reason="Расположение детали в строке и в справочнике материалов различается.")
    if any((source.head == material.head or source.words & material.words)
           and (_qualifier_conflict(source.qualifiers, material.qualifiers)
                or _qualifier_conflict(parenthesized, material.qualifiers)) for material in materials):
        return WorkMaterialMatch(candidates, reason="Уточнения детали в строке и в справочнике материалов различаются.")
    if not material_choices:
        return WorkMaterialMatch()

    eligible = {item.id: item for item, work, material in linked
                if (source.head is None or source.head == work.head)
                and not _position_conflict(source.words, work.words | material.words)
                and work.words <= source.words | material.words
                and source.words <= work.words | material.words
                and work.qualifiers <= source.qualifiers | material.qualifiers
                and not _qualifier_conflict(work.qualifiers, source.qualifiers)
                and not _qualifier_conflict(work.qualifiers, parenthesized)
                and not _qualifier_conflict(work.qualifiers, material.qualifiers)}
    # A specific source label can disagree with the part, even when both share
    # the same component head (for example a front and a rear arm).
    if text_choices and len(text_choices) == 1 and text_choices[0].id not in material_choices:
        eligible.clear()

    if len(eligible) == 1:
        target = next(iter(eligible.values()))
        competing = [(work, material) for item, work, material in linked if item.id != target.id]
        selected = [(work, material) for item, work, material in linked if item.id == target.id]
        incompatible = any(other.head != work.head or _position_conflict(part.words, material.words)
                           for work, material in selected for other, part in competing)
        unspecified_part = source.head is None and any(
            part.head and work.head not in part.words for work, _ in selected for part in materials
        )
        if not incompatible and not unspecified_part:
            return WorkMaterialMatch([target], target)
    if eligible or len(candidates) > 1 or text_choices or source.head or any(work.qualifiers for _, work, _ in linked):
        return WorkMaterialMatch(candidates, reason=AMBIGUOUS_REASON)
    return WorkMaterialMatch(candidates)
