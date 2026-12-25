"""Operator-approved fleet membership and import receipts for the separate XLSX database."""

import json
import sqlite3
from collections.abc import Collection, Mapping, Set
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from typing import Annotated

import typer

from zakaz.drivematics_xlsx import read_report, read_report_bytes
from zakaz.order_vin import normalize_order_vin
from zakaz.telematics_schedule import MOSCOW


@dataclass(frozen=True)
class ExpectedRoster:
    version: int
    effective_from: date
    confirmed_at: datetime
    evidence: str
    vins: frozenset[str]


@dataclass(frozen=True)
class ExportCoverage:
    exported_at: datetime
    received: int
    expected: int | None
    matched: int | None
    outside_roster: int

    @property
    def missing(self) -> int:
        return 0 if self.expected is None else self.expected - (self.matched or 0)


def archive_directory(database: Path) -> Path:
    return database.resolve().parent / "drivematics-reports"


def _state_path(database: Path) -> Path:
    return archive_directory(database) / "schedule.sqlite3"


@contextmanager
def _read_state(database: Path):
    path = _state_path(database)
    if not path.is_file():
        yield None
        return
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as state:
        yield state


def _timestamp(value: datetime) -> float:
    if value.utcoffset() is None:
        raise ValueError("Для даты нужен часовой пояс.")
    return value.timestamp()


def _has_table(state: sqlite3.Connection | None, table: str) -> bool:
    return state is not None and state.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone() is not None


def expected_roster(
    database: Path, day: date, *, confirmed_before: datetime | None = None,
) -> ExpectedRoster | None:
    with _read_state(database) as state:
        if state is None or not _has_table(state, "roster_versions"):
            return None
        bound = datetime.now(UTC) if confirmed_before is None else confirmed_before
        row = state.execute(
            """SELECT version, effective_from, confirmed_at, evidence, vins FROM roster_versions
               WHERE effective_from <= ? AND confirmed_at <= ? ORDER BY version DESC LIMIT 1""",
            (day.isoformat(), _timestamp(bound)),
        ).fetchone()
    if row is None:
        return None
    version, effective, confirmed, evidence, vins = row
    return ExpectedRoster(
        version, date.fromisoformat(effective), datetime.fromtimestamp(confirmed, UTC),
        evidence, frozenset(json.loads(vins)),
    )


def approve_roster(
    database: Path, values: Collection[str], effective_from: date, base_version: int, evidence: str,
    *, confirmed_at: datetime | None = None,
) -> ExpectedRoster:
    if not database.is_file():
        raise ValueError("Укажите существующую отдельную базу Драйвматики.")
    evidence = evidence.strip()
    if not values or not evidence:
        raise ValueError("Нужны полный список VIN и основание подтверждения.")
    vins = frozenset(normalize_order_vin(value) for value in values)
    if None in vins or len(vins) != len(values):
        raise ValueError("Список содержит некорректный или повторяющийся VIN.")
    confirmed_at = datetime.now(UTC) if confirmed_at is None else confirmed_at
    path = _state_path(database)
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as state, state:
        state.execute("BEGIN IMMEDIATE")
        state.execute(
            """CREATE TABLE IF NOT EXISTS roster_versions (
                   version INTEGER PRIMARY KEY,
                   effective_from TEXT NOT NULL,
                   confirmed_at REAL NOT NULL,
                   evidence TEXT NOT NULL,
                   vins TEXT NOT NULL
               )"""
        )
        previous = state.execute(
            "SELECT version, effective_from FROM roster_versions ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if base_version != (previous[0] if previous else 0):
            raise ValueError("Состав уже изменился. Сверьте его текущую версию.")
        if previous and effective_from.isoformat() < previous[1]:
            raise ValueError("Дата действия не может предшествовать последней версии.")
        version = base_version + 1
        state.execute(
            "INSERT INTO roster_versions VALUES (?, ?, ?, ?, ?)",
            (version, effective_from.isoformat(), _timestamp(confirmed_at), evidence, json.dumps(sorted(vins))),
        )
    return ExpectedRoster(version, effective_from, confirmed_at, evidence, vins)


def prepare_export_receipts(state: sqlite3.Connection) -> None:
    state.execute(
        """CREATE TABLE IF NOT EXISTS export_receipts (
               exported_at REAL NOT NULL,
               sha256 TEXT NOT NULL,
               accepted_at REAL NOT NULL,
               PRIMARY KEY (exported_at, sha256)
           )"""
    )


def record_export_receipt(
    database: Path, exported_at: datetime, sha256: str, accepted_at: datetime,
) -> None:
    path = _state_path(database)
    path.parent.mkdir(exist_ok=True)
    with closing(sqlite3.connect(path)) as state, state:
        prepare_export_receipts(state)
        state.execute(
            """INSERT OR IGNORE INTO export_receipts (exported_at, sha256, accepted_at)
               VALUES (?, ?, ?)""",
            (_timestamp(exported_at), sha256, _timestamp(accepted_at)),
        )


def report_receipts(
    database: Path, cutoff: datetime, *, start: datetime | None = None,
) -> set[tuple[datetime, str]] | None:
    with _read_state(database) as state:
        if state is None or not _has_table(state, "export_receipts"):
            return None
        result = state.execute(
            "SELECT exported_at, sha256 FROM export_receipts WHERE accepted_at <= ? AND exported_at >= ?",
            (_timestamp(cutoff), _timestamp(start) if start is not None else -float("inf")),
        ).fetchall()
    return {(datetime.fromtimestamp(exported, UTC), checksum) for exported, checksum in result}


def choose_export(expected: Set[str] | None, exports: Mapping[int, Set[str]]) -> int | None:
    """Choose one file. Files are in export-time order, and an empty file cannot win."""
    candidates = ((index, report_id, vins) for index, (report_id, vins) in enumerate(exports.items()) if vins)
    best = max(
        candidates,
        key=lambda item: (0 if expected is None else len(item[2] & expected), item[0]),
        default=None,
    )
    return None if best is None else best[1]


def _parse_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValueError("Укажите дату в формате ГГГГ-ММ-ДД.") from None


def _require_report_database(database: Path) -> None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not all(_has_table(db, name) for name in ("drivematics_reports", "drivematics_readings")):
            raise ValueError("В выбранной базе нет таблиц выгрузок Драйвматики.")


def _show(expected: ExpectedRoster | None, report: Path | None = None) -> None:
    result = {"status": "unknown"} if expected is None else {
        "status": "confirmed",
        "version": expected.version,
        "effective_from": expected.effective_from.isoformat(),
        "confirmed_at": expected.confirmed_at.isoformat(),
        "evidence": expected.evidence,
        "vins": sorted(expected.vins),
    }
    if report is not None:
        content = read_report_bytes(report)
        observed = {row.vin for row in read_report(content)}
        result["report"] = {
            "sha256": sha256(content).hexdigest(),
            "received": len(observed),
            "missing": sorted(expected.vins - observed) if expected is not None else None,
            "outside_roster": sorted(observed - expected.vins) if expected is not None else None,
        }
    typer.echo(json.dumps(result, ensure_ascii=False))


def drivematics_roster_approve(
    roster: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="Полный XLSX с VIN либо список VIN, UTF-8")
    ],
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False)],
    effective_from: Annotated[str, typer.Option("--effective-from")],
    base_version: Annotated[int, typer.Option("--base-version", min=0)],
    evidence: Annotated[str, typer.Option("--evidence", help="Основание подтверждения всего списка")],
) -> None:
    """Подтвердить версию ожидаемого состава парка Драйвматики."""
    try:
        _require_report_database(database)
        if not evidence.strip():
            raise ValueError("Укажите основание подтверждения всего списка.")
        content = read_report_bytes(roster)
        if roster.suffix.casefold() == ".xlsx":
            values = [row.vin for row in read_report(content)]
        else:
            values = [line.strip() for line in content.decode("utf-8-sig").splitlines() if line.strip()]
        description = f"{evidence.strip()} [SHA-256 {sha256(content).hexdigest()}]"
        _show(approve_roster(database, values, _parse_day(effective_from), base_version, description))
    except (OSError, sqlite3.Error, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc


def drivematics_roster_show(
    database: Annotated[Path, typer.Option("--database", exists=True, dir_okay=False)],
    day: Annotated[str | None, typer.Option("--date")] = None,
    report: Annotated[Path | None, typer.Option("--report", exists=True, dir_okay=False)] = None,
) -> None:
    """Показать подтверждённый состав и сверить его с необязательным XLSX."""
    try:
        _require_report_database(database)
        _show(expected_roster(database, _parse_day(day) if day else datetime.now(MOSCOW).date()), report)
    except (OSError, sqlite3.Error, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
