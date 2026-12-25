from datetime import date

import pytest
from test_engine_due_drivematics import (
    CODE,
    FIRST,
    NOW,
    OTHER_PLATE,
    PLATE,
    VIN,
    _report,
    _row,
    _timed_report,
    _write,
)
from test_engine_due_drivematics import (
    databases as databases,
)

from zakaz.domain import Draft
from zakaz.engine_due_drivematics import collect_drivematics, collect_drivematics_with_coverage
from zakaz.mileage_question_sources import LastMaintenance, mileage_question_values
from zakaz.one_c_fill import prepare_fill


@pytest.mark.parametrize(
    "former_vin",
    [VIN, "XWE219010B0001234", VIN[-8:], None],
    ids=["exact-vin", "foreign-vin-with-same-tail", "vin-tail-only", "no-vin"],
)
async def test_mileage_question_follows_former_plate_only_by_full_vin(databases, former_vin):
    orders, _ = databases
    await _write(
        orders,
        _row("101", "29.11.2026 10:00:00", 19_000, plate=OTHER_PLATE,
             vin=former_vin, reason="ТО ДВС"),
        _row("102", "01.12.2026 11:00:00", 20_000),
    )
    draft = Draft(plate=PLATE, vin=VIN, mileage=19_100, source_date=date(2026, 11, 28))
    plan = prepare_fill(draft, now=NOW, test_save=True)

    async with orders() as session:
        service, _ = await mileage_question_values(session, draft, plan, rejected_at=NOW)

    expected = LastMaintenance(19_000, date(2026, 11, 29), "101", "engine")
    assert service == (expected if former_vin == VIN else None)


@pytest.mark.parametrize(
    ("form_time", "expected"),
    [
        ("15:59:59", LastMaintenance(19_000, date(2026, 11, 29), "101", "engine")),
        ("16:00:00", LastMaintenance(20_001, date(2026, 12, 1), "103", "gearbox")),
    ],
    ids=["before-new-service", "at-new-service"],
)
async def test_mileage_question_uses_form_cutoff_after_plate_change(databases, form_time, expected):
    orders, _ = databases
    await _write(
        orders,
        _row("101", "29.11.2026 10:00:00", 19_000, plate=OTHER_PLATE, reason="ТО ДВС"),
        _row("102", "01.12.2026 11:00:00", 20_000),
        _row("103", "01.12.2026 16:00:00", 20_001, reason="ТО КПП"),
    )
    draft = Draft(plate=PLATE, vin=VIN, mileage=19_100, source_date=date(2026, 11, 28))
    plan = prepare_fill(draft, now=NOW, test_save=True)

    async with orders() as session:
        service, _ = await mileage_question_values(
            session, draft, plan, form_date=f"01.12.2026 {form_time}",
        )

    assert service == expected


@pytest.mark.parametrize(
    "new_plate_copy",
    [None, 10_000],
    ids=["former-plate-only", "same-document-under-both-plates"],
)
async def test_drivematics_uses_both_maintenance_units_after_plate_change(databases, new_plate_copy):
    orders, reports = databases
    history = [
        _row("101", "20.11.2026 10:00:00", 10_000, plate=OTHER_PLATE, reason="ТО ДВС"),
        _row("102", "26.11.2026 10:00:00", 15_000, plate=OTHER_PLATE, reason="ТО КПП"),
        _row("103", "29.11.2026 10:00:00", 20_000),
    ]
    if new_plate_copy is not None:
        history.append(_row("101", "20.11.2026 10:00:00", new_plate_copy, reason="ТО ДВС"))
    await _write(orders, *history)
    await _timed_report(reports, FIRST)

    [engine] = await collect_drivematics(orders, NOW, report_sessions=reports)
    [gearbox], _ = await collect_drivematics_with_coverage(
        orders, NOW, report_sessions=reports, gearbox_intervals={(PLATE, CODE): 40_000},
    )

    assert engine.plate == gearbox.plate == PLATE
    assert (engine.service_id, engine.service_km, engine.issue) == ("1c:2026:101", 10_000, None)
    assert (gearbox.service_id, gearbox.service_km, gearbox.issue) == ("1c:2026:102", 15_000, None)


async def test_drivematics_does_not_choose_between_conflicting_copies_after_plate_change(databases):
    orders, reports = databases
    await _write(
        orders,
        _row("101", "20.11.2026 10:00:00", 10_000, plate=OTHER_PLATE, reason="ТО ДВС"),
        _row("101", "20.11.2026 10:00:00", 11_000, reason="ТО ДВС"),
        _row("103", "29.11.2026 10:00:00", 20_000),
    )
    await _report(reports, FIRST)

    [engine] = await collect_drivematics(orders, NOW, report_sessions=reports)

    assert engine.plate == PLATE
    assert engine.service_id is None
    assert engine.issue
