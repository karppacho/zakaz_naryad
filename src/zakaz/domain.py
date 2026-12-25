"""Serializable drafts and business rules, independent of Telegram and OCR."""
import re
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import BaseModel, Field, ValidationInfo, field_validator, model_validator

from zakaz.photo_reading import (
    PhotoHeaderReading,
    PhotoMileageBasis,
    PhotoMileageConfirmation,
    PhotoVINHistory,
    PhotoWorkReading,
)
from zakaz.repair_reason import engine_service_note

_PLATE_CHARS = str.maketrans("ABEKMHOPCTYX", "АВЕКМНОРСТУХ")
_PLATE_LETTERS = "АВЕКМНОРСТУХ"
_FULL_PLATE = re.compile(r"[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}")
_PHOTO_PLATE_MASK = re.compile(rf"[{_PLATE_LETTERS}?][0-9]{{3}}[{_PLATE_LETTERS}?]{{2}}[0-9]{{2,3}}")
OCR_PLATE_ALTERNATIVES_PREFIX = "Сверьте госномер: "
_PHOTO = r"на фото(?:графии)?"
_VIN_LABEL = rf"(?:vin(?: {_PHOTO}| в документе)?|{_PHOTO} vin)"
_VIN_READING = (
    r"(?:отсутствует|не (?:виден|найден|читается|прочитан(?: однозначно)?|удалось прочитать)"
    r"|не ?разборчив|виден частично|прочитан неуверенно"
    r"|читается (?:неуверенно|неоднозначно|частично)(?: и выглядит неполным)?)"
)
_VIN_OMISSION = r"(?:не (?:указан|заполнен)|(?:указан|оставлен) null|оставлен пустым|пропущен)"
_OPTIONAL_VIN_WARNING = re.compile(
    rf"{_VIN_LABEL} (?:{_VIN_READING}(?:[,;] (?:поэтому )?(?:vin )?{_VIN_OMISSION})?"
    rf"|{_VIN_OMISSION}(?:(?:, (?:так как|поскольку)|:| —) (?:vin )?{_VIN_READING})?)"
)
_PLATE_LABEL = rf"(?:госномер(?: {_PHOTO})?|{_PHOTO} госномер)"
_PLATE_SCRIPT_WARNING = re.compile(
    rf"{_PLATE_LABEL} (?:(?:может содержать|содержит) (?:кириллические|латинские) буквы"
    r"|записан (?:кириллицей(?: и латиницей)?|латиницей(?: и кириллицей)?))"
    r"(?:[,;.] (?:переписан как (?:видимый текст|на фото)|написание сохранено))?"
)
_PLATE_FIRST_LETTER_WARNING = re.compile(
    rf"{_PLATE_LABEL} (?:прочитан|читается) неуверенно: первая буква может быть (?:как )?"
    r"(?:латинская |кириллическая )?«([a-zа-я])»,? (?:так и|или) "
    r"(?:латинская |кириллическая )?«([a-zа-я])»"
)
_PLATE_EQUIVALENT_TOKEN_WARNING = re.compile(
    rf"{_PLATE_LABEL} может читаться как [«\"]?([a-zа-я0-9]+)[»\"]?[,;] "
    r"(?:в plate_alternatives не добавляю, так как альтернативное прочтение не меняет машину"
    r"|это тот же госномер|написание отличается только алфавитом)"
)
_PLATE_EQUIVALENT_SUFFIX_WARNING = re.compile(
    r"plate: символы после ([0-9]{3}) могут читаться как «([a-zа-я]{2})» или «([a-zа-я]{2})»"
)
_PHOTO_CROP_FIRST_LETTER = re.compile(r"plate: first character may be «([a-zа-я])» or «([a-zа-я])»")
_PLATE_ALPHABET_REVIEW = re.compile(
    r"госномер прочитан как ([a-zа-я0-9]+); буквы ([a-zа-я](?:, [a-zа-я])*) на фото "
    r"могут быть латинскими или кириллическими, нужна сверка"
)
_SERVICE_NOTE_WARNING = re.compile(
    r"В строке ТО ДВС trailing «([0-9]+|LAR|TNT|7P\.M)» после \(([^()]+)\) читается, "
    r"но неясно, является ли это отдельным артикулом или частью записи\.?",
    re.I,
)


def normalize_plate(value: str) -> str:
    return re.sub(r"[\s\-]", "", value.upper()).translate(_PLATE_CHARS)


def recognized_plate(raw: str | None) -> str | None:
    """Plate of the ordinary format read from a document, or None when it does not fit.

    A digit zero where the format needs a letter is read as the letter О, but only when the
    whole number then fits. Digits stay digits and the raw reading is never changed."""
    plate = normalize_plate(raw or "")
    if _FULL_PLATE.fullmatch(plate):
        return plate
    if len(plate) not in (8, 9):
        return None
    corrected = "".join("О" if index in (0, 4, 5) and char == "0" else char for index, char in enumerate(plate))
    return corrected if _FULL_PLATE.fullmatch(corrected) else None


def photo_plate_candidates(raw: str | None) -> tuple[str, ...]:
    """Complete one unknown letter, leaving all visible letters, digits and the region fixed."""
    mask = normalize_plate(raw or "")
    if mask.count("?") != 1 or not _PHOTO_PLATE_MASK.fullmatch(mask):
        return ()
    return tuple(mask.replace("?", letter) for letter in _PLATE_LETTERS)


def correct_ocr_vaz_make(label: str) -> str:
    """Correct a digit misread in the make at the start of a vehicle model."""
    return re.sub(r"^(\s*)[BВ][AА]3(?=\s|$)", r"\1ВАЗ", label, flags=re.IGNORECASE)


def normalize_vehicle_model(value: str | None) -> str:
    """Compare the full model and trim using the same make spelling as the fleet card."""
    name = " ".join(correct_ocr_vaz_make(value or "").upper().replace("Ё", "Е").split())
    return re.sub(r"^(?:(?:LADA|ЛАДА)\s*\(ВАЗ\)|VAZ|ВАЗ|ЛАДА)(?= |$)", "LADA", name)


def source_vin(value: str | None) -> str | None:
    candidate = (value or "").strip().upper()
    return candidate if re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", candidate) else None


def _plate_typography_only(note: str, plate: str) -> bool:
    """Recognize the old OCR's standalone comments about equivalent spellings."""
    if not _FULL_PLATE.fullmatch(plate):
        return False
    value = note.strip().lower().rstrip(".")
    spelling = re.fullmatch(
        r"госномер читается по фотографии как «(\w+)», возможна путаница в регистре букв"
        r"|госномер на фото читается в смешанном написании латиницей и кириллицей: (\w+)", value,
    )
    if spelling:
        return normalize_plate(spelling[1] or spelling[2]) == plate
    pair = re.fullmatch(
        r"госномер на фото читается не совсем уверенно: первая буква похожа "
        r"на латинскую ([a-z])/кириллическую ([а-я])", value,
    )
    return bool(pair and normalize_plate(pair[1]) == normalize_plate(pair[2]) == plate[0])


def plate_alphabet_review_only(note: str, plate: str) -> bool:
    """Recognize the legacy alphabet prompt without accepting any distinct reading."""
    match = _PLATE_ALPHABET_REVIEW.fullmatch(" ".join(note.casefold().split()).removesuffix("."))
    if not match or not _FULL_PLATE.fullmatch(plate) or normalize_plate(match[1]) != plate:
        return False
    letters = {char for char in plate if char in _PLATE_LETTERS}
    return all(normalize_plate(char) in letters for char in match[2].split(", "))


def equivalent_plate_spelling(note: str, plate: str) -> bool:
    """Recognize a comment whose alternatives spell the same plate."""
    if not _FULL_PLATE.fullmatch(plate):
        return False
    note = " ".join(note.casefold().split()).removesuffix(".")
    if _plate_typography_only(note, plate) or plate_alphabet_review_only(note, plate):
        return True
    if _PLATE_SCRIPT_WARNING.fullmatch(note):
        return True
    pair = _PLATE_FIRST_LETTER_WARNING.fullmatch(note)
    if pair:
        return normalize_plate(pair[1]) == normalize_plate(pair[2]) == plate[0]
    token = _PLATE_EQUIVALENT_TOKEN_WARNING.fullmatch(note)
    if token:
        return normalize_plate(token[1]) == plate
    suffix = _PLATE_EQUIVALENT_SUFFIX_WARNING.fullmatch(note)
    return bool(suffix and suffix[1] == plate[1:4] and normalize_plate(suffix[2]) == normalize_plate(suffix[3]) == plate[4:6])


class WorkLine(BaseModel):
    name: str
    reason_name: str | None = None
    quantity: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    list_price: Decimal | None = None
    discount: Decimal | None = None
    part_codes: list[str] = Field(default_factory=list)
    column_part_codes: list[str] = Field(default_factory=list)
    part_codes_reviewed: bool = False
    performed: bool = True
    included_in_other_work: bool = False
    one_c_name: str | None = None
    work_decision_revision: str | None = None
    local_billing_override: bool = False
    one_c_ref: str | None = None
    source_page: str | None = None
    photo_reading: PhotoWorkReading | None = None

    @field_validator("column_part_codes")
    @classmethod
    def declared_column_part_codes(cls, codes: list[str], info: ValidationInfo) -> list[str]:
        column_codes = {code.strip() for code in codes}
        return list(dict.fromkeys(code for code in info.data.get("part_codes", [])
                                  if code.strip() and code.strip() in column_codes))

    @property
    def is_paid(self) -> bool:
        return self.performed and not self.included_in_other_work and self.price is not None and self.price > 0

    @property
    def is_included_catalog_work(self) -> bool:
        return bool(self.performed and self.included_in_other_work and self.one_c_name
                    and self.quantity is not None and self.quantity > 0
                    and self.price is not None and self.price > 0 and self.amount is not None and self.amount > 0
                    and abs(self.quantity * self.price - self.amount) <= Decimal("0.01"))


class MaterialProposal(BaseModel):
    name: str
    article: str | None = None
    catalog_id: str | None = None
    one_c_ref: str | None = None
    quantity: Decimal | None = None
    unit: str | None = None
    quantity_confirmed_for_work: Decimal | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    pdf_discount: Decimal | None = None
    source: str = "document"
    source_work: int | None = None
    candidates: list[str] = Field(default_factory=list)
    photo_oil_kind: Literal["engine", "gearbox"] | None = None


def _unconfirmed_service_note_material(row: MaterialProposal) -> bool:
    return (
        row.source == "document; default_quantity_1" and row.name == f"Материал ({row.article})"
        and row.quantity == 1 and row.unit == "шт" and row.price is None and row.amount is None
        and not (row.catalog_id or row.one_c_ref or row.candidates or row.photo_oil_kind)
    )


class OrderOilAnswer(BaseModel):
    name: str
    litres: Decimal
    catalog_id: str | None = None
    article: str | None = None
    unit: Literal["л"] = "л"
    source_date: date | None = None
    vehicle_scope: str | None = None
    order_basis: str | None = None


class PhotoPlateReading(BaseModel):
    """Original OCR assessment, independent of the editable list of notices."""

    low_confidence: bool
    alternatives: list[str]


class PhotoPlateMatch(BaseModel):
    plate_raw: str
    plate: str
    vin: str | None = None
    card_code: str
    resolved_warnings: list[str]
    certificate: str | None = None
    basis: Literal["masked", "header", "exact"] = "masked"
    vin_history: PhotoVINHistory | None = None
    confirmed_by_editor: bool = False


class PdfMileageAdjustment(BaseModel):
    source_mileage: int | None
    basis: PhotoMileageBasis

    @property
    def mileage(self) -> int:
        return self.basis.mileage + 10_000


class Draft(BaseModel):
    source_number: str | None = None
    source_date: date | None = None
    source_contractor: str | None = None
    source_customer: str | None = None
    source_reason: str | None = None
    plate_raw: str | None = None
    plate: str | None = None
    photo_plate_match: PhotoPlateMatch | None = None
    photo_plate_reading: PhotoPlateReading | None = None
    photo_header_first: PhotoHeaderReading | None = None
    photo_header_crop: PhotoHeaderReading | None = None
    photo_identity_issue: str | None = None
    vin: str | None = None
    model: str | None = None
    mileage: int | None = None
    pdf_mileage_adjustment: PdfMileageAdjustment | None = None
    order_history_base: Literal["Alpha", "Beta", "unconfirmed"] = "Alpha"
    photo_mileage_basis: PhotoMileageBasis | None = None
    photo_mileage_issue: str | None = None
    photo_mileage_confirmation: PhotoMileageConfirmation | None = None
    vehicle_ref: str | None = None
    works: list[WorkLine] = Field(default_factory=list)
    materials: list[MaterialProposal] = Field(default_factory=list)
    photo_service_reason: str | None = None
    service_oil_vehicle: tuple[str, str, str] | None = None
    service_oil_pending: list[Literal["engine", "gearbox"]] = Field(default_factory=list)
    service_oil_card_model: str | None = None
    service_oil_answers: dict[Literal["engine", "gearbox"], OrderOilAnswer] = Field(default_factory=dict)
    service_oil_originals: dict[Literal["engine", "gearbox"], list[MaterialProposal]] = Field(default_factory=dict)
    total: Decimal | None = None
    # The printed total stays on the card. A confirmed change of performed
    # work can establish a different amount to reconcile and send to 1C.
    adjusted_total: Decimal | None = None
    pages: list[str] = Field(default_factory=list)
    review_notes: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    ocr_engine: str = "manual"
    version: int = 1

    @property
    def has_unreadable_photo_plate(self) -> bool:
        return self.ocr_engine.startswith(("openai:", "gemini:")) and "?" in (self.plate_raw or "")

    @property
    def photo_crop_plate_with_equivalent_letter(self) -> str | None:
        """Recover the crop's first letter when both stated choices denote the same plate."""
        first, crop = self.photo_header_first, self.photo_header_crop
        plate = self.plate
        if (not self.ocr_engine.startswith("openai:") or not first or not crop or not plate
                or not _FULL_PLATE.fullmatch(plate) or normalize_plate(self.plate_raw or "") != plate
                or normalize_plate(first.plate or "") != plate
                or normalize_plate(crop.plate or "") != "?" + plate[1:]
                or not self.vin or source_vin(first.vin) != self.vin or source_vin(crop.vin) != self.vin):
            return None
        if len(crop.uncertain_positions) != 1:
            return None
        note = crop.uncertain_positions[0].strip().casefold().removesuffix(".")
        if pair := _PHOTO_CROP_FIRST_LETTER.fullmatch(note):
            if normalize_plate(pair[1]) == normalize_plate(pair[2]) == plate[0]:
                return plate
        return None

    @property
    def needs_photo_plate_recovery(self) -> bool:
        """A failed primary read is not a confident plate just because the editor now contains one."""
        first = self.photo_header_first
        return bool(
            self.ocr_engine.startswith("openai:") and first and not recognized_plate(first.plate)
            and (first.plate or first.uncertain_positions or self.photo_plate_reading)
        )

    @property
    def editor_plate_readings(self) -> Literal["complete", "incomplete", "corrected"] | None:
        """Use the original VIN as the anchor. Only valid plate positions can contradict an edit."""
        first, crop = self.photo_header_first, self.photo_header_crop
        plate, vin = self.plate, source_vin(self.vin)
        if (not self.ocr_engine.startswith("openai:") or not first or not plate or not _FULL_PLATE.fullmatch(plate)
                or not vin or len(set(vin)) == 1 or normalize_plate(self.plate_raw or "") != plate
                or source_vin(first.vin) != vin
                or self.photo_plate_reading and self.photo_plate_reading.alternatives):
            return None
        repeat_plate = (crop.plate or "").strip() if crop else ""
        repeat_vin = (crop.vin or "").strip() if crop else ""
        if ((repeat_plate and normalize_plate(repeat_plate) != plate)
                or (repeat_vin and source_vin(repeat_vin) != vin)):
            return None
        if self.needs_photo_plate_recovery:
            # Do not guess substitutions. Retain every legible letter, digit and region;
            # the editor and independent history must supply the actual full registration.
            raw = normalize_plate(first.plate or "")
            if raw and (len(raw) != len(plate) or any(
                char != plate[i] and char in (_PLATE_LETTERS if i in (0, 4, 5) else "0123456789")
                for i, char in enumerate(raw)
            )):
                return None
            return "corrected"
        if normalize_plate(first.plate or "") != plate:
            return None
        return "complete" if repeat_plate and repeat_vin else "incomplete"

    @property
    def has_matching_photo_plate_proof(self) -> bool:
        match = self.photo_plate_match
        if match and match.confirmed_by_editor:
            return bool(
                match.basis == "header" and self.editor_plate_readings and match.card_code and match.certificate
                and match.plate_raw == self.plate_raw and match.plate == self.plate and match.vin == self.vin
            )
        if match and match.basis == "exact":
            return bool(
                self.ocr_engine.startswith(("openai:", "gemini:")) and match.vin is None
                and match.plate_raw == self.plate_raw and normalize_plate(match.plate_raw) == match.plate == self.plate
                and _FULL_PLATE.fullmatch(match.plate)
            )
        if match and match.basis == "header":
            crop = self.photo_header_crop
            return bool(
                self.ocr_engine.startswith("openai:") and crop and crop.plate and match.plate_raw == self.plate_raw
                and (normalize_plate(crop.plate) == match.plate or self.photo_crop_plate_with_equivalent_letter == match.plate)
                and match.plate == self.plate
                and match.vin and match.vin == source_vin(self.vin)
            )
        return bool(
            match and self.has_unreadable_photo_plate and match.plate_raw == self.plate_raw
            and match.vin and match.vin == source_vin(self.vin) and match.plate == self.plate
            and match.plate in photo_plate_candidates(self.plate_raw)
        )

    @field_validator("plate")
    @classmethod
    def plate_format(cls, value: str | None) -> str | None:
        return normalize_plate(value) if value else None

    @field_validator("mileage")
    @classmethod
    def valid_mileage(cls, value: int | None) -> int | None:
        if value is not None and value <= 0:
            raise ValueError("Пробег должен быть больше нуля; неизвестный пробег — null")
        return value

    @field_validator("vin")
    @classmethod
    def valid_vin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = source_vin(value)
        if normalized is None:
            raise ValueError("VIN должен содержать 17 допустимых символов")
        return normalized

    @field_validator("uncertainties")
    @classmethod
    def skip_legacy_vin_warning(cls, notes: list[str], info: ValidationInfo) -> list[str]:
        # Older drafts contain this standalone warning from the photo parser.
        if info.data.get("vin") and photo_plate_candidates(info.data.get("plate_raw")):
            return notes
        return [note for note in notes if note != "VIN не прочитан однозначно"]

    @model_validator(mode="after")
    def normalize_photo_warnings(self) -> "Draft":
        if self.ocr_engine.startswith("openai:"):
            kept = []
            for note in self.uncertainties:
                if note == "VIN читается неуверенно из-за качества фото; возможна ошибка в одном символе.":
                    # VIN is optional. Never keep a disputed VIN as a reliable value.
                    self.vin = None
                elif not _plate_typography_only(note, self.plate or ""):
                    kept.append(note)
            self.uncertainties = kept
        return self

    @property
    def paid_works(self) -> list[WorkLine]:
        return [row for row in self.works if row.is_paid]

    @property
    def is_supplier_pdf(self) -> bool:
        return self.ocr_engine.startswith("pdf:")

    @property
    def is_demo_service_pdf(self) -> bool:
        issuer = " ".join(re.sub(r'["«»]', "", self.source_contractor or "").upper().split())
        return self.is_supplier_pdf and issuer == "ООО УК ДЕМОСЕРВИС"

    @property
    def is_native_order_pdf(self) -> bool:
        return self.ocr_engine == "pdf:1c-order"

    def with_attachment_source(self, media_type: str | None) -> "Draft":
        if media_type == "application/pdf" and not self.is_supplier_pdf:
            # Imported and older manually edited JSON can omit the parser's source marker.
            return self.model_copy(update={"ocr_engine": "pdf:attachment"})
        if media_type and media_type.startswith("image/") and self.is_supplier_pdf:
            return self.model_copy(update={"ocr_engine": "image:attachment"})
        return self

    @property
    def stock_materials(self) -> list[MaterialProposal]:
        """Only materials from photographed orders are issued from our warehouse."""
        return [] if self.is_supplier_pdf else self.materials

    @property
    def calculated_total(self) -> Decimal | None:
        if any(oil_cost_correction(self, row) and (row.price is None or row.amount is None)
               for row in self.materials):
            return None
        amounts = [row.amount for row in self.works if row.performed]
        amounts.extend(row.amount for row in self.materials if (
            self.is_supplier_pdf or row.price is not None or row.amount is not None
        ) and not (self.is_native_order_pdf and row.source == "pdf:1c-order:customer"))
        total = Decimal(0)
        for amount in amounts:
            if amount is None or amount < 0:
                return None
            total += amount
        return total

    @property
    def review_total(self) -> Decimal | None:
        return self.adjusted_total if self.adjusted_total is not None else self.total

    @property
    def payable_total(self) -> Decimal | None:
        performed = [row for row in self.works if row.performed]
        included = [row for row in performed if row.included_in_other_work]
        if not included:
            return self.review_total
        source_sum = self.calculated_total
        total = self.review_total
        if total is None or source_sum is None or not self.matches_total(source_sum):
            return None
        result = total - sum((row.amount for row in included), Decimal("0"))
        return result if result >= 0 else None

    def matches_total(self, calculated: Decimal) -> bool:
        total = self.review_total
        if total is None:
            return False
        return total == calculated if self.is_supplier_pdf else abs(calculated - total) <= Decimal("0.01")

    @property
    def reason(self) -> str:
        from zakaz.repair_reason import format_1c_reason, format_source_reason

        if self.is_demo_service_pdf:
            return format_1c_reason(self.works, demo_service=True)
        if self.source_reason and self.source_reason.strip():
            return format_source_reason(self.source_reason)
        return format_1c_reason(self.works)


def _without_transliterated_plate_note(warning: str, plate: str) -> str | None:
    prefix = f"{OCR_PLATE_ALTERNATIVES_PREFIX}{plate} или "
    if "В" not in plate or not warning.startswith(prefix):
        return warning
    alternatives = warning[len(prefix):].split(" или ")
    if not all(re.fullmatch(r"[A-ZА-Я0-9?]{8,9}", token) for token in alternatives):
        return warning
    # OpenAI sometimes transliterates Cyrillic В as V in its alternative only.
    remaining = [token for token in alternatives if "V" not in token or token.replace("V", "В") != plate]
    return prefix + " или ".join(remaining) if remaining else None


def only_transliterated_plate_alternatives(warning: str, plate: str) -> bool:
    return _without_transliterated_plate_note(warning.strip().removesuffix("."), plate) is None


def without_transliterated_plate_alternatives(draft: Draft) -> Draft:
    """Propose a warning-only edit for a verified fleet match; never amend a plate."""
    plate = draft.plate or ""
    if (not draft.ocr_engine.startswith("openai:") or "В" not in plate or not _FULL_PLATE.fullmatch(plate)
            or normalize_plate(draft.plate_raw or "") != plate):
        return draft
    kept = [note for warning in draft.uncertainties
            if (note := _without_transliterated_plate_note(warning, plate)) is not None]
    return draft if kept == draft.uncertainties else draft.model_copy(update={"uncertainties": kept})


def normalize_vehicle_ocr_warnings(draft: Draft) -> Draft:
    """Drop standalone OCR comments about omitted VIN and equivalent plate spelling."""
    if not draft.ocr_engine.startswith("openai:"):
        return draft
    plate = draft.plate or ""
    equivalent_plate = bool(_FULL_PLATE.fullmatch(plate) and normalize_plate(draft.plate_raw or "") == plate)
    warnings = []
    for warning in draft.uncertainties:
        note = " ".join(warning.casefold().split()).removesuffix(".")
        if draft.vin is None and _OPTIONAL_VIN_WARNING.fullmatch(note):
            continue
        if equivalent_plate and equivalent_plate_spelling(note, plate):
            continue
        warnings.append(warning)
    if warnings == draft.uncertainties:
        return draft
    return draft.model_copy(update={"uncertainties": warnings})


def normalize_engine_service_notes(draft: Draft) -> Draft:
    """Correct OCR proposals on the photo path and leave source text intact."""
    if draft.is_supplier_pdf:
        return draft
    notes: dict[int, str] = {}
    warning_targets: set[tuple[str, str]] = set()
    protected = {(row.source_work, row.article.strip().upper()) for row in draft.materials
                 if row.article and not _unconfirmed_service_note_material(row)}
    for index, work in enumerate(draft.works):
        note = engine_service_note(work.name)
        if (not note or len(work.name.strip().splitlines()) != 1 or work.part_codes_reviewed
                or (index, note) in protected or any(code.strip().upper() == note for code in work.column_part_codes)):
            continue
        groups = [part.strip() for part in re.findall(r"\(([^()]+)\)", work.name)]
        if note in groups or any(not re.search(r"[0-9]", part) for part in groups):
            continue
        notes[index] = note
        warning_targets.add((note, groups[-1].casefold()))
    if not notes:
        return draft
    works = []
    for index, work in enumerate(draft.works):
        codes = [code for code in work.part_codes if code.strip().upper() != notes.get(index)]
        works.append(work if codes == work.part_codes else work.model_copy(update={"part_codes": codes}))
    materials = [row for row in draft.materials if not (
        row.source_work in notes and (row.article or "").strip().upper() == notes[row.source_work]
        and _unconfirmed_service_note_material(row)
    )]
    warnings = []
    for warning in draft.uncertainties:
        match = _SERVICE_NOTE_WARNING.fullmatch(warning.strip())
        if match is None or (match[1].upper(), match[2].strip().casefold()) not in warning_targets:
            warnings.append(warning)
    if works == draft.works and materials == draft.materials and warnings == draft.uncertainties:
        return draft
    return draft.model_copy(update={"works": works, "materials": materials, "uncertainties": warnings})


def oil_cost_correction(draft: Draft, row: MaterialProposal) -> bool:
    """The charged oil on the document differs from its replacement in this order."""
    if draft.is_supplier_pdf or row.source not in {
        "service_oil:engine", "service_oil:gearbox", "service_oil_answer:engine", "service_oil_answer:gearbox"
    }:
        return False
    kind = row.source.split(":", 1)[1]
    priced = [r for r in draft.service_oil_originals.get(kind, []) if r.price is not None or r.amount is not None]
    return bool(priced) and (len(priced) != 1
                             or " ".join(priced[0].name.casefold().split()) != " ".join(row.name.casefold().split())
                             or priced[0].quantity != row.quantity
                             or (priced[0].unit or "").strip().casefold() not in {"л", "л.", "l", "литр", "литра", "литров"})


def reconcile_performed_total(previous: Draft, edited: Draft) -> None:
    """Carry forward an audited adjustment only when a work toggle explains the amount."""
    if edited.total != previous.total or previous.is_supplier_pdf:
        edited.adjusted_total = None
        return
    edited.adjusted_total = previous.adjusted_total
    if edited.total is None or len(previous.works) != len(edited.works):
        return
    toggled = []
    for old, new in zip(previous.works, edited.works):
        if (old.name, old.quantity, old.price, old.amount) != (new.name, new.quantity, new.price, new.amount):
            return
        if old.performed != new.performed:
            toggled.append(new)
    if len(toggled) != 1:
        return
    work = toggled[0]
    before, after = previous.calculated_total, edited.calculated_total
    if before is None or after is None or work.amount is None or work.amount <= 0:
        return
    if after - before != (work.amount if work.performed else -work.amount):
        return
    if abs(after - edited.total) <= Decimal("0.01"):
        # Removing a duplicate can restore the printed total without an adjustment.
        edited.adjusted_total = None
    elif previous.matches_total(before) and after < edited.total and (
        not work.performed or previous.adjusted_total is not None
    ):
        edited.adjusted_total = after


_SERVICE_PATTERNS = {
    unit: re.compile(rf"\bто\s*{unit.lower()}\b", re.I)
    for unit in ("ДВС", "АКПП", "МКПП")
}
_OIL_WORD = re.compile(r"\b(?:масл[оауыем]+|oil|atf|cvt)\b", re.I)
_FILTER_WORD = re.compile(r"\b(?:фильтр[а-яё]*|filter)\b", re.I)


def documented_service_units(draft: Draft) -> set[str]:
    """Identify service composition explicitly listed in this document.

    Codes/materials on the ТО row are already its composition. A separate oil-change
    row may cover the named unit too, but an engine service must never borrow gearbox
    oil or an unrelated repair's parts. This establishes composition, not oil volume.
    """
    active = {unit for unit, pattern in _SERVICE_PATTERNS.items()
              if any(work.performed and pattern.search(work.name) for work in draft.works)}
    documented: set[str] = set()
    for index, work in enumerate(draft.works):
        if not work.performed:
            continue
        has_composition = any(code.strip() for code in work.part_codes) or any(
            material.source_work == index and material.article
            and not material.source.startswith("history_required:")
            for material in draft.materials
        )
        if not has_composition:
            continue
        direct = {unit for unit, pattern in _SERVICE_PATTERNS.items() if pattern.search(work.name)}
        if len(direct) > 1:
            # One combined parts list has no per-unit attribution. It cannot
            # simultaneously prove the engine and gearbox compositions.
            continue
        documented.update(direct)
        if direct or not _OIL_WORD.search(work.name):
            continue
        if _FILTER_WORD.search(work.name) and not re.search(
            r"(?:масл[оауыем]+|oil)\s*(?:и|and|[+&])|"
            r"(?:и|and|[+&])\s+(?:масл[оауыем]+|oil)\b", work.name, re.I,
        ):
            # A filter for oil alone does not document the oil change.
            continue
        explicit = set()
        if re.search(r"\b(?:двс|моторн[а-яё]*|двигател[а-яё]*|engine)\b", work.name, re.I):
            explicit.add("ДВС")
        if re.search(r"\b(?:акпп|atf|automatic)\b", work.name, re.I):
            explicit.add("АКПП")
        if re.search(r"\b(?:мкпп|manual)\b", work.name, re.I):
            explicit.add("МКПП")
        if explicit:
            documented.update(explicit & active)
        elif re.search(r"\b(?:коробк[а-яё]*|трансмисс[а-яё]*|gearbox|gear|cvt)\b", work.name, re.I):
            gear_units = active & {"АКПП", "МКПП"}
            if len(gear_units) == 1 and not re.search(r"\bcvt\b", work.name, re.I):
                documented.update(gear_units)
        elif len(active) == 1:
            documented.update(active)
    return documented


class Issue(BaseModel):
    field: str
    code: str
    message: str


def oil_model_conflict_message(draft: Draft) -> str | None:
    if (draft.service_oil_card_model and draft.model and draft.service_oil_pending
            and draft.service_oil_vehicle is not None and not draft.is_supplier_pdf):
        return (f"В заказе указано «{draft.model}». В карточке указано «{draft.service_oil_card_model}». "
                "Сверьте госномер и модель в редакторе.")
    return None


def has_mileage_explanation(reason: str | None) -> bool:
    return bool(reason and any(character.isalpha() for character in reason))


def split_mileage_input(value: str) -> tuple[str, str | None]:
    """Split a whole mileage, optionally followed by an explanation, without guessing digit groups."""
    parsed = re.fullmatch(
        r"([+-]?(?:\d{1,3}(?:[ \u00a0\u202f]\d{3})+|\d+))(?:\s+(.+))?",
        value.strip(), re.DOTALL,
    )
    if parsed is None:
        raise ValueError("Укажите достоверный пробег на момент ремонта")
    number, reason = parsed.groups()
    if reason and (re.match(r"[+-]?\d", reason) or not has_mileage_explanation(reason)):
        raise ValueError("Укажите достоверный пробег на момент ремонта")
    return "".join(number.split()), reason


def validate_draft(draft: Draft, *, for_write: bool = False) -> list[Issue]:
    from zakaz.material_quantities import material_quantity_problem
    from zakaz.oil_store import photo_vehicle_needs_confirmation

    issues: list[Issue] = []

    def add(field: str, code: str, text: str) -> None:
        issues.append(Issue(field=field, code=code, message=text))

    vehicle_pending = photo_vehicle_needs_confirmation(draft)
    model_conflict = None if vehicle_pending else oil_model_conflict_message(draft)
    if model_conflict:
        add("model", "service_oil_model_conflict", model_conflict)
    for text in draft.uncertainties:
        add("uncertainties", "unresolved", text)
    if not _FULL_PLATE.fullmatch(draft.plate or "") or (
        (draft.has_unreadable_photo_plate or draft.photo_plate_match) and not draft.has_matching_photo_plate_proof
    ):
        add("plate", "plate_required", "Уточните госномер с регионом")
    if draft.photo_identity_issue:
        add("plate", "photo_vehicle_conflict", draft.photo_identity_issue)
    history = draft.photo_mileage_basis
    confirmation = draft.photo_mileage_confirmation
    history_text = (f"Последний пробег по истории 1С — {history.mileage:,} км от {history.date:%d.%m.%Y}. "
                    .replace(",", " ") if history else "")
    if draft.pdf_mileage_adjustment and (
        history != draft.pdf_mileage_adjustment.basis or draft.mileage != draft.pdf_mileage_adjustment.mileage
    ):
        add("mileage", "pdf_mileage_basis_missing", "Не удалось подтвердить основу расчётного пробега в истории 1С.")
    if draft.photo_mileage_issue:
        add("mileage", "photo_mileage_conflict", history_text + draft.photo_mileage_issue
            + " Введите действительный пробег в поле «Пробег».")
    if draft.mileage is None or draft.mileage <= 0:
        add("mileage", "mileage_required", history_text + "Укажите достоверный пробег на момент ремонта")
    elif history and draft.mileage < history.mileage and not (
        confirmation and has_mileage_explanation(confirmation.reason)
        and (confirmation.source_date, confirmation.plate, confirmation.vin, confirmation.mileage,
             confirmation.basis) == (draft.source_date, draft.plate, draft.vin, draft.mileage, history)
    ):
        detail = ("Нужен подтверждённый пробег на дату ремонта." if draft.is_supplier_pdf else
                  "Укажите действительный пробег или введите число и пояснение уменьшения в поле «Пробег».")
        add("mileage", "mileage_decreased", history_text
            + f"На заказе указан меньший пробег ({draft.mileage} км). " + detail)
    elif draft.is_supplier_pdf and draft.mileage == 1:
        add("mileage", "mileage_unverified", "В PDF указан 1 км. Нужен подтверждённый пробег на дату ремонта.")
    performed = [row for row in draft.works if row.performed]
    if not performed:
        add("works", "works_required", "Нет выполненных работ")
    for index, row in enumerate(draft.works):
        if not row.performed:
            continue
        field = f"works.{index}"
        if row.photo_reading and row.photo_reading.article_issue and not row.part_codes_reviewed:
            add(field, "photo_article_conflict", row.photo_reading.article_issue)
        if not row.name.strip():
            add(field, "name_required", "Уточните название работы")
        if row.quantity is None or row.quantity <= 0:
            add(field, "quantity_invalid", "Количество операций должно быть больше нуля")
        if row.price is None or row.amount is None:
            add(field, "price_required", f"Уточните цену и сумму: {row.name}")
        elif row.price < 0 or row.amount < 0:
            add(field, "negative_price", f"Проверьте отрицательную стоимость: {row.name}")
        elif row.quantity is not None:
            net = row.quantity * row.price
            matches = (net.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) == row.amount
                       if draft.is_supplier_pdf else abs(net - row.amount) <= Decimal("0.01"))
            if not matches:
                add(field, "amount_mismatch", f"Количество × цена не равно сумме: {row.name}")
        if row.list_price is not None or row.discount is not None:
            if row.list_price is None or row.discount is None:
                add(field, "discount_incomplete", f"Уточните цену до скидки и скидку: {row.name}")
            elif row.list_price < 0 or row.discount < 0:
                add(field, "negative_price", f"Проверьте цену до скидки и скидку: {row.name}")
            elif row.quantity is not None and row.amount is not None:
                gross = (row.quantity * row.list_price).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                if gross - row.discount != row.amount:
                    add(field, "discount_mismatch", f"Сумма за вычетом скидки отличается от строки: {row.name}")
        if for_write and row.is_paid and not row.one_c_ref:
            add(field, "work_unmapped", f"Не подтверждена позиция работы в 1С: {row.name}")
    if draft.total is None:
        add("total", "total_required", "Уточните итоговую стоимость")
    else:
        calculated = draft.calculated_total
        if calculated is not None and not draft.matches_total(calculated):
            message = ("Итог не совпадает с суммой строк работ и материалов" if draft.is_supplier_pdf
                       else "Итог не совпадает с суммой работ: проверьте скидки и материалы")
            add("total", "total_mismatch", message)
    for index, row in enumerate(draft.materials):
        field = f"materials.{index}"
        quantity_problem = material_quantity_problem(draft, index, row)
        if quantity_problem:
            issues.append(quantity_problem)
        elif row.quantity is None or row.quantity <= 0 or not row.unit:
            add(field, "material_quantity", f"Уточните количество и единицу: {row.name}")
        if oil_cost_correction(draft, row) and (row.price is None or row.amount is None):
            add(field, "oil_cost_changed", f"У масла №{index + 1} изменились товар или объём. "
                "Укажите цену за литр и сумму этой строки в редакторе.")
        elif draft.is_native_order_pdf and row.source == "pdf:1c-order:customer":
            if row.price is not None or row.amount is not None or row.pdf_discount is not None:
                add(field, "amount_mismatch", f"У принятого от заказчика материала не должно быть стоимости: {row.name}")
        elif draft.is_supplier_pdf or row.price is not None or row.amount is not None:
            if row.price is None or row.amount is None:
                add(field, "price_required", f"Уточните цену и сумму материала: {row.name}")
            elif row.price < 0 or row.amount < 0:
                add(field, "negative_price", f"Проверьте стоимость материала: {row.name}")
            elif row.quantity is not None:
                discount = (row.pdf_discount or Decimal(0)) if draft.is_native_order_pdf else Decimal(0)
                expected = row.quantity * row.price - discount
                amount = expected.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                # This form rounds the displayed unit price to cents independently of the line total.
                native_rounding = draft.is_native_order_pdf and (
                    abs(expected - row.amount) < Decimal("0.005") * (row.quantity + 1)
                )
                if discount < 0 or (amount != row.amount and not native_rounding):
                    add(field, "amount_mismatch", f"Количество × цена не равно сумме: {row.name}")
        if for_write and not draft.is_supplier_pdf and not row.one_c_ref:
            add(field, "material_unmapped", f"Не подтверждён материал в 1С: {row.name}")
    for index, row in enumerate(draft.works):
        if row.performed and not draft.is_supplier_pdf:
            for code in row.part_codes:
                if not any(material.source_work == index and material.article == code for material in draft.materials):
                    add(f"works.{index}", "material_missing", f"Не подобран материал ({code})")
    if draft.service_oil_vehicle is not None and not draft.is_supplier_pdf:
        if not model_conflict and not vehicle_pending:
            from zakaz.service_oils import pending_oils

            for kind in pending_oils(draft):
                unit = "ДВС" if kind == "engine" else "КПП"
                add("materials", "service_oil_missing", f"Уточните масло и количество литров для ТО {unit}")
    else:
        documented = documented_service_units(draft)
        for unit in ("ДВС", "АКПП", "МКПП"):
            if not draft.is_supplier_pdf and re.search(rf"\bто\s*{unit.lower()}\b", draft.reason.lower()):
                if unit not in documented and not any(material.source == f"history_required:{unit}" for material in draft.materials):
                    add("materials", "service_kit_missing", f"Не проверен комплект ТО {unit} по истории 1С")
    if for_write:
        if not draft.vehicle_ref:
            add("vehicle_ref", "vehicle_unmapped", "Машина не сверена с актуальной 1С")
        for note in draft.review_notes:
            add("review_notes", "review_required", note)
        add("integration", "write_unavailable", "Боевые операции 1С в этой версии не реализованы")
    return issues
