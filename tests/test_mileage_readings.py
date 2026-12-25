from datetime import UTC, date, datetime

import pytest
import test_maintenance_source as source_fixtures
from test_maintenance_source import NOW, PLATE, SECOND, row

from zakaz.domain import Draft, WorkLine
from zakaz.maintenance_source import load_mileage_readings
from zakaz.one_c_fill import PLAN, TEST_REASON_PREFIX, prepare_fill
from zakaz.storage import CurrentFleetVehicleRow, DraftRow, FillJobRow, FleetOrderRow

sessions = source_fixtures.sessions


@pytest.mark.parametrize(("reason", "confirmed", "uncertain"), [
    ("ТО АКПП", ("gearbox",), ()),
    ("ТО АКПП, при необходимости", (), ("gearbox",)),
])
async def test_readings_are_chronological_and_service_units_independent(sessions, reason, confirmed, uncertain):
    async with sessions.begin() as session:
        session.add_all([
            row("12", "22.11.2026 14:10:00", 10600, works=[("ТО ДВС", 1)]),
            row("11", "20.11.2026 11:10:00", 10500, reason=reason),
            row("13", "23.11.2026 18:00:00", 10800, works=[("Шиномонтаж", 1)]),
        ])
    async with sessions.begin() as session:
        session.add(row("10", "18.11.2026", 10000, works=[("ТО ДВС", 1), ("ТО АКПП", 1)]))
    data = (await load_mileage_readings(sessions, now=NOW, plates=[PLATE]))[PLATE]
    assert [r.mileage for r in data.readings] == [10000, 10500, 10600, 10800]
    assert [r.services for r in data.readings] == [("engine", "gearbox"), confirmed, ("engine",), ()]
    first = data.readings[0]
    assert first.day_only
    assert first.measured_at == datetime(2026, 11, 17, 21, tzinfo=UTC)
    assert first.gps_from == datetime(2026, 11, 18, 21, tzinfo=UTC)
    assert data.uncertain_services == uncertain
    assert not data.review


async def test_conflicts_do_not_replace_confirmed_reading_and_valid_reading_recovers(sessions):
    async with sessions.begin() as session:
        session.add_all([
            row("10", "15.11.2026 14:00:00", 100000),
            row("11", "16.11.2026 14:00:00", 95000, works=[("ТО ДВС", 1)]),
            row("12", "17.11.2026 14:00:00", 101000),
            row("13", "17.11.2026 14:00:00", 102000),
            row("14", "18.11.2026 14:00:00", 3000000),
        ])
    data = (await load_mileage_readings(sessions, now=NOW))[PLATE]
    assert [r.event_id for r in data.readings] == ["1c:2026:10"]
    assert len(data.review) == 3
    assert data.uncertain_services == ("engine",)
    async with sessions.begin() as session:
        session.add(row("15", "19.11.2026 14:00:00", 100910, works=[("ТО ДВС", 1)]))
    data = (await load_mileage_readings(sessions, now=NOW))[PLATE]
    assert [r.mileage for r in data.readings] == [100000, 100910]
    assert not data.uncertain_services


async def test_conflicting_vehicle_or_document_identity_is_reported(sessions):
    broken = row("3", "20.11.2026 14:00:00", 12000, works=[("ТО КПП", 1)], plate=SECOND)
    broken.snapshot["plate"] = PLATE
    async with sessions.begin() as session:
        session.add_all([broken, row("1", "18.11.2026 11:00:00", 11500, plate=SECOND),
                         row("2", "18.11.2026 11:00:00", 11400)])
        session.add_all([CurrentFleetVehicleRow(code=code, registration=PLATE, model="", plate=PLATE) for code in ("1", "2")])
    data = await load_mileage_readings(sessions, now=NOW)
    assert not data[PLATE].readings and any("несколько машин" in issue for issue in data[PLATE].review)
    assert [r.mileage for r in data[SECOND].readings] == [11500]
    assert any("госномера" in issue for issue in data[SECOND].review)
    assert await load_mileage_readings(sessions, plates=set()) == {}


async def test_corrected_document_preserves_its_id_across_years(sessions):
    number = "25123180005"
    stamp = "31.12.2025 23:10:00"
    async with sessions.begin() as session:
        session.add(row(number, stamp, 47800))
    before = (await load_mileage_readings(sessions, now=NOW))[PLATE].readings
    async with sessions.begin() as session:
        old = await session.get(FleetOrderRow, (PLATE, number, stamp))
        await session.delete(old)
        session.add(row(number, "01.01.2026 09:00:00", 47850))
    after = (await load_mileage_readings(sessions, now=NOW))[PLATE].readings
    assert len(before) == len(after) == 1
    assert before[0].event_id == after[0].event_id == "1c:2025:25123180005"
    assert after[0].mileage == 47850 and after[0].measured_at > before[0].measured_at


async def test_register_replaces_local_date_mileage_and_service_kind_even_for_test_save(sessions):
    draft = Draft(plate=PLATE, source_date=date(2026, 11, 11), mileage=13700,
                  works=[WorkLine(name="ТО ДВС", quantity=1, price=50, amount=50)], total=50)
    plan = prepare_fill(draft, now=NOW, test_save=True)
    async with sessions.begin() as session:
        session.add(DraftRow(id="d", batch_id="b", version=2, content=draft.model_dump(mode="json"),
                             created_at=NOW, updated_at=NOW))
        session.add(FillJobRow(owner_id=1, draft_id="d", version=2, state="done", attempt=1, detail="",
                               pending_notice=False, queued_at=NOW, updated_at=NOW, mode="test_save", save_key="one",
                               saved_number="26112780008", prepared_plan=PLAN.dump_python(plan, mode="json")))
        session.add(row("26111580004", "15.11.2026 14:00:00", 14000))
    initial = (await load_mileage_readings(sessions, now=NOW))[PLATE]
    assert [r.mileage for r in initial.readings] == [14000]
    async with sessions.begin() as session:
        session.add(row("26112780008", "27.11.2026 10:00:00", 13700, reason=f"{TEST_REASON_PREFIX} ТО ДВС"))
    assert (await load_mileage_readings(sessions, now=NOW))[PLATE] == initial
    async with sessions.begin() as session:
        key = (PLATE, "26112780008", "27.11.2026 10:00:00")
        official = await session.get(FleetOrderRow, key)
        official.summary = row(key[1], key[2], 14_500, reason="ТО КПП").summary
    current = (await load_mileage_readings(sessions, now=NOW))[PLATE]
    assert [r.mileage for r in current.readings] == [14000, 14500]
    assert current.readings[-1].measured_at == datetime(2026, 11, 27, 7, tzinfo=UTC)
    assert current.readings[-1].services == ("gearbox",)
    async with sessions.begin() as session:
        await session.delete(await session.get(FleetOrderRow, key))
    assert (await load_mileage_readings(sessions, now=NOW))[PLATE] == initial


async def test_impossible_first_date_and_odometer_cannot_poison_recent_history(sessions):
    async with sessions.begin() as session:
        session.add_all([
            row("20011200001", "12.01.0120 2:00:00", 138000, reason="ТО на 138000"),
            row("1", "18.11.2026 11:00:00", 34000020, plate=SECOND),
            row("2", "19.11.2026 11:00:00", 131000, works=[("ТО ДВС", 1)]),
            row("3", "19.11.2026 11:00:00", 131000, works=[("ТО ДВС", 1)], plate=SECOND),
        ])
    result = await load_mileage_readings(sessions, now=NOW)
    assert [r.mileage for r in result[PLATE].readings] == [131000]
    assert any("дата" in item.lower() for item in result[PLATE].review)
    assert [r.mileage for r in result[SECOND].readings] == [131000]
    assert any("начальный пробег" in item for item in result[SECOND].review)



async def test_old_credible_order_and_over_a_million_km_remain_valid(sessions):
    async with sessions.begin() as session:
        session.add_all([
            row("03020200001", "02.02.2003 12:00:00", 180000),
            row("2", "18.11.2026 11:00:00", 1100000, works=[("ТО ДВС", 1)]),
            row("3", "19.11.2026 11:00:00", 1100100),
        ])
    history = (await load_mileage_readings(sessions, now=NOW))[PLATE]
    assert [reading.mileage for reading in history.readings] == [180000, 1100000, 1100100]
    assert not history.review
