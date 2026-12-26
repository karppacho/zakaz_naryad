"""Exercise the bot's night schedule, database and telemetry sources without a live browser or network."""

import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from typer.testing import CliRunner

import zakaz.fleet_reconciliation as coverage
import zakaz.fleet_sync as sync
from zakaz.cli import app
from zakaz.contract_check_source import BASES
from zakaz.drivematics_roster import approve_roster, record_export_receipt
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCUnavailableError
from zakaz.stels import StelsObject
from zakaz.storage import CurrentFleetVehicleRow, ServiceMeta

START = datetime.fromisoformat("2026-12-15T22:00:00+03:00")
PLATE = "А123ВС002"
VIN = "XTA00000000123456"
CAR = FleetVehicle("1 201", PLATE, "Test", "1234567890", VIN)
OTHER = FleetVehicle("1210", "В111ВС00", "Other", "1234567899", "XTA00000000987654")
TRACKER = StelsObject("tracker", PLATE, PLATE, "")


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'bot.db'}")
    try:
        async with engine.begin() as conn:
            for table in (CurrentFleetVehicleRow, ServiceMeta):
                await conn.run_sync(table.__table__.create)
        yield HistoryStore(async_sessionmaker(engine))
    finally:
        await engine.dispose()


@pytest.fixture
def sources(tmp_path, monkeypatch):
    database = tmp_path / "drive.db"
    stamp = START - timedelta(hours=12)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.executescript("""
            CREATE TABLE drivematics_reports(id INTEGER, exported_at TEXT, content_sha256 TEXT);
            CREATE TABLE drivematics_readings(report_id INTEGER, vin TEXT, number TEXT);
        """)
        conn.execute("INSERT INTO drivematics_reports VALUES (1, ?, ?)",
                     (stamp.astimezone(UTC).replace(tzinfo=None).isoformat(" ", timespec="microseconds"), "a" * 64))
        conn.execute("INSERT INTO drivematics_readings VALUES (1, ?, ?)", (VIN, PLATE))
    approve_roster(database, [VIN], stamp.date(), 0, "Test data", confirmed_at=stamp)
    record_export_receipt(database, stamp, "a" * 64, stamp + timedelta(seconds=1))
    settings = SimpleNamespace(drivematics_database=database, stels_username=True, stels_password=True)
    client = MagicMock()
    client.__aenter__.return_value = client
    client.list_objects = AsyncMock(return_value=[TRACKER])
    monkeypatch.setattr(coverage, "stels_client", lambda settings: client)
    return settings, client


async def populate(store, start=START):
    for base in BASES:
        await store.replace_current_fleet((CAR, OTHER), started_at=start, base=base)


@pytest.mark.parametrize("base", BASES)
async def test_visual_vin_is_separate_and_replaced_with_its_snapshot(store, base):
    from dataclasses import replace

    mixed = replace(CAR, vin="ХТA" + VIN[3:])
    bad = replace(OTHER, vin="Х" + OTHER.vin[2:])
    await store.replace_current_fleet((mixed, bad), base=base, started_at=START)
    await store.replace_current_fleet((CAR,), base=base, started_at=START - timedelta(seconds=1))
    snapshot = await HistoryStore(store.sessions).current_fleet_snapshot(base=base)
    first, second = snapshot["vehicles"]
    assert first["vin"] is None and first["vin_visual"] == VIN
    assert second["vin"] is None and second["vin_issue"] == "invalid_length"
    assert not second.get("vin_visual") and bad.vin not in str(snapshot)
    await store.replace_current_fleet((CAR,), base=base, started_at=START + timedelta(seconds=1))
    new, = (await store.current_fleet_snapshot(base=base))["vehicles"]
    assert new["vin"] == VIN and not new.get("vin_visual")


async def test_stale_visual_evidence_is_never_transferred_between_captures(store):
    from dataclasses import replace

    await store.replace_current_fleet((replace(CAR, vin="Х" + VIN[1:]),), started_at=START)
    async with store.sessions.begin() as session:
        marker = await session.get(ServiceMeta, "fleet.current_catalogue_at")
        marker.value = (START + timedelta(minutes=5)).isoformat()
    row, = (await store.current_fleet_snapshot(base="Alpha"))["vehicles"]
    assert not row["vin"] and not row.get("vin_visual")


async def test_night_compares_mixed_spelling_without_proving_identity_or_suffix(store, sources):
    from dataclasses import replace

    settings, _ = sources
    await populate(store)
    await store.replace_current_fleet((replace(CAR, vin="Х" + VIN[1:]), OTHER),
                                      base="Beta", started_at=START + timedelta(seconds=1))
    await coverage.reconcile_night(store, START, settings=settings, now=START + timedelta(minutes=1))
    report = await store.fleet_coverage(base="Beta")
    assert not report["suffix_check"]
    assert report["counts"]["visual_vin"] == report["counts"]["drivematics_visual"] == 1
    assert report["counts"]["drivematics_exact"] == report["counts"]["covered"] == 0
    assert report["vehicles"][0]["status"] == "review"
    assert report["vehicles"][0]["vin"] is None and report["vehicles"][0]["identity"] is None


@pytest.mark.parametrize(("bad_vin", "accepted"), [
    ("ХTA00000000654321", True), ("ХTA0000000654321", True),
    ("ХTА10000000123456", False), ("TА10000000123456", False),
])
async def test_night_distinguishes_affected_suffixes_from_incomplete_fleet(store, sources, bad_vin, accepted):
    settings, client = sources
    client.list_objects.return_value = [StelsObject("tracker", "123456", PLATE, "")]
    await populate(store)
    extra = FleetVehicle("77", "Р777СС00", "Model", "1234567899", bad_vin)
    await store.replace_current_fleet((OTHER, extra), started_at=START + timedelta(seconds=1), base="Gamma")
    await coverage.reconcile_night(store, START, settings=settings, now=START + timedelta(minutes=1))
    report = await store.fleet_coverage(base="Beta")
    assert report["suffix_check_individual"] and not report["suffix_check"]
    assert report["status"] == "partial"
    assert report["counts"]["stels_vin_suffix"] == int(accepted)
    assert (await store.fleet_coverage(base="Gamma"))["vehicles"][1]["status"] == "review"


async def test_night_uses_one_registry_and_persists_results_across_restart(store, sources):
    settings, client = sources
    await populate(store)
    read = partial(coverage.reconcile_night, cutoff=START, settings=settings)
    await read(store, now=START + timedelta(hours=3))
    await read(HistoryStore(store.sessions), now=START + timedelta(hours=4))
    client.list_objects.assert_awaited_once()
    for base in BASES:
        report = await store.fleet_coverage(base=base)
        assert report == await store.fleet_coverage(base=base, last_complete=True)
        assert report["status"] == "complete"
        assert report["counts"]["cards"] == 2
        assert report["counts"]["covered"] == report["counts"]["both"] == 1
        assert report["source_details"]["drivematics"]["exported_at"] == "2026-12-15T07:00:00+00:00"
        assert report["vehicles"][0]["vin"] == VIN
        assert report["vehicles"][0]["code"] == "1201"


async def test_no_stale_fleet_or_sources_and_failed_retry_keeps_last_complete(store, sources):
    settings, client = sources
    await populate(store)
    await coverage.reconcile_night(store, START, settings=settings, now=START)
    old = await store.fleet_coverage(base="Beta")
    tomorrow = START + timedelta(days=1)
    await store.replace_current_fleet((CAR,), started_at=tomorrow, base="Beta")
    client.list_objects.side_effect = TimeoutError
    await coverage.reconcile_night(store, tomorrow, settings=settings, now=tomorrow)
    report = await store.fleet_coverage(base="Beta")
    assert report["status"] == "partial" and report["counts"]["both"] is None
    assert report["sources"] == {"drivematics": "unavailable", "stels": "unavailable"}
    assert report["missing_bases"] == ["Alpha", "Gamma"]
    assert (await store.fleet_coverage(base="Gamma"))["status"] == "missing_snapshot"
    assert await store.fleet_coverage(base="Beta", last_complete=True) == old
    await coverage.reconcile_night(store, tomorrow, settings=settings, now=tomorrow + timedelta(minutes=1))
    assert client.list_objects.await_count == 2
    client.list_objects.side_effect = None
    await coverage.reconcile_night(store, tomorrow, settings=settings, now=tomorrow + timedelta(minutes=15))
    assert (await store.fleet_coverage(base="Beta"))["counts"]["stels_official"] == 1
    assert client.list_objects.await_count == 3


async def test_no_claim_when_catalogue_changes_during_request(store, sources):
    settings, client = sources
    await populate(store)

    async def change():
        await store.replace_current_fleet((OTHER,), started_at=START + timedelta(minutes=1), base="Gamma")
        return [TRACKER]

    client.list_objects.side_effect = change
    await coverage.reconcile_night(store, START, settings=settings, now=START)
    assert all([await store.fleet_coverage(base=base) is None for base in BASES])


async def test_legacy_inventory_does_not_inherit_vins_from_a_different_timestamp(store):
    await populate(store)
    async with store.sessions.begin() as session:
        await session.execute(delete(ServiceMeta).where(ServiceMeta.key.endswith(".vins")))
        row = await session.get(ServiceMeta, "fleet.current_catalogue_at.Beta.rows")
        row.value = json.dumps([{"code": "1201", "plate": PLATE}])
    for base in ("Alpha", "Beta"):
        assert (await store.current_fleet_snapshot(base=base))["vehicles"][0]["vin"] is None


async def test_real_scheduler_retries_only_missing_login_and_recovers(store, sources, monkeypatch):
    settings, client = sources
    clock = [START - timedelta(seconds=1)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock[0].astimezone(tz)

    monkeypatch.setattr(sync, "datetime", Clock)
    monkeypatch.setattr(coverage, "datetime", Clock)
    calls = []

    async def read(*, base="Alpha"):
        calls.append(base)
        if base == "Gamma" and calls.count("Gamma") == 1:
            raise OneCUnavailableError("Вход")
        return (CAR,)

    cache = sync.CachedHistoryReader(store, SimpleNamespace(current_fleet_vehicles=read, fleet_excel_enabled=False))
    cache.sync_fleet = AsyncMock(side_effect=RuntimeError("Alpha history unavailable"))
    await store.scheduled_from(START.date())
    stages = []

    async def sleep(_delay):
        stages.append(len(calls))
        if len(stages) == 1:
            clock[0] = START
        elif len(stages) == 2:
            assert (await store.fleet_coverage(base="Beta"))["status"] == "partial"
            assert (await store.fleet_coverage(base="Gamma"))["status"] == "missing_snapshot"
            clock[0] += timedelta(minutes=15)
        elif len(stages) == 3:
            clock[0] = START + timedelta(hours=5)
        else:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        reconcile = partial(coverage.reconcile_night, settings=settings, registry=coverage.NightRegistry())
        await sync.run_scheduled_sync(cache, sleep=sleep, reconcile=reconcile)
    assert stages == [0, 3, 4, 4]
    assert calls == ["Alpha", "Beta", "Gamma", "Gamma"]
    client.list_objects.assert_awaited_once()
    assert (await store.fleet_coverage(base="Gamma"))["status"] == "complete"


async def test_partial_drive_does_not_assert_absence_or_refetch_successful_stels(store, sources):
    settings, client = sources
    await populate(store)
    approve_roster(settings.drivematics_database, [VIN, OTHER.vin], START.date(), 1, "Second roster",
                   confirmed_at=START - timedelta(minutes=5))
    for_time = partial(coverage.reconcile_night, store, START, settings=settings, registry=coverage.NightRegistry())
    await for_time(now=START)
    await for_time(now=START + timedelta(minutes=20))
    client.list_objects.assert_awaited_once()
    report = await store.fleet_coverage(base="Beta")
    assert report["status"] == "partial" and report["sources"]["drivematics"] == "partial"
    assert report["counts"]["no_match"] == 0 and report["counts"]["incomplete"] == 1
    assert report["counts"]["covered"] == 1


@pytest.mark.parametrize(("value", "allow"), [(None, False), ("", True), ("invalid", False)])
async def test_suffix_needs_readable_vin_column_in_every_catalogue(store, sources, value, allow):
    settings, _ = sources
    await populate(store)
    extra = FleetVehicle("77", "Р777СС00", "Model", "1234567899", value)
    await store.replace_current_fleet((OTHER, extra), started_at=START + timedelta(seconds=1), base="Gamma")
    await coverage.reconcile_night(store, START, settings=settings, now=START + timedelta(minutes=1))
    assert (await store.fleet_coverage(base="Beta"))["suffix_check"] is allow


async def test_read_budget_ends_before_next_source_and_does_not_publish(store, sources, monkeypatch):
    settings, client = sources
    await populate(store)
    waiting = asyncio.Event()

    async def delayed(*args):
        await waiting.wait()

    monkeypatch.setattr(coverage.asyncio, "to_thread", delayed)
    with pytest.raises(TimeoutError):
        await coverage.reconcile_night(store, START, settings=settings, now=START + timedelta(hours=5, milliseconds=-100))
    client.list_objects.assert_not_called()
    assert await store.fleet_coverage(base="Beta") is None


async def test_cli_reads_only_saved_evidence(store, sources, tmp_path):
    settings, client = sources
    await populate(store)
    await coverage.reconcile_night(store, START, settings=settings, now=START)
    result = await asyncio.to_thread(CliRunner().invoke, app, [
        "one-c", "fleet-coverage", "--base", "Gamma", "--database", str(tmp_path / "bot.db"),
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["matches_current_snapshot"]
    client.list_objects.assert_awaited_once()
