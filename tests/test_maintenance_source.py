from dataclasses import replace
from datetime import UTC, date, datetime

import pytest
from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.domain import Draft, PdfMileageAdjustment, WorkLine
from zakaz.maintenance_source import load_maintenance_anchors
from zakaz.one_c_fill import LEGACY_TEST_REASON_PREFIX, PLAN, TEST_REASON_PREFIX, prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.photo_reading import PhotoMileageBasis
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    DraftRow,
    FillJobRow,
    FleetOrderRow,
    ServiceMeta,
)

PLATE = "А123ВС00"
SECOND = "В123ВС00"
NOW = datetime(2026, 11, 27, 12, tzinfo=UTC)


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'anchors.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


def row(number, stamp, km, *, works=(), materials=(), reason="", plate=PLATE, verified=True):
    candidate = OrderCandidate(number, stamp, plate, km, reason=reason)
    snapshot = OneCSnapshot(document=SnapshotDocument(number=number, date=stamp), vehicle_display=plate,
                            plate=plate, mileage=km, source_identity_verified=verified, works=[
                                SnapshotLine(name=name, quantity_actual=qty, quantity_planned=1) for name, qty in works
                            ],
                            materials=[SnapshotLine(name=name, quantity_actual=qty, quantity_planned=1)
                                       for name, qty in materials]) if works or materials else None
    return FleetOrderRow(plate=plate, number=number, order_date=stamp,
                         summary=TypeAdapter(OrderCandidate).dump_json(candidate).decode(),
                         snapshot=snapshot.model_dump(mode="json") if snapshot else None)


async def test_independent_engine_and_gearbox_services(sessions):
    async with sessions.begin() as session:
        session.add_all([
            row("101", "18.11.2026 9:10:11", 10000, works=[("Замена масла в двигателе", 1), ("ТО АКПП", 1)]),
            row("102", "20.11.2026 8:10:11", 10100, works=[("ТО ДВС", 1)]),
            row("103", "21.11.2026 9:10:11", 10300, reason="ТО АКПП"),
            row("104", "22.11.2026 9:10:11", 10400, works=[("Замена масляного насоса", 1)]),
            row("105", "28.11.2026 9:10:11", 10900, works=[("ТО АКПП", 1)]),
            row("106", "26.11.2026 8:10:11", 1000, plate=SECOND),
        ])
    data = await load_maintenance_anchors(sessions, now=NOW, plates=["A123BC00"])
    assert set(data) == {PLATE}
    item = data[PLATE]
    assert item.mileage == 10400
    assert item.measured_at == datetime(2026, 11, 22, 6, 10, 11, tzinfo=UTC)
    assert item.services.keys() == {"engine", "gearbox"}
    assert item.services["engine"].event_id == "1c:2026:102"
    assert item.services["engine"].mileage == 10100
    assert item.services["gearbox"].event_id == "1c:2026:103"
    earlier = await load_maintenance_anchors(sessions, now=datetime(2026, 11, 19, tzinfo=UTC))
    assert earlier[PLATE].services.keys() == {"engine", "gearbox"}
    assert (await load_maintenance_anchors(sessions, plates=set())) == {}


@pytest.mark.parametrize("stamp", ["20.11.2026", "20.11.2026 0:00:00", "20.11.2026 00:00:00"])
async def test_day_only_waits_for_next_moscow_midnight(sessions, stamp):
    async with sessions.begin() as session:
        session.add_all([row("1", "18.11.2026 11:00:00", 18000), row("2", stamp, 18400)])
    item = (await load_maintenance_anchors(sessions, now=datetime(2026, 11, 20, 20, 59, tzinfo=UTC)))[PLATE]
    assert item.mileage == 18000
    item = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert item.mileage == 18400
    assert item.measured_at == datetime(2026, 11, 20, 21, 0, tzinfo=UTC)


@pytest.mark.parametrize(("label", "actual", "verified"), [
    ("ТО ДВС", None, True), ("ТО ДВС", 0, True), ("ТО ДВС", 1, False),
    ("Рекомендовано ТО ДВС", 1, True), ("Осмотр после выполнения ТО ДВС", 1, True),
    ("Замена масляного насоса", 1, True), ("Доливка масла в АКПП", 1, True),
])
async def test_requires_a_performed_work_row_for_this_unit(sessions, label, actual, verified):
    async with sessions.begin() as session:
        session.add(row("21", "01.11.2026 11:00:00", 18000, works=[(label, actual)], verified=verified))
    assert not (await load_maintenance_anchors(sessions, now=NOW))[PLATE].services


async def test_ambiguous_vehicle_and_conflicting_odometer(sessions):
    async with sessions.begin() as session:
        session.add_all([CurrentFleetVehicleRow(code=code, registration=PLATE, model=model, plate=PLATE)
                         for code, model in [("10", "A"), ("11", "B")]])
        session.add_all([row("1", "18.11.2026 11:00:00", 16000), row("2", "18.11.2026 11:00:00", 60000, plate=SECOND),
                         row("3", "19.11.2026 11:00:00", 9500, plate=SECOND)])
    assert not await load_maintenance_anchors(sessions, now=NOW)


@pytest.mark.parametrize("work", ["ТО Джили", "Замена масла МКПП", "Замена масла КПП", "Поддон АКПП с/у"])
async def test_saved_demo_service_without_register_order_cannot_supply_a_service(sessions, work):
    draft = Draft(plate=PLATE, source_date=date(2026, 11, 20), mileage=14500,
                  ocr_engine="pdf:1c-order", source_contractor='ООО "УК ДЕМОСЕРВИС"',
                  source_reason="ТО ДВС + ТО АКПП",
                  works=[WorkLine(name=work, quantity=1, price=100, amount=100)], total=100)
    plan = prepare_fill(draft, now=NOW, test_save=True)
    async with sessions.begin() as session:
        session.add(row("N1", "15.11.2026 11:00:00", 14000, works=[("ТО ДВС", 1), ("ТО АКПП", 1)]))
        session.add(DraftRow(id="d", batch_id="b", content=draft.model_dump(mode="json"), version=1,
                             created_at=NOW, updated_at=NOW))
        session.add(FillJobRow(owner_id=1, draft_id="d", version=1, state="done", attempt=1, detail="",
                               pending_notice=False, queued_at=NOW, updated_at=NOW, mode="test_save", save_key="pdf",
                               saved_number="N2", prepared_plan=PLAN.dump_python(plan, mode="json")))
    item = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert {kind: anchor.mileage for kind, anchor in item.services.items()} == {"engine": 14000, "gearbox": 14000}


async def test_saved_order_neither_replaces_the_register_nor_restores_a_test_order(sessions):
    draft = Draft(plate=PLATE, source_date=date(2026, 11, 15), mileage=14000,
                  works=[WorkLine(name="ТО ДВС", quantity=1, price=100, amount=100)], total=100)
    plan = prepare_fill(draft, now=NOW, test_save=True)
    async with sessions.begin() as session:
        session.add(row("N1", "20.11.2026 11:00:00", 14500, works=[("Работы по замене масла АКПП", 1)]))
        session.add(DraftRow(id="d", batch_id="b", content=draft.model_dump(mode="json"), version=2,
                             created_at=NOW, updated_at=NOW))
        session.add(FillJobRow(owner_id=1, draft_id="d", version=2, state="done", attempt=1, detail="",
                               pending_notice=False, queued_at=NOW, updated_at=NOW, mode="test_save", save_key="one",
                               saved_number="N2", prepared_plan=PLAN.dump_python(plan, mode="json")))
    before = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert before.mileage == 14500 and set(before.services) == {"gearbox"}
    async with sessions.begin() as session:
        session.add(row("N2", "27.11.2026 10:00:00", 14000, reason=f"{TEST_REASON_PREFIX} ТО ДВС"))
        session.add(row("N3", "27.11.2026 09:00:00", 38000, reason=f"{TEST_REASON_PREFIX} Проверка"))
    assert (await load_maintenance_anchors(sessions, now=NOW))[PLATE] == before


@pytest.mark.parametrize(("work", "actual", "materials", "expected"), [
    ("Работы по ТО", 1, [("Масло моторное SAE 5W-40", 4), ("Фильтр масляный двигателя", 1)], True),
    ("Работы по ТО", None, [("Масло моторное", 4), ("Масляный фильтр", 1)], False),
    ("Работы по ТО", 1, [("Масло моторное", None), ("Масляный фильтр", 1)], False),
    ("Работы по ТО", 1, [("Масло моторное", 4), ("Фильтр масляный АКПП", 1)], False),
    ("Работы по ТО", 1, [("Масло АКПП", 4), ("Фильтр масляный", 1)], False),
    ("Долив моторного масла", 1, [("Масло моторное", 4), ("Масляный фильтр", 1)], False),
    ("Работы по ТО не выполнены", 1, [("Масло моторное", 4), ("Масляный фильтр", 1)], False),
])
async def test_generic_oil_service_requires_positive_work_and_engine_consumables(sessions, work, actual, materials,
                                                                                expected):
    async with sessions.begin() as session:
        session.add(row("21", "02.11.2026 14:09:21", 130000, reason="Регламентное ТО ДВС",
                        works=[(work, actual)], materials=materials))
    result = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert ("engine" in result.services) is expected


@pytest.mark.parametrize("reason", ["ТО 140 000", "ТО по регламенту", "Работы по ТО", "ТО ДВС, при необходимости"])
async def test_later_possible_engine_service_blocks_old_anchor(sessions, reason):
    async with sessions.begin() as session:
        session.add_all([
            row("1", "18.11.2026 11:00:00", 130000, works=[("ТО ДВС", 1)]),
            row("2", "20.11.2026 11:00:00", 140000, reason=reason),
        ])
    assert "engine" not in (await load_maintenance_anchors(sessions, now=NOW))[PLATE].services

@pytest.mark.parametrize(("reason", "works", "materials", "verified", "units"), [
    ("ТО ДВС", [], [], True, {"engine"}),
    ("ТО ДВС/КПП", [], [], True, {"engine", "gearbox"}),
    ("ТО ДВ С + ТО АКПП", [], [], True, {"engine", "gearbox"}),
    ("ТО ДВС; ТО КПП", [], [], True, {"engine", "gearbox"}),
    ("ТО ДВС + замена патрубка", [], [("Масло моторное", 4)], False, {"engine"}),
    ("ТО ДВС + регулировка углов колёс", [("ТО ДВС", 0)], [], True, {"engine"}),
    ("ТО ДВС. Пробег 140 000 км", [], [], True, {"engine"}),
    ("ТО ДВС с пометкой", [], [], True, {"engine"}),
    ("ТО КПП", [], [], True, {"gearbox"}),
    ("ТО МКПП", [], [], True, {"gearbox"}),
    ("Замена масла АКПП", [("ТО АКПП", 0)], [], True, {"gearbox"}),
    ("ТО АКПП + ТО ДВС отменено", [], [], True, {"gearbox"}),
    ("ТО ДВС; ТО КПП не выполнено", [], [], True, {"engine"}),
    ("ТО ДВС, не сделано; ТО КПП", [], [], True, {"gearbox"}),
    ("ТО ДВС; замена масла АКПП не сделана", [], [], True, {"engine"}),
    ("ТО ДВС + ТО АКПП, при необходимости", [], [], True, {"engine"}),
])
async def test_explicit_service_in_order_reason_is_sufficient(sessions, reason, works, materials, verified, units):
    async with sessions.begin() as session:
        session.add(row("1", "20.11.2026 11:00:00", 140000, reason=reason,
                        works=works, materials=materials, verified=verified))

    services = (await load_maintenance_anchors(sessions, now=NOW))[PLATE].services
    assert set(services) == units
    assert {service.event_id for service in services.values()} == {"1c:2026:1"}
    assert {service.mileage for service in services.values()} == {140000}


async def test_supply_request_does_not_invalidate_confirmed_engine_service(sessions):
    async with sessions.begin() as session:
        session.add_all([
            row("1", "18.11.2026 11:00:00", 130000, works=[("ТО ДВС", 1)]),
            row("2", "20.11.2026 11:00:00", 140000, reason="выдал расходники на ТО ДВС"),
        ])
    assert (await load_maintenance_anchors(sessions, now=NOW))[PLATE].services["engine"].mileage == 130000


@pytest.mark.parametrize(("reason", "units"), [
    ("ТО ДВС не выполнено", {"gearbox"}),
    ("ТО не выполнено", set()),
    ("ТО ДВС + ТО ДВС не выполнено", {"gearbox"}),
    ("ТО ДВС + ТО не выполнено", set()),
    ("ТО ДВС/КПП отменено", set()),
    ("Рекомендовано ТО ДВС/КПП", set()),
])
async def test_cancellation_does_not_certify_the_affected_service(sessions, reason, units):
    async with sessions.begin() as session:
        session.add(row("1", "18.11.2026 11:00:00", 130000, works=[("ТО ДВС/КПП", 1)], reason=reason))
    services = (await load_maintenance_anchors(sessions, now=NOW))[PLATE].services
    assert set(services) == units


@pytest.mark.parametrize("prefix", [TEST_REASON_PREFIX, LEGACY_TEST_REASON_PREFIX])
async def test_explicit_service_in_test_order_is_ignored(sessions, prefix):
    async with sessions.begin() as session:
        session.add_all([
            row("1", "18.11.2026 11:00:00", 130000, reason="ТО ДВС/КПП"),
            row("2", "20.11.2026 11:00:00", 132000, reason=f"{prefix} ТО ДВС/КПП"),
        ])
    anchors = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert anchors.mileage == 130000
    assert {unit: service.event_id for unit, service in anchors.services.items()} == {
        "engine": "1c:2026:1", "gearbox": "1c:2026:1",
    }


@pytest.mark.parametrize("saved_number,original_plate", [("2", PLATE), (None, PLATE), ("2", SECOND)])
async def test_explicit_service_does_not_promote_estimated_mileage(sessions, saved_number, original_plate):
    draft = Draft(
        plate=original_plate, source_date=date(2026, 11, 25), mileage=140000,
        pdf_mileage_adjustment=PdfMileageAdjustment(
            source_mileage=1, basis=PhotoMileageBasis(date=date(2026, 11, 18), mileage=130000, order_number="1"),
        ),
    )
    plan = replace(prepare_fill(draft, now=NOW, test_save=True),
                   supplier_pdf=True, pdf_mileage_adjustment=draft.pdf_mileage_adjustment)
    async with sessions.begin() as session:
        session.add_all([
            row("1", "18.11.2026 11:00:00", 130000, reason="ТО ДВС/КПП"),
            row("2", "27.11.2026 10:00:00", 140000, reason="ТО ДВС/КПП", works=[("ТО ДВС/КПП", 1)]),
            DraftRow(id="d", batch_id="b", content=draft.model_dump(mode="json"), version=1,
                     created_at=NOW, updated_at=NOW),
            FillJobRow(owner_id=1, draft_id="d", version=1, state="done" if saved_number else "uncertain",
                       attempt=1, detail="", pending_notice=False, queued_at=NOW, updated_at=NOW,
                       mode="test_save", save_key="estimate", saved_number=saved_number,
                       prepared_plan=PLAN.dump_python(plan, mode="json")),
        ])
    anchors = (await load_maintenance_anchors(sessions, now=NOW))[PLATE]
    assert anchors.mileage == 130000
    assert {unit: service.event_id for unit, service in anchors.services.items()} == {
        "engine": "1c:2026:1", "gearbox": "1c:2026:1",
    }
