"""One confirmed delta per service cycle; a fresh reading replaces, not adds to, GPS."""
from datetime import datetime
from pathlib import Path

import test_stels_recovery as fixture
from test_stels_recovery import (
    CODE,
    CURRENT,
    DAY,
    END,
    NOW,
    OLD,
    PLATE,
    START,
    UID,
    H,
    _order,
    _prove,
    _track,
)

from zakaz import mileage_commands
from zakaz.engine_due import evaluate
from zakaz.engine_due_stels import collect_stels
from zakaz.mileage_check import _stored_report
from zakaz.mileage_fleet import MileageVehicle, StelsBindingPeriod
from zakaz.mileage_ledger import MileageLedger
from zakaz.mileage_recovery_commands import review
from zakaz.storage import FleetOrderRow

sessions = fixture.sessions


async def _repair(sessions):
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026 06:00:00", 20040, "ТО КПП"))
        s.add(_order("022", "20.11.2026 12:00:00", 20100, "Ремонт подвески"))


async def test_last_order_is_visible_for_both_units_even_before_first_gps_day(sessions, monkeypatch):
    await _repair(sessions)
    async with sessions.begin() as s:
        car = await s.get(MileageVehicle, PLATE)
        car.services = {"engine": {"km": 999999}}
    [report] = await review(sessions, NOW)
    assert report["odometer_km"] == 20100 and report["estimate_km"] is None
    assert report["gps_from"] == START + 12 * H and report["gaps"] == ((START + 12 * H, END),)
    for unit, since, interval in (("engine", 10100, None), ("gearbox", 60, {(PLATE, CODE): 40000})):
        cycle = report["services"][unit]
        assert cycle["confirmed_since_service_km"] == since and cycle["estimated_since_service_km"] is None
        assert cycle["service_km"] == 20100 - since and cycle["later_order"]
        [reading] = await collect_stels(sessions, NOW, gearbox_intervals=interval)
        result = evaluate([reading], {}, unit=unit)
        assert not result.alerts
        assert f"{since} км" in result.review[0][2] and "20.11.2026" in result.review[0][2]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(mileage_commands, "datetime", Clock)
    status = "\n".join(await mileage_commands._status(Path(sessions.kw["bind"].url.database), PLATE))
    assert "999999" not in status and "10100 км" in status and "60 км" in status
    details = await _stored_report(sessions, PLATE, END, False, NOW)
    assert "10100 км" in details and "60 км" in details and "Расчётный одометр:" not in details


async def test_whole_track_rebases_at_repair_then_corrected_order_then_withdrawal(sessions):
    await _repair(sessions)
    await _prove(sessions)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    for repair, gps, engine, gearbox in ((20100, 120, 10100, 60), (20080, 120, 10080, 40), (None, 180, 10040, 0)):
        if repair != 20100:
            async with sessions.begin() as s:
                key = (PLATE, "022", "20.11.2026 12:00:00")
                row = await s.get(FleetOrderRow, key)
                if repair is None:
                    await s.delete(row)
                else:
                    corrected = _order(key[1], key[2], repair, "Ремонт подвески")
                    row.summary, row.snapshot = corrected.summary, corrected.snapshot
        [report] = await review(sessions, NOW)
        assert report["gps_km"] == gps
        assert report["estimate_km"] == (repair or 20040) + gps
        for unit, delta in (("engine", engine), ("gearbox", gearbox)):
            cycle = report["services"][unit]
            assert cycle["confirmed_since_service_km"] == delta
            assert cycle["estimated_since_service_km"] == delta + gps
        assert [a.action for a in evaluate(await collect_stels(sessions, NOW), {}).alerts] == ["verify"]
        details = await _stored_report(sessions, PLATE, END, False, NOW)
        assert f"После ТО ДВС с учётом GPS (оценка): {engine + gps} км." in details
        assert f"После ТО КПП с учётом GPS (оценка): {gearbox + gps} км." in details


async def test_date_only_order_does_not_count_its_own_day_and_no_order_does_not_invent_zero(sessions):
    await _prove(sessions)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026", 20100, "Шиномонтаж"))
    [row] = await review(sessions, NOW)
    assert row["gps_from"] == END and row["gps_km"] is None and row["day_only"]
    assert row["services"]["engine"]["confirmed_since_service_km"] == 10100
    assert row["services"]["engine"]["estimated_since_service_km"] is None
    async with sessions.begin() as s:
        await s.delete(await s.get(FleetOrderRow, (PLATE, "001", "01.06.2026")))
    [row] = await review(sessions, NOW)
    assert row["odometer_km"] == 20100
    assert all(c["confirmed_since_service_km"] is None and c["reason"] for c in row["services"].values())


async def test_missing_period_still_reports_independent_odometer_but_never_invites(sessions):
    async with sessions.begin() as s:
        await s.delete(await s.get(StelsBindingPeriod, (PLATE, CURRENT)))
        s.add(_order("021", "20.11.2026 09:00:00", 20200))
    [row] = await review(sessions, NOW)
    assert row["next"] == "confirm_binding" and row["estimate_km"] is None
    assert row["services"]["engine"]["confirmed_since_service_km"] == 10200
    [reading] = await collect_stels(sessions, NOW)
    assert reading.issue and reading.odometer_km == 20200 and reading.current_km is None
    assert not evaluate([reading], {}).alerts


async def test_ambiguous_service_blocks_only_one_cycle(sessions):
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026 09:00:00", 20070, "ТО КПП, при необходимости"))
    [row] = await review(sessions, NOW)
    assert row["services"]["engine"]["confirmed_since_service_km"] == 10070
    gearbox = row["services"]["gearbox"]
    assert gearbox["confirmed_since_service_km"] is None and gearbox["reason"]


async def test_service_is_its_own_anchor_when_there_was_no_later_order(sessions):
    async with sessions.begin() as s:
        await s.delete(await s.get(FleetOrderRow, (PLATE, "020", "19.11.2026")))
    [row] = await review(sessions, NOW)
    assert row["odometer_km"] == 10000 and row["estimate_km"] is None
    details = await _stored_report(sessions, PLATE, END, False, NOW)
    assert "Более позднего показания 1С нет." in details
    for cycle in row["services"].values():
        assert cycle["confirmed_since_service_km"] == 0
        assert cycle["estimated_since_service_km"] is None
        assert not cycle["later_order"]


async def test_partial_gps_above_threshold_is_not_a_confirmed_service_distance(sessions):
    await _repair(sessions)
    await _prove(sessions, start=START + 18 * H)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    [row] = await review(sessions, NOW)
    assert row["gps_km"] == 60 and row["estimate_km"] is None
    assert row["services"]["engine"]["confirmed_since_service_km"] == 10100
    assert row["services"]["engine"]["estimated_since_service_km"] is None
    actions = [a.action for a in evaluate(await collect_stels(sessions, NOW), {}).alerts]
    assert actions == ["verify"]


async def test_conflicting_order_cannot_supply_a_confirmed_delta_or_alert(sessions):
    async with sessions.begin() as s:
        order = _order("021", "20.11.2026 12:00:00", 20200)
        order.vin_conflict = True
        s.add(order)
    [row] = await review(sessions, NOW)
    assert row["next"] == "check_1c" and row["odometer_km"] is None and not row["services"]
    [reading] = await collect_stels(sessions, NOW)
    assert reading.confirmed_since_service_km is None and not evaluate([reading], {}).alerts


async def test_incomplete_register_keeps_only_the_dated_reading(sessions, monkeypatch):
    from zakaz.storage import ServiceMeta

    await _repair(sessions)
    async with sessions.begin() as s:
        s.add(ServiceMeta(key="fleet.order_register_incomplete", value="1"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW.astimezone(tz)

    monkeypatch.setattr(mileage_commands, "datetime", Clock)
    status = "\n".join(await mileage_commands._status(Path(sessions.kw["bind"].url.database), PLATE))
    check = await _stored_report(sessions, PLATE, END, False, NOW)
    for result in (status, check):
        assert "20100 км" in result and "10100 км" not in result and "свежий полный журнал" in result
