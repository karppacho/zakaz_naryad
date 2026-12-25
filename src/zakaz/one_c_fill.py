"""Prepare field values and catalogue lookups for a new 1C order."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, TypeAdapter, ValidationError, model_serializer

from zakaz.article_match import exact_article_matches, normalize_article
from zakaz.catalog import (
    CatalogSnapshot,
    has_material_choice,
    load_optional_catalog,
    lookup_materials,
    select_material_match,
    work_part_annotations,
)
from zakaz.domain import Draft, Issue, PdfMileageAdjustment, normalize_vehicle_model, validate_draft
from zakaz.material_aliases import MaterialAlias
from zakaz.one_c_search import validated_plate
from zakaz.one_c_worker import OneCReadError
from zakaz.repair_reason import demo_service_service_name, format_1c_reason

TEST_REASON_PREFIX = "ТЕСТ!!!ТЕСТ!!!ТЕСТ"
LEGACY_TEST_REASON_PREFIX = "!!!ТЕСТ!!!ТЕСТ!!!"
_LEADING_TEST_MARKERS = re.compile(rf"^(?:(?:{TEST_REASON_PREFIX}|{LEGACY_TEST_REASON_PREFIX})\s*)+")

_MAINTENANCE = re.compile(r"\bто\s*(?:двс|акпп|мкпп)\b", re.IGNORECASE)
_MAINTENANCE_LINE = re.compile(
    rf"{_MAINTENANCE.pattern}|\bработы\s+по\s+то\b|\bтехническое\s+обслуживание\b", re.IGNORECASE,
)


@dataclass(frozen=True)
class FillHeader:
    date: date
    plate: str | None
    vehicle_ref: str | None
    model: str | None
    mileage: int | None
    reason: str
    maintenance: bool
    operation: str = "Ремонт на стороннем СТО"
    warehouse: str | None = "Склад Демо"
    status: str = "Ремонт завершен"
    contractor: str | None = "ИП Пример"
    contract: str | None = "Ремонт на СТО № ДЕМО-1 от 01.01.2026"
    price_type: str | None = "Наши материалы"
    service_without_separate_charge: bool = False
    station: str | None = None
    material_vehicle_model: str | None = None
    recovered_plate_certificate: str | None = None


@dataclass(frozen=True)
class FillWork:
    index: int
    name: str
    one_c_ref: str | None
    quantity: Decimal
    price: Decimal
    amount: Decimal
    part_codes: tuple[str, ...] = ()
    exact_name: bool = False
    list_price: Decimal | None = None
    discount: Decimal | None = None


@dataclass(frozen=True)
class FillMaterial:
    index: int
    name: str
    article: str | None
    one_c_ref: str | None
    unit: str
    quantity: Decimal
    catalog_article: str | None = None
    allow_source_article: bool = False


@dataclass(frozen=True)
class SupplierMaterialCost:
    index: int
    name: str
    article: str | None
    quantity: Decimal
    unit: str
    price: Decimal
    amount: Decimal


@dataclass(frozen=True)
class OrderRoute:
    division: str
    plate: str
    record_certificate: str
    target_certificate: str
    vin: str | None = None
    # None marks a route pinned before 0.17. New reads store the actual status or "".
    vehicle_status: str | None = None

    @model_serializer(mode="wrap")
    def _preserve_pinned_fields(self, handler):
        data = handler(self)
        if self.vehicle_status is None:
            data.pop("vehicle_status", None)
        return data


@dataclass(frozen=True)
class FillPlan:
    header: FillHeader
    works: tuple[FillWork, ...]
    materials: tuple[FillMaterial, ...]
    issues: tuple[Issue, ...]
    payable_total: Decimal | None = None
    supplier_pdf: bool = False
    supplier_materials: tuple[SupplierMaterialCost, ...] = ()
    write_requested: bool = False
    pdf_mileage_adjustment: PdfMileageAdjustment | None = None
    target_base: Literal["Alpha", "Beta"] = "Alpha"
    route: OrderRoute | None = None
    # Derived from the reviewed source, never persisted in the queue or Telegram card hash.
    verified_zero_photo: Annotated[bool, Field(exclude=True)] = False

    @property
    def legacy_write_marker(self) -> bool:
        return (not self.write_requested
                and self.header.reason.startswith((TEST_REASON_PREFIX, LEGACY_TEST_REASON_PREFIX))
                and bool(_LEADING_TEST_MARKERS.sub("", self.header.reason).strip()))

    @property
    def source_warnings(self) -> tuple[str, ...]:
        """Describe unresolved source data without copying free text or OCR results."""
        counts: dict[str, int] = {}
        for issue in self.issues:
            if issue.code.endswith("_unmapped"):
                continue  # The form adapter reports the actual live lookup.
            warning = _SOURCE_WARNINGS.get(issue.code, "Сверьте данные черновика с исходным документом")
            if self.supplier_pdf and issue.code == "total_mismatch":
                warning = "Итоговая стоимость отличается от суммы работ и материалов СТО"
            row = re.fullmatch(r"(works|materials)\.([0-9]{1,9})", issue.field)
            if row:
                section = "Работа" if row[1] == "works" else "Материал"
                warning = f"{section} №{int(row[2]) + 1} — {warning}"
            counts[warning] = counts.get(warning, 0) + 1
        return tuple(warning if count == 1 else f"{warning} ({count})" for warning, count in counts.items())


_SOURCE_WARNINGS = {
    "plate_required": "Уточните госномер с регионом",
    "mileage_required": "Уточните пробег на момент ремонта",
    "works_required": "В черновике нет выполненных работ",
    "name_required": "уточните название работы",
    "quantity_invalid": "уточните количество операций",
    "price_required": "уточните цену и сумму строки",
    "negative_price": "проверьте отрицательную стоимость",
    "amount_mismatch": "количество и цена не соответствуют сумме строки",
    "total_required": "Уточните итоговую стоимость заказа",
    "total_mismatch": "Итоговая стоимость отличается от суммы работ",
    "material_quantity": "уточните количество и единицу измерения",
    "material_quantity_review": "подтвердите расход материала для его строки работы",
    "material_missing": "уточните материал для работы",
    "unit_required": "уточните единицу измерения",
    "material_unknown": "уточните название или артикул",
    "material_ambiguous": "выберите одну позицию из нескольких",
    "material_alias_changed": "уточните сохранённое соответствие по текущему справочнику 1С",
    "material_article_conflict": "сверьте артикул в названии с артикулом карточки 1С",
    "source_work_unknown": "укажите связанную работу",
    "kit_unresolved": "уточните состав комплекта ТО",
    "service_kit_missing": "Проверьте комплект ТО по истории 1С",
    "review_required": "Проверьте замечания в черновике",
    "reason_required": "Уточните причину обращения",
    "unresolved": "Сверьте сомнительные данные с исходным документом",
    "included_work_name": "уточните позицию включённой работы для внесения без отдельной оплаты",
}


def require_fill_profile(draft: Draft) -> None:
    if draft.is_supplier_pdf:
        if draft.is_demo_service_pdf:
            return
        if draft.is_native_order_pdf:
            raise OneCReadError("Печатный заказ распознан, но его исполнитель не соответствует профилю «ДЕМОСЕРВИС».")
        raise OneCReadError(
            "Для заполнения 1С по такому заказу нужно настроить контрагента. "
            "Профиль PDF разрешён для документов ООО «УК ДЕМОСЕРВИС»."
        )
    if draft.source_contractor or any(
        item.price is not None or item.amount is not None for item in draft.materials
    ):
        raise OneCReadError(
            "Для заполнения 1С по такому заказу нужно настроить контрагента, договор, склад, "
            "тип цен и внесение материалов СТО с их стоимостью. Черновик доступен для проверки."
        )


def _material_vehicle_model(draft: Draft, plate: str | None, fallback: str | None) -> str | None:
    has_managed_oil = any(
        item.source.startswith(("service_oil:", "service_oil_answer:"))
        and (item.source_work is None
             or 0 <= item.source_work < len(draft.works) and draft.works[item.source_work].performed)
        for item in draft.stock_materials
    )
    if not has_managed_oil:
        return None
    bound_plate, _, bound_model = draft.service_oil_vehicle or ("", "", "")
    if bound_plate and validated_plate(bound_plate) != plate:
        raise OneCReadError("Госномер изменился после подбора масла. Проверьте масло и подготовьте заказ повторно.")
    return normalize_vehicle_model(bound_model) or normalize_vehicle_model(fallback) or None


def _zero_photo_stock_matches(draft: Draft, plan: FillPlan) -> bool:
    """Prove the frozen stock rows still refer to the reviewed parts, not just the same sum."""
    expected = []
    for index, item in enumerate(draft.stock_materials):
        if item.source_work is not None:
            if not 0 <= item.source_work < len(draft.works):
                return False
            if not draft.works[item.source_work].performed:
                continue
        expected.append((index, item))
    if len(expected) != len(plan.materials):
        return False
    for (index, item), line in zip(expected, plan.materials, strict=True):
        if ((line.index, line.name, line.article, line.one_c_ref, line.quantity, line.unit)
                != (index, item.name, item.article, item.one_c_ref, item.quantity, (item.unit or "").strip())):
            return False
        if line.allow_source_article or (line.catalog_article and
                normalize_article(line.catalog_article) != normalize_article(item.article or "")):
            return False
    return True


def _check_zero_photo(draft: Draft, plan: FillPlan, *, test_save: bool) -> FillPlan:
    """An empty 1C works grid is not proof that the original work was free."""
    if plan.verified_zero_photo:
        plan = replace(plan, verified_zero_photo=False)  # Do not trust a persisted assertion.
    if (not test_save or not plan.write_requested or plan.supplier_pdf or draft.is_supplier_pdf
            or plan.works or plan.payable_total != 0 or draft.total != 0 or draft.payable_total != 0
            or plan.source_warnings or validate_draft(draft)):
        return plan
    performed = [row for row in draft.works if row.performed]
    if (not performed or any(row.price != 0 or row.amount != 0 for row in performed)
            or plan.header.reason != _LEADING_TEST_MARKERS.sub("", draft.reason.lstrip())
            or plan.header.plate != draft.plate or plan.header.mileage != draft.mileage):
        return plan
    # Older edits could drop a printed article together with its material. Do not silently
    # approve that incomplete plan on retry; an explicit article edit is authoritative.
    for row in performed:
        reading = row.photo_reading
        if not reading or row.part_codes_reviewed:
            continue
        printed = (*reading.first_bracket_articles, *reading.first_column_articles, *reading.first_articles)
        if not {normalize_article(code) for code in printed} <= {normalize_article(code) for code in row.part_codes}:
            return plan
    if not _zero_photo_stock_matches(draft, plan):
        return plan
    return replace(plan, verified_zero_photo=True)


def prepare_fill(draft: Draft, *, now: datetime | None = None, catalog_path: Path | None = None,
                 aliases: dict[str, MaterialAlias] | None = None, test_save: bool = False,
                 catalog: CatalogSnapshot | None = None, exact_work_names: bool = False) -> FillPlan:
    """Preserve source values. Catalogue candidates still need a unique match in the open 1C."""
    require_fill_profile(draft)
    moscow = ZoneInfo("Europe/Moscow")
    if now is None:
        now = datetime.now(moscow)
    elif now.utcoffset() is None:
        raise ValueError("Дата заполнения должна содержать часовой пояс")

    # A test-save job is already reviewed by its owner. Concrete validation issues still apply.
    issues = [issue for issue in validate_draft(draft, for_write=True)
              if issue.code != "write_unavailable" and not (test_save and issue.code == "review_required")]
    plate = None if any(issue.code == "plate_required" for issue in issues) else validated_plate(draft.plate)
    if plate is None and not any(i.code == "plate_required" for i in issues):
        issues.append(Issue(field="plate", code="plate_required", message="Уточните госномер с регионом"))
    reason = draft.reason
    # A Демосервис PDF reports work separately from the original complaint.
    # Match complete performed rows, never fragments such as "ТО ДВС отменено".
    if draft.is_demo_service_pdf:
        service_rows = [row for row in draft.works if row.performed and demo_service_service_name(row.name)]
        maintenance = bool(service_rows)
    else:
        service_rows = [row for row in draft.works
                        if row.performed and _MAINTENANCE_LINE.search(format_1c_reason((row,)))]
        maintenance = _MAINTENANCE.search(reason) is not None
    if test_save:
        reason = _LEADING_TEST_MARKERS.sub("", reason.lstrip())
        if not reason:
            issues.append(Issue(field="reason", code="reason_required", message="Уточните причину обращения"))
    header = FillHeader(
        date=now.astimezone(moscow).date(), plate=plate, vehicle_ref=draft.vehicle_ref if plate else None,
        model=draft.model, mileage=draft.mileage, reason=reason,
        material_vehicle_model=_material_vehicle_model(draft, plate, draft.model),
        recovered_plate_certificate=draft.photo_plate_match.certificate if draft.has_matching_photo_plate_proof else None,
        maintenance=maintenance,
        service_without_separate_charge=maintenance and all(
            row.included_in_other_work or row.price == row.amount == 0 for row in service_rows
        ),
    )

    if draft.is_supplier_pdf:
        header = replace(header, operation="Ремонт на своем СТО", warehouse="ЦЕНТРАЛЬНЫЙ СКЛАД", station="ДЕМОСЕРВИС",
                         contractor=None, contract=None, price_type=None)
        # Supplier expenses stay in the source draft and reporting. 1C receives the repair header only.
        return FillPlan(header, (), (), tuple(i for i in issues if i.code != "work_unmapped"),
                        payable_total=Decimal(0), supplier_pdf=True, write_requested=test_save,
                        pdf_mileage_adjustment=draft.pdf_mileage_adjustment)

    invalid_costs = {i.field for i in issues if i.code in {"negative_price", "amount_mismatch"}}
    if catalog is None and draft.stock_materials:
        catalog = load_optional_catalog(catalog_path)
    annotations = work_part_annotations(draft, catalog)
    works = []
    for index, row in enumerate(draft.works):
        if row.performed and row.included_in_other_work and row.price and row.price > 0 and not row.one_c_name:
            issues.append(Issue(field=f"works.{index}", code="included_work_name",
                                message="Уточните позицию включённой работы в справочнике 1С"))
        included = row.is_included_catalog_work
        if (not (row.is_paid or included) or not row.name.strip() or row.quantity is None or row.quantity <= 0
                or row.amount is None or f"works.{index}" in invalid_costs):
            continue
        works.append(FillWork(index, row.one_c_name or row.name, row.one_c_ref, row.quantity,
                              Decimal(0) if included else row.price, Decimal(0) if included else row.amount,
                              part_codes=annotations.get(index, ()), exact_name=exact_work_names))

    materials = []
    disputed_quantities = {i.field for i in issues if i.code == "material_quantity_review"}
    excluded_fields = set()
    for index, item in enumerate(draft.stock_materials):
        field = f"materials.{index}"
        if item.source_work is not None:
            if not 0 <= item.source_work < len(draft.works):
                issues.append(Issue(field=field, code="source_work_unknown", message="Не определена работа для материала"))
                continue
            if not draft.works[item.source_work].performed:
                excluded_fields.add(field)
                continue
        if item.source.startswith("history_required:"):
            issues.append(Issue(field=field, code="kit_unresolved", message="Требуется проверенный состав комплекта ТО"))
            continue
        if field in disputed_quantities:
            continue
        name, catalog_article = item.name, None
        allow_source_article = False
        ambiguous = len(set(item.candidates)) > 1 and item.catalog_id not in item.candidates
        alias = (aliases or {}).get(normalize_article(item.article or ""))
        if item.article and not item.one_c_ref and (catalog or alias):
            source_name = item.name if not item.catalog_id else ""
            if item.source_work is not None:
                work = draft.works[item.source_work]
                if len(work.part_codes) == 1:
                    source_name += " " + work.name
            matches = lookup_materials(catalog, item.article, source_name, alias=alias,
                                       exact_photo=draft.photo_header_first is not None) if catalog else []
            if alias is not None and not matches:
                issues.append(Issue(field=field, code="material_alias_changed",
                                    message="Требуется новое подтверждение позиции по справочнику 1С"))
                continue
            selected = matches[0] if alias else select_material_match(item, matches)
            if selected:
                candidate, catalog_article = selected
                name = candidate.name
                ambiguous = False
                # With no exported article field, the live column may contain
                # the paper code while the full name prints it with its brand.
                allow_source_article = (
                    not (alias or has_material_choice(item) or candidate.article.strip())
                    and normalize_article(catalog_article) != normalize_article(item.article)
                    and selected in exact_article_matches([candidate], item.article)
                )
            elif has_material_choice(item):
                issues.append(Issue(field=field, code="material_alias_changed",
                                    message="Перепроверьте ранее выбранную позицию в справочнике 1С"))
                continue
            elif len(matches) == 1:
                issues.append(Issue(field=field, code="material_article_conflict",
                                    message="Артикул в названии расходится с артикулом карточки 1С"))
                continue
            elif matches:
                ambiguous = True
        if not item.one_c_ref and ambiguous:
            issues.append(Issue(field=field, code="material_ambiguous", message=f"Уточните позицию: {item.name}"))
            continue
        if not item.name.strip() and not (item.article or "").strip() and not item.one_c_ref:
            issues.append(Issue(field=field, code="material_unknown", message="Уточните название или артикул материала"))
            continue
        if item.unit and not item.unit.strip():
            issues.append(Issue(field=field, code="unit_required", message=f"Уточните единицу: {item.name}"))
        if not (item.unit or "").strip() or item.quantity is None or item.quantity <= 0:
            continue
        materials.append(FillMaterial(index, name, item.article, item.one_c_ref, item.unit.strip(), item.quantity,
                                      catalog_article=catalog_article, allow_source_article=allow_source_article))
    plan = FillPlan(header, tuple(works), tuple(materials),
                    tuple(i for i in issues if i.field not in excluded_fields), draft.payable_total,
                    write_requested=test_save)
    return _check_zero_photo(draft, plan, test_save=test_save)


def destination_plan(plan: FillPlan, route: OrderRoute | None) -> FillPlan:
    """Bind the approved plan, keeping the Beta supplier rules separate from Alpha."""
    from zakaz.order_route import route_base, validate_route

    base = route_base(route) if route else "Alpha"
    header = plan.header
    if plan.supplier_pdf and base == "Beta":
        header = replace(header, warehouse="", station="")
    bound = replace(plan, header=header, target_base=base, route=route)
    validate_route(bound)
    return bound


def supplier_references_match(plan: FillPlan) -> bool:
    from zakaz.order_route import validate_route

    try:
        validate_route(plan)
    except OneCReadError:
        return False
    expected = ("", "") if plan.target_base == "Beta" else ("ЦЕНТРАЛЬНЫЙ СКЛАД", "ДЕМОСЕРВИС")
    return (plan.header.warehouse, plan.header.station) == expected


def validate_frozen_pdf_plan(draft: Draft, plan: FillPlan, *, test_save: bool | None = None) -> None:
    """Reject obsolete supplier plans at every point where an approved plan is reused."""
    from zakaz.order_route import validate_route

    validate_route(plan, draft)
    if not draft.is_supplier_pdf and not plan.supplier_pdf and not plan.supplier_materials and not plan.header.station:
        return
    if draft.is_supplier_pdf and plan.supplier_pdf and not validate_draft(draft):
        if test_save is None:
            test_save = plan.write_requested or plan.legacy_write_marker
        expected = destination_plan(prepare_fill(draft, test_save=test_save), plan.route)
        if test_save and plan.legacy_write_marker:
            plan = replace(plan, write_requested=True, header=replace(
                plan.header, reason=_LEADING_TEST_MARKERS.sub("", plan.header.reason),
            ))
        if replace(expected, header=replace(expected.header, date=plan.header.date)) == plan:
            return
    raise OneCReadError("Состав заказа для 1С изменился. Проверьте новую карточку перед передачей.")


PLAN = TypeAdapter(FillPlan)


def validate_pdf_payload(draft: Draft, payload: dict | None, mode: str) -> FillPlan:
    try:
        plan = PLAN.validate_python(payload)
    except ValidationError as error:
        raise OneCReadError("Формат сохранённой карточки 1С устарел.") from error
    validate_frozen_pdf_plan(draft, plan, test_save=mode == "test_save")
    plan = _check_zero_photo(draft, plan, test_save=mode == "test_save")
    if draft.has_unreadable_photo_plate and not draft.has_matching_photo_plate_proof and (
        plan.header.plate or plan.header.vehicle_ref
    ):
        raise OneCReadError("Для номера с нечитаемой буквой требуется подтверждение автомобиля.")
    if proof := draft.photo_plate_match:
        if (not draft.has_matching_photo_plate_proof or plan.header.plate != proof.plate
                or plan.header.recovered_plate_certificate != proof.certificate):
            raise OneCReadError("Изменились данные подтверждения госномера. Проверьте карточку перед передачей.")
    expected = _material_vehicle_model(draft, plan.header.plate, plan.header.model)
    if plan.header.material_vehicle_model is None and expected:
        # Older approved plans kept the vehicle used to choose the oil only in the draft.
        return replace(plan, header=replace(plan.header, material_vehicle_model=expected))
    if normalize_vehicle_model(plan.header.material_vehicle_model) != (expected or ""):
        raise OneCReadError("Данные подбора масла изменились. Подготовьте заказ повторно.")
    return plan
