"""Read-only XLS snapshots. Local row IDs are never 1C object references."""
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import xlrd
from pydantic import BaseModel, Field

from zakaz.article_match import (
    catalog_article_agrees,
    catalogued_article_codes,
    close_article_matches,
    exact_article_matches,
    normalize_article,
    visual_article_matches,
)
from zakaz.domain import Draft, MaterialProposal, documented_service_units, normalize_plate
from zakaz.material_aliases import SERVICE_WORK, MaterialAlias, effective_part_codes, resolve_alias
from zakaz.material_quantities import (
    WORK_QUANTITY,
    apply_approved_piece_quantities,
    has_automatic_piece_quantities,
    needs_stock_measure,
    review_material_quantities,
)


class CatalogItem(BaseModel):
    id: str
    name: str
    code: str = ""
    article: str = ""


class CatalogSnapshot(BaseModel):
    imported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source_sha256: str
    items: list[CatalogItem]

    def stats(self) -> dict:
        articles = Counter(normalize_article(item.article) for item in self.items if item.article)
        return {
            "rows": len(self.items),
            "empty_articles": sum(not item.article for item in self.items),
            "nonunique_articles": sum(count > 1 for count in articles.values()),
            "source_sha256": self.source_sha256,
            "imported_at": self.imported_at.isoformat(),
        }


class HistoryEntry(BaseModel):
    document_date: str
    number: str
    plate: str
    model: str
    vin: str
    mileage: int | None
    reason: str
    repair_types: str
    completed_at: str
    display_reference: str


class HistorySnapshot(BaseModel):
    imported_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    source_sha256: str
    entries: list[HistoryEntry]
    warning: str = "Исторический XLS-снимок; актуальность и ссылки объектов 1С не подтверждены"

    def stats(self) -> dict:
        return {
            "rows": len(self.entries),
            "vehicles": len({item.plate for item in self.entries if item.plate}),
            "missing_mileage": sum(item.mileage is None for item in self.entries),
            "source_sha256": self.source_sha256,
            "imported_at": self.imported_at.isoformat(),
            "warning": self.warning,
        }


def _rows(path: Path, columns: list[str]) -> tuple[str, list[list]]:
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    book = xlrd.open_workbook(file_contents=data)
    sheet = book.sheet_by_index(0)
    headers = [str(value).strip() for value in sheet.row_values(0)]
    if headers != columns:
        raise ValueError(f"Неожиданные колонки XLS: {headers}")
    return digest, [sheet.row_values(index) for index in range(1, sheet.nrows)]


def import_catalog(path: Path) -> CatalogSnapshot:
    digest, rows = _rows(path, ["Наименование", "Код", "Артикул"])
    return CatalogSnapshot(source_sha256=digest, items=[
        CatalogItem(id=f"{digest[:12]}:{index}", name=str(row[0]).strip(),
                    code=str(row[1]).strip(), article=str(row[2]).strip())
        for index, row in enumerate(rows, 1) if str(row[0]).strip()
    ])


def import_history(path: Path) -> HistorySnapshot:
    digest, rows = _rows(path, [
        "Дата заказ-наряда", "Номер", "Гос. номер", "Марка/Модель", "VIN", "Пробег",
        "Причина обращения (неисправности)", "Контрагент", "Типы ремонта",
        "Дата завершения ремонта", "Ссылка",
    ])
    entries = []
    for row in rows:
        value = row[5]
        mileage = None
        if value != "":
            numeric = float(value)
            if numeric <= 0 or not numeric.is_integer():
                raise ValueError(f"Некорректный пробег в документе {row[1]}")
            mileage = int(numeric)
        entries.append(HistoryEntry(
            document_date=str(row[0]).strip(), number=str(row[1]).strip(),
            plate=normalize_plate(str(row[2])), model=str(row[3]).strip(),
            vin=str(row[4]).strip(), mileage=mileage, reason=str(row[6]).strip(),
            repair_types=str(row[8]).strip(), completed_at=str(row[9]).strip(),
            display_reference=str(row[10]).strip(),
        ))
    return HistorySnapshot(source_sha256=digest, entries=entries)


def save_snapshot(snapshot: BaseModel, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
    tmp.chmod(0o600)
    tmp.replace(path)


def load_catalog(path: Path) -> CatalogSnapshot:
    return CatalogSnapshot.model_validate_json(path.read_text(encoding="utf-8"))


def load_optional_catalog(path: Path | None, *, strict: bool = False) -> CatalogSnapshot | None:
    if path is None:
        return None
    try:
        return load_catalog(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        if strict:
            raise
        logging.getLogger(__name__).warning("Material catalogue unavailable; using existing draft evidence")
        return None


_FILTER_STOCK_LABEL = re.compile(
    r"фильтр\s+(?:масляный\b.* - (OF[-.]?\d{3,}[A-Z]?)|воздушный\b.* - (FA[-.]?\d{3,}[A-Z]?))",
    re.I,
)


def _service_filter_code(draft, material, card):
    index = material.source_work
    if (card is None or card.name != material.name or not 0 <= index < len(draft.works)
            or not SERVICE_WORK.search(draft.works[index].name) or not catalog_article_agrees(card, material.article)):
        return False
    # Some catalogue rows lack the article column and end with the filter's
    # stock designation. Only use the actual linked card and a matching code.
    label = _FILTER_STOCK_LABEL.fullmatch(card.name.strip())
    return bool(label and normalize_article(label.group(1) or label.group(2)) == normalize_article(material.article))


def work_part_annotations(draft: Draft, catalog: CatalogSnapshot | None) -> dict[int, tuple[str, ...]]:
    """Corroborate a source annotation using the materials linked to that same work."""
    linked = [m for m in draft.stock_materials if m.source_work is not None and m.article]
    wanted = {normalize_article(m.article) for m in linked} - {""}
    stock_codes = catalogued_article_codes(catalog.items, wanted) if catalog else set()
    selected_ids = {m.catalog_id for m in linked if m.catalog_id}
    selected = {item.id: item for item in catalog.items if item.id in selected_ids} if catalog and selected_ids else {}
    by_work = defaultdict(set)
    for material in linked:
        confirmed_alias = material.catalog_id and material.source.endswith(CONFIRMED_ARTICLE_SUFFIX)
        if (material.one_c_ref or confirmed_alias or normalize_article(material.article) in stock_codes
                or _service_filter_code(draft, material, selected.get(material.catalog_id))):
            by_work[material.source_work].add(" ".join(material.article.casefold().split()))
    return {
        index: tuple(code for code in work.part_codes if " ".join(code.casefold().split()) in by_work[index])
        for index, work in enumerate(draft.works)
        if index in by_work and not (work.one_c_name or work.one_c_ref)
    }


def find_materials(snapshot: CatalogSnapshot, article: str) -> list[CatalogItem]:
    """Return all plausible matches, never auto-bind to a 1C reference."""
    return [item for item, _ in exact_article_matches(snapshot.items, article)]


_PART_ORIENTATION = (
    (r"\b(?:лев(?:ая|ый|ое|ые|ой|ую|ого|ому|ых|ом)?|lh?|left)\b",
     r"\b(?:прав(?:ая|ый|ое|ые|ой|ую|ого|ому|ых|ом)?|rh?|right)\b"),
    (r"\b(?:перед(?:н[а-яё]*)?|front)\b", r"\b(?:зад(?:н[а-яё]*)?|rear)\b"),
)


def orientation_conflicts(source_name: str, catalog_name: str) -> bool:
    # Left/right and front/rear variants can differ by a single digit.
    for axis in _PART_ORIENTATION:
        requested = {side for side in axis if re.search(side, source_name, re.I)}
        offered = {side for side in axis if re.search(side, catalog_name, re.I)}
        if requested and offered and not requested.issubset(offered):
            return True
    return False


def lookup_materials(snapshot: CatalogSnapshot, article: str, source_name: str = "", *,
                     alias: MaterialAlias | None = None, exact_photo: bool = False) -> list[tuple[CatalogItem, str]]:
    """Prefer exact matches and keep the catalogue spelling for the form lookup."""
    if alias is not None:
        resolved = resolve_alias(snapshot, alias)
        return [resolved] if resolved else []
    if exact_photo:
        article = article.replace(",", ".")
    exact = exact_article_matches(snapshot.items, article)
    if exact_photo:
        # All stock rows with that printed spelling require a choice. A fuzzy
        # candidate can be proposed for confirmation in the material editor.
        matches = {card.id: (card, spelling) for card, spelling in visual_article_matches(snapshot.items, article)}
        matches.update({card.id: (card, spelling) for card, spelling in exact})
        return list(matches.values())
    if exact:
        return exact
    matches = close_article_matches(snapshot.items, article)
    if len(matches) == 1 and source_name and orientation_conflicts(source_name, matches[0][0].name):
        return []
    return matches


def has_material_choice(row: MaterialProposal) -> bool:
    return len(set(row.candidates)) > 1 and row.catalog_id in row.candidates


def has_catalog_placeholder(row: MaterialProposal) -> bool:
    return bool(row.article and not row.one_c_ref and not row.catalog_id and not row.candidates
                and (row.source == "document" or row.source.startswith("document;"))
                and row.name == f"Материал ({row.article})")


def select_material_match(row: MaterialProposal, matches: list[tuple[CatalogItem, str]]) -> tuple[CatalogItem, str] | None:
    """Respect an earlier operator choice; otherwise require one consistent candidate."""
    if has_material_choice(row):
        chosen = [(card, card.article.strip() or spelling) for card, spelling in matches if card.id == row.catalog_id]
        if chosen:
            return chosen[0] if len(chosen) == 1 else None
        # Import row IDs include the export digest. Only the same full name and
        # article can re-establish a previous choice following reimport.
        name = " ".join(row.name.casefold().split())
        named = [card for card, _ in matches if " ".join(card.name.casefold().split()) == name]
        matches = exact_article_matches(named, row.article or "")
    if len(matches) == 1 and catalog_article_agrees(*matches[0]):
        return matches[0]
    return None


_OIL_WORD = re.compile(r"\b(?:масл[оауыем]+|oil|atf|cvt)\b|\b\d{1,2}w[- ]?\d{2}\b", re.I)
_FILTER_WORD = re.compile(r"\b(?:фильтр[а-яё]*|filter)\b", re.I)
_SPARK_WORD = re.compile(r"\bсвеч[аиуыей]+\b", re.I)
CONFIRMED_ARTICLE_SUFFIX = "; confirmed_article"


def _is_oil(name: str) -> bool:
    # A filter "for engine oil" is an ordinary piece, not an oil volume.
    return bool(_OIL_WORD.search(name) and not _FILTER_WORD.search(name))


def _material_default(work_name: str, candidates: list[CatalogItem], *, spark: bool, article: str):
    # A literal viscosity/oil designation is already identifiable even when its
    # surrounding ТО line also lists ordinary filters with no catalog snapshot.
    if _is_oil(article):
        return None, "л", "oil_volume_requires_review"
    if spark:
        return 4, "шт", "spark_rule_4"
    if len(candidates) == 1:
        if _is_oil(candidates[0].name):
            return None, "л", "oil_volume_requires_review"
        if needs_stock_measure(candidates[0].name):
            return None, None, "quantity_requires_review"
        return 1, "шт", "default_quantity_1"
    if candidates:
        if any(_is_oil(item.name) or _SPARK_WORD.search(item.name) or needs_stock_measure(item.name)
               for item in candidates):
            return None, None, "quantity_requires_review"
        return 1, "шт", "default_quantity_1"

    # A service row's literal parts already document its composition. The ТО label
    # alone must not make every part an unknown oil volume. Identified oils and
    # ambiguous plug materials still retain their exceptions.
    if _SPARK_WORD.search(work_name):
        return None, None, "quantity_requires_review"
    if SERVICE_WORK.search(work_name):
        return 1, "шт", "default_quantity_1"
    # A separate oil-change operation may contain oil and filter codes that cannot
    # yet be distinguished. An explicit oil-filter-only operation is an ordinary part.
    oil_work = bool(_OIL_WORD.search(work_name))
    if oil_work and _FILTER_WORD.search(work_name):
        oil_work = bool(re.search(
            r"(?:масл[оауыем]+|oil)\s*(?:и|с\b|and|[+&])|(?:и|and|[+&])\s+(?:масл[оауыем]+|oil)\b",
            work_name, re.I,
        ))
    if oil_work:
        return None, None, "quantity_requires_review"
    return 1, "шт", "default_quantity_1"


def _spark_rule(work_name: str, part_codes: list[str], candidates: list[CatalogItem]) -> bool:
    spark_material = len(candidates) == 1 and bool(_SPARK_WORD.search(candidates[0].name))
    spark_work = (len(part_codes) == 1 and bool(_SPARK_WORD.search(work_name))
                  and not re.search(r"\b(?:и|катуш|наконеч|провод)", work_name, re.I))
    return spark_material or (not candidates and spark_work)


def confirmed_material_defaults(draft: Draft, snapshot: CatalogSnapshot | None, aliases: dict[str, MaterialAlias]) -> Draft:
    """Resolve missing measures and recheck approved piece quantities against current stock."""
    missing_alias_measures = bool(snapshot and aliases and any(
        row.article and normalize_article(row.article) in aliases and (row.quantity is None or row.unit is None)
        for row in draft.stock_materials
    ))
    if not missing_alias_measures and not has_automatic_piece_quantities(draft):
        return draft
    result = draft.model_copy(deep=True)
    if missing_alias_measures:
        _fill_existing_defaults(result, snapshot, aliases, confirmed_only=True)
    apply_approved_piece_quantities(result, snapshot, aliases)
    review_material_quantities(result)
    return result


def _fill_existing_defaults(draft: Draft, snapshot: CatalogSnapshot | None, aliases: dict[str, MaterialAlias], *,
                            confirmed_only: bool = False) -> None:
    for material in draft.materials:
        # Unknown auto-generated proposals may adopt the new agreed rule. A non-null
        # quantity, custom unit or manually/history supplied material remains untouched.
        index = material.source_work
        if (not material.article or material.one_c_ref or
                not (material.source == "document" or material.source.startswith("document;"))):
            continue
        work = draft.works[index] if index is not None and 0 <= index < len(draft.works) else None
        if index is not None and (work is None or not work.performed):
            continue
        key = normalize_article(material.article)
        source_name = work.name if work and len(work.part_codes) == 1 else ""
        alias = aliases.get(key)
        if confirmed_only and (not alias or (material.quantity is not None and material.unit is not None)):
            continue
        used_alias = material.source.endswith(CONFIRMED_ARTICLE_SUFFIX)
        placeholder = has_catalog_placeholder(material)
        if not (alias or used_alias or placeholder) and (work is None or material.unit not in (None, "шт")):
            continue
        candidates = [item for item, _ in lookup_materials(
            snapshot, material.article, source_name, alias=alias, exact_photo=draft.photo_header_first is not None,
        )] if snapshot else []
        if confirmed_only and not candidates:
            continue
        if alias or used_alias:
            material.source = material.source.removesuffix(CONFIRMED_ARTICLE_SUFFIX)
            if alias and candidates:
                material.source += CONFIRMED_ARTICLE_SUFFIX
            material.candidates = [item.id for item in candidates]
            material.catalog_id = candidates[0].id if len(candidates) == 1 else None
            material.name = candidates[0].name if len(candidates) == 1 else f"Материал ({material.article})"
        elif (placeholder and len(candidates) == 1
              and select_material_match(material, exact_article_matches(candidates, material.article))):
            material.catalog_id = candidates[0].id
            material.candidates = [candidates[0].id]
            material.name = candidates[0].name
        if (material.unit not in (None, "шт") or work is None or
                key not in {normalize_article(code) for code in work.part_codes}
                or material.quantity_confirmed_for_work is not None
                or WORK_QUANTITY in material.source.split("; ")):
            continue
        if not candidates and not material.name.startswith("Материал ("):
            candidates = [CatalogItem(id=material.catalog_id or "stored", name=material.name,
                                      article=material.article)]
        quantity, unit, rule = _material_default(
            work.name, candidates, spark=_spark_rule(work.name, work.part_codes, candidates),
            article=material.article,
        )
        changed = ((material.quantity is None and quantity is not None)
                   or (material.unit is None and unit is not None))
        if changed:
            if material.quantity is None and quantity is not None:
                material.quantity = Decimal(quantity)
                material.source = f"document; {rule}" + (CONFIRMED_ARTICLE_SUFFIX if alias and candidates else "")
            if material.unit is None:
                material.unit = unit


def empty_service_kit(material: MaterialProposal) -> bool:
    prefix = "history_required:"
    return (material.source.startswith(prefix)
            and material.name == f"Комплект ТО {material.source.removeprefix(prefix)}: требуется история 1С"
            and all(value is None for value in (material.quantity, material.unit, material.price, material.amount,
                    material.article, material.catalog_id, material.one_c_ref, material.source_work))
            and not material.candidates)


def enrich_draft(draft: Draft, snapshot: CatalogSnapshot | None, *, aliases: dict[str, MaterialAlias] | None = None) -> Draft:
    """Suggest materials using agreed defaults, never an operation count as volume."""
    draft = draft.model_copy(deep=True)
    aliases = aliases or {}
    if draft.is_supplier_pdf:
        # The printed supplier bill is independent of our warehouse catalogue.
        return draft
    # Some vision responses retain the service composition in the work name but omit
    # part_codes because the separate table's "Код" column is empty. In a ТО row the
    # user has confirmed these literal bracketed designations are its materials.
    # Preserve uncertainty notes and existing spellings; never repair a character.
    for work in draft.works:
        work.part_codes = effective_part_codes(work)
    _fill_existing_defaults(draft, snapshot, aliases)
    existing = {(row.source_work, normalize_article(row.article or "")) for row in draft.materials}
    for index, work in enumerate(draft.works):
        if not work.performed:
            continue
        for code in work.part_codes:
            key = (index, normalize_article(code))
            if key in existing:
                continue
            existing.add(key)
            source_name = work.name if len(work.part_codes) == 1 else ""
            alias = aliases.get(key[1])
            candidates = [item for item, _ in lookup_materials(
                snapshot, code, source_name, alias=alias, exact_photo=draft.photo_header_first is not None,
            )] if snapshot else []
            # A combined work can include a coil as well as plugs. Apply the
            # four-plug rule only to an identified plug material or a single,
            # unambiguous plug-only work designation.
            spark = _spark_rule(work.name, work.part_codes, candidates)
            quantity, unit, rule = _material_default(work.name, candidates, spark=spark, article=code)
            proposal = MaterialProposal(
                name=candidates[0].name if len(candidates) == 1 else f"Материал ({code})",
                article=code, catalog_id=candidates[0].id if len(candidates) == 1 else None,
                quantity=quantity, unit=unit, source=f"document; {rule}" + (CONFIRMED_ARTICLE_SUFFIX if alias and candidates else ""),
                source_work=index, candidates=[item.id for item in candidates],
            )
            draft.materials.append(proposal)
    # Do not add a fictitious second kit when its parts are listed in the document.
    # Remove only our untouched, empty legacy placeholders; filled/custom data stays.
    documented = documented_service_units(draft)
    draft.materials = [m for m in draft.materials
                       if not (empty_service_kit(m) and m.source.removeprefix("history_required:") in documented)]
    # History remains necessary only where the document does not identify composition.
    text = draft.reason.lower()
    for unit, pattern in [("ДВС", r"\bто\s*двс\b"), ("АКПП", r"\bто\s*акпп\b"), ("МКПП", r"\bто\s*мкпп\b")]:
        if (re.search(pattern, text) and unit not in documented
                and not any(row.source == f"history_required:{unit}" for row in draft.materials)):
            draft.materials.append(MaterialProposal(
                name=f"Комплект ТО {unit}: требуется история 1С", source=f"history_required:{unit}",
            ))
    apply_approved_piece_quantities(draft, snapshot, aliases)
    review_material_quantities(draft)
    return draft


def catalog_report_json(snapshot: CatalogSnapshot | HistorySnapshot) -> str:
    return json.dumps(snapshot.stats(), ensure_ascii=False, indent=2)
