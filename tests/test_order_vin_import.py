import asyncio
import json
import sqlite3
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.sql.elements import Label
from typer.testing import CliRunner

from zakaz import cli
from zakaz.catalog import HistoryEntry, HistorySnapshot
from zakaz.order_vin_import import import_order_vins
from zakaz.storage import FleetOrderRow, VehicleHistoryRow

PLATE = "А123ВС77"
STAMP = "29.11.2026 00:05:00"
VIN = "WVWZZZ1JZXW000001"
OTHER = "WVWZZZ1JZXW000002"
CHECKED = datetime(2026, 11, 30, 10, tzinfo=UTC)


def entry(number, stamp=STAMP, vin=VIN, plate=PLATE):
    return HistoryEntry(document_date=stamp, number=number, plate=plate, vin=vin, model="Test",
                        mileage=None, reason="", repair_types="", completed_at="", display_reference="")


def snapshot(*rows):
    return HistorySnapshot(source_sha256="test", entries=list(rows))


@pytest.fixture
async def registry(tmp_path):
    db = tmp_path / "orders.db"
    engine = create_async_engine(URL.create("sqlite+aiosqlite", database=str(db)))
    try:
        async with engine.begin() as connection:
            await connection.run_sync(VehicleHistoryRow.__table__.create)
            await connection.run_sync(FleetOrderRow.__table__.create)
            await connection.execute(insert(VehicleHistoryRow), [
                {"plate": value, "checked_at": datetime.now(UTC)} for value in (PLATE, "A123BC77")
            ])
        yield engine, async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def orders(sessions, *rows):
    async with sessions.begin() as session:
        await session.execute(insert(FleetOrderRow.__table__), [
            dict(plate=row.plate, number=row.number, order_date=row.document_date,
                 summary="untouched", pdf=b"sentinel", vin=row.vin or None, document_at=CHECKED,
                 snapshot={"_vin_pdf_checked_at": CHECKED.isoformat()}) for row in rows
        ])


async def test_only_matching_null_vins_are_changed_and_repeat_is_idempotent(registry):
    engine, sessions = registry
    await orders(sessions, entry("0007", vin="", plate="A123BC77"), entry("08", "29.11.2026 0:06", ""),
                 entry("existing"), entry("other", vin=OTHER), entry("old-invalid", vin="unverified"))
    source = snapshot(entry("0007", "29.11.2026 0:05:00", VIN.lower()), entry("08", "29.11.2026 00:06"),
                      entry("7"), entry("08", "29.11.2026 00:06:00"), entry("existing"),
                      entry("other"), entry("old-invalid"), entry("bad-date", "31.02.2026 00:01:00"),
                      entry("day", "29.11.2026"), entry("bad-plate", plate="А123"), entry("no-vin", vin=""),
                      entry("placeholder", vin="0" * 17))
    projections = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture_queries(conn, cursor, statement, params, context, executemany):
        if statement.upper().startswith("SELECT"):
            projections.extend(column.element if isinstance(column, Label) else column
                               for column in context.compiled.statement.selected_columns)

    first = await import_order_vins(sessions, source)
    assert (first.total_rows, first.added, first.already_present, first.conflicts, first.unmatched,
            first.ambiguous, first.invalid_key, first.invalid_vin) == (12, 2, 1, 2, 2, 0, 3, 2)
    again = await import_order_vins(sessions, source)
    assert (again.added, again.already_present, again.conflicts) == (0, 3, 2)
    table = FleetOrderRow.__table__
    assert projections and not any(column.compare(table.c[field]) for column in projections
                                   for field in ("pdf", "snapshot", "summary"))
    async with sessions() as session:
        records = {row.number: row for row in await session.scalars(select(FleetOrderRow))}
    assert {n: r.vin for n, r in records.items()} == {
        "0007": VIN, "08": VIN, "existing": VIN, "other": OTHER, "old-invalid": "unverified",
    }
    assert all(r.pdf == b"sentinel" and r.summary == "untouched" for r in records.values())


async def test_ambiguous_source_keys_and_ambiguous_register_keys_are_skipped(registry):
    _, sessions = registry
    await orders(sessions, entry("source-dupe", vin=""),
                 entry("db-dupe", vin=""), entry("db-dupe", "29.11.2026 0:05:00", "", "A123BC77"))
    counts = await import_order_vins(sessions, snapshot(
        entry("source-dupe"), entry("source-dupe", "29.11.2026 0:05:00", OTHER, "A123BC77"), entry("db-dupe"),
    ))
    assert (counts.total_rows, counts.ambiguous, counts.added) == (3, 3, 0)
    async with sessions() as session:
        assert all(v is None for v in await session.scalars(select(FleetOrderRow.vin)))


async def test_concurrent_imports_fill_once_and_preserve_the_winning_value(registry):
    _, sessions = registry
    await orders(sessions, entry("same", vin=""))
    results = await asyncio.gather(*(import_order_vins(sessions, snapshot(entry("same", vin=vin)))
                                     for vin in (VIN, OTHER)))
    assert sorted((r.added, r.conflicts) for r in results) == [(0, 1), (1, 0)]
    async with sessions() as session:
        assert await session.scalar(select(FleetOrderRow.vin)) == (VIN if results[0].added else OTHER)


async def test_legacy_pdfs_checked_by_target_and_conflicting_or_unreadable_print_cannot_be_overwritten(registry):
    from test_one_c_pdf import printed_form

    _, sessions = registry
    seeds = []
    # Different PDF, contradictory card/PDF, confirmed print without VIN, damaged print, unrelated PDF.
    for number, card_vin, pdf_vin in [
        ("26112980001", None, OTHER), ("26112980002", VIN, OTHER), ("26112980003", None, None),
        ("26112980004", None, None), ("26112980005", None, OTHER),
    ]:
        pdf = printed_form(f"ЗАКАЗ-НАРЯД на ремонт автомобиля № {number} от 29 ноября 2026 г.",
                           f"Гос. №: {PLATE}", f"VIN: {pdf_vin or ''}")
        seeds.append(dict(plate=PLATE, number=number, order_date=STAMP, document_at=CHECKED,
                          summary=json.dumps(dict(plate=PLATE, number=number, date=STAMP)),
                          snapshot=dict(document=dict(number=number, date=STAMP), plate=PLATE,
                                        vehicle_display=PLATE, vin=card_vin, source_identity_verified=True),
                          pdf=b"broken" if number.endswith("4") else pdf))
    async with sessions.begin() as session:
        await session.execute(insert(FleetOrderRow.__table__), seeds)
    incoming = snapshot(*(entry(s["number"]) for s in seeds[:4]))
    first = await import_order_vins(sessions, incoming)
    assert (first.total_rows, first.added, first.conflicts, first.unverified_pdf) == (4, 1, 2, 1)
    again = await import_order_vins(sessions, incoming)
    assert (again.added, again.already_present, again.conflicts, again.unverified_pdf) == (0, 1, 2, 1)
    async with sessions() as session:
        result = await session.execute(select(FleetOrderRow.number, FleetOrderRow.vin, FleetOrderRow.vin_conflict)
                                       .order_by(FleetOrderRow.number))
        assert [(r.vin, r.vin_conflict) for r in result] == [
            (OTHER, False), (None, True), (VIN, False), (None, False), (None, False),
        ]


def test_cli_standalone_and_explicit_database(tmp_path, monkeypatch):
    source = tmp_path / "history.xls"
    source.touch()
    output = tmp_path / "history.json"
    db = tmp_path / "register.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE fleet_orders (plate TEXT, number TEXT, order_date TEXT, vin TEXT, "
                           "vin_conflict BOOLEAN DEFAULT FALSE, pdf BLOB, snapshot JSON, document_at DATETIME, "
                           "PRIMARY KEY (plate, number, order_date))")
        connection.execute("INSERT INTO fleet_orders (plate, number, order_date) VALUES (?, ?, ?)", (PLATE, "0007", STAMP))
    monkeypatch.setattr(cli, "import_history", lambda file: snapshot(entry("0007")))
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", f"sqlite:///{db.as_posix()}")
    monkeypatch.setenv("ZAKAZ_HISTORY_PATH", str(tmp_path / "default.json"))
    runner = CliRunner()
    result = runner.invoke(cli.app, ["history", "import", str(source), "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert "order_vins" not in json.loads(result.stdout)
    assert json.loads(output.read_text(encoding="utf8"))["entries"][0]["number"] == "0007"
    with sqlite3.connect(db) as connection:
        assert connection.execute("SELECT vin FROM fleet_orders").fetchone() == (None,)
    result = runner.invoke(cli.app, ["history", "import", str(source), "--output", str(output), "--database", str(db)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["order_vins"]["added"] == 1
    result = runner.invoke(cli.app, ["history", "import", str(source)])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["order_vins"]["already_present"] == 1
    assert (tmp_path / "default.json").exists()


def test_cli_writes_json_with_uninitialized_or_missing_local_database(tmp_path, monkeypatch):
    source = tmp_path / "history.xls"
    source.touch()
    output, db = tmp_path / "history.json", tmp_path / "not-initialized.db"
    monkeypatch.setattr(cli, "import_history", lambda file: snapshot(entry("0001")))
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", f"sqlite+aiosqlite:///{db.as_posix()}")
    monkeypatch.setenv("ZAKAZ_HISTORY_PATH", str(output))
    runner = CliRunner()
    result = runner.invoke(cli.app, ["history", "import", str(source)])
    assert result.exit_code == 0 and json.loads(result.stdout)["rows"] == 1
    assert output.exists() and not db.exists()
    db.touch()
    result = runner.invoke(cli.app, ["history", "import", str(source), "--database", str(db)])
    assert result.exit_code == 0 and json.loads(result.stdout)["order_vins"]["status"] == "register_not_initialized"
