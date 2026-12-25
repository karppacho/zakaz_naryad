"""Use the current 1C register, not old printouts or the bot's own drafts."""

from datetime import timedelta

import pytest
import test_maintenance_source as fixtures
from test_maintenance_source import NOW, PLATE, SECOND, row

from zakaz.fleet_store import HistoryStore
from zakaz.maintenance_source import load_maintenance_anchors, load_mileage_readings
from zakaz.one_c_search import FleetVehicle
from zakaz.storage import ServiceMeta, VehicleHistoryRow

sessions = fixtures.sessions
VIN = "XTA219010B0001234"
OTHER_VIN = "XWEHN512BK0001234"


async def current(sessions):
    await HistoryStore(sessions).replace_current_fleet((
        FleetVehicle(code="1", registration=PLATE, model="Car", vin=VIN, registration_certificate="1111111111"),
    ), started_at=NOW)


def order(plate, number, stamp, km, reason, *, vin=VIN, **kwargs):
    record = row(number, stamp, km, plate=plate, reason=reason, **kwargs)
    record.vin = vin
    return record


async def history(sessions):
    return (await load_mileage_readings(sessions, vehicle_codes={PLATE: "1"}, now=NOW))[PLATE]


async def test_exact_vin_transfers_service_once_and_keeps_engine_and_gearbox_independent(sessions):
    await current(sessions)
    async with sessions.begin() as s:
        s.add_all([
            order(SECOND, "1", "10.11.2026 10:00:00", 10_000, "ТО АКПП(полное)"),
            order(SECOND, "2", "11.11.2026 9:00:00", 10_200, "ТО ДВС"),
            order(PLATE, "2", "11.11.2026 09:00:00", 10_200, "ТО ДВС"),
            order(SECOND, "3", "12.11.2026 10:00:00", 10_500, "ТО КПП", vin=OTHER_VIN),
            order(SECOND, "4", "13.11.2026 10:00:00", 10_700, "ТО КПП", vin=None),
            order(PLATE, "5", "14.11.2026 10:00:00", 11_000, "Замена стартера"),
        ])
    before = await history(sessions)
    assert not before.review and not before.uncertain_services
    assert [(r.mileage, r.services) for r in before.readings] == [
        (10_000, ("gearbox",)), (10_200, ("engine",)), (11_000, ()),
    ]
    assert before == await history(sessions)
    anchors = (await load_maintenance_anchors(sessions, plates=[PLATE], now=NOW))[PLATE]
    assert {unit: a.mileage for unit, a in anchors.services.items()} == {"gearbox": 10_000, "engine": 10_200}


@pytest.mark.parametrize("reason,confirmed", [
    pytest.param("ТО ДВС, АКПП", ("engine", "gearbox"), id="comma"),
    pytest.param("ТО ДВС,АКПП", ("engine", "gearbox"), id="compact-comma"),
    pytest.param("ТО ДВС + АКПП", ("engine", "gearbox"), id="plus"),
    pytest.param("то двс+акпп", ("engine", "gearbox"), id="compact-lowercase-plus"),
    pytest.param("ТО ДВС + ремонт АКПП", ("engine",), id="gearbox-repair"),
    pytest.param("ТО ДВС, АКПП при необходимости", ("engine",), id="conditional-gearbox"),
    pytest.param("ТО ДВС + АКПП?", ("engine",), id="question"),
    pytest.param("ТО ДВС, АКПП — отказ клиента", ("engine",), id="gearbox-declined"),
    pytest.param("Рекомендовано ТО ДВС + АКПП", (), id="recommended"),
])
async def test_register_combined_service_reason(sessions, reason, confirmed):
    await current(sessions)
    async with sessions.begin() as s:
        s.add(order(PLATE, "1", "11.11.2026 09:00:00", 10_200, reason))

    result = await history(sessions)
    assert not result.review
    [reading] = result.readings
    anchors = (await load_maintenance_anchors(sessions, plates=[PLATE], now=NOW))[PLATE]

    assert reading.event_id == "1c:2026:1"
    assert reading.mileage == anchors.mileage == 10_200
    assert reading.services == confirmed
    assert set(anchors.services) == set(confirmed)
    for service in anchors.services.values():
        assert service.event_id == reading.event_id
        assert service.mileage == reading.mileage
        assert service.performed_at == reading.measured_at


@pytest.mark.parametrize("difference", ["mileage", "time", "revoked"])
async def test_contradictory_versions_of_a_moved_order_require_review(sessions, difference):
    await current(sessions)
    old = order(SECOND, "2", "11.11.2026 09:00:00", 10_200, "ТО ДВС")
    if difference == "revoked":
        old.vehicle_match_evidence = {"status": "revoked"}
    async with sessions.begin() as s:
        s.add_all([old, order(
            PLATE, "2", "11.11.2026 09:00:01" if difference == "time" else "11.11.2026 09:00:00",
            10_201 if difference == "mileage" else 10_200, "ТО ДВС",
        )])
    result = await history(sessions)
    assert result.review and not result.readings
    assert "engine" in result.uncertain_services


@pytest.mark.parametrize("reason,confirmed,uncertain", [
    ("ТО КПП", (), ("engine", "gearbox")),
    ("ТО ДВС + ТО КПП", ("engine",), ("gearbox",)),
])
async def test_copies_can_disagree_on_one_unit_without_losing_the_odometer(sessions, reason, confirmed, uncertain):
    await current(sessions)
    async with sessions.begin() as s:
        s.add_all([order(SECOND, "2", "11.11.2026 09:00:00", 10_200, "ТО ДВС"),
                   order(PLATE, "2", "11.11.2026 09:00:00", 10_200, reason)])
    result = await history(sessions)
    [reading] = result.readings
    assert not result.review and reading.mileage == 10_200
    assert reading.services == confirmed and result.uncertain_services == uncertain
    anchors = (await load_maintenance_anchors(sessions, plates=[PLATE], now=NOW))[PLATE]
    assert tuple(anchors.services) == confirmed


async def test_incomplete_history_cannot_restore_an_old_service(sessions):
    await current(sessions)
    async with sessions.begin() as s:
        s.add_all([order(SECOND, "2", "11.11.2026 09:00:00", 10_200, "ТО ДВС"),
                   ServiceMeta(key=f"fleet.partial_history_at.{SECOND}", value=NOW.isoformat())])
    result = await history(sessions)
    assert result.review and not result.readings
    assert not await load_maintenance_anchors(sessions, plates=[PLATE], now=NOW)


async def test_old_printout_does_not_veto_current_vin_or_add_a_service(sessions):
    await current(sessions)
    entry = order(PLATE, "1", "21.09.2026 16:01:13", 39_960, "ТО ДВС", works=[("ТО АКПП", 1)])
    entry.snapshot["vehicle_display"] = f"{PLATE} - 2222222222"
    entry.document_at = NOW - timedelta(days=4)
    entry.pdf = b"old"
    async with sessions.begin() as s:
        s.add_all([VehicleHistoryRow(plate=PLATE, checked_at=NOW), entry,
                   order(PLATE, "0", "01.07.2026 10:00:00", 29_930, "ТО")])
    result = await history(sessions)
    assert not result.review
    assert result.readings[-1].services == ("engine",)
    assert result.uncertain_services == ("gearbox",)


async def test_stale_snapshot_cannot_fill_missing_register_mileage(sessions):
    await current(sessions)
    entry = order(PLATE, "1", "21.09.2026 16:01:13", None, "ТО ДВС", works=[("ТО ДВС", 1)])
    entry.snapshot["mileage"] = 39_960
    entry.document_at = NOW - timedelta(days=4)
    entry.pdf = b"old"
    async with sessions.begin() as s:
        s.add_all([VehicleHistoryRow(plate=PLATE, checked_at=NOW), entry])
    result = await history(sessions)
    assert result.review and not result.readings and result.uncertain_services == ("engine",)
