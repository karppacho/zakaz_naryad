"""Search terms and full presentation comparisons for the native 1C works list."""

import re
from collections.abc import Sequence

from zakaz.article_match import normalize_article
from zakaz.repair_reason import (
    engine_service_article_groups,
    engine_service_note,
    format_source_reason,
    gearbox_service_shorthand_article,
    without_lar_engine_service_note,
    without_part_articles,
)

_OPERATIONS = {"замена", "ремонт", "снятие", "установка", "диагностика", "проверка", "работа"}


class AmbiguousWorkReference(Exception):
    """More than one visible catalogue card has the requested presentation."""


# Shop wording that always means one particular 1C work is kept in the rules table (zakaz.work_rules).


def _canonical(name: str) -> str:
    name = " ".join(name.split())
    # In a catalogue even a trailing '+' can distinguish a different package.
    if name.startswith("+") or name.endswith("+"):
        return name.casefold().replace("ё", "е")
    # The catalog sometimes repeats the same part name in everyday terminology.
    # Keep every other token, including sides, dimensions and vehicle qualifiers.
    key = format_source_reason(name).casefold().replace("ё", "е")
    return re.sub(r"\bрадиатора отопителя печки\b", "радиатора отопителя", key)


def _plain_engine_service(source: str, part_codes: Sequence[str]) -> bool:
    """ТО ДВС with nothing but part codes. The warehouse need not know every code, but
    a group that only extends a confirmed code (AB123-2 next to AB123) or names a drive
    type is a qualifier and keeps the literal name."""
    groups = engine_service_article_groups(source)
    if not groups:
        return False
    confirmed = {key for code in part_codes if (key := normalize_article(code))}
    for group in groups:
        key = normalize_article(group)
        if key not in confirmed and any(key.startswith(known) or known.startswith(key) for known in confirmed):
            return False
    return True


def _service_name(source: str, part_codes: Sequence[str]) -> str:
    if _plain_engine_service(source, part_codes):
        return "то двс"
    if (article := gearbox_service_shorthand_article(source)) and any(
        normalize_article(code) == normalize_article(article) for code in part_codes
    ):
        return "то акпп"
    note = engine_service_note(source)
    source = " ".join(source.split())
    annotated = source.removesuffix(note).rstrip() if note else source
    stripped = without_part_articles(annotated, part_codes, suffix_only=True)
    name = " ".join(stripped.split())
    if note and name.casefold() != "то двс":
        return source
    return name if name and name.casefold() not in _OPERATIONS else source


def work_names_match(source: str, presentation: str, part_codes: Sequence[str] = ()) -> bool:
    source = without_lar_engine_service_note(source)
    observed = _canonical(presentation)
    if not observed:
        return False
    return observed == _canonical(source) or (
        bool(part_codes) and observed == _canonical(_service_name(source, part_codes))
    )


def work_lookup_queries(name: str, part_codes: Sequence[str] = ()) -> list[str]:
    name = without_lar_engine_service_note(name)
    original = " ".join(name.split())
    service = _service_name(name, part_codes)
    canonical = _canonical(service)
    queries = [service, canonical.upper(), original, _canonical(original).upper()]
    # Both spellings are in use for the same component. A query for ВАНОСА
    # alone will not surface a 1C card spelled ВАНУСА.
    if re.search(r"\bваноса\b", canonical):
        queries.append(re.sub(r"\bваноса\b", "вануса", canonical).upper())
    # Shorten only the search, never the condition for selecting the result.
    words = re.findall(r"[^\W\d_]{4,}", canonical)
    components = [w for w in words if w not in _OPERATIONS]
    if components:
        queries.append(max(components, key=len).upper())
    result = []
    seen = set()
    for query in queries:
        if query and query.casefold() not in seen:
            result.append(query)
            seen.add(query.casefold())
    return result
