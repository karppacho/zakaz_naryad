"""Compare printed photo data independently of OCR hints and the editable draft."""

import hashlib
import re
from collections.abc import AsyncIterator
from datetime import date
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.orm import aliased

from zakaz.article_match import normalize_article
from zakaz.domain import Draft
from zakaz.photo_reading import is_standard_photo_customer
from zakaz.storage import AuditEvent, Batch, DraftPage, DraftPhotoSource, DraftRow, FillJobRow, Page

_PLATE = re.compile(r"[АВЕКМНОРСТУХ]\d{3}[АВЕКМНОРСТУХ]{2}\d{2,3}")
_BRACKETS = re.compile(r"\(([^()]*)\)")


class PhotoIdentity(BaseModel):
    number: str
    date: date
    vin: str | None
    plate: str | None

    @classmethod
    def from_draft(cls, draft: Draft) -> "PhotoIdentity | None":
        number = re.sub(r"\s+", "", (draft.source_number or "").strip().removeprefix("№")).upper()
        if not re.fullmatch(r"[\w/-]{1,40}", number) or not re.search(r"[0-9]", number) or not draft.source_date:
            return None
        plate = draft.plate if _PLATE.fullmatch(draft.plate or "") else None
        return cls(number=number, date=draft.source_date, vin=draft.vin, plate=plate)

    @property
    def document_key(self) -> str:
        return hashlib.sha256(f"{self.date.isoformat()}\n{self.number}".encode()).hexdigest()

    def vehicle_evidence(self, other: "PhotoIdentity") -> tuple[bool, bool]:
        pairs = [(self.vin, other.vin), (self.plate, other.plate)]
        known = [(left, right) for left, right in pairs if left and right]
        return any(left == right for left, right in known), any(left != right for left, right in known)

    def can_share_write(self, other: "PhotoIdentity") -> bool:
        if self.document_key != other.document_key:
            return False
        same, different = self.vehicle_evidence(other)
        # An unreadable or disputed vehicle is not evidence that a previous
        # write permit belongs to a different document.
        return same or not different or not (self.vin and other.vin and self.plate and other.plate)


def _words(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold().replace("ё", "е")))


def _customer_labels(draft: Draft) -> dict[str, str | None]:
    alternate = draft.photo_header_crop.customer if draft.photo_header_crop else None
    return {"source_customer": " ".join((draft.source_customer or "").split()) or None,
            "alternate_customer": " ".join((alternate or "").split()) or None}


def _customer_comparison(label: str) -> str:
    return "".join(label.casefold().split())


def _one_missing_letter(before: str, after: str) -> bool:
    old_words, new_words = before.split(), after.split()
    if len(old_words) != len(new_words):
        return False
    edits = [(old, new) for old, new in zip(old_words, new_words) if old != new]
    if len(edits) != 1:
        return False
    short, long = sorted(edits[0], key=len)
    return (len(short) >= 5 and len(long) == len(short) + 1 and short.isalpha() and long.isalpha()
            and any(long[:i] + long[i + 1:] == short for i in range(len(long))))


def _decimal(value: Decimal | None) -> str | None:
    return format(value.normalize(), "f") if value is not None and value.is_finite() else None


class PhotoLine(BaseModel):
    name: str
    quantity: str | None
    price: str | None
    amount: str | None
    performed: bool = True
    unit: str = ""
    oil_kind: str = ""
    codes: tuple[str, ...] = ()

    def changes_from(self, before: "PhotoLine", *, ignore_codes: bool) -> str:
        fields = (
            ("название", before.name[:70], self.name[:70], before.name != self.name),
            ("количество", before.quantity, self.quantity, before.quantity != self.quantity),
            ("цена", before.price, self.price, before.price != self.price),
            ("сумма", before.amount, self.amount, before.amount != self.amount),
            ("единица", before.unit, self.unit, before.unit != self.unit),
            ("тип масла", before.oil_kind, self.oil_kind, before.oil_kind != self.oil_kind),
            ("выполнена", "да" if before.performed else "нет", "да" if self.performed else "нет",
             before.performed != self.performed),
            ("артикулы", ", ".join(before.codes), ", ".join(self.codes), not ignore_codes and before.codes != self.codes),
        )
        return ", ".join(f"{label} {old or '—'} → {new or '—'}" for label, old, new, changed in fields if changed)


class PhotoSignature(BaseModel):
    identity: PhotoIdentity
    mileage: int | None
    total: str | None
    works: tuple[PhotoLine, ...]
    materials: tuple[PhotoLine, ...]
    source_customer: str | None = None
    alternate_customer: str | None = None

    @classmethod
    def from_draft(cls, draft: Draft) -> "PhotoSignature | None":
        identity = PhotoIdentity.from_draft(draft)
        if identity is None:
            return None
        # Older creation snapshots may already link a printed oil to a work
        # or retain it behind a catalogue suggestion in service_oil_originals.
        original_oils = [row for rows in draft.service_oil_originals.values() for row in rows
                         if row.source == "photo_oil"]
        materials = [
            PhotoLine(name=_words(material.name), unit=_words(material.unit or ""),
                      oil_kind={"engine": "ДВС", "gearbox": "КПП"}.get(material.photo_oil_kind, ""),
                      quantity=_decimal(material.quantity), price=_decimal(material.price), amount=_decimal(material.amount),
                      codes=(normalize_article(material.article),) if material.article else ())
            for material in [*draft.materials, *original_oils]
            if material.source == "photo_oil" or (material.source == "document" and material.source_work is None)
        ]
        return cls(identity=identity, mileage=draft.mileage, total=_decimal(draft.total), works=tuple(
            PhotoLine(name=_words(_BRACKETS.sub(" ", work.name)), performed=work.performed,
                      quantity=_decimal(work.quantity), price=_decimal(work.price), amount=_decimal(work.amount),
                      codes=tuple(sorted({key for code in (*work.part_codes, *_BRACKETS.findall(work.name))
                                          if (key := normalize_article(code))}))) for work in draft.works
        ), materials=tuple(sorted(materials, key=PhotoLine.model_dump_json)), **_customer_labels(draft))

    def customer_difference(self, other: "PhotoSignature") -> str | None:
        previous = self.source_customer or self.alternate_customer
        read = other.source_customer or other.alternate_customer
        if previous and read and _customer_comparison(previous) != _customer_comparison(read):
            return f"заказчик «{previous}» → «{read}»"
        previous_labels = {_customer_comparison(label) for label in (self.source_customer, self.alternate_customer) if label}
        new_warning = next((
            label for label in (other.source_customer, other.alternate_customer)
            if label and not is_standard_photo_customer(label) and _customer_comparison(label) not in previous_labels
        ), None)
        if new_warning:
            return (f"другое чтение заказчика «{new_warning}» при прежнем «{previous}»" if previous
                    else f"заказчик не прочитан → «{new_warning}»")
        return None

    def comparable(self, other: "PhotoSignature") -> bool:
        same_vehicle, vehicle_conflict = self.identity.vehicle_evidence(other.identity)
        return (self.identity.document_key == other.identity.document_key and same_vehicle and not vehicle_conflict
                and self.total is not None and bool(self.works)
                and all(line.name and None not in (line.quantity, line.price, line.amount) for line in self.works))

    def strict_match(self, other: "PhotoSignature") -> bool:
        return self.comparable(other) and not self.differences(other, ignore_work_codes=True)

    def possible_ocr_spelling_difference(self, other: "PhotoSignature") -> bool:
        if (not self.comparable(other) or self.total != other.total or self.mileage != other.mileage
                or len(self.works) != len(other.works) or self.materials != other.materials
                or self.customer_difference(other)):
            return False
        # A missing letter in an otherwise identical row needs a separate
        # proof from both images. Missing words, digits and articles stay in review.
        return all(
            before.model_copy(update={"name": after.name}) == after
            and (before.name == after.name or _one_missing_letter(before.name, after.name))
            for before, after in zip(self.works, other.works)
        )

    def differences(self, other: "PhotoSignature", *, ignore_work_codes: bool = False) -> list[str]:
        differences = []
        if customer := self.customer_difference(other):
            differences.append(customer)
        if self.total != other.total:
            differences.append(f"сумма {self.total or 'не прочитана'} → {other.total or 'не прочитана'}")
        if self.mileage != other.mileage:
            differences.append("пробег")
        if self.identity.vehicle_evidence(other.identity)[1]:
            differences.append("госномер или VIN")
        if len(self.works) != len(other.works):
            differences.append(f"количество работ {len(self.works)} → {len(other.works)}")
        for i, (before, after) in enumerate(zip(self.works, other.works), 1):
            changed = after.changes_from(before, ignore_codes=ignore_work_codes)
            if changed:
                differences.append(f"работа в строке {i} ({changed})")
        if len(self.materials) != len(other.materials):
            differences.append(f"количество материалов {len(self.materials)} → {len(other.materials)}")
        for i, (before, after) in enumerate(zip(self.materials, other.materials), 1):
            changed = after.changes_from(before, ignore_codes=False)
            if changed:
                differences.append(f"материал {i} ({changed})")
        return differences


def same_photo_frame(first: Path, second: Path, *, native_pixels: bool = False) -> bool:
    """Compare another encoding of one frame when the OCR readings differ."""
    import cv2
    import numpy as np
    from PIL import Image, ImageOps

    try:
        with Image.open(first) as first_image, Image.open(second) as second_image:
            colors = "RGB" if native_pixels else "L"
            a, b = [np.asarray(ImageOps.exif_transpose(image).convert(colors)) for image in (first_image, second_image)]
    except (OSError, ValueError, Image.DecompressionBombError):
        return False
    height, width = min(a.shape[0], b.shape[0], 1280), min(a.shape[1], b.shape[1], 1280)
    if min(height, width) < 400 or abs(a.shape[1] / a.shape[0] - b.shape[1] / b.shape[0]) > 0.003:
        return False
    if native_pixels:
        # Keep every original pixel for spelling differences. Rescaling and
        # blurring can hide a stroke that distinguishes two printed words.
        if a.shape != b.shape:
            return False
        delta = cv2.absdiff(a, b)
        return bool(delta.mean() <= 0.25 and delta.max() <= 12 and cv2.blur(delta, (3, 3)).max() <= 4)
    a, b = [cv2.GaussianBlur(cv2.resize(frame, (width, height), interpolation=cv2.INTER_AREA), (0, 0), 0.8)
            for frame in (a, b)]
    delta = cv2.absdiff(a, b).astype(np.float32)
    # Local differences are checked as well as overall noise. A high global
    # similarity alone can miss a replacement part number in one small cell.
    return bool(delta.mean() <= 1.5 and cv2.boxFilter(delta, -1, (7, 7)).max() <= 6.0)


async def document_candidates(session, identity: PhotoIdentity, *,
                              owner_id: int | None = None) -> AsyncIterator[tuple[DraftRow, Page, PhotoSignature]]:
    """Yield the immutable signatures of matching new and historical photo sources."""
    current = (select(DraftRow, Page, DraftPhotoSource.signature).select_from(DraftRow).join(DraftPhotoSource,
                DraftPhotoSource.draft_id == DraftRow.id).join(Page, Page.id == DraftPhotoSource.page_id)
               .where(DraftPhotoSource.document_key == identity.document_key))
    created = aliased(AuditEvent)
    snapshot = created.details["after"]
    original_page = (select(DraftRow, Page, snapshot).select_from(DraftRow).join(DraftPage, DraftPage.draft_id == DraftRow.id)
                     .join(Page, Page.id == DraftPage.page_id).outerjoin(created, and_(
                         created.object_id == DraftRow.id, created.object_type == "draft", created.action == "draft_created",
                     )).where(DraftPage.position == 0, Page.media_type.like("image/%"),
                              ~select(DraftPhotoSource.page_id).where(DraftPhotoSource.page_id == Page.id).exists(),
                              ~select(DraftPage.page_id).where(DraftPage.draft_id == DraftRow.id, DraftPage.position != 0)
                              .correlate(DraftRow).exists(),
                              func.coalesce(snapshot["source_date"].as_string(),
                                            DraftRow.content["source_date"].as_string()) == identity.date.isoformat()))
    for query, historical in ((current, False), (original_page, True)):
        query = query.join(Batch, Batch.id == DraftRow.batch_id)
        if owner_id is None:
            query = query.join(FillJobRow, FillJobRow.draft_id == DraftRow.id).where(FillJobRow.save_key.is_not(None))
        else:
            query = query.where(Batch.owner_id == owner_id, Batch.state.not_in(("archived", "paused_access_revoked")))
        for row, page, data in (await session.execute(query.order_by(DraftRow.created_at, DraftRow.id))).all():
            signature = (PhotoSignature.from_draft(Draft.model_validate(data or row.content)) if historical
                         else PhotoSignature.model_validate(data))
            if not historical and owner_id is not None and not {"source_customer", "alternate_customer"} <= data.keys():
                # The draft keeps these original header fields through edits.
                labels = _customer_labels(row.source_draft())
                signature = signature.model_copy(update={field: value for field, value in labels.items() if field not in data})
            if signature and signature.identity.document_key == identity.document_key:
                yield row, page, signature
