import json
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import typer

from zakaz.domain import source_vin

if TYPE_CHECKING:
    from zakaz.drivematics_xlsx import DrivematicsRow


def _status(old_km: int | None, new_km: int | None) -> str:
    if old_km is None:
        return "absent" if new_km is None else "added"
    if new_km is None:
        return "missing"
    if new_km > old_km:
        return "increased"
    if new_km < old_km:
        return "decreased"
    return "unchanged"


def compare_reports(
    old_rows: Iterable["DrivematicsRow"],
    new_rows: Iterable["DrivematicsRow"],
    *,
    vin: str | None = None,
) -> dict[str, int | str | None]:
    """Compare validated Drivematics rows by their full VIN."""
    old = {row.vin: row.mileage_km for row in old_rows}
    new = {row.vin: row.mileage_km for row in new_rows}

    if vin is not None:
        normalized_vin = source_vin(vin) if vin.strip().isascii() else None
        if normalized_vin is None or len(set(normalized_vin)) == 1:
            raise ValueError("Укажите полный VIN из 17 символов.")
        old_km, new_km = old.get(normalized_vin), new.get(normalized_vin)
        return {
            "vin": normalized_vin,
            "old_mileage_km": old_km,
            "new_mileage_km": new_km,
            "delta_km": new_km - old_km if old_km is not None and new_km is not None else None,
            "status": _status(old_km, new_km),
        }

    counts = Counter(_status(old.get(key), new.get(key)) for key in old.keys() | new.keys())
    return {
        "old_count": len(old),
        "new_count": len(new),
        "increased_count": counts["increased"],
        "decreased_count": counts["decreased"],
        "unchanged_count": counts["unchanged"],
        "added_count": counts["added"],
        "missing_count": counts["missing"],
    }


def _read_file(path: Path, label: str) -> tuple["DrivematicsRow", ...]:
    from zakaz.drivematics_xlsx import read_report, read_report_bytes

    try:
        return read_report(read_report_bytes(path))
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc), param_hint=label) from exc


def drivematics_compare(
    old_xlsx: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="Исходный XLSX-отчёт")
    ],
    new_xlsx: Annotated[
        Path, typer.Argument(exists=True, dir_okay=False, readable=True, help="Новый XLSX-отчёт")
    ],
    vin: Annotated[str | None, typer.Option("--vin", help="Полный VIN одной машины")] = None,
) -> None:
    """Сравнить пробег в двух отчётах Драйвматики."""
    old_rows = _read_file(old_xlsx, "OLD_XLSX")
    new_rows = _read_file(new_xlsx, "NEW_XLSX")
    try:
        result = compare_reports(old_rows, new_rows, vin=vin)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="--vin") from exc
    typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
