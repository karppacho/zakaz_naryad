import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.domain import Draft
from zakaz.drivematics_store import (
    DrivematicsBase,
    DrivematicsReadingRow,
    DrivematicsReportRow,
    save_report,
)
from zakaz.drivematics_xlsx import DrivematicsRow
from zakaz.engine_due import EngineReading, SourceUnavailable, evaluate
from zakaz.engine_due_daily import check_daily
from zakaz.engine_due_drivematics import collect_drivematics, collect_drivematics_with_coverage
from zakaz.one_c_fill import PLAN, TEST_REASON_PREFIX, prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument, SnapshotLine
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    DraftRow,
    FillJobRow,
    FleetOrderRow,
    OilVehicleRow,
    ServiceMeta,
    VehicleHistoryRow,
)
from zakaz.telematics_schedule import DRIVEMATICS_TIME, moscow_slot

NOW = datetime(2026, 12, 1, 13, tzinfo=UTC)
EXPORTED = NOW - timedelta(hours=2)
PLATE = "А123ВС000"
OTHER_PLATE = "В456ЕК000"
VIN = "XTA219010B0001234"
OTHER_VIN = "XWEHN512BK0001234"
CODE = "001"
SECOND_CODE = "002"
STS = "1234567890"
OTHER_STS = "2345678901"
FIRST = DrivematicsRow(vin=VIN, mileage_km=20_100, number=PLATE, model="Granta")
_ORDER = TypeAdapter(OrderCandidate)


@pytest.fixture
async def databases(tmp_path):
    working = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'onec.db'}")
    report = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reports.db'}")
    async with working.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(ServiceMeta.__table__.insert(), {
            "key": "fleet.order_register_at", "value": NOW.replace(hour=6).isoformat(),
        })
        await connection.execute(ServiceMeta.__table__.insert(), {"key": CURRENT_FLEET_CATALOGUE, "value": "2026-11-01T22:00:00+00:00"})
        await connection.execute(ServiceMeta.__table__.insert(), {
            "key": f"{CURRENT_FLEET_CATALOGUE}.vins",
            "value": json.dumps({"captured_at": "2026-11-01T22:00:00+00:00", "vins": {CODE: VIN, SECOND_CODE: OTHER_VIN}}),
        })
        await connection.run_sync(DrivematicsBase.metadata.create_all)
    async with report.begin() as connection:
        await connection.run_sync(DrivematicsBase.metadata.create_all)
    try:
        yield async_sessionmaker(working), async_sessionmaker(report)
    finally:
        await working.dispose()
        await report.dispose()


def _row(number, stamp, km, *, vin=VIN, plate=PLATE, actual=None, reason="",
         snapshot_vin=None, conflict=False, code=None, evidence=None, work="ТО ДВС"):
    order = OrderCandidate(number, stamp, plate, km, reason=reason)
    snapshot = OneCSnapshot(
        document=SnapshotDocument(number=number, date=stamp),
        vehicle_display=plate, plate=plate, mileage=km, vin=snapshot_vin,
        source_identity_verified=True,
        works=[SnapshotLine(name=work, quantity_actual=actual, quantity_planned=1)]
        if actual is not None else [],
    )
    return FleetOrderRow(
        plate=plate, number=number, order_date=stamp, vin=vin, vin_conflict=conflict,
        summary=_ORDER.dump_json(order).decode(),
        snapshot=snapshot.model_dump(mode="json"),
        vehicle_code=code, vehicle_match_evidence=evidence,
    )


async def _write(sessions, *orders, plates=(PLATE,), extra=()):
    async with sessions.begin() as session:
        for plate in plates:
            session.add(VehicleHistoryRow(plate=plate, checked_at=NOW))
        certificates = {car.code: car.registration_certificate for car in extra if isinstance(car, OilVehicleRow)}
        for car in extra:
            if isinstance(car, CurrentFleetVehicleRow):
                car.registration_certificate = certificates.get(car.code)
        for index, plate in enumerate(plates, start=1):
            session.add(CurrentFleetVehicleRow(code=f"00{index}", plate=plate, registration=plate, model="Granta",
                                              registration_certificate=certificates.get(f"00{index}")))
        session.add_all([*orders, *extra])


async def _report(sessions, *rows, at=EXPORTED):
    return await save_report(
        sessions, source_name="Машины.xlsx", exported_at=at,
        content_sha256=sha256(repr(rows).encode()).hexdigest(), rows=rows,
    )


async def _timed_report(sessions, *rows, at=EXPORTED):
    """Synthetic dashboard observation taken at export; ordinary XLSX has no clock."""
    await _report(sessions, *rows, at=at)
    at = at.astimezone(UTC)
    async with sessions.begin() as session:
        report_id = select(DrivematicsReportRow.id).where(DrivematicsReportRow.exported_at == at)
        await session.execute(update(DrivematicsReadingRow).where(
            DrivematicsReadingRow.report_id.in_(report_id),
        ).values(measured_at=at))


def _maintained(**kwargs):
    return _row("101", "20.11.2026 10:00:00", 10_000, actual=1, **kwargs)


@pytest.mark.parametrize("current", [49_999, 50_000, 50_001])
async def test_gearbox_due_uses_independent_history_and_the_confirmed_interval(databases, current):
    primary, reports = databases
    await _write(primary, _row("101", "01.06.2026 10:00:00", 10_000, actual=1, work="ТО АКПП"),
                 _row("102", "29.11.2026 10:00:00", 49_990))
    await _timed_report(reports, replace(FIRST, mileage_km=current))

    rows, _ = await collect_drivematics_with_coverage(primary, NOW, report_sessions=reports,
                                                      gearbox_intervals={(PLATE, CODE): 40_000})
    assert rows == [EngineReading("drivematics", "1c:001", PLATE, "1c:2026:101", 10_000, current,
                                  interval_km=40_000)]
    digest = evaluate(rows, {}, unit="gearbox")
    assert not digest.review
    assert [alert.overrun_km for alert in digest.alerts] == ([1] if current == 50_001 else [])
    [engine] = await collect_drivematics(primary, NOW, report_sessions=reports)
    assert "нет подтверждённого ТО ДВС" in engine.issue


@pytest.mark.parametrize("reason", ["ТО АКПП", "ТО 50 000"])
async def test_gearbox_due_uses_the_new_order_only_when_the_reason_identifies_the_unit(databases, reason):
    primary, reports = databases
    await _write(primary, _row("101", "01.06.2026 10:00:00", 10_000, actual=1, work="ТО АКПП"),
                 _row("102", "29.11.2026 10:00:00", 49_990, reason=reason))
    await _timed_report(reports, replace(FIRST, mileage_km=50_001))

    [reading], _ = await collect_drivematics_with_coverage(primary, NOW, report_sessions=reports,
                                                           gearbox_intervals={(PLATE, CODE): 40_000})
    if reason == "ТО АКПП":
        assert reading.service_id == "1c:2026:102" and reading.service_km == 49_990 and reading.issue is None
    else:
        assert reading.service_id is None and "Последнее ТО КПП" in reading.issue
    assert not evaluate([reading], {}, unit="gearbox").alerts


async def test_morning_digest_accepts_only_an_export_from_todays_slot(databases):
    working, reports = databases
    await _write(working, _maintained())
    sending = NOW.replace(hour=7, minute=30)  # 10:30 МСК
    slot = moscow_slot(sending, DRIVEMATICS_TIME)
    for earlier in (slot - timedelta(days=1), slot - timedelta(seconds=1)):
        await _timed_report(reports, FIRST, at=earlier)
        with pytest.raises(SourceUnavailable, match="Утренний отчёт"):
            await collect_drivematics(working, sending, report_sessions=reports, not_before=slot)
    assert (await collect_drivematics(working, sending, report_sessions=reports))[0].issue is None
    await _timed_report(reports, FIRST, at=slot)
    result, = await collect_drivematics(working, sending, report_sessions=reports, not_before=slot)
    assert result.current_km == FIRST.mileage_km and result.issue is None


async def test_morning_export_reaches_one_combined_digest_at_half_past(databases, monkeypatch):
    import zakaz.engine_due_stels as stels

    working, reports = databases
    await _write(working, _maintained())
    sending = NOW.replace(hour=7, minute=30)
    await _timed_report(reports, replace(FIRST, mileage_km=20_150), at=moscow_slot(sending, DRIVEMATICS_TIME))
    stels_car = EngineReading("stels", "1c:other", OTHER_PLATE, "1c:2026:205", 40_000, 50_200)
    monkeypatch.setattr(stels, "collect_stels", AsyncMock(return_value=[stels_car]))
    settings = Settings(_env_file=None, engine_due_chat_id=123, one_c_read_enabled=True,
                        drivematics_database=Path(reports.kw["bind"].url.database))
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)))
    service = SimpleNamespace(sessions=working, get_role=AsyncMock(return_value="worker"))

    assert await check_daily(service, bot, settings, sending - timedelta(seconds=1)) == "wait"
    bot.send_message.assert_not_awaited()
    assert await check_daily(service, bot, settings, sending) == "sent"
    assert await check_daily(service, bot, settings, sending + timedelta(minutes=5)) == "done"
    assert bot.send_message.await_count == 1
    message = bot.send_message.await_args.args[1]
    assert PLATE in message and OTHER_PLATE in message


async def test_exact_vin_has_a_real_service_with_the_report_in_a_separate_database(databases):
    main, reports = databases
    await _write(main, _maintained(), _row("102", "30.11.2026 12:00:00", 19_900))
    await _timed_report(reports, FIRST, at=EXPORTED - timedelta(days=1))
    await _timed_report(reports, FIRST)
    # A standalone report DB has no 1C tables, while the 1C DB has no report.
    with pytest.raises(SourceUnavailable, match="Нет импортированного"):
        await collect_drivematics(main, NOW)
    result = await collect_drivematics(main, NOW, report_sessions=reports)
    assert result == [EngineReading("drivematics", "1c:001", PLATE, "1c:2026:101", 10_000, 20_100)]
    assert await collect_drivematics(main, NOW, report_sessions=reports) == result


async def test_absence_from_latest_report_does_not_reuse_previous_vehicles(databases):
    main, _ = databases
    await _write(main, _maintained())
    await _report(main, FIRST, at=EXPORTED - timedelta(days=1))
    await _report(main, replace(FIRST, vin=OTHER_VIN, number=OTHER_PLATE))
    [result] = await collect_drivematics(main, NOW)
    assert result.vehicle_key == f"vin:{OTHER_VIN}"
    assert result.issue


@pytest.mark.parametrize(("hours", "message"), [(27, "старше 26"), (-1, "позднее")])
async def test_date_of_latest_report_is_a_freshness_gate(databases, hours, message):
    main, _ = databases
    await _report(main, FIRST, at=NOW - timedelta(hours=hours))
    with pytest.raises(SourceUnavailable, match=message):
        await collect_drivematics(main, NOW)


async def test_exactly_26_hours_is_fresh(databases):
    main, _ = databases
    await _write(main, _maintained(), _row("102", "30.11.2026 12:00:00", 19_900))
    await _timed_report(main, FIRST, at=NOW - timedelta(hours=26))
    [result] = await collect_drivematics(main, NOW)
    assert result.current_km == 20_100 and result.issue is None


@pytest.mark.parametrize("number", ["A123 BC 000", ""])
async def test_valid_alias_or_blank_number_needs_exact_vin_in_1c(databases, number):
    main, _ = databases
    await _write(main, _maintained())
    await _timed_report(main, replace(FIRST, number=number))
    [result] = await collect_drivematics(main, NOW)
    assert result.plate == PLATE
    assert result.vehicle_key == "1c:001"
    assert result.issue is None


@pytest.mark.parametrize("number", [OTHER_PLATE, "A123BC", "<нет номера>"])
async def test_a_wrong_report_plate_cannot_be_replaced_silently_by_vin(databases, number):
    main, _ = databases
    await _write(main, _maintained(), plates=(PLATE, OTHER_PLATE))
    await _report(main, replace(FIRST, number=number))
    [result] = await collect_drivematics(main, NOW)
    assert result.issue
    assert result.vehicle_key == f"vin:{VIN}" and result.service_id is None
    if number != OTHER_PLATE:
        assert result.plate == VIN


async def test_corrupted_vin_is_counted_for_review(databases):
    main, _ = databases
    await _write(main, _maintained())
    await _report(main, FIRST)
    async with main.begin() as session:
        await session.execute(update(DrivematicsReadingRow).values(vin="0" * 17))
    [result] = await collect_drivematics(main, NOW)
    assert result.plate == PLATE
    assert "VIN" in result.issue and result.service_id is None


async def test_absent_current_card_keeps_an_old_service_out_of_auto_alerts(databases):
    main, _ = databases
    await _write(main, _maintained(), plates=())
    await _report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.issue
    assert result.vehicle_key == f"vin:{VIN}"


async def test_two_vins_under_one_report_plate_both_require_review(databases):
    main, _ = databases
    await _write(main, _maintained())
    await _report(main, FIRST, replace(FIRST, vin=OTHER_VIN, number="A123BC000"))
    results = await collect_drivematics(main, NOW)
    assert len(results) == 2 and all(r.issue and r.service_id is None for r in results)


async def test_older_different_vin_orders_do_not_contribute_mileage_or_service(databases):
    main, _ = databases
    await _write(
        main, _maintained(),
        _row("100", "19.11.2026 10:00:00", 99_000, vin=OTHER_VIN, actual=1),
    )
    await _timed_report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.service_id == "1c:2026:101" and result.issue is None


@pytest.mark.parametrize(("vin", "conflict", "snapshot_vin", "case"), [
    (OTHER_VIN, False, None, "другой VIN"),
    (None, False, None, "VIN неизвестен"),
    (None, True, None, "VIN спорный"),
    (VIN, False, OTHER_VIN, "оригинал содержит другой VIN"),
])
async def test_recent_identity_conflict_only_goes_to_review(databases, vin, conflict, snapshot_vin, case):
    main, _ = databases
    await _write(main, _maintained(), _row(
        "102", "30.11.2026 10:00:00", 19_900, vin=vin, conflict=conflict, snapshot_vin=snapshot_vin,
    ))
    await _report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.issue and result.service_id is None, case


def _oil(code, certificate):
    return OilVehicleRow(code=code, plate=PLATE, registration_certificate=certificate,
                         model="Granta", gearbox="")


@pytest.mark.parametrize("linked_elsewhere", [False, True])
async def test_possible_service_between_vin_confirmations_requires_own_card(databases, linked_elsewhere):
    main, _ = databases
    known = {
        "basis": "master_full_vin", "sts": STS, "master_vin": VIN,
        "unique_vin_for_plate": True, "other_cards_missing_vin": [],
    }
    alternative = (
        {"code": SECOND_CODE, "evidence": {"basis": "last_order_certificate", "sts": OTHER_STS}}
        if linked_elsewhere else {}
    )
    await _write(
        main, _maintained(code=CODE, evidence=known),
        _row("100", "19.11.2026 10:00:00", 9000, vin=OTHER_VIN, code=SECOND_CODE,
             evidence={"basis": "last_order_certificate", "sts": OTHER_STS}),
        _row("102", "27.11.2026 10:00:00", 16_000, vin=None, reason="ТО ДВС", **alternative),
        _row("103", "30.11.2026 10:00:00", 19_900),
        extra=[
            CurrentFleetVehicleRow(code=SECOND_CODE, plate=PLATE, registration=PLATE, model="Granta"),
            _oil(CODE, STS), _oil(SECOND_CODE, OTHER_STS),
        ],
    )
    await _timed_report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    if linked_elsewhere:
        assert result.service_id == "1c:2026:101" and result.issue is None
    else:
        assert result.service_id is None and "Принадлежность более нового ТО" in result.issue


async def test_duplicate_plates_need_evidence_for_every_current_card(databases):
    main, _ = databases
    evidence = {
        "basis": "master_full_vin", "sts": STS, "master_vin": VIN,
        "unique_vin_for_plate": True, "other_cards_missing_vin": [],
    }
    other = CurrentFleetVehicleRow(code=SECOND_CODE, plate=PLATE, registration=PLATE, model="Granta")
    await _write(
        main, _maintained(code=CODE, evidence=evidence),
        _row("100", "19.11.2026 10:00:00", 9000, vin=OTHER_VIN, code=SECOND_CODE,
             evidence={"basis": "last_order_certificate", "sts": OTHER_STS}),
        extra=[other, _oil(CODE, STS), _oil(SECOND_CODE, OTHER_STS)],
    )
    await _timed_report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.issue is None and result.vehicle_key == "1c:001"

    async with main.begin() as session:
        session.add_all([
            CurrentFleetVehicleRow(code="003", plate=PLATE, registration=PLATE, model="Granta"),
            _oil("003", "3456789012"),
        ])
    [result] = await collect_drivematics(main, NOW)
    assert result.issue and result.vehicle_key == f"vin:{VIN}"


@pytest.mark.parametrize(("mileage", "actual", "expected_service"), [
    (0, 1, None), (9900, 1, None), (19_900, 0, "1c:2026:102"), (19_900, None, "1c:2026:102"),
])
async def test_newer_engine_order_needs_valid_mileage_but_not_work_rows(
    databases, mileage, actual, expected_service,
):
    main, _ = databases
    await _write(main, _maintained(), _row(
        "102", "30.11.2026 12:00:00", mileage, actual=actual, reason="ТО ДВС",
    ))
    await _timed_report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.vehicle_key == "1c:001"
    assert result.service_id == expected_service
    assert bool(result.issue) == (expected_service is None)


async def test_register_not_local_write_mode_defines_a_test_order(databases):
    main, _ = databases
    draft = Draft(plate=PLATE, mileage=19_000, source_date=NOW.date())
    plan = prepare_fill(draft, now=NOW, test_save=True)
    await _write(
        main, _maintained(),
        _row("102", "30.11.2026 14:00:00", 20_000, actual=1, reason=f"{TEST_REASON_PREFIX} ТО ДВС"),
        _row("103", "30.11.2026 13:00:00", 19_900, reason="ТО ДВС"),
        extra=[
            DraftRow(id="d", batch_id="b", content=draft.model_dump(mode="json"), version=1,
                     created_at=NOW, updated_at=NOW),
            FillJobRow(
                owner_id=1, draft_id="d", version=1, state="done", attempt=1, detail="",
                pending_notice=False, queued_at=NOW, updated_at=NOW, mode="test_save",
                save_key="test-key", saved_number="103", prepared_plan=PLAN.dump_python(plan, mode="json"),
            ),
        ],
    )
    await _timed_report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert result.service_id == "1c:2026:103" and result.issue is None


@pytest.mark.parametrize(("mileage", "prior", "measured_at", "message"), [
    (0, None, None, "положительного"),
    (19_800, None, None, "ниже или старше"),
    (20_100, 21_000, None, "уменьшился"),
    (99_000, None, None, "скачок"),
    (25_000, 20_000, None, "между отчётами"),
    (20_100, None, EXPORTED + timedelta(minutes=1), "Время замера"),
    (20_100, None, NOW - timedelta(days=2), "Время замера"),
])
async def test_anomalous_current_odometer_is_never_an_automatic_reading(
    databases, mileage, prior, measured_at, message,
):
    main, _ = databases
    await _write(main, _maintained(), _row("102", "30.11.2026 12:00:00", 19_900))
    if prior:
        await _report(main, replace(FIRST, mileage_km=prior), at=EXPORTED - timedelta(hours=1))
    await _report(main, replace(FIRST, mileage_km=mileage))
    if measured_at is not None:
        async with main.begin() as session:
            await session.execute(update(DrivematicsReadingRow).values(measured_at=measured_at))
    [result] = await collect_drivematics(main, NOW)
    assert message in result.issue
    assert result.current_km is None


async def test_latest_service_after_export_blocks_older_odometer(databases):
    main, _ = databases
    await _write(main, _maintained(), _row("102", "01.12.2026 15:00:00", 19_900, actual=1))
    await _report(main, FIRST)
    [result] = await collect_drivematics(main, NOW)
    assert "ниже или старше" in result.issue
    assert result.service_id is None

async def test_digest_uses_one_report_and_marks_missing_or_unconfirmed_members(databases):
    from zakaz.drivematics_roster import approve_roster
    from zakaz.engine_due import format_coverage
    from zakaz.engine_due_daily import collect_digest

    working, reports = databases
    database = Path(reports.kw["bind"].url.database)
    await _write(working, _maintained())
    slot = NOW.replace(hour=7, minute=0)
    cutoff = slot + timedelta(minutes=30)
    approve_roster(database, [VIN, OTHER_VIN], NOW.date(), 0, "Проверка состава", confirmed_at=slot)

    third_vin = "JH4KA8260MC000001"
    third = replace(FIRST, vin=third_vin, number="А516ВК000")
    await _timed_report(reports, replace(FIRST, mileage_km=20_150), third, at=slot)
    await _timed_report(reports, replace(FIRST, vin=third_vin, number="А516ВК000"), at=slot + timedelta(minutes=5))
    result = await collect_digest(working, cutoff, database, morning_only=True, deadline=cutoff)
    assert result.drivematics.missing == 1
    assert result.drivematics.outside_roster == 1
    assert result.drivematics.exported_at == slot
    assert result.coverage["drivematics"] == (2, 1)
    assert [alert.plate for alert in result.alerts] == [PLATE]
    assert "1 из 2 ожидаемых VIN" in format_coverage(result)
    assert "частичная выгрузка" in format_coverage(result)


async def test_late_import_does_not_replace_morning_snapshot(databases):
    from zakaz.drivematics_roster import approve_roster, record_export_receipt
    from zakaz.engine_due_drivematics import collect_drivematics_with_coverage

    working, reports = databases
    database = Path(reports.kw["bind"].url.database)
    await _write(working, _maintained())
    slot = NOW.replace(hour=7, minute=0)
    cutoff = slot + timedelta(minutes=30)
    approve_roster(database, [VIN, OTHER_VIN], NOW.date(), 0, "Проверка состава", confirmed_at=slot)
    early = FIRST,
    late = FIRST, replace(FIRST, vin=OTHER_VIN, number=OTHER_PLATE)
    late_export = cutoff - timedelta(seconds=1)
    await _report(reports, *early, at=slot)
    await _report(reports, *late, at=late_export)
    record_export_receipt(database, slot, sha256(repr(early).encode()).hexdigest(), slot)
    record_export_receipt(
        database, late_export, sha256(repr(late).encode()).hexdigest(), cutoff + timedelta(seconds=1)
    )
    result, coverage = await collect_drivematics_with_coverage(
        working, cutoff + timedelta(minutes=1), report_sessions=reports, database=database,
        not_before=slot, deadline=cutoff,
    )
    assert [row.plate for row in result] == [PLATE]
    assert coverage.missing == 1


async def test_anomalous_previous_export_does_not_poison_next_valid_reading(databases):
    working, reports = databases
    await _write(working, _maintained(), _row("102", "01.12.2026 10:00:00", 19_900))
    at = NOW - timedelta(hours=1)
    await _timed_report(reports, replace(FIRST, mileage_km=20_100), at=at - timedelta(minutes=10))
    await _timed_report(reports, replace(FIRST, mileage_km=200_100), at=at - timedelta(minutes=5))
    await _timed_report(reports, replace(FIRST, mileage_km=20_150), at=at)
    row, = await collect_drivematics(working, NOW, report_sessions=reports)
    assert row.issue is None
    assert row.current_km == 20_150


async def test_later_partial_regression_blocks_only_affected_vin(databases):
    from zakaz.drivematics_roster import approve_roster
    from zakaz.engine_due_drivematics import collect_drivematics_with_coverage

    working, reports = databases
    database = Path(reports.kw["bind"].url.database)
    second = replace(FIRST, vin=OTHER_VIN, number=OTHER_PLATE, mileage_km=20_150)
    await _write(working, _maintained(), _row("102", "20.11.2026 10:01:00", 10_000,
                 vin=OTHER_VIN, plate=OTHER_PLATE, actual=1), plates=(PLATE, OTHER_PLATE))
    slot = NOW.replace(hour=7, minute=0)
    cutoff = slot + timedelta(minutes=30)
    approve_roster(database, [VIN, OTHER_VIN], NOW.date(), 0, "Проверка состава", confirmed_at=slot)
    await _timed_report(reports, FIRST, second, at=slot)
    await _timed_report(reports, replace(FIRST, mileage_km=18_000), at=slot + timedelta(minutes=5))
    result, coverage = await collect_drivematics_with_coverage(
        working, cutoff, report_sessions=reports, database=database, not_before=slot, deadline=cutoff,
    )
    assert coverage.matched == coverage.expected == 2
    assert next(row for row in result if row.plate == PLATE).issue
    assert next(row for row in result if row.plate == OTHER_PLATE).current_km == 20_150

async def test_partial_coverage_without_alerts_keeps_delivery_silent(databases, monkeypatch, caplog):
    import zakaz.engine_due_stels as stels
    from zakaz.drivematics_roster import approve_roster

    working, reports = databases
    database = Path(reports.kw["bind"].url.database)
    await _write(working, _maintained())
    sending = NOW.replace(hour=7, minute=30)
    slot = sending - timedelta(minutes=30)
    approve_roster(database, [VIN, OTHER_VIN], sending.date(), 0, "Confirmed", confirmed_at=slot)
    await _report(reports, FIRST, at=slot)
    monkeypatch.setattr(stels, "collect_stels", AsyncMock(return_value=[]))
    settings = Settings(
        _env_file=None, engine_due_chat_id=123, one_c_read_enabled=True, drivematics_database=database,
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SimpleNamespace(sessions=working, get_role=AsyncMock(return_value="worker"))

    with caplog.at_level("INFO", logger="zakaz.engine_due_daily"):
        assert await check_daily(service, bot, settings, sending) == "empty"
    bot.send_message.assert_not_awaited()
    assert "частичная выгрузка" in caplog.text

async def test_manual_odometer_evidence_does_not_override_source_or_anchor(databases):
    from zakaz.engine_due_drivematics import collect_drivematics_with_coverage
    from zakaz.odometer_evidence import EvidenceInput, record_odometer_evidence

    working, reports = databases
    fleet_db = Path(working.kw["bind"].url.database)
    report_db = Path(reports.kw["bind"].url.database)
    stamp = "30.11.2026 10:00:00"
    await _write(working, _maintained(), _row("26113080001", stamp, 21_500))
    await _report(reports, FIRST, at=EXPORTED)
    evidence = record_odometer_evidence(
        fleet_db, report_db,
        EvidenceInput(PLATE, VIN, EXPORTED + timedelta(minutes=5), 22_100, "dashboard",
                      "reference-private", EXPORTED, "26113080001", stamp),
        now=EXPORTED + timedelta(minutes=10),
    )

    (result,), _ = await collect_drivematics_with_coverage(
        working, NOW, report_sessions=reports, database=report_db,
    )
    assert "ниже" in result.issue
    assert "Ручная сверка" in result.issue
    assert "reference-private" not in result.issue
    assert result.current_km is None and result.service_id is None
    assert evidence.original_order_km == 21_500
    assert evidence.original_xlsx_km == FIRST.mileage_km


async def test_current_catalogue_supersedes_archive_but_not_conflicting_order_vin(databases):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle
    from zakaz.storage import FleetVehicleRow

    sessions, _ = databases
    await _write(sessions, _maintained(), extra=[
        FleetVehicleRow(code=key, plate=PLATE, registration=PLATE, model="Granta") for key in ("001", "002")
    ])
    await _timed_report(sessions, FIRST)
    [reading] = await collect_drivematics(sessions, NOW)
    assert reading.vehicle_key == "1c:001" and not reading.issue

    current = FleetVehicle(code=CODE, registration=PLATE, model="Granta", vin=OTHER_VIN, registration_certificate=STS)
    await HistoryStore(sessions).replace_current_fleet((current,), started_at=NOW)
    [reading] = await collect_drivematics(sessions, NOW)
    assert "VIN" in reading.issue and reading.service_id is None

    await HistoryStore(sessions).replace_current_fleet(
        (replace(current, registration=OTHER_PLATE),), started_at=NOW + timedelta(days=1),
    )
    [reading] = await collect_drivematics(sessions, NOW)
    assert "нет карточки" in reading.issue and reading.service_id is None


@pytest.mark.parametrize("with_code", [True, False])
async def test_exact_vin_links_alpha_orders_to_a_current_gamma_not_by_raw_code(databases, with_code):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle

    sessions, _ = databases
    await _write(sessions, _maintained(code=CODE if with_code else None), plates=())
    await _timed_report(sessions, FIRST)
    car = FleetVehicle(code=CODE, registration=PLATE, model="Granta", vin=VIN, registration_certificate=STS)
    await HistoryStore(sessions).replace_current_fleet((car,), started_at=NOW, base="Gamma")
    [result] = await collect_drivematics(sessions, NOW)
    assert not result.issue and result.vehicle_key == "1c:Gamma:001"
    await HistoryStore(sessions).replace_current_fleet(
        (replace(car, vin=""),), started_at=NOW + timedelta(minutes=5), base="Gamma",
    )
    [result] = await collect_drivematics(sessions, NOW)
    assert result.issue and result.service_id is None


async def test_previous_plate_owner_does_not_obscure_current_vehicle_vin(databases):
    sessions, _ = databases
    await _write(sessions, _maintained(), _row("1", "01.01.2026", 9876, vin=VIN, plate=OTHER_PLATE),
                 plates=(PLATE, OTHER_PLATE))
    await _timed_report(sessions, replace(FIRST, number=""))
    [result] = await collect_drivematics(sessions, NOW)
    assert result.plate == PLATE and result.issue is None
