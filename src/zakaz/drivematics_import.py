"""Import one Drivematics odometer export into an explicitly selected SQLite database."""

import asyncio
import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated

import typer
from sqlalchemy import URL
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

_EXPORT_FILENAME = re.compile(r"cars_(\d{13})(?: \(\d+\))?\.xlsx", re.IGNORECASE | re.ASCII)


def export_time(filename: str, supplied: str | None) -> datetime:
    match = _EXPORT_FILENAME.fullmatch(filename)
    original = (
        datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=int(match[1])) if match else None
    )
    if supplied is not None:
        try:
            stamp = datetime.fromisoformat(supplied)
        except ValueError as exc:
            raise ValueError("Введите --exported-at в формате ISO 8601 с часовым поясом.") from exc
        if stamp.utcoffset() is None:
            raise ValueError("Для --exported-at нужен часовой пояс, например +03:00.")
        try:
            stamp = stamp.astimezone(UTC)
        except OverflowError as exc:
            raise ValueError("Время выгрузки выходит за допустимый диапазон UTC.") from exc
        if original is not None and stamp != original:
            raise ValueError("Время --exported-at отличается от времени в исходном имени XLSX.")
        return stamp
    if original is not None:
        return original
    raise ValueError("В имени файла нет времени выгрузки. Укажите --exported-at с часовым поясом.")


def _read_snapshot(report: Path):
    from zakaz.drivematics_xlsx import read_report, read_report_bytes

    content = read_report_bytes(report)
    return read_report(content), hashlib.sha256(content).hexdigest()


async def import_report(report: Path, database: Path, exported_at: datetime) -> dict:
    from zakaz.drivematics_store import save_report

    rows, checksum = await asyncio.to_thread(_read_snapshot, report)
    url = URL.create(
        "sqlite+aiosqlite",
        database=database.resolve().as_uri(),
        query={"mode": "rw", "uri": "true"},
    )
    engine = create_async_engine(url, connect_args={"timeout": 30})
    try:
        created = await save_report(
            async_sessionmaker(engine, expire_on_commit=False),
            source_name=report.name,
            exported_at=exported_at,
            content_sha256=checksum,
            rows=rows,
        )
    finally:
        await engine.dispose()
    return {
        "status": "imported" if created else "already_imported",
        "vehicles": len(rows),
        "exported_at": exported_at.isoformat(),
    }


def drivematics_import(
    report: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, help="Отчёт «Машины» в XLSX")
    ],
    database: Annotated[
        Path,
        typer.Option(
            "--database", exists=True, dir_okay=False, help="База бота с таблицами Драйвматики"
        ),
    ],
    exported_at: Annotated[
        str | None,
        typer.Option(
            "--exported-at",
            help="Время выгрузки для переименованного файла, например 2026-12-01T14:08:53.914+03:00",
        ),
    ] = None,
) -> None:
    """Сохранить отдельный снимок одометров по VIN. Время выгрузки берётся из имени cars_<мс>.xlsx."""
    try:
        stamp = export_time(report.name, exported_at)
        result = asyncio.run(import_report(report, database, stamp))
    except (OSError, ValueError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from exc
    except SQLAlchemyError as exc:
        typer.echo(
            "Запись не выполнена. Проверьте доступ к выбранной базе и миграцию 0019_drivematics_reports.",
            err=True,
        )
        raise typer.Exit(1) from exc
    typer.echo(json.dumps(result, ensure_ascii=False))
