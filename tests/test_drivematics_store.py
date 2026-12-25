"""Import and retry Drivematics snapshots in isolated SQLite databases."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.drivematics_store import (
    DrivematicsBase,
    DrivematicsReadingRow,
    DrivematicsReportRow,
    save_report,
)
from zakaz.drivematics_xlsx import DrivematicsRow
from zakaz.storage import Base

STAMP = datetime(2026, 12, 1, 11, 8, tzinfo=UTC)
SHA = sha256(b"original").hexdigest()
OTHER_SHA = sha256(b"changed").hexdigest()
FIRST = DrivematicsRow(
    vin="XTA219010B0001234", mileage_km=130_000, number="А123ВС799", model="Vesta"
)
SECOND = DrivematicsRow(vin="XWEHN512BK0001234", mileage_km=90_000, number="М456ЕК799", model="Rio")


def test_bot_startup_does_not_create_pilot_tables():
    assert set(DrivematicsBase.metadata.tables).isdisjoint(Base.metadata.tables)


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'reports.sqlite3'}")
    async with engine.begin() as conn:
        await conn.run_sync(DrivematicsBase.metadata.create_all)
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


async def save(
    sessions, *, name="Машины.xlsx", exported_at=STAMP, digest=SHA, rows=(FIRST, SECOND)
):
    return await save_report(
        sessions, source_name=name, exported_at=exported_at, content_sha256=digest, rows=rows
    )


async def test_same_export_is_idempotent_after_rename_with_equivalent_time_offset(sessions):
    assert await save(sessions)
    moscow_time = STAMP.astimezone(timezone(timedelta(hours=3)))
    assert not await save(sessions, name="Копия.xlsx", exported_at=moscow_time)

    async with sessions() as session:
        report = (await session.scalars(select(DrivematicsReportRow))).one()
        assert report.source_name == "Машины.xlsx"
        assert report.exported_at.replace(tzinfo=UTC) == STAMP
        assert report.content_sha256 == SHA
        readings = (
            await session.scalars(select(DrivematicsReadingRow).order_by(DrivematicsReadingRow.vin))
        ).all()
        assert [(r.vin, r.mileage_km, r.number, r.model) for r in readings] == [
            (row.vin, row.mileage_km, row.number, row.model) for row in (FIRST, SECOND)
        ]
        assert all(r.report_id == report.id and r.measured_at is None for r in readings)


async def test_new_exports_preserve_same_values_and_late_import_preserves_earlier_export(sessions):
    assert await save(sessions)
    assert await save(sessions, exported_at=STAMP + timedelta(days=1))
    assert await save(
        sessions,
        exported_at=STAMP - timedelta(days=1),
        digest=OTHER_SHA,
        rows=(replace(FIRST, mileage_km=FIRST.mileage_km + 500), SECOND),
    )

    async with sessions() as session:
        reports = (
            await session.scalars(
                select(DrivematicsReportRow).order_by(DrivematicsReportRow.exported_at)
            )
        ).all()
        assert [r.content_sha256 for r in reports] == [OTHER_SHA, SHA, SHA]
        readings = await session.execute(
            select(DrivematicsReadingRow.mileage_km, DrivematicsReadingRow.measured_at)
            .join(DrivematicsReportRow)
            .where(DrivematicsReadingRow.vin == FIRST.vin)
            .order_by(DrivematicsReportRow.exported_at)
        )
        assert readings.all() == [(130_500, None), (130_000, None), (130_000, None)]


async def test_conflicting_export_time_cannot_replace_the_report(sessions):
    assert await save(sessions)
    with pytest.raises(ValueError, match="другой контрольной суммой"):
        await save(sessions, digest=OTHER_SHA, rows=(SECOND,))
    assert not await save(sessions)

    async with sessions() as session:
        assert (await session.scalars(select(DrivematicsReportRow.content_sha256))).all() == [SHA]
        assert set(await session.scalars(select(DrivematicsReadingRow.vin))) == {
            FIRST.vin,
            SECOND.vin,
        }


async def test_failed_rows_roll_back_the_header_and_can_be_retried(sessions):
    with pytest.raises(IntegrityError):
        await save(sessions, rows=(FIRST, replace(FIRST, mileage_km=131_000)))
    async with sessions() as session:
        assert not (await session.scalars(select(DrivematicsReportRow.id))).all()
        assert not (await session.scalars(select(DrivematicsReadingRow.vin))).all()
    assert await save(sessions)
    assert not await save(sessions)


async def test_parallel_retries_create_one_report_and_one_copy_of_each_reading(sessions):
    outcomes = await asyncio.gather(*(save(sessions, name=f"Машины ({i}).xlsx") for i in range(6)))
    assert sorted(outcomes) == [False] * 5 + [True]

    async with sessions() as session:
        report_id = (await session.scalars(select(DrivematicsReportRow.id))).one()
        assert set(
            await session.execute(
                select(DrivematicsReadingRow.report_id, DrivematicsReadingRow.vin)
            )
        ) == {
            (report_id, FIRST.vin),
            (report_id, SECOND.vin),
        }


async def test_export_time_requires_an_explicit_time_zone(sessions):
    with pytest.raises(ValueError, match="часовым поясом"):
        await save(sessions, exported_at=STAMP.replace(tzinfo=None))
    assert await save(sessions)


@pytest.mark.parametrize("orm_created_first", [False, True])
def test_migration_adds_and_removes_only_drivematics_tables(tmp_path, orm_created_first):
    root = Path(__file__).resolve().parents[1]
    db = tmp_path / "migrate.sqlite3"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(
        settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{db}"),
        configure_logger=False,
    )
    engine = create_engine(f"sqlite:///{db}")
    tables = [DrivematicsReportRow.__table__, DrivematicsReadingRow.__table__]
    table_names = {table.name for table in tables}
    try:
        command.upgrade(config, "0018_order_vehicle_match")
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fleet_vehicles(code, registration, model) VALUES ('1', 'A123', 'Rio')"
            )
            conn.exec_driver_sql(
                "INSERT INTO mileage_reading_batches(plate, checked_at) VALUES ('A123', '2026-12-01')"
            )
            original_tables = set(inspect(conn).get_table_names())
            assert not table_names & original_tables
            if orm_created_first:
                DrivematicsBase.metadata.create_all(conn, tables=tables)
        command.upgrade(config, "0019_drivematics_reports")
        with engine.connect() as conn:
            schema = inspect(conn)
            assert set(schema.get_table_names()) == original_tables | table_names
            for table in tables:
                assert {col["name"] for col in schema.get_columns(table.name)} == set(
                    table.columns.keys()
                )
            assert schema.get_pk_constraint("drivematics_readings")["constrained_columns"] == [
                "report_id",
                "vin",
            ]
            assert schema.get_unique_constraints("drivematics_reports")[0]["column_names"] == [
                "exported_at"
            ]
        command.downgrade(config, "0018_order_vehicle_match")
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) == original_tables
            assert conn.exec_driver_sql("SELECT code FROM fleet_vehicles").scalar_one() == "1"
            assert (
                conn.exec_driver_sql("SELECT plate FROM mileage_reading_batches").scalar_one()
                == "A123"
            )
    finally:
        engine.dispose()
