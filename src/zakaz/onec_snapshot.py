"""Conservative, advisory-only interpretation of an explicitly supplied 1C snapshot."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from zakaz.article_match import exact_article_matches
from zakaz.catalog import CatalogSnapshot, work_part_annotations
from zakaz.domain import Draft, MaterialProposal, normalize_plate, source_vin
from zakaz.work_match import work_names_match

MAX_BYTES = 2 * 1024 * 1024
_LETTERS = "ABEKMHOPCTYXАВЕКМНОРСТУХ"
_PLATE = re.compile(rf"^\s*([{_LETTERS}]\s*\d{{3}}\s*[{_LETTERS}]{{2}}\s*\d{{2,3}})(?=$|[\s,;/\-])", re.I)
_NUMBER = re.compile(r"[+-]?(?:\d+|\d{1,3}(?:\s\d{3})+)(?:[,.]\d+)?")


class SnapshotError(ValueError):
    """A public error whose message never includes supplied business data."""


class SnapshotLine(BaseModel):
    model_config = ConfigDict(frozen=True)
    material_group: Literal["customer", "sto"] | None = None
    name: str | None = None
    article: str | None = None
    unit: str | None = None
    quantity: Decimal | None = None
    quantity_planned: Decimal | None = None
    quantity_actual: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    discount_surcharge_amount: Decimal | None = None


class SnapshotDocument(BaseModel):
    model_config = ConfigDict(frozen=True)
    number: str
    date: str


class OneCSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)
    document: SnapshotDocument
    vehicle_display: str
    plate: str | None = None
    model: str | None = None
    mileage: int | None = None
    works: list[SnapshotLine] = Field(default_factory=list)
    materials: list[SnapshotLine] = Field(default_factory=list)
    created_at: str | None = None
    source_sha256: str | None = None
    source_identity_verified: bool = False
    source_row_counts_verified: bool = False
    source_complete: bool = False
    issues: list[str] = Field(default_factory=list)
    advisory_only: Literal[True] = True
    vin: str | None = None

    @field_validator("vin", mode="before")
    @classmethod
    def normalize_vin(cls, value: object) -> str | None:
        return source_vin(value) if isinstance(value, str) else None

def _text(value: object, *, limit: int = 2000) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > limit:
        raise SnapshotError("Некорректная структура или размер поля снимка 1С.")
    return value.strip() or None


def snapshot_mileage(value: object) -> int | None:
    digits = re.sub(r"\s", "", _text(value) or "")
    return int(digits) if digits.isascii() and digits.isdigit() and len(digits) <= 10 and int(digits) > 0 else None


def _decimal(value: str | None, field: str, issues: list[str]) -> Decimal | None:
    if value is None:
        return None
    if not _NUMBER.fullmatch(value):
        issues.append(f"{field}.invalid_number")
        return None
    try:
        result = Decimal(re.sub(r"\s", "", value).replace(",", "."))
    except InvalidOperation:
        issues.append(f"{field}.invalid_number")
        return None
    return result if result.is_finite() else None


def _normal(value: str) -> str:
    return re.sub(r"[\s.\-]+", "", value.casefold().replace("ё", "е"))


def _table(raw: object, kind: str, issues: list[str]) -> list[SnapshotLine]:
    if not isinstance(raw, dict):
        raise SnapshotError("В снимке 1С отсутствует таблица документа.")
    columns, rows = raw.get("columns"), raw.get("rows")
    if not isinstance(columns, list) or not 1 <= len(columns) <= 50 or not isinstance(rows, list) or len(rows) > 200:
        raise SnapshotError("Некорректная структура или размер таблицы снимка 1С.")
    aliases = {
        "name": {"Работа", "Авторабота"} if kind == "works" else {"Номенклатура", "Наименование"},
        "article": {"Артикул"}, "unit": {"Единица измерения", "Ед. изм.", "Единица"},
        "quantity": {"Количество", "Кол-во"}, "quantity_planned": {"Количество план"},
        "quantity_actual": {"Количество факт"}, "price": {"Цена"}, "amount": {"Сумма"},
        "discount_surcharge_amount": {"Сумма скидки/наценки руб."},
    }
    found: dict[str, list[int]] = {field: [] for field in aliases}
    visible = []
    for index, column in enumerate(columns):
        if not isinstance(column, dict) or type(column.get("index")) is not int or column["index"] != index:
            raise SnapshotError("Нарушен порядок колонок снимка 1С.")
        shown = column.get("visible") is True
        visible.append(shown)
        caption = _text(column.get("text"))
        if shown and caption and column.get("truncated") is not True:
            for field, names in aliases.items():
                if _normal(caption) in {_normal(name) for name in names}:
                    found[field].append(index)
    mapping = {field: positions[0] for field, positions in found.items() if len(positions) == 1}
    issues.extend(f"{kind}.{field}.ambiguous_column" for field, positions in found.items() if len(positions) > 1)
    result = []
    for index, row in enumerate(rows):
        if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index:
            raise SnapshotError("Нарушен порядок строк снимка 1С.")
        cells = row.get("cells")
        if not isinstance(cells, list) or len(cells) != len(columns):
            raise SnapshotError("Число ячеек не совпадает с колонками снимка 1С.")
        # Rebuild interpretation from columns/cells. Supplied `mapped` and refs are ignored.
        values = {field: _text(cells[position]) if visible[position] else None for field, position in mapping.items()}
        for field in ("quantity", "quantity_planned", "quantity_actual", "price", "amount", "discount_surcharge_amount"):
            values[field] = _decimal(values.get(field), f"{kind}.{index}.{field}", issues)
        if not values.get("name"):
            issues.append(f"{kind}.{index}.name_unknown")
        if kind == "works" and (values["price"] is None or values["amount"] is None):
            issues.append(f"{kind}.{index}.cost_unknown")
        if row.get("truncated") is True:
            issues.append(f"{kind}.{index}.truncated")
        result.append(SnapshotLine(**values))
    counter = raw.get("counter")
    expected = counter.get("expected") if isinstance(counter, dict) else None
    if type(expected) is not int or expected < 0:
        issues.append(f"{kind}.row_count_unverified")
    elif expected != len(result) or raw.get("truncated") is True:
        issues.append(f"{kind}.row_count_mismatch")
    return result


def parse_one_c_snapshot(data: dict, *, history=False, loading_tables: frozenset[str] = frozenset()) -> OneCSnapshot:
    if not isinstance(data, dict) or data.get("schema") != "zakaz.local-document.v1":
        raise SnapshotError("Ожидается снимок zakaz.local-document.v1.")
    document, sections = data.get("document"), data.get("sections")
    if not isinstance(document, dict) or not isinstance(sections, dict):
        raise SnapshotError("В снимке отсутствуют общие данные документа.")
    number, date = _text(document.get("number"), limit=40), _text(document.get("date"), limit=30)
    if number is None or not re.fullmatch(r"[0-9A-Za-zА-Яа-яЁё/-]{1,40}", number) or date is None:
        raise SnapshotError("Некорректный номер или дата документа в снимке.")
    try:
        datetime.strptime(date, "%d.%m.%Y %H:%M:%S" if " " in date else "%d.%m.%Y")
    except ValueError:
        raise SnapshotError("Некорректный номер или дата документа в снимке.") from None
    general = sections.get("general")
    fields = general.get("fields") if isinstance(general, dict) else None
    if not isinstance(fields, dict):
        raise SnapshotError("В снимке отсутствует раздел общих данных.")
    issues = ["advisory_snapshot_only", "manual_source_link_required", "completeness_not_independently_verified"]
    vehicle = _text(fields.get("vehicle")) or ""
    match = _PLATE.match(vehicle)
    plate = normalize_plate(match[1]) if match else None
    if plate is None:
        issues.append("vehicle.plate_unknown")
    mileage = snapshot_mileage(fields.get("mileage"))
    if mileage is None:
        issues.append("vehicle.mileage_unknown")
    status = data.get("status") if isinstance(data.get("status"), dict) else {}
    identity_claim = document.get("identity_verified") is True
    complete_claim = data.get("complete") is True
    if not identity_claim:
        issues.append("source_identity_unverified")
    if not complete_claim:
        issues.append("source_incomplete")
    created_at = _text(data.get("created_at"), limit=80)
    if created_at:
        try:
            if datetime.fromisoformat(created_at.replace("Z", "+00:00")).tzinfo is None:
                raise ValueError()
        except ValueError:
            raise SnapshotError("Некорректное время создания снимка.") from None
    groups = {"materials": "customer", "customer_materials": "customer",
              "sto_materials": "sto", "sto_on_customer_grid": "sto"}
    if loading_tables:
        missing = status.get("missing_sections")
        if (not history or not identity_claim or complete_claim or status.get("sections_complete") is not False
                or status.get("row_counts_verified") is not False or not isinstance(missing, list)
                or set(missing) != loading_tables or loading_tables.intersection(sections)
                or not loading_tables <= {"works", *groups}):
            raise SnapshotError("Не подтверждены доступные разделы истории заказ-наряда.")
        if "works" in loading_tables:
            issues.append("works.row_count_unverified")
        if loading_tables.intersection(groups):
            issues.append("materials.row_count_unverified")
    works = [] if "works" in loading_tables else _table(sections.get("works"), "works", issues)
    represented = groups.keys() & (sections.keys() | loading_tables)
    if history and represented - {"materials"}:
        if (not loading_tables and status.get("sections_complete") is not True) or not (
            represented <= {"customer_materials", "sto_materials"} or represented <= {"materials", "sto_on_customer_grid"}
        ):
            raise SnapshotError("Не удалось прочитать все вкладки материалов истории.")
        materials = []
        for section, group in groups.items():
            if section in sections:
                materials.extend(row.model_copy(update={"material_group": group})
                                 for row in _table(sections[section], "materials", issues))
    else:
        materials = [] if "materials" in loading_tables else _table(sections.get("materials"), "materials", issues)
        if history:
            materials = [row.model_copy(update={"material_group": "customer"}) for row in materials]
    return OneCSnapshot(
        document=SnapshotDocument(number=number, date=date), vehicle_display=vehicle, plate=plate,
        model=_text(fields.get("model")), mileage=mileage, works=works, materials=materials, vin=fields.get("vin"),
        created_at=created_at, source_identity_verified=identity_claim,
        source_row_counts_verified=status.get("row_counts_verified") is True,
        source_complete=complete_claim, issues=sorted(set(issues)),
    )


def load_one_c_snapshot(path: Path, *, history=False, loading_tables: frozenset[str] = frozenset()) -> OneCSnapshot:
    try:
        with Path(path).open("rb") as stream:
            payload = stream.read(MAX_BYTES + 1)
        if len(payload) > MAX_BYTES:
            raise SnapshotError("Снимок 1С превышает допустимый размер 2 МиБ.")
        data = json.loads(payload.decode("utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError, RecursionError):
        raise SnapshotError("Не удалось прочитать JSON снимка 1С.") from None
    snapshot = parse_one_c_snapshot(data, history=history, loading_tables=loading_tables)
    return snapshot.model_copy(update={"source_sha256": hashlib.sha256(payload).hexdigest()})


def snapshot_summary(snapshot: OneCSnapshot) -> dict:
    return {
        "advisory_only": True, "document": snapshot.document.model_dump(),
        "plate": snapshot.plate, "model": snapshot.model, "mileage": snapshot.mileage,
        "counts": {"works": len(snapshot.works), "materials": len(snapshot.materials)},
        "source_claims": {"identity_verified": snapshot.source_identity_verified,
                          "row_counts_verified": snapshot.source_row_counts_verified, "complete": snapshot.source_complete},
        "source_sha256": snapshot.source_sha256, "created_at": snapshot.created_at,
        "warnings": list(snapshot.issues),
    }


def _check(field: str, draft: object, snapshot: object, **extra) -> dict:
    def serial(value):
        return str(value) if isinstance(value, Decimal) else value
    status = "unknown" if draft is None or snapshot is None else "match" if draft == snapshot else "mismatch"
    return {"field": field, "status": status, "draft": serial(draft), "snapshot": serial(snapshot), **extra}


def _item_key(value: str) -> str:
    return " ".join(value.casefold().split())


def _unit_key(value: str | None) -> str | None:
    if not value:
        return None
    key = _normal(value)
    if key in {"л", "литр", "литра", "литры", "литров", "l"}:
        return "л"
    if key in {"шт", "штука", "штуки", "штук", "pcs"}:
        return "шт"
    return _item_key(value)


def _line_checks(item, row: SnapshotLine, *, materials: bool) -> list[dict]:
    source = "quantity_actual" if row.quantity_actual is not None else "quantity" if row.quantity is not None else None
    quantity = getattr(row, source) if source else None
    checks = [_check("quantity", item.quantity, quantity, source=source)]
    if materials:
        checks.append(_check("unit", _unit_key(item.unit), _unit_key(row.unit)))
    if not materials or item.price is not None or item.amount is not None:
        checks.extend([_check("price", item.price, row.price), _check("amount", item.amount, row.amount)])
    return checks


def _material_candidates(item: MaterialProposal, rows: list[SnapshotLine],
                         catalog: CatalogSnapshot | None) -> tuple[list[int], str]:
    article = _item_key(item.article or "")
    candidates = [i for i, row in enumerate(rows) if article and row.article and _item_key(row.article) == article]
    method = "article" if candidates else "name"
    if not candidates:
        candidates = [i for i, row in enumerate(rows) if row.name and _item_key(row.name) == _item_key(item.name)
                      and not (article and row.article and article != _item_key(row.article))]
    if not catalog or not article:
        return candidates, method

    cards = exact_article_matches(catalog.items, article)
    if len(cards) != 1:
        return candidates, method
    card, spelling = cards[0]
    name = _item_key(card.name)
    if (not name or (card.article and _item_key(card.article) != _item_key(spelling))
            or (item.catalog_id and item.catalog_id != card.id)
            or (item.one_c_ref and _item_key(item.name) != name)):
        return candidates, method
    named_rows = [i for i, row in enumerate(rows) if row.name and _item_key(row.name) == name]
    codes = {article, _item_key(spelling)}
    observed = {_item_key(rows[i].article or "") for i in named_rows}
    if codes.isdisjoint(observed):
        if ("" not in observed
                or any(other.id != card.id and _item_key(other.name) == name for other in catalog.items)):
            named_rows = []
    if not candidates and not named_rows:
        return [], method
    # A printed catalogue spelling on another row can contradict an identification.
    # It cannot identify a differently named row on its own.
    article_rows = (i for i, row in enumerate(rows) if row.article and _item_key(row.article) in codes)
    return sorted(set(candidates).union(named_rows, article_rows)), method if candidates else "catalog_name"


def _rows_compare(drafts: list, rows: list[SnapshotLine], *, materials: bool,
                  draft_indices: list[int] | None = None, catalog: CatalogSnapshot | None = None) -> dict:
    plans = []
    for item in drafts:
        if materials:
            candidates, method = _material_candidates(item, rows, catalog)
        else:
            candidates = [i for i, row in enumerate(rows)
                          if row.name and work_names_match(item.name, row.name, item.part_codes)]
            method = "name"
        plans.append((candidates, method))
    claims = Counter(position for candidates, _ in plans for position in candidates)
    matched, unmatched, used = [], [], set()
    disputed_drafts, disputed_rows = [], set()
    for position_in_draft, (item, (candidates, method)) in enumerate(zip(drafts, plans, strict=True)):
        index = draft_indices[position_in_draft] if draft_indices is not None else position_in_draft
        # Duplicate names/articles stay unresolved; row order must not decide identity.
        if len(candidates) != 1 or claims[candidates[0]] != 1:
            unmatched.append({"index": index, "name": item.name})
            if materials and candidates:
                disputed_drafts.append(index)
                disputed_rows.update(candidates)
            continue
        position = candidates[0]
        used.add(position)
        checks = _line_checks(item, rows[position], materials=materials)
        matched.append({"draft_index": index, "snapshot_index": position, "method": method, "checks": checks})
    result = {"matched": matched, "unmatched_draft": unmatched,
              "unmatched_snapshot": [{"index": index, "name": row.name} for index, row in enumerate(rows)
                                     if index not in used]}
    if materials:
        result.update(disputed_drafts=disputed_drafts, disputed_rows=sorted(disputed_rows))
    return result


def _material_suggestions(drafts: list, rows: list[SnapshotLine], comparison: dict) -> list[dict]:
    """Compare displayed codes without assigning catalog references."""
    suggestions = []
    for unmatched in comparison["unmatched_draft"]:
        index = unmatched["index"]
        item = drafts[index]
        article = item.article
        if not article or not re.fullmatch(r"[A-Za-zА-Яа-яЁё0-9.\-_/]+", article.strip()):
            continue
        code = re.sub(r"[.\-_/]", "", article.strip()).upper()
        if not (4 <= len(code) <= 80 and re.search(r"[A-ZА-ЯЁ]", code) and re.search(r"[0-9]", code)):
            continue
        # Separators may explain a display spelling, but characters are never
        # inserted, removed or repaired. Alphanumeric neighbours are not a match.
        body = r"[.\-_/]*".join(re.escape(character) for character in code)
        pattern = re.compile(rf"(?<![A-ZА-ЯЁ0-9]){body}(?![A-ZА-ЯЁ0-9])", re.I)
        for remaining in comparison["unmatched_snapshot"]:
            position = remaining["index"]
            row = rows[position]
            hit = (pattern.fullmatch(row.article.strip()) if row.article
                   else pattern.search(row.name or ""))
            if not hit:
                continue
            suggestions.append({
                "draft_index": index, "snapshot_index": position, "article": article,
                "method": "display_article" if row.article else "code_in_name_candidate",
                "observed_code": hit.group(), "confirmed": False,
                "checks": _line_checks(item, row, materials=True),
            })
    draft_claims = Counter(s["draft_index"] for s in suggestions)
    row_claims = Counter(s["snapshot_index"] for s in suggestions)
    for s in suggestions:
        s["unique"] = (draft_claims[s["draft_index"]] == row_claims[s["snapshot_index"]] == 1
                       and s["draft_index"] not in comparison["disputed_drafts"]
                       and s["snapshot_index"] not in comparison["disputed_rows"])
    return suggestions


def _one_code_edit(left: str, right: str) -> bool:
    if len(left) == len(right):
        return sum(a != b for a, b in zip(left, right, strict=True)) == 1
    short, long = sorted((left, right), key=len)
    if len(long) != len(short) + 1:
        return False
    index = next((i for i, char in enumerate(short) if char != long[i]), len(short))
    return short[index:] == long[index + 1:]


def _different_material_codes(drafts: list, rows: list[SnapshotLine], comparison: dict) -> list[dict]:
    """Point out unique one-character differences for manual review only."""
    suggestions = comparison["suggestions"]
    occupied_drafts = set(comparison["disputed_drafts"]) | {s["draft_index"] for s in suggestions}
    occupied_rows = set(comparison["disputed_rows"]) | {s["snapshot_index"] for s in suggestions}
    token = r"[A-ZА-ЯЁ0-9]+"
    compound = rf"{token}(?:[./_\-]{token})*"

    def code_key(value: str) -> str:
        if not re.fullmatch(compound, value.upper().strip(". ")):
            return ""
        key = re.sub(r"[./_\-]", "", value.upper().strip(". "))
        return key if 5 <= len(key) <= 80 and re.search(r"[A-ZА-ЯЁ]", key) and re.search(r"[0-9]", key) else ""

    codes = {}
    for entry in comparison["unmatched_snapshot"]:
        position = entry["index"]
        if position in occupied_rows:
            continue
        row = rows[position]
        if row.article:
            spellings = [row.article]
        else:
            name = row.name or ""
            spellings = re.findall(compound, name, re.I) + re.findall(token, name, re.I)
        codes[position] = {key: spelling for spelling in spellings if (key := code_key(spelling))}
    pairs = []
    for entry in comparison["unmatched_draft"]:
        index = entry["index"]
        key = code_key(drafts[index].article or "")
        if not key or index in occupied_drafts:
            continue
        for position, options in codes.items():
            for other, spelling in options.items():
                if _one_code_edit(key, other):
                    pairs.append({"draft_index": index, "snapshot_index": position, "observed_code": spelling})
    draft_claims = Counter(p["draft_index"] for p in pairs)
    row_claims = Counter(p["snapshot_index"] for p in pairs)
    return [p for p in pairs if draft_claims[p["draft_index"]] == row_claims[p["snapshot_index"]] == 1]


def compare_one_c_snapshot(snapshot: OneCSnapshot, draft: Draft, *, catalog: CatalogSnapshot | None = None) -> dict:
    warnings = set(snapshot.issues)
    expected_indices = []
    expected_works = []
    annotations = work_part_annotations(draft, catalog)
    for index, row in enumerate(draft.works):
        unknown_price = row.performed and not row.included_in_other_work and row.price is None
        if row.is_paid or row.is_included_catalog_work or unknown_price:
            expected_indices.append(index)
            values = {"name": row.one_c_name or row.name, "part_codes": list(annotations.get(index, ()))}
            if row.is_included_catalog_work:
                values.update(price=Decimal(0), amount=Decimal(0))
            expected_works.append(row.model_copy(update=values))
    if any(row.performed and row.price is None for row in draft.works):
        warnings.add("draft_work_prices_unknown")
    if any(row.performed and row.price is not None and row.price < 0 for row in draft.works):
        warnings.add("draft_negative_prices")
    warnings.add("manual_source_link_required")
    materials = _rows_compare(draft.materials, snapshot.materials, materials=True, catalog=catalog)
    materials["suggestions"] = _material_suggestions(draft.materials, snapshot.materials, materials)
    materials["different_codes"] = _different_material_codes(draft.materials, snapshot.materials, materials)
    return {
        "advisory_only": True, "write_authorized": False, "same_document_verified": False,
        "source": snapshot_summary(snapshot),
        "checks": [_check("plate", normalize_plate(draft.plate) if draft.plate else None, snapshot.plate),
                   _check("mileage", draft.mileage, snapshot.mileage)],
        "works": _rows_compare(expected_works, snapshot.works, materials=False, draft_indices=expected_indices),
        "materials": materials,
        "warnings": sorted(warnings),
    }
