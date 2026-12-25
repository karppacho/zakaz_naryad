"""Look up maintenance oil for one vehicle and record an employee's confirmed answer."""
import asyncio
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
from json import dumps, loads
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from zakaz.domain import (
    OCR_PLATE_ALTERNATIVES_PREFIX,
    Draft,
    PdfMileageAdjustment,
    PhotoPlateMatch,
    correct_ocr_vaz_make,
    equivalent_plate_spelling,
    has_mileage_explanation,
    normalize_plate,
    normalize_vehicle_model,
    normalize_vehicle_ocr_warnings,
    only_transliterated_plate_alternatives,
    photo_plate_candidates,
    plate_alphabet_review_only,
    recognized_plate,
    source_vin,
    without_transliterated_plate_alternatives,
)
from zakaz.one_c_search import OrderCandidate, validated_plate, vehicle_display_certificate
from zakaz.order_vehicle_photo import (
    PhotoVehicleEvidence,
    duplicate_vin_readings,
    photo_fleet_table,
    photo_mileage_before,
    photo_vehicle_evidence,
    photo_vin_before,
)
from zakaz.order_vin import normalize_order_vin
from zakaz.photo_reading import PHOTO_HEADER_NOTICE, PhotoHeaderReading, mentions_plate_field
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    AuditEvent,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    FleetVehicleRow,
    OilStandardRow,
    OilVehicleRow,
    ServiceMeta,
    VehicleOilAnswerRow,
)
from zakaz.vehicle_catalog_match import visual_vin

OilKind = Literal["engine", "gearbox"]
_PHOTO_OCR = ("openai:", "gemini:")
_VIN_WARNING = re.compile(r"\b(?:vin|вин)\b", re.IGNORECASE)
_PLATE_TOKEN = re.compile(r"(?<!\w)[a-zа-яё?][0-9]{3}[a-zа-яё?]{2}[0-9]{2,3}(?!\w)", re.IGNORECASE)
_UNCERTAIN_PLATE = re.compile(
    r"госномер(?: на фото(?:графии)?)? (?:не прочитан однозначно|не читается полностью"
    r"|(?:прочитан|читается) (?:неуверенно|неоднозначно|частично))"
)
_UNCERTAIN_LETTER = re.compile(
    rf"{_UNCERTAIN_PLATE.pattern}: (в середине|первая буква|последняя буква|одна буква)"
    r" может быть [«„“\"']?[a-zа-яё][»“”\"']?(?:,? (?:или|либо|так и) [«„“\"']?[a-zа-яё][»“”\"']?)+"
)
_MIXED_PRICE_WARNING = re.compile(
    rf"{_UNCERTAIN_PLATE.pattern}[.;]\s*((?:сверьте|уточните|проверьте) (?:цену|стоимость|сумму)\b.*)"
)
_LETTER_POSITIONS = {"первая буква": (0,), "в середине": (4, 5), "последняя буква": (5,), "одна буква": (0, 4, 5)}
_HISTORY_VIN_FIELDS = ("master_vin", "raw_vin", "printed_vin", "vin")
_FLEET_CATALOGUE_SYNC = "fleet.catalogue_at"
_CERTIFICATE = re.compile(r"[0-9]{10}")


class PhotoVehicleRequired(ValueError):
    def __init__(self) -> None:
        super().__init__("Сверьте госномер и VIN с оригиналом в редакторе заказа.")


@dataclass(frozen=True)
class OilSpec:
    name: str
    litres: Decimal
    catalog_id: str | None = None
    article: str | None = None
    vehicle_scope: str | None = None
    evidence_date: date | None = None
    undated_vehicle_answer: bool = False

    def __post_init__(self):
        if not self.name.strip() or not self.litres.is_finite() or self.litres <= 0:
            raise ValueError("Укажите название масла и положительный объём в литрах")
        object.__setattr__(self, "name", " ".join(self.name.split()))
        if self.litres.adjusted() > 12 or self.litres.as_tuple().exponent < -12:
            raise ValueError("Проверьте точность объёма масла в литрах")


@dataclass(frozen=True)
class _OilChoice:
    spec: OilSpec
    recency: tuple[date, datetime] | None = None


def model_key(label: str | None) -> str:
    name = normalize_vehicle_model(label)
    aliases = {"VW POLO": "VOLKSWAGEN POLO", "ПОЛО": "VOLKSWAGEN POLO",
               "ЛАРГУС": "LADA LARGUS",
               "VOYAH DREAMER": "VOYAH DREAM"}
    return aliases.get(name, name)


def gearbox_key(label: str) -> str:
    name = " ".join(label.upper().split())
    if name in {"-", "—", "?", "Н/Д", "N/A", "НЕТ", "НЕТ ДАННЫХ", "НЕИЗВЕСТНО", "НЕИЗВЕСТЕН",
                "НЕ УКАЗАНО", "НЕ ОПРЕДЕЛЕНО", "UNKNOWN"}:
        return ""
    return {"АВТОМАТИЧЕСКАЯ (АКПП)": "АКПП", "МЕХАНИЧЕСКАЯ (МКПП)": "МКПП",
            "ВАРИАТОР (CVT)": "ВАРИАТОР"}.get(name, name)


def card_code(raw: str) -> str:
    # 1C renders its numeric IDs using grouping spaces in some list views.
    return "".join(raw.split())


@dataclass(frozen=True)
class _Vehicle:
    plate: str | None = None
    vin: str | None = None
    card: str | None = None
    certificate: str | None = None
    model: str = ""
    gearbox: str = ""
    conflicting_card_model: str | None = None
    confirmed_card_model: bool = False
    confirmed_configuration: bool = False
    plate_card_authoritative: bool = False

    @property
    def key(self) -> str | None:
        if self.card:
            if self.certificate and self.certificate.isdigit() and len(self.certificate) == 10:
                return f"card:{self.card}:{self.certificate}"
            return f"card:{self.card}"
        if self.vin:
            return f"vin:{self.vin}"
        return f"plate:{self.plate}" if self.plate else None


async def _same_model(session: AsyncSession, left: str, right: str) -> bool:
    left, right = model_key(left), model_key(right)
    if left == right:
        return True
    if not left or not right:
        return False
    # A short model from OCR ("T7") is accepted only as an exact, unique full model
    # name, never as a prefix of a different variant such as "Tiggo 4 Pro".
    short, full = sorted((left, right), key=len)
    if full.partition(" ")[2] != short:
        return False
    labels = await session.scalars(select(OilVehicleRow.model).distinct().union(
        select(FleetVehicleRow.model).distinct(), select(OilStandardRow.model_key).distinct()))
    matches = {key for label in labels if (key := model_key(label)).partition(" ")[2] == short}
    return matches == {full}


def _mentions_vehicle_identity(warning: str) -> bool:
    return bool(_mentions_plate(warning) or _VIN_WARNING.search(warning))


def _mentions_plate(warning: str) -> bool:
    return mentions_plate_field(warning) or bool(_PLATE_TOKEN.search(warning))


def _contains_price_and_mask_warning(warning: str) -> bool:
    note = " ".join(warning.casefold().split())
    match = _MIXED_PRICE_WARNING.fullmatch(note)
    return bool(match and not _mentions_vehicle_identity(match[1]))


def unambiguous_plate(draft: Draft) -> str | None:
    plate = validated_plate(draft.plate)
    proven = draft.has_matching_photo_plate_proof
    if not plate or draft.photo_identity_issue or (draft.photo_plate_match and not proven):
        return None
    if draft.plate_raw and recognized_plate(draft.plate_raw) != plate and not proven:
        return None
    if any(
        mentions_plate_field(warning)
        and not (proven and _contains_price_and_mask_warning(warning))
        for warning in draft.uncertainties
    ):
        return None
    return plate


def photo_vehicle_needs_confirmation(draft: Draft) -> bool:
    if draft.is_supplier_pdf:
        return False
    checks_photo_identity = draft.photo_header_first is not None or (
        draft.ocr_engine.startswith(_PHOTO_OCR) and requires_catalog_oil(draft)
    )
    return bool(draft.photo_identity_issue or (
        checks_photo_identity and not unambiguous_plate(without_transliterated_plate_alternatives(draft))
    ))


async def _fleet_cards(session: AsyncSession, plate: str) -> list[FleetVehicleRow | CurrentFleetVehicleRow]:
    table = await photo_fleet_table(session)
    return list(await session.scalars(select(table).where(table.plate == plate)))


async def _fleet_card_certificate(
    session: AsyncSession, plate: str, card: FleetVehicleRow | CurrentFleetVehicleRow,
) -> str | None:
    if isinstance(card, CurrentFleetVehicleRow):
        return card.registration_certificate
    if certificate := vehicle_display_certificate(plate, card.registration):
        return certificate
    code = card_code(card.code)
    matches = [row for row in await session.scalars(select(OilVehicleRow).where(OilVehicleRow.plate == plate))
               if card_code(row.code) == code]
    if len(matches) == 1 and await _same_model(session, card.model, matches[0].model):
        certificate = matches[0].registration_certificate.strip()
        if _CERTIFICATE.fullmatch(certificate):
            return certificate
    return None


def _resolved_plate_warnings(draft: Draft, mask: str) -> list[str] | None:
    """Keep warnings scoped to this mask and stop on additional vehicle ambiguity."""
    unknown_index = mask.index("?")
    resolved = []
    prefix = OCR_PLATE_ALTERNATIVES_PREFIX.casefold()
    for warning in draft.uncertainties:
        note = " ".join(warning.casefold().split()).removesuffix(".")
        if note.startswith(prefix):
            alternatives = [normalize_plate(token) for token in note[len(prefix):].split(" или ")]
            if not all(
                _PLATE_TOKEN.fullmatch(token) and len(token) == len(mask)
                and token[:unknown_index] == mask[:unknown_index] and token[unknown_index + 1:] == mask[unknown_index + 1:]
                for token in alternatives
            ):
                return None
        elif _UNCERTAIN_PLATE.fullmatch(note):
            pass
        elif letter := _UNCERTAIN_LETTER.fullmatch(note):
            if unknown_index not in _LETTER_POSITIONS[letter[1]]:
                return None
        elif _contains_price_and_mask_warning(warning):
            continue
        elif _mentions_vehicle_identity(warning):
            return None
        else:
            continue
        resolved.append(warning)
    if any(_mentions_vehicle_identity(note) for note in draft.review_notes):
        return None
    return resolved


async def _photo_plate_history_match(
    session: AsyncSession, candidates: tuple[str, ...], vin: str,
) -> tuple[str, str, str | None] | None:
    # Read the unique fleet card and all relevant order rows from the same
    # database statement so a concurrent import cannot mix their snapshots.
    fleet = await photo_fleet_table(session)
    orders = FleetOrderRow
    current = fleet is CurrentFleetVehicleRow
    identity_columns = [fleet.registration_certificate] if current else []
    cards = select(fleet.plate, fleet.code, fleet.registration, fleet.model, *identity_columns).where(
        fleet.plate.in_(candidates)
    ).limit(2).cte()
    count = select(func.count()).select_from(cards).scalar_subquery()
    evidence_column = orders.vehicle_match_evidence
    relevant = or_(
        orders.plate == cards.c.plate, orders.vin == vin, orders.vehicle_code == cards.c.code,
        *(evidence_column[field].as_string() == vin for field in _HISTORY_VIN_FIELDS),
    )
    certificate_column = [cards.c.registration_certificate] if current else []
    statement = select(
        cards.c.plate.label("candidate"), cards.c.code, cards.c.registration, cards.c.model,
        *certificate_column,
        orders.plate, orders.vin, orders.vin_conflict, orders.vehicle_code, evidence_column,
    ).select_from(cards).join(orders, relevant).where(count == 1)

    match = None
    order_certificates = set()
    for row in await session.execute(statement):
        plate, code = row.candidate, card_code(row.code)
        if not code or row.plate != plate or row.vin_conflict:
            return None
        recorded_vin = normalize_order_vin(row.vin)
        if row.vin is not None and recorded_vin != vin:
            return None
        if row.vehicle_code is not None and card_code(row.vehicle_code) != code:
            return None
        evidence = row.vehicle_match_evidence
        if evidence is not None:
            if not isinstance(evidence, dict):
                return None
            if (evidence.get("status") == "revoked" or evidence.get("unique_vin_for_plate") is False
                    or evidence.get("other_cards_missing_vin")):
                return None
            if sts := evidence.get("sts"):
                if not isinstance(sts, str) or not _CERTIFICATE.fullmatch(sts):
                    return None
                order_certificates.add(sts)
            if any(value and visual_vin(value) != vin for field in _HISTORY_VIN_FIELDS
                   if (value := evidence.get(field)) is not None):
                return None
        if recorded_vin == vin:
            match = (plate, code, row.registration, row.model, getattr(row, "registration_certificate", None))
    if match is None:
        return None

    plate, code, registration, model, observed_certificate = match
    certificate = observed_certificate if current else vehicle_display_certificate(plate, registration)
    if current and not certificate:
        return None
    oil_cards = [
        row for row in await session.scalars(select(OilVehicleRow).where(OilVehicleRow.plate == plate))
        if card_code(row.code) == code
    ]
    if len(oil_cards) == 1 and model.strip() and await _same_model(session, model, oil_cards[0].model):
        oil_certificate = oil_cards[0].registration_certificate.strip()
        if _CERTIFICATE.fullmatch(oil_certificate):
            if certificate and oil_certificate != certificate:
                return None
            certificate = oil_certificate
    if len(order_certificates) > 1 or (certificate and order_certificates - {certificate}):
        return None
    return plate, code, certificate


async def _reconcile_photo_plate(session: AsyncSession, draft: Draft) -> Draft:
    if draft.is_supplier_pdf or not draft.ocr_engine.startswith(_PHOTO_OCR):
        return draft
    mask = normalize_plate(draft.plate_raw or "")
    candidates = photo_plate_candidates(mask)
    vin = normalize_order_vin(draft.vin)
    if proof := draft.photo_plate_match:
        if proof.basis == "exact":
            return draft
        if proof.basis == "header":
            if proof.confirmed_by_editor:
                # Recheck the original card and, for incomplete OCR, the independent order history.
                if draft.has_matching_photo_plate_proof and await _editor_plate_proof(session, draft) == proof:
                    return draft
            elif (proof.vin and draft.has_matching_photo_plate_proof
                    and await _photo_plate_history_match(session, (proof.plate,), proof.vin)
                    == (proof.plate, proof.card_code, proof.certificate)
                    and (proof.vin_history is None or (
                        draft.source_date and draft.photo_header_first and draft.photo_header_crop
                        and validated_plate(draft.photo_header_first.plate) == proof.plate
                        and proof.vin in duplicate_vin_readings(draft.photo_header_first.vin, draft.photo_header_crop.vin)
                        and await photo_vin_before(session, proof.plate, proof.vin, draft.source_date,
                                                   source=proof.vin_history) == proof.vin_history
                    ))):
                return draft
            return draft.model_copy(update={
                "photo_identity_issue": _STALE_PHOTO_HEADER_MATCH,
                "vehicle_ref": None,
            })
        if draft.plate and validated_plate(draft.plate_raw) == draft.plate:
            # The editor supplies both fields when the employee enters a complete number.
            return draft.model_copy(update={"photo_plate_match": None})
        if (vin and draft.has_matching_photo_plate_proof and _resolved_plate_warnings(draft, mask) is not None
                and await _photo_plate_history_match(session, candidates, vin)
                == (proof.plate, proof.card_code, proof.certificate)):
            return draft
        return draft.model_copy(update={
            "plate": None, "photo_plate_match": None, "vehicle_ref": None,
            "uncertainties": list(dict.fromkeys([*draft.uncertainties, *proof.resolved_warnings])),
        })
    if not draft.plate_raw or not candidates or not vin or draft.plate not in (None, mask) or draft.vehicle_ref:
        return draft
    warnings = _resolved_plate_warnings(draft, mask)
    if warnings is None:
        return draft
    found = await _photo_plate_history_match(session, candidates, vin)
    if found is None:
        return draft
    plate, code, certificate = found
    return draft.model_copy(update={
        "plate": plate,
        "photo_plate_match": PhotoPlateMatch(
            plate_raw=draft.plate_raw, plate=plate, vin=vin, card_code=code, resolved_warnings=warnings,
            certificate=certificate,
        ),
        "uncertainties": [note for note in draft.uncertainties if note not in warnings],
    })


_SUBSTANTIVE_OTHER_FIELD = re.compile(
    r"\b(?:цен[аыуеой]|стоимост\w*|сумм\w*|артикул\w*|количеств\w*|строк[аеуиой]|работ\w*|"
    r"заказчик\w*|модел\w*|пробег\w*|дат[ауыеой]|материал\w*|масл\w*|литр\w*|объ[её]м\w*)\b", re.IGNORECASE,
)
_EMPTY_PHOTO_CATALOGUE = "Справочник автомобилей 1С пуст. Проверьте карточку машины и пробег до записи."
_STALE_PHOTO_HEADER_MATCH = "Изменилась проверка машины по VIN и госномеру. Сверьте оба поля."
_PHOTO_HEADER_MISMATCH = "Не удалось подтвердить госномер и VIN по двум чтениям. Сверьте оба поля с оригиналом."
_PHOTO_VIN_CONFLICT = (
    "Госномер и VIN расходятся с данными 1С или соответствуют нескольким машинам. Сверьте оба поля с оригиналом."
)
_UNCERTAIN_PHOTO_HEADER_PLATE = "Госномер на фото прочитан неоднозначно. Сверьте его с оригиналом."
_EXACT_PHOTO_CARD_UNAVAILABLE = "Карточка автомобиля по госномеру изменилась в 1С. Сверьте госномер."
_GENERIC_PLATE_WARNING = "Госномер на фото читается неуверенно; возможны другие варианты букв в номере."


_SPECIFIC_PLATE_VALUE = re.compile(
    r"\d|\b(?i:регион\w*|region|plate_alternatives)\b|[«„“\"']\s*[A-Za-zА-Яа-яЁё?]{1,3}\s*[»”\"']"
    r"|\b[A-ZА-ЯЁ]{1,2}\b|\b[a-z]\b|\b(?i:[а-яa-z]{1,2}\s*(?:/|\bили\b|\bлибо\b|\bor\b)\s*[а-яa-z]{1,2})\b"
    r"|\b[а-яё]\b(?=\s*(?:[.,:;!?/]|$))|\b(?i:как|вместо|либо|или)\s+[а-яё]\b"
)


def _plate_only_notice(note: str, plate: str) -> bool:
    """Prose cannot prove identity. Retain mixed fields and competing values, including legacy OCR."""
    if not _mentions_plate(note) or _VIN_WARNING.search(note) or _SUBSTANTIVE_OTHER_FIELD.search(note):
        return False
    # An echo of the complete, identical plate is not a competing candidate.
    remaining = _PLATE_TOKEN.sub(lambda m: "" if normalize_plate(m[0]) == plate else m[0], note)
    # A capitalized sentence-initial preposition ("С бликами ...") is not a quoted glyph.
    remaining = re.sub(r"^[АВОСКУ]\s+(?=[а-яё]{3,}\b)", lambda m: m[0].lower(), remaining)
    if not _SPECIFIC_PLATE_VALUE.search(remaining):
        # A second, unscoped sentence is not part of an employee's plate confirmation.
        clauses = re.split(r"(?<!\bгос)[.!?;]\s+", note, flags=re.I)
        return all(_mentions_plate(part) or re.search(r"\b(?:букв|символ|цифр|знак)\w*", part, re.I)
                   for part in clauses)
    # Older drafts sometimes quote the actual glyphs. Accept only provably identical readings.
    note = " ".join(note.split())
    if equivalent_plate_spelling(note, plate) or only_transliterated_plate_alternatives(note, plate):
        return True
    initial = r'(?:(?:кириллическ|латинск)(?:ая|ой) )?[«"]?([а-яa-z])[»"]?'
    pair = re.fullmatch(
        r"госномер(?: на фото(?:графии)?)?(?: (?:прочитан|читается) "
        r"(?:не идеально|не совсем уверенно|не до конца уверенно|неуверенно))?: "
        r"(?:первая буква|первый символ) (?:может быть (?:как )?|читается как )"
        rf"{initial}(?:\s*/\s*|,? (?:или|так и) ){initial}"
        r"(?:, поэтому указан исходный вид в plate_raw)?"
        r"(?:\. комбинация в plate_alternatives требует сверки)?\.?",
        note, re.I,
    )
    if pair:
        return normalize_plate(pair[1]) == normalize_plate(pair[2]) == plate[:1]
    match = re.fullmatch(
        r"госномер(?: на фото(?:графии)?)? (?:прочитан|читается) (?:не до конца уверенно|неуверенно)"
        r": первая буква похожа на ([а-яa-z]), вторая часть после ([0-9]{3}) [—–-] на ([а-яa-z]{2})\.?",
        note, re.I,
    )
    return bool(match and normalize_plate("".join(match.groups())) == plate[:6])


def _crop_identity_conflict(crop: PhotoHeaderReading, plate: str) -> bool:
    if any(normalize_plate(m[0]) != plate for m in _PLATE_TOKEN.finditer(crop.vehicle_line_as_printed or "")):
        return True
    for note in crop.uncertain_positions:
        if _mentions_vehicle_identity(note):
            if not _plate_only_notice(note, plate):
                return True
        elif _SPECIFIC_PLATE_VALUE.search(note.replace("?", "")):
            # The crop can describe a specific symbol without naming its field.
            return True
    return False


async def _editor_plate_proof(session: AsyncSession, draft: Draft) -> PhotoPlateMatch | None:
    """Rebuild the proof from immutable readings and current data, never from dismissed notices."""
    first, crop = draft.photo_header_first, draft.photo_header_crop
    plate, vin = validated_plate(draft.plate_raw), normalize_order_vin(draft.vin)
    readings = draft.editor_plate_readings
    if not readings or not first or not plate or not vin:
        return None
    warnings = first.uncertain_positions
    if ((not warnings and readings != "corrected") or not all(_plate_only_notice(note, plate) for note in warnings)
            or any(_mentions_vehicle_identity(n) and n not in warnings for n in (*draft.uncertainties, *draft.review_notes))
            or crop and _crop_identity_conflict(crop, plate)):
        return None
    # Read both markers with the card: the VIN map belongs to exactly one fleet snapshot.
    def metadata(key):
        return select(ServiceMeta.value).where(ServiceMeta.key == key).scalar_subquery()

    fleet = CurrentFleetVehicleRow
    rows = (await session.execute(select(
        fleet.code, fleet.registration_certificate, fleet.model,
        metadata(CURRENT_FLEET_CATALOGUE), metadata(f"{CURRENT_FLEET_CATALOGUE}.vins"),
    ).where(fleet.plate == plate).limit(2))).all()
    if len(rows) != 1:
        return None
    code, certificate, model, stamp, raw = rows[0]
    if not stamp or not code or not _CERTIFICATE.fullmatch(certificate or "") or not model.strip():
        return None
    try:
        payload = loads(raw or "{}")
    except ValueError:
        return None
    if not isinstance(payload, dict) or payload.get("captured_at") != stamp:
        return None
    vins = payload.get("vins")
    if not isinstance(vins, dict) or [key for key, value in vins.items() if normalize_order_vin(value) == vin] != [code]:
        return None
    if readings != "complete" or crop.uncertain_positions:
        # A missing crop is not a second vote. Require an independent order with this exact pair.
        if await _photo_plate_history_match(session, (plate,), vin) != (plate, code, certificate):
            return None
    elif (await photo_vehicle_evidence(session, plate, vin)).conflicts(plate, vin):
        return None
    return PhotoPlateMatch(plate_raw=draft.plate_raw, plate=plate, vin=vin, card_code=code,
                           certificate=certificate, basis="header", confirmed_by_editor=True, resolved_warnings=warnings)


def preserve_photo_identity_warnings(previous: Draft, draft: Draft) -> Draft:
    # Old versions did not copy every vehicle warning into the immutable header.
    # Clearing the visible list must not erase the only evidence of a conflicting plate/VIN.
    first = previous.photo_header_first
    if not first or not (previous.needs_photo_plate_recovery
                         or previous.photo_identity_issue == _UNCERTAIN_PHOTO_HEADER_PLATE):
        return draft
    missing = [note for note in previous.uncertainties if _mentions_vehicle_identity(note)
               and note not in first.uncertain_positions and note not in draft.uncertainties]
    return draft.model_copy(update={"uncertainties": [*draft.uncertainties, *missing]}) if missing else draft


async def confirm_photo_plate(session: AsyncSession, previous: Draft, draft: Draft, *, retyped: bool) -> Draft:
    """Dismissal requires a visible notice and two readings. Only retyping can use the history fallback."""
    if previous.photo_plate_match or previous.vin != draft.vin:
        return draft
    if previous.needs_photo_plate_recovery:
        if not retyped or draft.editor_plate_readings != "corrected":
            return draft
    elif previous.photo_identity_issue != _UNCERTAIN_PHOTO_HEADER_PLATE or previous.plate != draft.plate:
        return draft
    proof = await _editor_plate_proof(session, draft)
    if not proof:
        return draft
    if not retyped and (
        draft.editor_plate_readings != "complete" or draft.photo_header_crop.uncertain_positions
        or not any(note in previous.uncertainties for note in proof.resolved_warnings)
    ):
        return draft
    return draft.model_copy(update={
        "photo_plate_match": proof, "photo_identity_issue": None,
        "uncertainties": [note for note in draft.uncertainties if note not in proof.resolved_warnings],
    })


def _vin_only_notice(note: str) -> bool:
    header = PHOTO_HEADER_NOTICE.match(note.lstrip())
    return bool(header and _VIN_WARNING.search(header[0]) and not _mentions_plate(note)
                and not _SUBSTANTIVE_OTHER_FIELD.search(note))


def _header_plate_uncertain(reading: PhotoHeaderReading, plate: str) -> bool:
    return any(
        not equivalent_plate_spelling(note, plate) and not _vin_only_notice(note)
        and not only_transliterated_plate_alternatives(note, plate)
        and (_mentions_plate(note) or not _SUBSTANTIVE_OTHER_FIELD.search(note))
        for note in reading.uncertain_positions
    )


def _confident_photo_plate(draft: Draft) -> str | None:
    if draft.needs_photo_plate_recovery:
        return None
    if draft.photo_plate_match and draft.photo_plate_match.confirmed_by_editor:
        return None  # Never downgrade a stale editor proof to a plate-only match.
    if draft.photo_plate_reading and draft.photo_plate_reading.low_confidence:
        return None
    plate = validated_plate(draft.plate_raw)
    if not plate or plate != draft.plate:
        return None
    for reading in (draft.photo_header_first, draft.photo_header_crop):
        if reading and (((reading.plate or "").strip() and validated_plate(reading.plate) != plate)
                        or _header_plate_uncertain(reading, plate)):
            return None
    if any(_mentions_plate(note) and not equivalent_plate_spelling(note, plate)
           and not only_transliterated_plate_alternatives(note, plate)
           for note in (*draft.uncertainties, *draft.review_notes)):
        return None
    return plate


async def photo_header_needs_reread(session: AsyncSession, draft: Draft) -> bool:
    first = draft.photo_header_first
    if first is None:
        return False
    if (not validated_plate(draft.plate) or first.vin and not normalize_order_vin(first.vin)
            or first.uncertain_positions or draft.mileage is None):
        return True
    checked, evidence = await _photo_vehicle_checks(session, draft)
    if len(evidence.vin_plates) == 1 and draft.plate not in evidence.vin_plates:
        # A known VIN under another registration is a reason to double-check the photo.
        return True
    return bool(checked.photo_identity_issue and checked.photo_identity_issue != _EMPTY_PHOTO_CATALOGUE or (
        checked.photo_mileage_basis and draft.mileage < checked.photo_mileage_basis.mileage
    ))


async def reconcile_photo_header(session: AsyncSession, draft: Draft, crop: PhotoHeaderReading) -> Draft:
    """Compare the crop with the first reading and keep independent mileage evidence."""
    draft = draft.model_copy(update={"photo_header_crop": crop})
    plate = _confident_photo_plate(draft)
    fleet = await _fleet_cards(session, plate) if plate else []
    if len(fleet) != 1 or not card_code(fleet[0].code):
        draft = await _reconcile_ambiguous_photo_header(session, draft, crop)
    if crop.customer and not draft.source_customer:
        draft = draft.model_copy(update={"source_customer": crop.customer.strip() or None})
    crop_mileage = re.fullmatch(r"\s*([0-9][0-9\s]*)\s*(?:км)?\s*", crop.mileage or "", re.IGNORECASE)
    if crop_mileage and 0 < (repeat_km := int("".join(crop_mileage[1].split()))) != draft.mileage:
        note = f"Пробег на фото прочитан по-разному ({draft.mileage or 'пусто'} и {repeat_km} км)."
        draft = draft.model_copy(update={"photo_mileage_issue": note})
    return draft


async def _reconcile_ambiguous_photo_header(session: AsyncSession, draft: Draft, crop: PhotoHeaderReading) -> Draft:
    """Choose a changed registration only when the VIN independently proves it."""
    first = draft.photo_header_first
    assert first is not None
    equivalent_crop_plate = draft.photo_crop_plate_with_equivalent_letter
    if equivalent_crop_plate:
        # A specific crop reading can explain the generic warning, but cannot override a real alternative.
        notes = (*first.uncertain_positions, *draft.uncertainties, *draft.review_notes)
        if any(note != _GENERIC_PLATE_WARNING and _mentions_plate(note)
               and not equivalent_plate_spelling(note, equivalent_crop_plate) for note in notes):
            equivalent_crop_plate = None
    plate = validated_plate(crop.plate) or equivalent_crop_plate
    primary_plate = validated_plate(draft.plate)
    primary_vin = normalize_order_vin(draft.vin)
    if (primary_plate and primary_vin and not equivalent_crop_plate and draft.photo_plate_reading
            and (draft.photo_plate_reading.alternatives or draft.photo_plate_reading.low_confidence and (
                draft.editor_plate_readings != "complete" or crop.uncertain_positions
                or not all(_plate_only_notice(n, primary_plate) for n in first.uncertain_positions)
            ))):
        # Do not manufacture a clean second reading from a blank VIN or ignore a competing value.
        return draft.model_copy(update={"photo_identity_issue": _UNCERTAIN_PHOTO_HEADER_PLATE})
    # An empty visible VIN can't be supplied by either the fleet or a secondary guess.
    vin = (normalize_order_vin(crop.vin) or primary_vin) if first.vin else None
    primary_match = primary_plate and primary_vin and await _photo_plate_history_match(
        session, (primary_plate,), primary_vin,
    )
    match = plate and vin and await _photo_plate_history_match(session, (plate,), vin)
    vin_history = None
    if not vin and plate and plate == primary_plate == validated_plate(first.plate) and draft.source_date:
        candidates = []
        for candidate in duplicate_vin_readings(first.vin, crop.vin):
            candidate_match = await _photo_plate_history_match(session, (plate,), candidate)
            if candidate_match and (history := await photo_vin_before(session, plate, candidate, draft.source_date)):
                candidates.append((candidate, candidate_match, history))
        if len(candidates) == 1:
            vin, match, vin_history = candidates[0]
    changes_identity = (plate, vin) != (primary_plate, primary_vin)
    has_header_warning = any(PHOTO_HEADER_NOTICE.match(warning) for warning in draft.uncertainties)
    if match and (not primary_match or primary_match == match):
        if changes_identity or has_header_warning or equivalent_crop_plate:
            resolved = [warning for warning in draft.uncertainties
                        if PHOTO_HEADER_NOTICE.match(warning) and not _SUBSTANTIVE_OTHER_FIELD.search(warning)]
            plate_raw = draft.plate_raw if equivalent_crop_plate else crop.plate
            identity_issue = draft.photo_identity_issue
            if equivalent_crop_plate and identity_issue == _UNCERTAIN_PHOTO_HEADER_PLATE:
                identity_issue = None
            draft = draft.model_copy(update={
                "plate_raw": plate_raw, "plate": plate, "vin": vin,
                "photo_identity_issue": identity_issue,
                "photo_plate_match": PhotoPlateMatch(
                    plate_raw=plate_raw, plate=plate, vin=vin, card_code=match[1], certificate=match[2],
                    resolved_warnings=resolved, basis="header",
                    vin_history=vin_history,
                ),
                "uncertainties": [warning for warning in draft.uncertainties if warning not in resolved],
            })
    elif (
        changes_identity and (plate and plate != primary_plate or vin and primary_vin and vin != primary_vin)
        or first.vin and not primary_vin
    ):
        draft = draft.model_copy(update={"photo_identity_issue": _PHOTO_HEADER_MISMATCH})
    return draft


async def _photo_vehicle_checks(session: AsyncSession, draft: Draft) -> tuple[Draft, PhotoVehicleEvidence]:
    """Keep the original reading and compute current vehicle and mileage checks."""
    plate, vin = validated_plate(draft.plate), normalize_order_vin(draft.vin)
    evidence = await photo_vehicle_evidence(session, plate, vin)
    proof = draft.photo_plate_match
    identity_issue = draft.photo_identity_issue
    readings = tuple(reading for reading in (draft.photo_header_first, draft.photo_header_crop) if reading)
    if plate and any(plate_alphabet_review_only(note, plate)
                     for reading in readings for note in reading.uncertain_positions):
        # The alphabet correction is not a new identity proof. In particular,
        # don't let it clear a disagreement between the VIN readings or with 1C.
        read_vins = {reading.vin.strip().upper() for reading in readings if reading.vin and reading.vin.strip()}
        if evidence.conflicts(plate, vin) or len(read_vins | ({vin} if vin else set())) > 1:
            return draft.model_copy(update={"photo_identity_issue": _PHOTO_VIN_CONFLICT,
                                            "photo_plate_match": None, "vehicle_ref": None}), evidence
    plate_identifies_vehicle = bool(_confident_photo_plate(draft) and len(evidence.cards) == 1 and evidence.cards[0])
    uncertainties = draft.uncertainties
    if plate_identifies_vehicle:
        if identity_issue == _STALE_PHOTO_HEADER_MATCH:
            proof = None
        if identity_issue in (_STALE_PHOTO_HEADER_MATCH, _PHOTO_HEADER_MISMATCH, _PHOTO_VIN_CONFLICT,
                              _EMPTY_PHOTO_CATALOGUE, _UNCERTAIN_PHOTO_HEADER_PLATE, _EXACT_PHOTO_CARD_UNAVAILABLE):
            identity_issue = None
        uncertainties = [note for note in uncertainties if not _vin_only_notice(note)]
    elif proof and proof.basis == "exact":
        identity_issue = _EXACT_PHOTO_CARD_UNAVAILABLE
    elif evidence.conflicts(plate, vin):
        identity_issue = _PHOTO_VIN_CONFLICT
    elif evidence.empty_authoritative_catalogue:
        identity_issue = _EMPTY_PHOTO_CATALOGUE
    elif identity_issue == _EMPTY_PHOTO_CATALOGUE:
        identity_issue = None
    if not proof and not identity_issue and plate and (
        draft.needs_photo_plate_recovery
        or draft.photo_plate_reading and draft.photo_plate_reading.low_confidence
        or any(reading and validated_plate(reading.plate) in (None, plate) and _header_plate_uncertain(reading, plate)
               for reading in (draft.photo_header_first, draft.photo_header_crop))
    ):
        identity_issue = _UNCERTAIN_PHOTO_HEADER_PLATE
    if proof and proof.basis == "header" and proof.card_code not in evidence.cards:
        identity_issue = _STALE_PHOTO_HEADER_MATCH
    basis = None
    if (not identity_issue and plate and draft.source_date and len(evidence.cards) == 1 and evidence.cards[0]
            and (plate_identifies_vehicle or unambiguous_plate(draft))):
        certificate = None
        history_vin = vin
        if plate_identifies_vehicle:
            fleet = await _fleet_cards(session, plate)
            if len(fleet) == 1 and card_code(fleet[0].code) == evidence.cards[0]:
                certificate = await _fleet_card_certificate(session, plate, fleet[0])
            if evidence.conflicts(plate, vin):
                history_vin = None
        elif not history_vin and len(evidence.plate_vins) == 1:
            history_vin = next(iter(evidence.plate_vins))
        basis = await photo_mileage_before(session, plate, history_vin, evidence.cards[0], draft.source_date,
                                          certificate=certificate)
    confirmation = draft.photo_mileage_confirmation
    if confirmation and (confirmation.basis, confirmation.source_date, confirmation.plate, confirmation.vin,
                         confirmation.mileage) != (basis, draft.source_date, plate, vin, draft.mileage):
        confirmation = None
    changes = {
        "photo_identity_issue": identity_issue,
        "photo_plate_match": proof,
        "uncertainties": uncertainties,
        "photo_mileage_basis": basis,
        "photo_mileage_confirmation": confirmation,
    }
    if any(getattr(draft, key) != value for key, value in changes.items()):
        draft = draft.model_copy(update=changes)
    return draft, evidence


async def _vehicle(session: AsyncSession, draft: Draft, *, verify_plate: bool = True) -> _Vehicle:
    if photo_vehicle_needs_confirmation(draft):
        return _Vehicle()
    photo_ocr = draft.ocr_engine.startswith(_PHOTO_OCR)
    plate = validated_plate(draft.plate)
    vin = source_vin(draft.vin)
    reported = model_key(draft.model)
    if not plate:
        return _Vehicle(vin=vin, model=reported if vin else "")
    if verify_plate and not unambiguous_plate(without_transliterated_plate_alternatives(draft)):
        return _Vehicle(vin=vin)
    fleet = await _fleet_cards(session, plate)
    if len(fleet) > 1:
        return _Vehicle(vin=vin)
    proof = draft.photo_plate_match
    if proof and (not fleet or card_code(fleet[0].code) != proof.card_code):
        return _Vehicle(vin=vin)
    plate_card_authoritative = bool(fleet and photo_ocr and draft.photo_header_first and _confident_photo_plate(draft)
                                    and (not proof or proof.basis == "exact"))
    if plate_card_authoritative:
        # A confidently read registration identifies the card. The OCR VIN is not an oil answer anchor.
        vin = None
    cards = list(await session.scalars(select(OilVehicleRow).where(OilVehicleRow.plate == plate)))
    if cards and not fleet and (await session.get(ServiceMeta, CURRENT_FLEET_CATALOGUE)
                                or await session.get(ServiceMeta, _FLEET_CATALOGUE_SYNC)):
        # The oil import upserts rows and may retain cars absent from the complete fleet snapshot.
        return _Vehicle(vin=vin)
    if not fleet and len(cards) > 1:
        return _Vehicle(vin=vin)
    if not fleet and not cards:
        return _Vehicle(plate=plate, vin=vin, model=reported)
    code = card_code(fleet[0].code if fleet else cards[0].code)
    if not code:
        return _Vehicle(vin=vin)
    matching = [row for row in cards if card_code(row.code) == code]
    ancillary = matching[0] if len(matching) == 1 else None
    official = fleet[0].model.strip() if fleet else ""
    active_card = bool(fleet and isinstance(fleet[0], CurrentFleetVehicleRow))
    certificate = None
    if fleet:
        certificate = (fleet[0].registration_certificate if active_card
                       else vehicle_display_certificate(plate, fleet[0].registration))
    if ancillary and fleet:
        ancillary_certificate = ancillary.registration_certificate.strip()
        if (not official or not await _same_model(session, official, ancillary.model)
                or (certificate and ancillary_certificate and certificate != ancillary_certificate)):
            ancillary = None
    card_model = official or (ancillary.model.strip() if ancillary else "")
    same_model = bool(reported and card_model and await _same_model(session, reported, card_model))
    if reported and card_model and not same_model and not (official and photo_ocr and verify_plate):
        return _Vehicle(conflicting_card_model=card_model)
    if ancillary and not certificate and not active_card:
        certificate = ancillary.registration_certificate.strip() or None
    if (proof and (proof.basis != "exact" or proof.certificate)
            and proof.certificate != (certificate if _CERTIFICATE.fullmatch(certificate or "") else None)):
        return _Vehicle(vin=vin)
    model = model_key(card_model) if fleet else model_key(card_model) or reported
    gearbox = gearbox_key(ancillary.gearbox) if ancillary else ""
    confirmed_configuration = bool(gearbox and ancillary and " " in model
                                   and model_key(ancillary.model) == model and (not reported or same_model))
    return _Vehicle(plate, vin, code, certificate, model,
                    gearbox, confirmed_card_model=same_model, confirmed_configuration=confirmed_configuration,
                    plate_card_authoritative=plate_card_authoritative)


async def refresh_pdf_mileage(session: AsyncSession, draft: Draft) -> Draft:
    """Check a supplier reading against a prior repair, without replacing the printed value."""
    if not draft.is_supplier_pdf or draft.order_history_base != "Alpha":
        return draft
    basis = None
    if draft.source_date and (plate := unambiguous_plate(draft)):
        cards = await _fleet_cards(session, plate)
        if len(cards) == 1 and (code := card_code(cards[0].code)):
            basis = await photo_mileage_before(
                session, plate, normalize_order_vin(draft.vin), code, draft.source_date,
                certificate=await _fleet_card_certificate(session, plate, cards[0]), minimum_mileage=2,
            )
    if basis != draft.photo_mileage_basis:
        return draft.model_copy(update={"photo_mileage_basis": basis})
    return draft


def apply_pdf_mileage_adjustment(draft: Draft) -> Draft:
    """Apply an estimate once at intake, not when a job is retried or a draft is read."""
    if not draft.is_demo_service_pdf or not (basis := draft.photo_mileage_basis):
        return draft
    if draft.mileage is not None and draft.mileage != 1 and draft.mileage >= basis.mileage:
        return draft
    adjustment = PdfMileageAdjustment(source_mileage=draft.mileage, basis=basis)
    return draft.model_copy(update={"mileage": adjustment.mileage, "pdf_mileage_adjustment": adjustment})


async def normalize_fleet_vehicle(session: AsyncSession, draft: Draft, *, photo: bool) -> Draft:
    """Use the official name for a full, unambiguous plate in the fleet catalogue."""
    if photo:
        draft = normalize_vehicle_ocr_warnings(draft)
        if not draft.photo_plate_match and draft.photo_crop_plate_with_equivalent_letter:
            draft = await _reconcile_ambiguous_photo_header(session, draft, draft.photo_header_crop)
        draft = await _reconcile_photo_plate(session, draft)
        if draft.photo_header_first or draft.photo_plate_match and draft.photo_plate_match.basis == "exact":
            draft, _ = await _photo_vehicle_checks(session, draft)
    else:
        draft = await refresh_pdf_mileage(session, draft)
    corrected = without_transliterated_plate_alternatives(draft) if photo else draft
    plate = unambiguous_plate(corrected)
    if plate:
        fleet = await _fleet_cards(session, plate)
        proof = draft.photo_plate_match
        if proof and proof.basis == "exact" and len(fleet) == 1 and not fleet[0].model.strip():
            return draft.model_copy(update={"photo_identity_issue": _EXACT_PHOTO_CARD_UNAVAILABLE})
        if (len(fleet) == 1 and (code := card_code(fleet[0].code))
                and (not proof or proof.basis == "exact" or proof.card_code == code) and (model := fleet[0].model.strip())):
            updates: dict[str, str | PhotoPlateMatch | None] = {}
            if model != corrected.model:
                updates["model"] = model
            if photo and corrected.service_oil_card_model is not None:
                updates["service_oil_card_model"] = None
            if (photo and corrected.photo_header_first and corrected.ocr_engine.startswith(_PHOTO_OCR) and corrected.plate_raw
                    and _confident_photo_plate(corrected) and (not proof or proof.basis == "exact")):
                exact_match = PhotoPlateMatch(
                    plate_raw=corrected.plate_raw, plate=plate, card_code=code, resolved_warnings=[], basis="exact",
                    certificate=await _fleet_card_certificate(session, plate, fleet[0]),
                )
                if exact_match != proof:
                    updates["photo_plate_match"] = exact_match
            return corrected.model_copy(update=updates) if updates else corrected
    if not photo or not draft.ocr_engine.startswith(_PHOTO_OCR):
        return draft
    model = draft.model or ""
    spelling = correct_ocr_vaz_make(model) if recognized_plate(draft.plate_raw) == draft.plate else model
    if corrected is draft and spelling == model:
        return draft
    # Legacy spelling cleanup can remove a redundant reading while keeping a distinct alternative.
    vehicle = await _vehicle(session, draft, verify_plate=False)
    if not vehicle.card or not vehicle.confirmed_card_model:
        return draft
    return corrected if spelling == model else corrected.model_copy(update={"model": spelling})


async def photo_plate_still_current(session: AsyncSession, draft: Draft) -> bool:
    if draft.photo_plate_match is None and draft.photo_header_first is None:
        return True
    if draft.photo_plate_match and not draft.has_matching_photo_plate_proof:
        return False
    verified = await normalize_fleet_vehicle(session, draft, photo=True)
    match_still_current = verified.photo_plate_match == draft.photo_plate_match
    if not draft.photo_plate_match and _confident_photo_plate(draft):
        # Older reviewed photos did not save a separate proof for a full registration.
        match_still_current = bool(verified.photo_plate_match and verified.photo_plate_match.basis == "exact")
    return (not verified.photo_identity_issue and not (
        verified.photo_mileage_basis and (verified.mileage is None or verified.mileage < verified.photo_mileage_basis.mileage)
        and not (verified.photo_mileage_confirmation
                 and has_mileage_explanation(verified.photo_mileage_confirmation.reason))
    ) and match_still_current and verified.model == draft.model)


async def conflicting_oil_card_model(session: AsyncSession, draft: Draft) -> str | None:
    return (await _vehicle(session, draft)).conflicting_card_model


async def _answer(session: AsyncSession, vehicle: _Vehicle, kind: OilKind
                  ) -> tuple[VehicleOilAnswerRow | None, Literal["known", "unbound", "ambiguous", "missing"]]:
    """Read a saved answer, distinguishing a known identity from a plate awaiting confirmation."""
    if not vehicle.key:
        return None, "ambiguous"
    identifiers = [VehicleOilAnswerRow.vehicle_key == vehicle.key]
    anchors = {"plate": vehicle.plate, "vin": vehicle.vin, "card": vehicle.card}
    for key, value in anchors.items():
        if value:
            identifiers.append(getattr(VehicleOilAnswerRow, key) == value)
    rows = await session.scalars(select(VehicleOilAnswerRow).where(
        VehicleOilAnswerRow.kind == kind, or_(*identifiers)).execution_options(populate_existing=True))
    confirmed, by_plate = [], []
    for row in rows:
        if vehicle.plate_card_authoritative and row.vin and not row.card:
            continue
        if row.vin and vehicle.vin and row.vin != vehicle.vin:
            continue
        if row.card and vehicle.card and row.card != vehicle.card:
            continue
        if row.certificate and vehicle.certificate and row.certificate != vehicle.certificate:
            continue
        if row.card and not vehicle.card and not (vehicle.vin and vehicle.vin == row.vin):
            continue
        if row.model_key and vehicle.model and not await _same_model(session, row.model_key, vehicle.model):
            continue
        if (vehicle.vin and vehicle.vin == row.vin) or (vehicle.card and vehicle.card == row.card):
            confirmed.append(row)
        else:
            by_plate.append(row)
    matches = confirmed or by_plate
    if not matches:
        return None, "missing"
    if len(matches) > 1:
        return None, "ambiguous"
    if not confirmed and (vehicle.vin or vehicle.card):
        return matches[0], "unbound"
    return matches[0], "known"


def _spec(row: VehicleOilAnswerRow) -> OilSpec:
    return OilSpec(row.name, Decimal(row.litres))


async def _bind(session: AsyncSession, answer: VehicleOilAnswerRow, vehicle: _Vehicle) -> bool:
    # Called only for an employee-confirmed answer or the vehicle-card import. Compare
    # the entire observed identity so two competing confirmations cannot merge anchors.
    anchors = dict(plate=vehicle.plate, vin=vehicle.vin, card=vehicle.card,
                   certificate=vehicle.certificate, model_key=vehicle.model)
    additions = {key: value for key, value in anchors.items()
                 if value and not getattr(answer, key)}
    if additions:
        changed = await session.execute(update(VehicleOilAnswerRow).where(
            VehicleOilAnswerRow.vehicle_key == answer.vehicle_key, VehicleOilAnswerRow.kind == answer.kind,
            *(getattr(VehicleOilAnswerRow, key) == getattr(answer, key) for key in anchors)
        ).values(**additions))
        return bool(changed.rowcount)
    return True


async def bind_imported_card(session: AsyncSession, plate: str, kind: OilKind) -> None:
    vehicle = await _vehicle(session, Draft(plate=plate))
    if not vehicle.card or not vehicle.model:
        return
    row, status = await _answer(session, vehicle, kind)
    # The export supplies no VIN. Require independent model and plate agreement,
    # preserve all earlier VIN/card/STS values, and leave plate-only replies for staff.
    if (row and status == "unbound" and row.plate == vehicle.plate and row.model_key
            and await _same_model(session, row.model_key, vehicle.model)):
        await _bind(session, row, vehicle)


async def lookup_oil(session: AsyncSession, draft: Draft, kind: OilKind) -> OilSpec | None:
    if kind not in ("engine", "gearbox"):
        raise ValueError("Неизвестный вид ТО")
    vehicle = await _vehicle(session, draft)
    answer, status = await _answer(session, vehicle, kind)
    if status not in {"known", "missing"}:
        return None
    if status == "known" and not vehicle.confirmed_configuration:
        return _spec(answer)
    standard = await _model_oil(session, vehicle, kind, repair_date=draft.source_date, apply_import_dates=False)
    if status == "known" and not (standard and standard.recency):
        return _spec(answer)
    return standard.spec if standard else None


def oil_standard_date_key(model: str, gearbox: str, kind: OilKind) -> str:
    key = f"{model_key(model)}\n{gearbox}\n{kind}"
    return "oil.standard:" + sha256(key.encode()).hexdigest()


def oil_standard_confirmation_key(model: str, gearbox: str, kind: OilKind) -> str:
    return oil_standard_date_key(model, gearbox, kind).replace("oil.standard:", "oil.confirmed:", 1)


def _standard_values(row: OilStandardRow, kind: OilKind) -> tuple[str | None, str | None]:
    return (row.engine_oil, row.engine_litres) if kind == "engine" else (row.gearbox_oil, row.gearbox_litres)


async def oil_standard_confirmation(session: AsyncSession, row: OilStandardRow, kind: OilKind) -> dict | None:
    meta = await session.get(ServiceMeta, oil_standard_confirmation_key(row.model_key, row.gearbox, kind))
    if meta is not None:
        value = loads(meta.value)
        name, litres = _standard_values(row, kind)
        if (name and litres and value.get("name") == name and value.get("litres")
                and Decimal(value["litres"]) == Decimal(litres)):
            return value
    return None


async def _model_oil(
    session: AsyncSession, vehicle: _Vehicle, kind: OilKind, *, repair_date: date | None = None,
    apply_import_dates: bool = True,
) -> _OilChoice | None:
    if not vehicle.model:
        return None
    # Older imports can store the same model under a different make spelling.
    standards = [row for row in await session.scalars(select(OilStandardRow))
                 if model_key(row.model_key) == vehicle.model]
    if kind == "engine":
        # A gearbox confirmation can create the exact row before an engine
        # standard exists. Its empty engine fields are not an engine rule.
        standards = [row for row in standards if any(_standard_values(row, kind))
                     or not await oil_standard_confirmation(session, row, "gearbox")]
    if vehicle.gearbox:
        exact = [row for row in standards if row.gearbox == vehicle.gearbox]
        standards = exact if kind == "gearbox" else exact or [row for row in standards if not row.gearbox]
    elif kind == "gearbox":
        return None
    else:
        # A legacy, model-wide recommendation can still be established by the
        # imported rules. A confirmation for one gearbox supplies no such evidence.
        if any([await oil_standard_confirmation(session, row, kind) for row in standards if row.gearbox]):
            standards = [row for row in standards if not row.gearbox]
    options = set()
    confirmed_options: dict[OilSpec, tuple[date, datetime]] = {}
    for row in standards:
        confirmation = await oil_standard_confirmation(session, row, kind)
        if confirmation and not vehicle.confirmed_configuration:
            continue
        applies_on = None
        if confirmation or (repair_date and apply_import_dates):
            handle = await session.get(ServiceMeta, oil_standard_date_key(row.model_key, row.gearbox, kind))
            if handle is not None:
                applies_on = date.fromisoformat(handle.value)
                if repair_date and applies_on > repair_date:
                    return None
        name, litres = _standard_values(row, kind)
        if not name or not litres:
            return None
        if confirmation and applies_on:
            spec = OilSpec(name, Decimal(litres), confirmation.get("catalog_id"), confirmation.get("article"))
            confirmed_at = datetime.fromisoformat(confirmation["confirmed_at"])
            confirmed_options[spec] = applies_on, confirmed_at
        else:
            options.add(OilSpec(name, Decimal(litres)))
    if confirmed_options:
        if len(confirmed_options) != 1:
            return None
        spec, recency = confirmed_options.popitem()
        return _OilChoice(spec, recency)
    return _OilChoice(options.pop()) if len(options) == 1 else None


def _oil_scope(vehicle: _Vehicle, kind: OilKind) -> str | None:
    if not vehicle.key or not (vehicle.card or vehicle.vin) or not vehicle.model:
        return None
    key = f"{vehicle.key}\n{vehicle.model}\n{vehicle.gearbox if kind == 'gearbox' else ''}\n{kind}"
    return sha256(key.encode()).hexdigest()[:36]


async def order_oil_scope(session: AsyncSession, draft: Draft, kind: OilKind) -> str | None:
    return _oil_scope(await _vehicle(session, draft), kind)


async def oil_confirmation_context(session: AsyncSession, draft: Draft, kind: OilKind) -> tuple[str | None, str]:
    """Return the existing prompt scope and the gearbox verified on that same vehicle."""
    vehicle = await _vehicle(session, draft)
    scope = _oil_scope(vehicle, kind)
    if vehicle.confirmed_configuration:
        return f"{scope}\n{vehicle.gearbox}", vehicle.gearbox
    return (scope if requires_catalog_oil(draft) else None), ""


async def oil_confirmation_scope(session: AsyncSession, draft: Draft, kind: OilKind) -> str | None:
    scope, _ = await oil_confirmation_context(session, draft, kind)
    return scope


def requires_catalog_oil(draft: Draft) -> bool:
    return bool((draft.source_date or draft.source_number) and draft.ocr_engine != "manual"
                and not draft.is_supplier_pdf)


_OIL_CONFIRMED = "stock_oil_confirmed"
_MOSCOW = ZoneInfo("Europe/Moscow")


async def remember_model_oil(
    session: AsyncSession, draft: Draft, kind: OilKind, spec: OilSpec, *,
    owner: int | None = None, draft_id: str | None = None, source: str = "telegram",
) -> bool:
    """Publish an explicit confirmation for the exact configuration in the caller's transaction."""
    if kind not in ("engine", "gearbox"):
        raise ValueError("Неизвестный вид ТО")
    vehicle = await _vehicle(session, draft)
    if not vehicle.confirmed_configuration:
        return False
    make, _, model = vehicle.model.partition(" ")
    previous_rows = [item for item in await session.scalars(select(OilStandardRow).where(
        OilStandardRow.gearbox == vehicle.gearbox,
    )) if model_key(item.model_key) == vehicle.model]
    # Keep a unique older spelling in place. The metadata uses the canonical key
    # either way, and adding a duplicate could hide the other kind's imported value.
    stored_model_key = previous_rows[0].model_key if len(previous_rows) == 1 else vehicle.model
    key = stored_model_key, vehicle.gearbox
    # Lock the shared pair, then update just one kind. Different owners can
    # confirm either kind independently and at the same time.
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(insert(OilStandardRow).values(model_key=key[0], gearbox=key[1], make=make, model=model)
                          .on_conflict_do_nothing(index_elements=["model_key", "gearbox"]))
    row = await session.get(OilStandardRow, key, with_for_update=True, populate_existing=True)
    assert row is not None
    previous_date = await session.get(ServiceMeta, oil_standard_date_key(*key, kind), populate_existing=True)
    existing = [_standard_values(item, kind) for item in ([row] + previous_rows)]
    has_existing_oil = any(name or litres for name, litres in existing)
    if has_existing_oil:
        confirmation = await oil_standard_confirmation(session, row, kind)
        if confirmation:
            if (confirmation["name"] == spec.name and Decimal(confirmation["litres"]) == spec.litres
                    and (not spec.article or spec.article == confirmation.get("article"))
                    and (not spec.catalog_id or confirmation.get("catalog_id"))):
                return False
            as_of = datetime.fromisoformat(confirmation["confirmed_at"]).astimezone(_MOSCOW).date()
            if confirmation.get("repair_date"):
                as_of = max(as_of, date.fromisoformat(confirmation["repair_date"]))
        else:
            if any(name == spec.name and litres and Decimal(litres) == spec.litres for name, litres in existing):
                return False
            as_of = date.fromisoformat(previous_date.value) if previous_date else date.min
        if draft.source_date is None or draft.source_date <= as_of:
            return False
    confirmed_at = datetime.now(UTC)
    today = confirmed_at.astimezone(_MOSCOW).date()
    active_after = max(today, draft.source_date or today)
    litres = format(spec.litres, "f")
    setattr(row, f"{kind}_oil", spec.name)
    setattr(row, f"{kind}_litres", litres)
    await session.merge(ServiceMeta(key=oil_standard_date_key(*key, kind), value=active_after.isoformat()))
    confirmation = {
        "source": source, "name": spec.name, "litres": litres, "catalog_id": spec.catalog_id,
        "article": spec.article, "repair_date": draft.source_date.isoformat() if draft.source_date else None,
        "confirmed_at": confirmed_at.isoformat(), "owner": owner, "draft_id": draft_id,
    }
    if kind == "engine":
        # A previous dated standard can survive an import that clears its oil fields.
        confirmation["initial_standard"] = not has_existing_oil and previous_date is None
    await session.merge(ServiceMeta(key=oil_standard_confirmation_key(*key, kind),
                                    value=dumps(confirmation, ensure_ascii=False)))
    return True


async def remember_stock_oil(
    session: AsyncSession, draft: Draft, kind: OilKind, spec: OilSpec, *, owner: int, draft_id: str,
) -> None:
    """Keep independent dated choices so an oil change cannot rewrite older orders."""
    if not (draft.source_date and spec.catalog_id and spec.vehicle_scope):
        return
    session.add(AuditEvent(
        id=str(uuid4()), actor_id=owner, action=_OIL_CONFIRMED, object_type="vehicle_oil",
        object_id=spec.vehicle_scope, created_at=datetime.now(UTC),
        details={"draft_id": draft_id, "repair_date": draft.source_date.isoformat(), "kind": kind,
                 "name": spec.name, "catalog_id": spec.catalog_id, "article": spec.article,
                 "unit": "л", "litres": format(spec.litres, "f")},
    ))


async def _prior_stock_oil(session: AsyncSession, scope: str, repair_date: date) -> _OilChoice | None:
    events = await session.scalars(
        select(AuditEvent).where(AuditEvent.object_type == "vehicle_oil", AuditEvent.object_id == scope,
                                 AuditEvent.action == _OIL_CONFIRMED)
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
    )
    latest = None
    for event in events:
        confirmed = event.created_at
        if confirmed.tzinfo is None:
            confirmed = confirmed.replace(tzinfo=UTC)
        if confirmed.astimezone(_MOSCOW).date() >= repair_date:
            continue
        value = event.details
        effective = date.fromisoformat(value["repair_date"])
        if value["unit"] != "л" or effective >= repair_date:
            continue
        if latest is None or effective > latest[0]:
            latest = effective, confirmed, value
    if latest is None:
        return None
    effective, confirmed, value = latest
    spec = OilSpec(value["name"], Decimal(value["litres"]), value["catalog_id"], value["article"], scope)
    return _OilChoice(spec, (effective, confirmed))


async def _previous_oil_document(session: AsyncSession, vehicle: _Vehicle, kind: OilKind,
                                 repair_date: date, catalog) -> OilSpec | None:
    """Offer the most recent verified print-form consumption for this card."""
    from zakaz.oil_stock import resolve_oil_product
    from zakaz.one_c_pdf import _verify_pdf
    from zakaz.onec_snapshot import OneCSnapshot
    from zakaz.service_oils import _mentions

    if not (catalog and vehicle.plate and vehicle.card and vehicle.certificate and vehicle.confirmed_card_model):
        return None
    eligible = []
    rows = await session.scalars(select(FleetOrderRow).where(
        FleetOrderRow.plate == vehicle.plate, FleetOrderRow.pdf.is_not(None), FleetOrderRow.vin_conflict.is_(False),
    ))
    for row in rows:
        try:
            when = datetime.strptime(row.order_date.split()[0], "%d.%m.%Y").date()
            if when >= repair_date or (vehicle.vin and row.vin != vehicle.vin):
                continue
            doc = OneCSnapshot.model_validate(row.snapshot)
        except (ValueError, IndexError):
            continue
        order = OrderCandidate(row.number, row.order_date, row.plate)
        if (doc.source_identity_verified and order.matches_snapshot(doc)
                and model_key(doc.model) == vehicle.model
                and vehicle_display_certificate(row.plate, doc.vehicle_display) == vehicle.certificate):
            eligible.append((when, order, row.pdf, doc))
    for when, order, pdf, doc in sorted(eligible, key=lambda match: match[0], reverse=True):
        products = []
        for material in doc.materials:
            litres = material.quantity_actual
            if (not material.name or not litres or litres <= 0
                    or (material.unit or "").casefold().strip(". ") not in {"л", "литр"}):
                continue
            candidate = resolve_oil_product(catalog, kind, OilSpec(material.name, litres, article=material.article))
            if candidate:
                products.append((material.name, candidate))
        if len(products) != 1:
            continue
        label, product = products[0]
        try:
            text = await asyncio.to_thread(_verify_pdf, pdf, order)
        except ValueError:
            continue
        reasons = [line.partition(":")[2] for line in text.splitlines()
                   if line.casefold().strip().startswith("причина обращения:")]
        if len(reasons) != 1 or kind not in _mentions(reasons[0])[0]:
            continue
        pattern = re.compile(r"^\d+\s+" + re.escape(" ".join(label.split()))
                             + r"\s+(?:л\.?|литр)\s+(\d+(?:[.,]\d+)?)\s*$", re.I)
        verified = [Decimal(match[1].replace(",", ".")) for line in text.splitlines()
                    if (match := pattern.fullmatch(" ".join(line.split())))]
        if verified == [product.litres]:
            return replace(product, evidence_date=when)
    return None


def _gearbox_family(label: str) -> str:
    if label.startswith("ВАРИАТОР") or label == "CVT":
        return "ВАРИАТОР"
    if label.startswith("РОБОТ") or label in {"РКПП", "DSG", "DCT"}:
        return "РОБОТ"
    return label


async def _order_model_baseline(
    session: AsyncSession, vehicle: _Vehicle, scope: str, repair_date: date, catalog, kind: OilKind, draft: Draft,
) -> tuple[OilSpec, bool] | None:
    """Resolve the common stock item and volume, never a gearbox or a vehicle identity."""
    from zakaz.oil_stock import resolve_oil_product

    if not (catalog and vehicle.card and vehicle.confirmed_card_model and " " in vehicle.model):
        return None
    rules = [row for row in await session.scalars(select(OilStandardRow))
             if model_key(row.model_key) == vehicle.model]
    standards = [row for row in rules if any(_standard_values(row, kind))]
    if not standards:
        return None
    cards = [row for row in await session.scalars(select(OilVehicleRow)) if model_key(row.model) == vehicle.model]
    if vehicle.gearbox:
        if not vehicle.confirmed_configuration:
            return None
        standards = [row for row in standards if not row.gearbox or gearbox_key(row.gearbox) == vehicle.gearbox]
        required_gearboxes = {vehicle.gearbox}
    else:
        # A missing vehicle link is not a missing model standard. Check coverage
        # for known variants, including those with only the other unit populated.
        required_gearboxes = {gearbox_key(row.gearbox) for row in (*cards, *rules)} - {""}
    covered = {gearbox_key(row.gearbox) for row in standards}
    if "" not in covered and not required_gearboxes <= covered:
        return None
    if kind == "gearbox":
        from zakaz.service_oils import stated_gearboxes

        explicit = {_gearbox_family(box) for box in stated_gearboxes(draft)}
        if len(explicit) > 1 or ("" not in covered and not explicit <= {_gearbox_family(box) for box in covered}):
            return None

    candidates = set()
    needs_history = False
    for row in standards:
        confirmation = await oil_standard_confirmation(session, row, kind)
        effective = await session.get(ServiceMeta, oil_standard_date_key(row.model_key, row.gearbox, kind))
        if confirmation and not (confirmation.get("catalog_id") and confirmation.get("repair_date") and effective):
            return None
        if effective and repair_date < date.fromisoformat(effective.value):
            if not confirmation or kind != "engine":
                return None
            initial = confirmation.get("initial_standard")
            owner_standard = confirmation.get("source") == "owner_confirmed"
            if owner_standard and initial is None:
                # Legacy confirmation metadata did not record whether the model norm replaced an earlier one.
                needs_history = True
            elif initial is not True:
                return None
            elif not owner_standard and repair_date < date.fromisoformat(confirmation["repair_date"]):
                return None
        name, litres = _standard_values(row, kind)
        if not name or not litres:
            return None
        requested = OilSpec(name, Decimal(litres), article=(confirmation or {}).get("article"))
        spec = resolve_oil_product(catalog, kind, requested)
        if spec is None:
            return None
        candidates.add(spec)
    if len(candidates) != 1:
        return None
    spec = candidates.pop()
    if kind == "gearbox":
        return spec, False

    # A previous review can establish a different oil or volume for this model,
    # including a repair whose approval was recorded after the repair itself.
    scopes = {scope}
    corroborating_scopes = {scope}
    for card in cards:
        gearbox = gearbox_key(card.gearbox)
        if gearbox and gearbox not in required_gearboxes:
            continue
        code = card_code(card.code)
        for certificate in {None, card.registration_certificate.strip() or None}:
            card_scope = _oil_scope(_Vehicle(card=code, certificate=certificate, model=vehicle.model), "engine")
            if card_scope:
                scopes.add(card_scope)
                if gearbox in required_gearboxes:
                    corroborating_scopes.add(card_scope)
    reviews = await session.scalars(select(AuditEvent).where(
        AuditEvent.object_type == "vehicle_oil", AuditEvent.object_id.in_(scopes),
        AuditEvent.action == _OIL_CONFIRMED,
    ))
    for review in reviews:
        value = review.details
        if value.get("unit") != "л":
            continue
        recorded = resolve_oil_product(catalog, "engine", OilSpec(
            value["name"], Decimal(value["litres"]), article=value.get("article"),
        ))
        if recorded != spec:
            return None
        if review.object_id in corroborating_scopes and date.fromisoformat(value["repair_date"]) <= repair_date:
            needs_history = False
    return spec, needs_history


async def order_oil_options(
    session: AsyncSession, draft: Draft, kind: OilKind, catalog, *, include_document_hint: bool = True,
) -> tuple[OilSpec | None, OilSpec | None]:
    """Return a reusable stock selection and a candidate that needs a fresh reply."""
    from zakaz.oil_stock import resolve_oil_product, same_oil_class

    if not requires_catalog_oil(draft):
        known = await lookup_oil(session, draft, kind)
        return known, known
    vehicle = await _vehicle(session, draft)
    scope = _oil_scope(vehicle, kind)
    if not scope:
        return None, None
    repair_date = draft.source_date
    prior = await _prior_stock_oil(session, scope, repair_date) if repair_date else None
    use_model = bool(repair_date and not vehicle.gearbox and vehicle.card and vehicle.confirmed_card_model)
    choice = await _model_oil(session, vehicle, kind, repair_date=repair_date) if (
        not use_model and (vehicle.confirmed_configuration or not prior)
    ) else None
    standard = choice.spec if choice else None
    if prior and (not choice or not choice.recency or prior.recency >= choice.recency):
        selected = resolve_oil_product(catalog, kind, prior.spec)
        return selected, selected or replace(prior.spec, catalog_id=None)
    answer, status = await _answer(session, vehicle, kind)
    if answer and status == "known" and not (choice and choice.recency):
        historical_hint = _spec(answer)
        hint = resolve_oil_product(catalog, kind, historical_hint)
        if hint is None and standard and same_oil_class(historical_hint, standard):
            hint = resolve_oil_product(catalog, kind, replace(standard, litres=historical_hint.litres))
        return None, replace(hint or historical_hint, undated_vehicle_answer=True)
    if status not in {"known", "missing"} and not prior:
        return None, None
    if standard is None and (use_model or kind == "engine") and repair_date and status == "missing":
        candidate = await _order_model_baseline(session, vehicle, scope, repair_date, catalog, kind, draft)
        if candidate:
            baseline, needs_document = candidate
            document = await _previous_oil_document(session, vehicle, kind, repair_date, catalog)
            if document and (document.catalog_id, document.litres) != (baseline.catalog_id, baseline.litres):
                return None, document if include_document_hint else None
            if needs_document and not document:
                return None, None
            selected = replace(baseline, vehicle_scope=scope)
            return selected, selected
    selected = resolve_oil_product(catalog, kind, standard) if standard else None
    if selected:
        selected = replace(selected, vehicle_scope=scope)
    hint = selected or (replace(standard, catalog_id=None) if standard else None)
    if hint is None and include_document_hint and repair_date:
        hint = await _previous_oil_document(session, vehicle, kind, repair_date, catalog)
    return (selected if repair_date else None), hint


async def remember_oil(session: AsyncSession, draft: Draft, kind: OilKind, spec: OilSpec) -> bool:
    """Participate in the caller's transaction. A conflicting older prompt cannot overwrite data."""
    if kind not in ("engine", "gearbox"):
        raise ValueError("Неизвестный вид ТО")
    vehicle = await _vehicle(session, draft)
    if not vehicle.key:
        return False
    previous, status = await _answer(session, vehicle, kind)
    if status == "ambiguous":
        return False
    if previous and _spec(previous) == spec:
        return await _bind(session, previous, vehicle)
    if status == "known":
        return False
    # If the previous answer was attached only to a plate and the employee confirms
    # a different oil for a newly identified vehicle, keep the original answer intact.
    insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    row = {"vehicle_key": vehicle.key, "kind": kind, "name": spec.name.strip(),
           "litres": format(spec.litres, "f"), "plate": vehicle.plate, "vin": vehicle.vin,
           "card": vehicle.card, "certificate": vehicle.certificate, "model_key": vehicle.model or None}
    await session.execute(insert(VehicleOilAnswerRow).values(row).on_conflict_do_nothing(
        index_elements=["vehicle_key", "kind"]))
    saved, status = await _answer(session, vehicle, kind)
    return status == "known" and _spec(saved) == spec
