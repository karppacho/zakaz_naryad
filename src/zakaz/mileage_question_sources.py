"""Read the source odometer and the latest proven 1C maintenance for a prompt."""

import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import cast
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.active_fleet import load_active_fleet
from zakaz.domain import Draft
from zakaz.maintenance_source import _mileage_history, _observations, _service_state
from zakaz.oil_store import OilKind
from zakaz.one_c_fill import FillPlan
from zakaz.one_c_fill_evidence import observed_mileage
from zakaz.one_c_search import validated_plate
from zakaz.order_vehicle_photo import photo_vehicle_evidence
from zakaz.order_vin import normalize_order_vin
from zakaz.storage import AuditEvent, DraftPage

_MOSCOW = ZoneInfo("Europe/Moscow")
_MILEAGE_UNIT = re.compile(r"\s*км\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class LastMaintenance:
    mileage: int
    date: date
    number: str | None
    kind: OilKind | None = None


async def _original_draft(session: AsyncSession, draft: Draft) -> Draft | None:
    if len(draft.pages) != 1:
        return None
    creation = AuditEvent.details["after"]
    query = (select(creation).join(DraftPage, DraftPage.draft_id == AuditEvent.object_id)
             .where(DraftPage.page_id == draft.pages[0], AuditEvent.object_type == "draft",
                    AuditEvent.action == "draft_created", creation["version"].as_integer() == 1).limit(2))
    rows = (await session.scalars(query)).all()
    if len(rows) == 1:
        try:
            original = Draft.model_validate(rows[0])
        except ValidationError:
            return None
        if original.pages == draft.pages and original.ocr_engine == draft.ocr_engine:
            return original
    return None


def _has_original_parser(draft: Draft) -> bool:
    return (draft.ocr_engine in {"pdf:demo_service", "pdf:1c-order"}
            or draft.ocr_engine.startswith(("gemini:", "tesseract:")))


def source_document_mileage(draft: Draft) -> int | None:
    """Use only odometer evidence still present in the supplied draft."""
    if draft.pdf_mileage_adjustment is not None:
        return draft.pdf_mileage_adjustment.source_mileage
    readings = [r for r in (draft.photo_header_first, draft.photo_header_crop) if r and r.mileage]
    if readings:
        values = {observed_mileage(_MILEAGE_UNIT.sub("", r.mileage or "")) for r in readings}
        certain = any(not any("пробег" in note.casefold() for note in r.uncertain_positions) for r in readings)
        return next(iter(values)) if len(values) == 1 and certain else None
    if draft.version == 1 and _has_original_parser(draft):
        return draft.mileage
    return None


async def _source_mileage(session: AsyncSession, draft: Draft) -> int | None:
    # Native PDF/parser and legacy OCR readings may only be retained in the
    # creation snapshot. Never label the edited mileage as the document's value.
    if (draft.version > 1 and _has_original_parser(draft) and draft.pdf_mileage_adjustment is None
            and draft.photo_header_first is None and draft.photo_header_crop is None):
        if original := await _original_draft(session, draft):
            return source_document_mileage(original)
        return None
    return source_document_mileage(draft)


def _entry_cutoff(plan: FillPlan, form_date: str | None, rejected_at: datetime | None) -> datetime | None:
    # A retried Telegram notice must still reflect the original 1C form time.
    if form_date:
        try:
            stamp = datetime.strptime(form_date, "%d.%m.%Y %H:%M:%S").replace(tzinfo=_MOSCOW)
        except ValueError:
            return None
        return stamp if stamp.date() == plan.header.date else None
    # Early field replacements can precede capture of the exact form timestamp.
    # The job stopped at rejection. Retrying notification does not change that timestamp.
    if rejected_at is None or rejected_at.utcoffset() is None:
        return None
    return min(rejected_at, datetime.combine(plan.header.date, time.max, tzinfo=_MOSCOW))


async def _last_maintenance(
    session: AsyncSession, draft: Draft, plan: FillPlan, cutoff: datetime,
) -> LastMaintenance | None:
    plate = validated_plate(draft.plate)
    if not plate or plate != plan.header.plate or draft.photo_identity_issue:
        return None
    active = await load_active_fleet(session)
    card = active.unique(plate)
    if not card or card.base != plan.target_base:
        return None
    vin = normalize_order_vin(draft.vin)
    if vin and card.vin and vin != card.vin:
        return None
    if draft.photo_plate_match and draft.photo_plate_match.card_code != card.code:
        return None
    if not card.vin and (await photo_vehicle_evidence(session, plate, vin)).conflicts(plate, vin):
        return None

    @asynccontextmanager
    async def borrow_session():
        # Reuse the caller's transaction; do not close or commit it.
        yield session

    observations, duplicates, issues = await _observations(
        cast(async_sessionmaker[AsyncSession], borrow_session), {plate}, {plate: card.code}, cutoff, active=active,
    )
    if plate in duplicates or issues.get(plate):
        return None
    prior = observations.get(plate, [])
    history = _mileage_history(prior, cutoff, [])
    if not history.readings:
        return None
    accepted = {reading.event_id for reading in history.readings}
    services, _ = _service_state(prior, history.readings[-1].mileage, accepted)
    if not services:
        return None
    kind, latest = max(services.items(), key=lambda item: (item[1].performed_at, item[1].event_id))
    _, _, number = latest.event_id.split(":", 2)
    day = latest.performed_at.astimezone(_MOSCOW).date()

    # Check the actual selected event, including an order under its former plate.
    if not any(o.event_id == latest.event_id and o.vehicle_verified for o in prior):
        return None
    same_event = sum(anchor.event_id == latest.event_id for anchor in services.values())
    return LastMaintenance(latest.mileage, day, number, cast(OilKind, kind) if same_event == 1 else None)


async def mileage_question_values(
    session: AsyncSession, draft: Draft, plan: FillPlan, *, form_date: str | None = None,
    rejected_at: datetime | None = None,
) -> tuple[LastMaintenance | None, int | None]:
    """Return independently evidenced maintenance and source values, without writing."""
    with session.no_autoflush:
        source = await _source_mileage(session, draft)
        cutoff = _entry_cutoff(plan, form_date, rejected_at)
        maintenance = await _last_maintenance(session, draft, plan, cutoff) if cutoff else None
        return maintenance, source
