"""Local pilot entry points for the daily driver/contract reconciliation."""

import csv
import hashlib
import json
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated

import typer

from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_report import format_contract_report
from zakaz.contract_check_rules import reconcile_contracts
from zakaz.contract_check_source import (
    BASES,
    DIRECT_EXPORT_METHODS,
    MOSCOW,
    ContractSnapshot,
    GridWitness,
    contract_export_metadata,
    contract_export_witness,
    direct_package_run_id,
    read_contract_snapshot,
)
from zakaz.contract_drivers import DriverExport


def _base(value: str) -> str:
    for base in BASES:
        if base.casefold() == value.strip().casefold():
            return base
    raise ValueError("Укажите одну из баз: Alpha, Beta, Gamma.")


def _timestamp(value: str) -> datetime:
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("Укажите дату и время чтения в формате 2026-12-07T12:05:00+03:00.") from None
    if stamp.tzinfo is None:
        raise ValueError("У времени чтения должен быть указан часовой пояс.")
    return stamp


def _card_observations(path: Path, base: str) -> list[dict]:
    # One row per opened, identified card. An empty extension_dates cell records
    # a confirmed empty table; an unread card has no row at all.
    fields = {
        "base", "captured_at", "number", "document_date", "plate", "driver",
        "status", "starts_on", "ends_on", "extension_dates",
    }
    cards = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t", strict=True)
        headers = reader.fieldnames or ()
        if set(headers) != fields or len(headers) != len(fields):
            raise ValueError("В файле карточек ожидаются колонки " + ", ".join(sorted(fields)))
        for line, row in enumerate(reader, 2):
            if None in row or None in row.values() or row["base"] != base:
                raise ValueError(f"Неполная строка или чужая база в файле карточек, строка {line}.")
            dates = row.pop("extension_dates").strip()
            cards.append({
                **row, "form": "Договор", "extension_column": "Продлен до",
                "extension_table_complete": True,
                "extension_dates": [date.strip() for date in dates.split(",")] if dates else [],
            })
    return cards


def prepare_contract_package(
    directory: Path, *, base: str, statuses_at: datetime, contracts_at: datetime,
    status_count: int, contract_count: int, cards: Path | None, now: datetime,
) -> Path:
    """Keep immutable-by-convention copies so the next export can reuse its input filenames."""
    base = _base(base)
    ops = (("statuses", statuses_at, status_count), ("contracts", contracts_at, contract_count))
    exports = {}
    for kind, stamp, checked_count in ops:
        path = directory / f"{kind}.tsv"
        raw = path.read_bytes()
        witness = contract_export_witness(kind, raw)
        if checked_count < 1 or witness.row_count != checked_count:
            raise ValueError(f"{path.name}: в файле {witness.row_count} строк, в форме 1С {checked_count}.")
        exports[kind] = (stamp, raw, witness)
    return publish_contract_package(
        directory, base=base, entries=exports,
        observations=_card_observations(cards, base) if cards else [], now=now,
    )


def publish_contract_package(
    directory: Path, *, base: str, entries: dict[str, tuple[datetime, bytes, GridWitness]],
    observations: list[dict], now: datetime, before_publish: Callable[[Path], None] | None = None,
    drivers: DriverExport | None = None,
) -> Path:
    """Validate one base's complete set, then publish atomically."""
    if set(entries) != {"statuses", "contracts"} or base not in BASES:
        raise ValueError("Требуются два списка одной известной базы.")
    methods = {kind: witness.method for kind, (_, _, witness) in entries.items()}
    direct = methods == DIRECT_EXPORT_METHODS
    if not direct and not all(method in ("manual", "grid") for method in methods.values()):
        raise ValueError("Нельзя смешивать прямые выгрузки и пакеты с карточками.")
    if direct and observations:
        raise ValueError("Прямой пакет использует сроки только из журнала, без карточек.")
    if drivers is not None and (not direct or drivers.base != base
                                or drivers.attempt_id != entries["statuses"][2].attempt_id):
        raise ValueError("Справочник водителей относится к другой базе или попытке сбора.")
    with tempfile.TemporaryDirectory(dir=directory, prefix=".contract-pack-") as staging:
        stage = Path(staging)
        for kind, (_, raw, _) in entries.items():
            path = stage / f"{kind}.tsv"
            path.write_bytes(raw)
        if direct:
            run_id = "pending"
        else:
            identity = {"version": 1, "base": base, "cards": observations}
            for kind, (stamp, raw, witness) in entries.items():
                source_key = (stamp.isoformat(), hashlib.sha256(raw).hexdigest())
                identity[kind] = source_key if witness.method == "manual" else (*source_key, witness.method)
            run_id = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        exports = {
            kind: contract_export_metadata(
                stage / f"{kind}.tsv", kind=kind, base=base, run_id=run_id,
                captured_at=stamp, witness=witness,
            )
            for kind, (stamp, _, witness) in entries.items()
        }
        manifest_data = {
            "version": 2 if direct else 1, "base": base, "run_id": run_id, "exports": exports,
            "cards": [{**card, "run_id": run_id} for card in observations],
        }
        if direct:
            manifest_data.update(deadline_source="journal", attempt_id=entries["statuses"][2].attempt_id)
            if drivers is not None:
                manifest_data["version"] = 3
                projection = drivers.projection()
                (stage / "drivers.tsv").write_bytes(projection)
                exports["drivers"] = {
                    "base": base, "captured_at": drivers.captured_at.isoformat(),
                    "attempt_id": drivers.attempt_id, "form": "Водители", "file": "drivers.tsv",
                    "sha256": hashlib.sha256(projection).hexdigest(),
                    "source_sha256": drivers.source_sha256, "row_count": len(drivers.rows),
                    "expected_row_count": drivers.expected_count,
                }
            run_id = direct_package_run_id(manifest_data)
            manifest_data["run_id"] = run_id
            for metadata in exports.values():
                metadata["run_id"] = run_id
        temporary = stage / "manifest.json"
        temporary.write_text(
            json.dumps(manifest_data, ensure_ascii=False, indent=2, sort_keys=direct), encoding="utf-8",
        )
        read_contract_snapshot(
            temporary, base=base, now=now,
            not_before=now.astimezone(MOSCOW).replace(hour=0, minute=0, second=0, microsecond=0),
        )
        target = directory / f"run-{run_id}"
        if before_publish is not None:
            before_publish(target)
        try:
            stage.rename(target)
        except OSError:
            if not target.is_dir():
                raise
            manifest = target / "manifest.json"
            if manifest.read_bytes() != temporary.read_bytes():
                raise ValueError("Сохранённый манифест этого запуска изменился.") from None
            read_contract_snapshot(
                manifest, base=base, now=now, not_before=min(stamp for stamp, _, _ in entries.values()),
            )
    return target / "manifest.json"


def check_contract_package(
    manifest: Path, *, base: str, history: Path, now: datetime,
    before_commit: Callable[[], None] | None = None,
) -> dict:
    base = _base(base)
    local_now = now.astimezone(MOSCOW)
    snapshot = read_contract_snapshot(
        manifest, base=base, now=now,
        not_before=local_now.replace(hour=0, minute=0, second=0, microsecond=0),
    )
    result = reconcile_contracts(
        base=base, as_of=local_now.date(), source=snapshot.run_id,
        status_rows=snapshot.status_rows, contract_rows=snapshot.contract_rows,
        deadline_source=snapshot.deadline_source,
    )
    if not result["complete"]:
        # Show the unresolved cases without moving the baseline.
        return {
            "base": base, "run_id": snapshot.run_id, "complete": False, "issues": result["issues"],
            "unlinked_contracts": result["unlinked_contracts"],
            "vehicles_requiring_verification": [
                row for row in result["vehicles"] if row["outcome"] == "unverified"
            ],
        }
    changes = ContractCheckHistory(history).record_run(
        result, run_id=snapshot.run_id, collected_at=snapshot.captured_at,
        exports=contract_export_coverage(snapshot, result["as_of"]), before_commit=before_commit,
    )
    return {
        "base": base, "as_of": result["as_of"], "run_id": snapshot.run_id, "complete": True,
        "vehicles_checked": len(result["vehicles"]), "contracts_read": len(snapshot.contract_rows),
        **({"drivers_read": len(snapshot.drivers.rows)} if snapshot.drivers is not None else {}),
        "unlinked_contracts": result["unlinked_contracts"],
        "outcomes": dict(Counter(row["outcome"] for row in result["vehicles"])), "changes": changes,
    }


def contract_export_coverage(snapshot: ContractSnapshot, as_of: str) -> dict:
    """Same evidence at commit and at offline revalidation of a selected run."""
    coverage = {}
    for kind, key, rows in (("statuses", "vehicles", snapshot.status_rows),
                            ("contracts", "contracts", snapshot.contract_rows)):
        metadata = snapshot.exports[kind]
        proof = metadata["proof"]
        coverage[key] = {
            "base": metadata["base"], "run_id": metadata["run_id"], "as_of": as_of,
            "complete": True, "row_count": len(rows),
            "expected_row_count": proof.get("expected_count", proof["row_count"]),
            "captured_at": metadata["captured_at"], "sha256": metadata["sha256"],
        }
        if kind == "contracts" and proof["method"] == DIRECT_EXPORT_METHODS["contracts"]:
            coverage[key]["method"] = proof["method"]
    if snapshot.drivers is not None:
        metadata = snapshot.exports["drivers"]
        coverage["drivers"] = {
            "base": snapshot.base, "run_id": snapshot.run_id, "as_of": as_of,
            "complete": True, "row_count": len(snapshot.drivers.rows),
            "expected_row_count": snapshot.drivers.expected_count,
            "method": "driver_directory", "captured_at": metadata["captured_at"],
            "sha256": metadata["sha256"], "source_sha256": metadata["source_sha256"],
        }
    return coverage


def contract_pack(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False, help="Папка с statuses.tsv и contracts.tsv")],
    base: Annotated[str, typer.Option(help="База 1С: Alpha, Beta или Gamma")],
    statuses_at: Annotated[str, typer.Option(help="Фактическое время чтения статусов с часовым поясом")],
    contracts_at: Annotated[str, typer.Option(help="Фактическое время чтения договоров с часовым поясом")],
    status_count: Annotated[int, typer.Option(min=1, help="Число машин в форме 1С")],
    contract_count: Annotated[int, typer.Option(min=1, help="Число строк журнала в форме 1С")],
    checked_in_1c: Annotated[bool, typer.Option("--checked-in-1c", help="В одной базе сверены формы, отборы, границы списков и указанные карточки")] = False,
    cards: Annotated[Path | None, typer.Option(exists=True, dir_okay=False, help="TSV наблюдений открытых карточек")] = None,
) -> None:
    """Подготовить пакет из двух полных выгрузок, проверенных оператором в 1С."""
    if not checked_in_1c:
        raise typer.BadParameter("Подтвердите проверку форм, отборов и границ в 1С флагом --checked-in-1c.")
    try:
        path = prepare_contract_package(
            directory, base=base, statuses_at=_timestamp(statuses_at), contracts_at=_timestamp(contracts_at),
            status_count=status_count, contract_count=contract_count, cards=cards, now=datetime.now(MOSCOW),
        )
    except (ValueError, OSError, csv.Error) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(str(path))


def contract_check(
    manifest: Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="Файл manifest.json одной базы")],
    base: Annotated[str, typer.Option(help="База, которую требуется проверить")],
    history: Annotated[Path, typer.Option(help="Отдельная SQLite с историей сверок")] = Path(".private/contract-check/history.sqlite3"),
    as_json: Annotated[bool, typer.Option("--json", help="Вывести структурированные результаты")] = False,
) -> None:
    """Сверить водителей по свежему пакету и сохранить полный результат локально."""
    try:
        report = check_contract_package(manifest, base=base, history=history, now=datetime.now(MOSCOW))
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2) if as_json else format_contract_report(report))
    if not report["complete"]:
        raise typer.Exit(1)
