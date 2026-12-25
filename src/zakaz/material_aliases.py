"""Match an operator's confirmed material against the current 1C catalogue."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from zakaz.article_match import (
    article_completions,
    catalog_article_agrees,
    close_article_matches,
    exact_article_matches,
    normalize_article,
)
from zakaz.parser import extract_part_codes
from zakaz.repair_reason import (
    GEARBOX_MAINTENANCE,
    GEARBOX_SERVICE,
    gearbox_material_line,
)

if TYPE_CHECKING:
    from zakaz.catalog import CatalogItem, CatalogSnapshot
    from zakaz.domain import Draft, WorkLine


SERVICE_WORK = re.compile(rf"\b(?:то\s*двс|{GEARBOX_MAINTENANCE})\b", re.I)


@dataclass(frozen=True)
class MaterialAlias:
    code: str
    name: str
    article: str
    revision: str = ""


def effective_part_codes(work: WorkLine) -> list[str]:
    codes = list(work.part_codes)
    if work.performed and not work.part_codes_reviewed and (
        SERVICE_WORK.search(work.name) or GEARBOX_SERVICE.search(gearbox_material_line(work.name))
    ):
        seen = {normalize_article(code) for code in codes}
        for code in extract_part_codes(work.name):
            key = normalize_article(code)
            if key and key not in seen:
                codes.append(code)
                seen.add(key)
    return codes


def draft_articles(draft: Draft) -> list[str]:
    if draft.is_supplier_pdf:
        return []
    codes = [m.article for m in draft.materials if m.article]
    for work in draft.works:
        if work.performed:
            codes.extend(effective_part_codes(work))
    return list(dict.fromkeys(key for code in codes if (key := normalize_article(code))))


def _exact_choices(items: list[CatalogItem], article: str) -> list[tuple[CatalogItem, str]]:
    query = normalize_article(article)
    if not query:
        return []
    # A catalogue article can also be a literal designation such as 5W-30,
    # which is intentionally excluded from automatic fuzzy matching.
    tokens = {id(item): spelling for item, spelling in close_article_matches(items, article, minimum=100)}
    if any(ch.isdigit() for ch in query):
        for item, spelling in exact_article_matches(items, article):
            tokens[id(item)] = item.article.strip() or spelling
    result = []
    for item in items:
        spelling = tokens.get(id(item))
        if item.article and normalize_article(item.article) == query:
            spelling = item.article.strip()
        if spelling:
            result.append((item, spelling))
    return result


def exact_choices(snapshot: CatalogSnapshot, article: str) -> list[tuple[CatalogItem, str]]:
    return _exact_choices(snapshot.items, article)


def resolve_alias(snapshot: CatalogSnapshot, alias: MaterialAlias) -> tuple[CatalogItem, str] | None:
    # The row ID incorporates the export digest. The 1C code survives reimport.
    name_key = " ".join(alias.name.casefold().split())
    if not name_key or not normalize_article(alias.article):
        return None
    if alias.code:
        items = [item for item in snapshot.items if item.code == alias.code]
        if len(items) != 1:
            return None
    else:
        items = snapshot.items
    named = [item for item in items if " ".join(item.name.casefold().split()) == name_key]
    matches = [(card, spelling) for card, spelling in _exact_choices(named, alias.article)
               if normalize_article(spelling) == normalize_article(alias.article)]
    return matches[0] if len(matches) == 1 else None


def clarification_choices(snapshot: CatalogSnapshot, article: str, source_name: str = "") -> list[tuple[CatalogItem, str]]:
    from zakaz.catalog import lookup_materials, orientation_conflicts

    automatic = lookup_materials(snapshot, article, source_name)
    if len(automatic) == 1 and catalog_article_agrees(*automatic[0]):
        return []
    if automatic:
        return [(card, card.article.strip() or spelling) for card, spelling in automatic]
    matches = article_completions(snapshot.items, article)
    seen = {card.id for card, _ in matches}
    matches.extend((card, spelling) for card, spelling in close_article_matches(snapshot.items, article, minimum=80)
                   if card.id not in seen)
    return [(card, spelling) for card, spelling in matches
            if not source_name or not orientation_conflicts(source_name, card.name)]
