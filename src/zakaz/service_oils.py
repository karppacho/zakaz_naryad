"""Apply a vehicle's oil specifications to maintenance on a photographed order."""
import re
from decimal import Decimal
from hashlib import sha256
from typing import TYPE_CHECKING

from zakaz.catalog import empty_service_kit
from zakaz.domain import (
    Draft,
    MaterialProposal,
    OrderOilAnswer,
    WorkLine,
    normalize_plate,
    normalize_vehicle_model,
    oil_cost_correction,
)
from zakaz.oil_stock import oil_kind_conflicts, resolve_oil_product
from zakaz.oil_store import (
    OilKind,
    OilSpec,
    conflicting_oil_card_model,
    lookup_oil,
    order_oil_options,
    order_oil_scope,
    photo_vehicle_needs_confirmation,
    requires_catalog_oil,
)
from zakaz.repair_reason import (
    GEARBOX_OIL_CHANGE,
    GEARBOX_UNIT,
    without_engine_service_article_separators,
    without_engine_service_note,
    without_part_articles,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


_UNIT = rf"(?:ДВС|{GEARBOX_UNIT})"
_SERVICE = re.compile(
    rf"\b[ТT][ОO]\s*[-:]?\s*({_UNIT})\b(?:\s*(?:/|\+|И)\s*({_UNIT})\b)?"
    rf"|\b{GEARBOX_OIL_CHANGE}({GEARBOX_UNIT})\b", re.I,
)
_PLAIN_ENGINE_SERVICE = re.compile(r"(?:[ТT][ОO]|[ТT]\.\s*[ОO]\.?)\s*[-:]?\s*ДВС", re.I)
_PLAIN_GEARBOX_SERVICE = re.compile(rf"(?:[тt]\.?\s*[оo]\.?\s*[-:]?\s*|{GEARBOX_OIL_CHANGE}){GEARBOX_UNIT}", re.I)
_EXCLUDED_BEFORE = re.compile(r"\b(?:НЕ|ОТКАЗ\w*|ОТМЕН\w*|РЕКОМЕНД\w*|ПЛАНИРУ\w*|ЗАПЛАНИРОВАН\w*|"
                              r"ПРЕДСТО\w*|ПРЕДЫДУЩ\w*|СЛЕДУЮЩ\w*|ПРОШЛ\w*|ЗАПИСЬ НА)\b"
                              r"|\b(?:БЕЗ|ПОСЛЕ|ДО|ДЛЯ|ПРОВЕРК\w*|КОНТРОЛ\w*)\s+$", re.I)
_EXCLUDED_AFTER = re.compile(r"^\s*[-:(]?\s*(?:НЕ\s+(?:ВЫПОЛН\w*|ДЕЛА\w*|ПРОВ\w*|ТРЕБУ\w*|НУЖ\w*)|"
                             r"ОТЛОЖ\w*|ОТКАЗ\w*|ОТМЕН\w*|РЕКОМЕНД\w*|ЗАПЛАНИРОВАН\w*)\b", re.I)
_CONDITIONAL = re.compile(r"^\s*[,(-]?\s*(?:ЕСЛИ|ПРИ\s+НЕОБХОДИМОСТИ)\b", re.I)
_OIL = re.compile(r"\b(?:МАСЛО|OIL|ATF|CVTF?|DSG|DCT|DEXRON)\b|\b\d{1,2}W\s*-\s*\d{2}\b", re.I)
_OIL_WORD = re.compile(r"\bмасл\w*", re.I)
_VISCOSITY = re.compile(r"\b\d{1,2}W\s*-\s*\d{2}\b", re.I)
_OTHER_PART = re.compile(r"\b(?:ФИЛЬТР\w*|ПРОКЛАДК\w*|САЛЬНИК\w*|КОЛЬЦ\w*|ПРОБК\w*|FILTER)\b", re.I)
_ENGINE = re.compile(r"\b(?:ДВС|МОТОРН\w*|ДВИГАТЕЛ\w*|ENGINE|[0-2]?\dW\s*-\s*\d{2})\b", re.I)
_GEARBOX = re.compile(rf"\b(?:{GEARBOX_UNIT}|ТРАНСМИ[СC]+ИОН\w*|ATF|CVTF|DEXRON|GEAR)\b", re.I)
_KINDS: tuple[OilKind, ...] = ("engine", "gearbox")
_LITRES = {"л", "л.", "l", "литр", "литра", "литров"}


def _identity(draft: Draft) -> tuple[str, str, str]:
    return (normalize_plate(draft.plate or draft.plate_raw or ""), draft.vin or "",
            " ".join((draft.model or "").casefold().split()))


def _same_vehicle(saved: tuple[str, str, str] | None, current: tuple[str, str, str]) -> bool:
    return (saved is not None and saved[:2] == current[:2]
            and normalize_vehicle_model(saved[2]) == normalize_vehicle_model(current[2]))


def _mentions(text: str, *, gearbox_units: set[str] | None = None) -> tuple[set[OilKind], set[OilKind]]:
    yes: set[OilKind] = set()
    no: set[OilKind] = set()
    text = re.sub(r"\b[ТT]\.\s*[ОO]\.?", "ТО ", text, flags=re.I)
    for part in re.split(r"[;\n]|,(?!\s*(?:ЕСЛИ\b|ПРИ\s+НЕОБХОДИМОСТИ\b))|\.(?=\s|$)", text, flags=re.I):
        matches = list(_SERVICE.finditer(part))
        for index, match in enumerate(matches):
            before = part[matches[index - 1].end() if index else 0:match.start()]
            after = part[match.end():matches[index + 1].start() if index + 1 < len(matches) else len(part)]
            excluded = _EXCLUDED_BEFORE.search(before) or _EXCLUDED_AFTER.search(after)
            for unit in filter(None, match.groups()):
                kind = "engine" if unit.upper() == "ДВС" else "gearbox"
                target = no if excluded or (kind == "gearbox" and _CONDITIONAL.search(after)) else yes
                target.add(kind)
                if gearbox_units is not None and kind == "gearbox" and target is yes:
                    gearbox_units.add(unit.upper())
    return yes, no


def stated_gearboxes(draft: Draft) -> set[str]:
    """Only explicit types in performed services; generic ТО КПП gives no type."""
    units = set()
    for text in (draft.photo_service_reason, draft.source_reason, *(w.name for w in draft.works if w.performed)):
        _mentions(text or "", gearbox_units=units)
    return {unit for unit in units if unit != "КПП" and not unit.startswith("КОРОБК")}


def _services(draft: Draft) -> dict[OilKind, int | None]:
    if draft.is_supplier_pdf:
        return {}
    result: dict[OilKind, int | None] = {}
    skipped: set[OilKind] = set()
    for index, work in enumerate(draft.works):
        yes, no = _mentions(work.name)
        skipped.update(no)
        if work.performed:
            for kind in yes:
                result.setdefault(kind, index)
        else:
            skipped.update(yes)
    for reason in (draft.photo_service_reason, draft.source_reason):
        yes, _ = _mentions(reason or "")
        for kind in yes - skipped:
            result.setdefault(kind, None)
    return result


def _managed_kind(row: MaterialProposal) -> OilKind | None:
    for kind in _KINDS:
        if row.source in (f"service_oil:{kind}", f"service_oil_answer:{kind}"):
            return kind
    return None


def _row_kind(row: MaterialProposal, draft: Draft) -> OilKind | None:
    if row.source_work is not None and (not 0 <= row.source_work < len(draft.works)
                                        or not draft.works[row.source_work].performed):
        return None
    if row.photo_oil_kind:
        return row.photo_oil_kind
    if _OTHER_PART.search(row.name) or not _OIL.search(row.name):
        return None
    if _GEARBOX.search(row.name):
        return "gearbox"
    if _ENGINE.search(row.name):
        return "engine"
    if row.source_work is not None:
        units, _ = _mentions(draft.works[row.source_work].name)
        if len(units) == 1:
            return next(iter(units))
    return None


class OilNameInPartCodes(ValueError):
    """The employee typed an oil product name where only part codes belong; the text is for them."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"«{name[:80]}» похоже на название масла, а не на артикул. Масло укажите в ответе на вопрос о масле. "
            "В артикулах работы оставьте только коды деталей.")


def _looks_like_oil_name(code: str) -> bool:
    """A bare grade such as "5W-40" can be an article; a grade next to a brand or the word "масло" is a name."""
    if _OIL_WORD.search(code):
        return True
    rest = _VISCOSITY.sub(" ", code)
    return bool(_VISCOSITY.search(code)) and bool(re.search(r"[^\W\d_]{3,}", rest))


def oil_names_in_part_codes(previous: Draft, draft: Draft) -> list[str]:
    """Oil product names newly typed as part codes; a code is an article, not a product name.

    The oil is named in the answer to the oil question. As a part code the name replaces the
    work's real codes, and the materials built from those codes (the filters) disappear.
    """
    known = {" ".join(code.casefold().split()) for work in previous.works for code in work.part_codes}
    return [code for work in draft.works for code in work.part_codes
            if _looks_like_oil_name(code) and " ".join(code.casefold().split()) not in known]


def documented_oils(draft: Draft, kind: OilKind) -> list[MaterialProposal]:
    if draft.is_supplier_pdf:
        return []
    originals = draft.service_oil_originals.get(kind, [])
    return [*originals, *(r for r in draft.materials
                          if not _managed_kind(r) and _row_kind(r, draft) == kind)]


def pending_oils(draft: Draft) -> tuple[OilKind, ...]:
    services = _services(draft)
    if not _same_vehicle(draft.service_oil_vehicle, _identity(draft)):
        return tuple(kind for kind in _KINDS if kind in services)
    return tuple(
        kind for kind in _KINDS if kind in services
        and (kind in draft.service_oil_pending or any(
            _managed_kind(row) == kind and oil_kind_conflicts(kind, row.name) for row in draft.materials
        ) or (
            requires_catalog_oil(draft) and not any(
                row.catalog_id and _known_litres(row)
                and (_managed_kind(row) == kind or _row_kind(row, draft) == kind)
                for row in draft.materials
            )
        ))
    )


def service_oil_kinds(draft: Draft) -> tuple[OilKind, ...]:
    services = _services(draft)
    return tuple(kind for kind in _KINDS if kind in services)


def _key(name: str) -> str:
    return " ".join(name.casefold().split())


def _order_oil_basis(draft: Draft, kind: OilKind) -> str:
    works = sorted((_key(work.name), str(work.quantity.normalize()) if work.quantity is not None else "")
                   for work in _performed_service_works(draft, kind))
    reasons = tuple(_key(reason) for reason in (draft.photo_service_reason, draft.source_reason)
                    if reason and kind in _mentions(reason)[0])
    printed = sorted((_key(row.name), row.article or "", row.unit or "",
                      str(row.quantity.normalize()) if row.quantity is not None else "")
                     for row in documented_oils(draft, kind) if row.source == "photo_oil")
    basis = (draft.source_number, draft.source_date.isoformat() if draft.source_date else None, works, reasons, printed)
    return sha256(repr(basis).encode("utf-8")).hexdigest()


def _known_litres(row: MaterialProposal) -> bool:
    return (row.quantity is not None and row.quantity.is_finite() and row.quantity > 0
            and (row.unit or "").strip().lower() in _LITRES)


def _matches(rows: list[MaterialProposal], spec: OilSpec) -> bool:
    if not rows or not all(_key(row.name) == _key(spec.name) and _known_litres(row) for row in rows):
        return False
    return sum(row.quantity for row in rows) == spec.litres


def _incomplete_match(row: MaterialProposal, spec: OilSpec) -> bool:
    if _key(row.name) != _key(spec.name):
        return False
    if row.unit and row.unit.strip().casefold() not in _LITRES:
        return False
    return row.quantity is None or row.quantity == spec.litres


def _restore_originals(draft: Draft, kind: OilKind) -> list[MaterialProposal]:
    previous = [row for row in draft.materials if _managed_kind(row) == kind]
    originals = draft.service_oil_originals.pop(kind, [])
    if previous:
        draft.materials = [row for row in draft.materials if _managed_kind(row) != kind]
        # DraftService drops materials of removed/replaced work rows before this
        # hook. A deleted derived row must not resurrect the old article at its index.
        draft.materials.extend(originals)
    return previous


def _materialize(draft: Draft, kind: OilKind, spec: OilSpec, work_index: int | None,
                 *, confirmed: bool, previous: list[MaterialProposal]) -> bool:
    rows = documented_oils(draft, kind)
    # OCR can read a separately printed oil while the same work's article has
    # already produced a catalogue proposal. They describe a single stock item.
    printed = [r for r in rows if r.source == "photo_oil"]
    coded = [r for r in rows if r.article and r.source_work is not None]
    duplicate = (len(rows) == 2 and len(printed) == len(coded) == 1
                 and _key(printed[0].name) == _key(coded[0].name)
                 and coded[0].price is None and coded[0].amount is None)
    evidence = printed if duplicate else rows
    exact_evidence = _matches(evidence, spec)
    if not duplicate and not spec.catalog_id and exact_evidence:
        return True
    if evidence and not (confirmed or exact_evidence
                         or (len(evidence) == 1 and _incomplete_match(evidence[0], spec))):
        return False
    if len(rows) > 1 and not duplicate and any(r.price is not None or r.amount is not None or r.article for r in rows):
        # These lines have independent financial or part-number evidence. An aggregate answer
        # cannot distribute it between them. Leave them available for the normal draft editor.
        return False
    source = f"service_oil_answer:{kind}" if confirmed else f"service_oil:{kind}"
    replaced = {id(row) for row in rows}
    if rows:
        draft.service_oil_originals[kind] = rows
        draft.materials = [row for row in draft.materials if id(row) not in replaced]
    base = coded[0] if duplicate else rows[0] if len(rows) == 1 else None
    same_item = base is not None and _key(base.name) == _key(spec.name)
    row = base.model_copy(deep=True) if same_item else MaterialProposal(name=spec.name)
    row.name, row.quantity, row.unit, row.source = spec.name, spec.litres, "л", source
    row.catalog_id = spec.catalog_id or row.catalog_id
    row.article = spec.article or row.article
    row.source_work = work_index if row.source_work is None else row.source_work
    if oil_cost_correction(draft, row):
        row.price = row.amount = None
        if len(previous) == 1 and previous[0].name == row.name and previous[0].quantity == row.quantity:
            row.price, row.amount = previous[0].price, previous[0].amount
    # Keep an already resolved catalogue selection only for the same oil.
    if len(previous) == 1 and previous[0].name == row.name and previous[0].article == row.article:
        row.one_c_ref = previous[0].one_c_ref
        row.catalog_id = spec.catalog_id or previous[0].catalog_id
        row.candidates = previous[0].candidates.copy()
    draft.materials.append(row)
    return True


async def apply_service_oils(
    session: "AsyncSession", draft: Draft, *, catalog=None, only_kind: OilKind | None = None,
    previous_draft: Draft | None = None,
) -> tuple[OilKind, ...]:
    """Reconcile a photo draft, or retry one oil when the vehicle has already been checked."""
    if draft.is_supplier_pdf:
        return ()
    services = _services(draft)
    identity = _identity(draft)
    same_vehicle = (_same_vehicle(draft.service_oil_vehicle, identity)
                    and not photo_vehicle_needs_confirmation(draft))
    if only_kind is not None and (only_kind not in services or not same_vehicle):
        return tuple(draft.service_oil_pending)
    if not services and draft.service_oil_vehicle is None and not any(empty_service_kit(m) for m in draft.materials):
        draft.service_oil_card_model = None
        return ()
    needs_catalog = requires_catalog_oil(draft)
    if needs_catalog and catalog is None:
        from zakaz.catalog_store import read_catalog

        stored = await read_catalog(session, "materials")
        catalog = stored.snapshot if stored else None
    if not same_vehicle:
        draft.service_oil_answers.clear()
    draft.service_oil_vehicle = identity
    if only_kind is None:
        draft.materials = [m for m in draft.materials if not empty_service_kit(m)]
    for row in draft.materials:
        if (row.source == "photo_oil" and row.source_work is None and row.photo_oil_kind in services
                and (only_kind is None or row.photo_oil_kind == only_kind)):
            row.source_work = services[row.photo_oil_kind]
    pending = set(draft.service_oil_pending) - {only_kind} if only_kind is not None else set()
    missing_spec = False
    for kind in _KINDS:
        if only_kind is not None and kind != only_kind:
            continue
        prev = _restore_originals(draft, kind)
        if kind not in services:
            draft.service_oil_answers.pop(kind, None)
            continue
        answer = draft.service_oil_answers.get(kind)
        if answer:
            basis = answer.order_basis
            if basis is None and previous_draft is not None:
                # Old persisted replies predate the basis; compare to the saved
                # source before applying a user edit, not to the edited draft.
                basis = _order_oil_basis(previous_draft, kind)
            if (oil_kind_conflicts(kind, answer.name)
                    or (basis is not None and basis != _order_oil_basis(draft, kind))):
                draft.service_oil_answers.pop(kind)
                answer = None
        repeated_service = needs_catalog and _single_repeated_service(draft, kind)
        spec = None
        if answer:
            spec = OilSpec(answer.name, answer.litres, answer.catalog_id, answer.article, answer.vehicle_scope)
            if needs_catalog:
                scope = await order_oil_scope(session, draft, kind)
                same_order = bool(scope and scope == answer.vehicle_scope and answer.source_date == draft.source_date)
                spec = resolve_oil_product(catalog, kind, spec) if same_order else None
                # Losing a configuration link must not silently replace an explicit
                # answer on the same order with the common model volume.
                gearbox_scope_changed = (kind == "gearbox" and same_vehicle
                                         and answer.source_date == draft.source_date and not same_order)
                if spec is None and not gearbox_scope_changed and (not same_order or not repeated_service):
                    draft.service_oil_answers.pop(kind, None)
                    answer = None
        if spec is None and answer is None and (
            not multiple_service_operations(draft, kind)
            or (repeated_service and not documented_oils(draft, kind))
        ):
            if needs_catalog:
                spec, _ = await order_oil_options(session, draft, kind, catalog, include_document_hint=False)
            else:
                spec = await lookup_oil(session, draft, kind)
                if spec and oil_kind_conflicts(kind, spec.name):
                    spec = None
        missing_spec = missing_spec or spec is None
        if spec is None or not _materialize(draft, kind, spec, services[kind], confirmed=answer is not None,
                                            previous=prev if same_vehicle else []):
            pending.add(kind)
    draft.service_oil_pending = [kind for kind in _KINDS if kind in pending]
    if only_kind == "engine" and draft.materials and _managed_kind(draft.materials[-1]) == "engine":
        # Full reconciliation puts engine oil before gearbox oil. Keep that order for review.
        for index, row in enumerate(draft.materials):
            if _managed_kind(row) == "gearbox":
                draft.materials.insert(index, draft.materials.pop())
                break
    if only_kind is None or not any(kind != only_kind for kind in pending):
        draft.service_oil_card_model = (
            await conflicting_oil_card_model(session, draft) if missing_spec and draft.model else None
        )
    return tuple(draft.service_oil_pending)


def _performed_service_works(draft: Draft, kind: OilKind) -> list[WorkLine]:
    return [work for work in draft.works if work.performed and kind in _mentions(work.name)[0]]


def multiple_service_operations(draft: Draft, kind: OilKind) -> bool:
    rows = _performed_service_works(draft, kind)
    return len(rows) > 1 or any(work.quantity is not None and work.quantity > 1 for work in rows)


def single_repeated_engine_service(draft: Draft) -> bool:
    """Whether one plain engine-service line has a whole quantity greater than one."""
    return _single_repeated_service(draft, "engine")


def _single_repeated_service(draft: Draft, kind: OilKind) -> bool:
    rows = _performed_service_works(draft, kind)
    if len(rows) != 1:
        return False
    work = rows[0]
    name = work.name
    pattern = _PLAIN_GEARBOX_SERVICE
    if kind == "engine":
        name = without_engine_service_article_separators(without_engine_service_note(name))
        pattern = _PLAIN_ENGINE_SERVICE
    source = without_part_articles(name, work.part_codes, suffix_only=True)
    if not pattern.fullmatch(source.strip()) or (work.one_c_name and not pattern.fullmatch(work.one_c_name.strip())):
        return False
    quantity = work.quantity
    return (quantity is not None and quantity.is_finite()
            and quantity > 1 and quantity == quantity.to_integral_value())


def apply_oil_answer(draft: Draft, kind: OilKind, spec: OilSpec) -> None:
    pending_before = pending_oils(draft)
    if kind not in pending_before:
        raise ValueError("Это масло уже уточнено или соответствующего ТО нет в заказе")
    if not spec.name.strip() or not isinstance(spec.litres, Decimal) or not spec.litres.is_finite() or spec.litres <= 0:
        raise ValueError("Укажите название масла и положительный объём в литрах")
    if oil_kind_conflicts(kind, spec.name):
        raise ValueError("Укажите масло для КПП" if kind == "gearbox" else "Укажите моторное масло для ДВС")
    previous = _restore_originals(draft, kind)
    basis = _order_oil_basis(draft, kind)
    if not _materialize(draft, kind, spec, _services(draft)[kind], confirmed=True, previous=previous):
        raise ValueError("В заказе несколько отдельных строк масла с ценами или артикулами. Уточните их в редакторе")
    draft.service_oil_answers[kind] = OrderOilAnswer(
        name=spec.name, litres=spec.litres, catalog_id=spec.catalog_id, article=spec.article,
        source_date=draft.source_date, vehicle_scope=spec.vehicle_scope, order_basis=basis,
    )
    draft.service_oil_vehicle = _identity(draft)
    draft.service_oil_pending = [pending for pending in pending_before if pending != kind]
