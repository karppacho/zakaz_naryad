from datetime import UTC, date, datetime

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.domain import Draft, PdfMileageAdjustment, WorkLine
from zakaz.mileage_question_sources import (
    LastMaintenance,
    mileage_question_values,
    source_document_mileage,
)
from zakaz.one_c_fill import prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.photo_reading import PhotoHeaderReading, PhotoMileageBasis
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    AuditEvent,
    Base,
    CurrentFleetVehicleRow,
    DraftPage,
    FleetOrderRow,
    ServiceMeta,
)

_PLATE = "А123ВС00"
_NOW = datetime(2026, 12, 10, 9, tzinfo=UTC)
_REPAIR_DATE = date(2026, 12, 9)


@pytest.fixture
async def source_sessions():
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


def _order(number, stamp, mileage, label, *, code="10", performed=True):
    candidate = OrderCandidate(number, stamp, _PLATE, mileage, reason=label)
    snapshot = OneCSnapshot(
        document=SnapshotDocument(number=number, date=stamp), vehicle_display=_PLATE, plate=_PLATE,
        mileage=mileage, source_identity_verified=True,
        works=[SnapshotLine(name=label, quantity_actual=1, quantity_planned=1)] if performed else [],
    )
    return FleetOrderRow(plate=_PLATE, number=number, order_date=stamp, vehicle_code=code,
                         summary=TypeAdapter(OrderCandidate).dump_json(candidate).decode(),
                         snapshot=snapshot.model_dump(mode="json"))


@pytest.mark.parametrize(("later", "expected"), [
    ("same-day", LastMaintenance(1_200, date(2026, 12, 9), "3", "engine")),
    ("reason-only", LastMaintenance(1_200, date(2026, 12, 8), "3", "engine")),
    ("unspecified-unit", None),
    ("other-card", None),
    ("duplicate-card", None),
    ("no-link", None),
])
async def test_last_service_uses_the_same_vehicle_at_entry(source_sessions, later, expected):
    engine = _order("1", "07.12.2026 10:00:00", 1_000, "ТО ДВС", code=None if later == "no-link" else "10")
    entries = [CurrentFleetVehicleRow(code="10", registration=_PLATE, model="Car", plate=_PLATE), engine,
               _order("2", "08.12.2026 10:00:00", 1_100, "ТО АКПП", code=None if later == "no-link" else "10")]
    if later == "duplicate-card":
        entries.append(CurrentFleetVehicleRow(code="11", registration=_PLATE, model="Other", plate=_PLATE))
    elif later in {"reason-only", "unspecified-unit"}:
        reason = "ТО ДВС" if later == "reason-only" else "ТО"
        entries.append(_order("3", "08.12.2026 18:00:00", 1_200, reason, performed=False))
    elif later != "no-link":
        entries.append(_order("3", "09.12.2026 00:00:00", 1_200, "ТО ДВС",
                              code="11" if later == "other-card" else "10"))
    async with source_sessions.begin() as session:
        session.add_all(entries)

    draft = Draft(plate=_PLATE, source_date=_REPAIR_DATE, mileage=1_300,
                  works=[WorkLine(name="ТО ДВС", quantity=1, price=100, amount=100)])
    plan = prepare_fill(draft, now=_NOW, test_save=True)
    async with source_sessions() as session:
        maintenance, source = await mileage_question_values(session, draft, plan, form_date="10.12.2026 12:00:00")
    assert (maintenance, source) == (expected, None)


@pytest.mark.parametrize(("form_date", "expected"), [
    ("10.12.2026 10:xx:00", None),
    ("11.12.2026 12:00:00", None),
    ("10.12.2026 12:00:00", LastMaintenance(273_950, date(2026, 12, 3), "26120380028", "engine")),
    ("10.12.2026 12:00:01", LastMaintenance(274_020, date(2026, 12, 10), "4", "gearbox")),
    ("10.12.2026 12:05:00", LastMaintenance(274_030, date(2026, 12, 10), "5", None)),
])
async def test_late_entry_uses_form_time_even_when_replaying_a_question(source_sessions, form_date, expected):
    async with source_sessions.begin() as session:
        session.add_all([
            CurrentFleetVehicleRow(code="10", registration=_PLATE, model="Car", plate=_PLATE),
            _order("26092880010", "28.09.2026 11:54:34", 259_211, "ТО ДВС"),
            _order("26120380028", "03.12.2026 12:02:55", 273_950, "ТО ДВС"),
            _order("3", "07.12.2026 16:45:58", 274_018, "Шиномонтаж"),
            _order("4", "10.12.2026 12:00:01", 274_020, "ТО АКПП"),
            _order("5", "10.12.2026 12:04:00", 274_030, "ТО ДВС/КПП"),
            _order("6", "11.12.2026 08:00:00", 274_050, "ТО ДВС"),
        ])
    draft = Draft(plate=_PLATE, source_date=date(2026, 12, 2), mileage=273_950)
    plan = prepare_fill(draft, now=_NOW, test_save=True)
    async with source_sessions() as session:
        maintenance, _ = await mileage_question_values(session, draft, plan, form_date=form_date)
    assert maintenance == expected


async def test_early_prompt_without_form_time_uses_recorded_stop_on_redelivery(source_sessions):
    async with source_sessions.begin() as session:
        session.add_all([
            CurrentFleetVehicleRow(code="10", registration=_PLATE, model="Car", plate=_PLATE),
            _order("1", "10.12.2026 11:59:59", 1_000, "ТО ДВС"),
            _order("2", "10.12.2026 12:00:01", 1_100, "ТО КПП"),
        ])
    draft = Draft(plate=_PLATE, source_date=date(2026, 12, 2), mileage=1_000)
    plan = prepare_fill(draft, now=_NOW, test_save=True)
    for _ in range(2):
        async with source_sessions() as session:
            last, _ = await mileage_question_values(session, draft, plan, rejected_at=_NOW)
        assert last == LastMaintenance(1_000, date(2026, 12, 10), "1", "engine")


async def test_edited_pdf_recovers_original_mileage_without_relabeling_current_value(source_sessions):
    original = Draft(pages=["p"], ocr_engine="pdf:demo_service", source_contractor="ООО УК ДЕМОСЕРВИС", mileage=1)
    edited = original.model_copy(update={"version": 2, "mileage": 51_000})
    async with source_sessions.begin() as session:
        session.add_all([DraftPage(draft_id="d", page_id="p", position=0),
                         AuditEvent(id="a", actor_type="robot", object_type="draft", object_id="d",
                                    action="draft_created", details={"after": original.model_dump(mode="json")},
                                    created_at=_NOW)])
    async with source_sessions() as session:
        assert await mileage_question_values(session, edited, prepare_fill(edited, now=_NOW)) == (None, 1)
    assert source_document_mileage(edited) is None
    adjusted = edited.model_copy(update={"pdf_mileage_adjustment": PdfMileageAdjustment(
        source_mileage=1, basis=PhotoMileageBasis(date=date(2026, 12, 7), mileage=41_000, order_number="last"),
    )})
    assert source_document_mileage(adjusted) == 1


def test_original_ocr_disagreement_is_not_overridden_by_manual_mileage():
    raw = dict(vehicle_line_as_printed=None, plate=None, vin=None, customer=None, uncertain_positions=[])
    primary = PhotoHeaderReading(mileage="111 326 км", **raw)
    draft = Draft(mileage=123_456, version=2, photo_header_first=primary)
    assert source_document_mileage(draft) == 111_326
    conflict = draft.model_copy(update={"photo_header_crop": PhotoHeaderReading(mileage="111 328", **raw)})
    assert source_document_mileage(conflict) is None
