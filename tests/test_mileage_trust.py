from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from test_engine_due_drivematics import (
    CODE,
    EXPORTED,
    FIRST,
    NOW,
    PLATE,
    _maintained,
    _report,
    _row,
    _write,
)
from test_engine_due_drivematics import databases as databases

from zakaz.engine_due import evaluate, format_alert
from zakaz.engine_due_daily import collect_digest
from zakaz.engine_due_drivematics import collect_drivematics_with_coverage


@pytest.mark.parametrize(("unit", "km", "confirmed"), [
    ("engine", 20_149, False), ("engine", 20_150, True),
    ("gearbox", 50_000, False), ("gearbox", 50_001, True),
])
async def test_undated_export_requires_independent_overrun_in_same_service_cycle(
    databases, unit, km, confirmed,
):
    orders, reports = databases
    await _write(orders, _row("1", "01.09.2026 10:00:00", 10_000, reason="ТО ДВС/КПП"),
                 _row("2", "30.11.2026 10:00:00", km))
    await _report(reports, replace(FIRST, mileage_km=km - 100), at=EXPORTED - timedelta(days=1, hours=3))
    await _report(reports, replace(FIRST, mileage_km=km + 333))
    intervals = None if unit == "engine" else {(PLATE, CODE): 40_000}
    rows, _ = await collect_drivematics_with_coverage(
        orders, NOW, report_sessions=reports, gearbox_intervals=intervals,
    )
    digest = evaluate(rows, {}, unit=unit)
    assert rows[0].confirmed_since_service_km == km - 10_000
    if confirmed:
        [alert] = digest.alerts
        assert alert.action == "invite" and alert.current_km == km
        assert alert.one_c_date == "2026-11-30"
        assert "1С" in format_alert(alert) and "30.11.2026" in format_alert(alert)
    else:
        assert not digest.alerts and "время замера" in rows[0].issue
        assert rows[0].current_km is None
        assert f"{km - 10_000} км" in digest.review[0][2]


async def test_previous_export_above_later_order_blocks_even_independent_overrun(databases):
    orders, reports = databases
    await _write(orders, _maintained(), _row("2", "30.11.2026 15:00:00", 20_200))
    await _report(reports, replace(FIRST, mileage_km=20_450), at=EXPORTED - timedelta(days=2))
    await _report(reports, replace(FIRST, mileage_km=20_550), at=EXPORTED - timedelta(days=1))
    await _report(reports, replace(FIRST, mileage_km=20_700))
    rows, _ = await collect_drivematics_with_coverage(orders, NOW, report_sessions=reports)
    assert not evaluate(rows, {}).alerts
    assert "20550" in rows[0].issue and "20200" in rows[0].issue
    assert "30.11.2026" in rows[0].issue


def test_newer_partial_with_measurement_before_service_cannot_validate_an_invite():
    from zakaz.engine_due_drivematics import _odometer_history_issue, _Sample
    from zakaz.maintenance_source import MileageReading

    row = _Sample(EXPORTED, 20_200, EXPORTED)
    start = NOW - timedelta(days=30)
    checkpoint = MileageReading("service", start, start, 10_000, False, ("engine",))
    later = _Sample(EXPORTED + timedelta(minutes=5), 9_000, start - timedelta(days=1))
    assert _odometer_history_issue(row, [later], EXPORTED, NOW, [checkpoint], start)


async def test_service_after_confirmed_overrun_resets_only_that_cycle(databases):
    orders, reports = databases
    await _write(orders, _maintained(), _row("2", "30.11.2026 12:00:00", 20_200, reason="ТО ДВС"))
    await _report(reports, replace(FIRST, mileage_km=20_300))
    rows, _ = await collect_drivematics_with_coverage(orders, NOW, report_sessions=reports)
    assert not evaluate(rows, {}).alerts and "время замера" in rows[0].issue


async def test_sustained_improbable_growth_is_not_an_independent_confirmation(databases):
    orders, reports = databases
    await _write(orders, _maintained(), _row("2", "28.11.2026 10:00:00", 38_400))
    await _report(reports, replace(FIRST, mileage_km=38_450))
    rows, _ = await collect_drivematics_with_coverage(orders, NOW, report_sessions=reports)
    assert not evaluate(rows, {}).alerts and "скачок" in rows[0].issue


@pytest.mark.parametrize("stamp", [None, NOW + timedelta(seconds=1), NOW - timedelta(hours=26, seconds=1)])
async def test_no_digest_on_missing_future_or_old_register(monkeypatch, stamp):
    fetch = AsyncMock()
    monkeypatch.setattr("zakaz.fleet_store.HistoryStore.register_time", AsyncMock(return_value=stamp))
    monkeypatch.setattr("zakaz.engine_due_stels.collect_stels", fetch)
    result = await collect_digest(object(), NOW)
    assert not result.alerts and set(result.errors) == {"drivematics", "stels"}
    fetch.assert_not_awaited()


async def test_refresh_during_calculation_discards_both_results_and_can_retry(databases, monkeypatch):
    orders, reports = databases
    await _write(orders, _maintained(), _row("2", "30.11.2026 10:00:00", 20_151))
    await _report(reports, replace(FIRST, mileage_km=20_200))
    path = Path(reports.kw["bind"].url.database)
    stamps = [NOW - timedelta(hours=26), NOW, NOW, NOW]
    monkeypatch.setattr("zakaz.fleet_store.HistoryStore.register_time", AsyncMock(side_effect=stamps))
    monkeypatch.setattr("zakaz.engine_due_stels.collect_stels", AsyncMock(return_value=[]))
    first = await collect_digest(orders, NOW, path)
    assert not first.alerts and len(first.errors) == 2
    second = await collect_digest(orders, NOW, path)
    assert [a.current_km for a in second.alerts] == [20_151]
