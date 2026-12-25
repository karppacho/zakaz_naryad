"""Operator-triggered, local-only pilot in the existing order bot."""

import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from zakaz.contract_check import MOSCOW, check_contract_package
from zakaz.contract_check_browser import BrowserContractExport, ContractJournalError
from zakaz.contract_check_collection import save_browser_package
from zakaz.contract_check_history import ContractCheckHistory, ContractCheckHistoryError
from zakaz.contract_check_source import (
    BASES,
    ContractSourceError,
    direct_export_witness,
    read_contract_snapshot,
)
from zakaz.contract_drivers import attach_driver_details
from zakaz.maintenance import _publication_owner
from zakaz.one_c_worker import OneCReadError, OneCUnavailableError

logger = logging.getLogger(__name__)

_REQUEST = "requested"
_REQUEST_ONCE = "requested-once"
# A separate marker prevents an older bot from silently serving the two-list
# protocol for a request that also requires the drivers directory and Excel.
_DRIVERS_ONCE = "requested-drivers-once"
_TEMPORARY_FILTERS_ONCE = "requested-drivers-temporary-filters-once"
_REQUESTS = (_REQUEST, _REQUEST_ONCE, _DRIVERS_ONCE, _TEMPORARY_FILTERS_ONCE)
_STARTED_ONCE = "started-once"
_DAILY = "daily.json"


def _write(path: Path, data: dict) -> None:
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
            temporary = Path(out.name)
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.flush()
            os.fsync(out.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _today() -> datetime:
    return datetime.now(MOSCOW)


def _has_day_results(run: Path, day: date) -> bool:
    if any((run / base).exists() for base in BASES):
        return True
    history = ContractCheckHistory(run.parent.resolve() / "history.sqlite3")
    try:
        for base in BASES:
            latest = history.latest_run(base)
            if latest and date.fromisoformat(latest["result"]["as_of"]) >= day:
                return True
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        raise ValueError("Хранилище пилота недоступно. Проверьте локальную историю сверки.") from None
    return False


def request_contract_pilot(
    directory: Path, day: date, *, once: bool = False, with_drivers: bool = False,
    temporary_driver_filters: bool = False,
) -> Path:
    request = _DRIVERS_ONCE if with_drivers else (_REQUEST_ONCE if once else _REQUEST)
    if temporary_driver_filters:
        if not (once and with_drivers):
            raise ValueError("Для временного снятия отборов нужны --once и --with-drivers.")
        request = _TEMPORARY_FILTERS_ONCE
    run = directory / day.isoformat()
    run.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize marker creation across invocations of either mode.
    with _publication_owner(run / "request") as acquired:
        if not acquired:
            raise ValueError("Другой запрос сверки сейчас сохраняется.")
        if (run / _DAILY).exists():
            raise ValueError("За эту московскую дату начат ежедневный сбор.")
        if (run / _STARTED_ONCE).exists():
            raise ValueError("Однократный проход за эту московскую дату уже начат. Повторный запрос отклонён.")
        if any((run / other).exists() for other in _REQUESTS if other != request):
            raise ValueError("За эту московскую дату уже сохранён запрос сверки в другом режиме.")
        if request != _REQUEST and _has_day_results(run, day):
            raise ValueError("За эту московскую дату уже есть результаты или материалы сбора.")
        # Markers carry no paths, commands or credentials.
        (run / request).touch(exist_ok=True)
    return run


def _package_name(state: dict) -> str:
    name = state.get("package")
    if not isinstance(name, str) or not re.fullmatch(r"run-[0-9a-f]{64}", name):
        raise ContractSourceError("Повреждена ссылка на сохранённый пакет.")
    return name


def _same_day(day: date) -> datetime:
    now = _today()
    if now.date() != day:
        raise ContractSourceError("Сменился московский день. Нужна новая пара выгрузок.")
    return now


def _keep_verified_statuses(output: Path, source: BrowserContractExport, day: date, base: str) -> dict:
    """Keep evidence of this attempt only, never a package or input to the next run."""
    now = _same_day(day)
    if (source.captured_at.utcoffset() is None or source.captured_at > now
            or source.captured_at.astimezone(MOSCOW).date() != day):
        raise ContractSourceError("Дата списка статусов не подтверждена.")
    attempt = source.witness.attempt_id
    if not attempt or direct_export_witness("statuses", source.raw, base=base, attempt_id=attempt) != source.witness:
        raise ContractSourceError("Контроль выгрузки статусов не совпал.")
    proof = {**source.witness.as_proof(), "captured_at": source.captured_at.isoformat()}
    with tempfile.TemporaryDirectory(dir=output) as temp:
        folder = Path(temp)
        (folder / "statuses.tsv").write_bytes(source.raw)
        _write(folder / "proof.json", proof)
        _same_day(day)
        folder.rename(output / f"partial-{attempt}")
    return proof


async def _run_base(
    reader, directory: Path, day: date, base: str, *, with_drivers: bool = False,
    temporary_driver_filters: bool = False,
) -> bool:
    output = directory / day.isoformat() / base
    output.mkdir(mode=0o700, exist_ok=True)
    checkpoint = output / "state.json"
    state = {}
    operation = "чтение состояния сбора"
    started = time.monotonic()

    def remember_target(target: Path) -> None:
        # Journal the exact validated destination before the atomic rename. A
        # crash immediately after it must not cause another visit to 1C.
        nonlocal state
        _same_day(day)
        state = {"status": "publishing", "package": target.name}
        _write(checkpoint, state)

    def check_day() -> None:
        _same_day(day)

    try:
        if checkpoint.exists():
            state = json.loads(checkpoint.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError("Повреждено состояние сбора.")
        if state.get("status") == "complete":
            return True
        if state.get("status") == "publishing":
            package = _package_name(state)
            # If rename did not happen there is no pair to recover. Only an
            # ordinary, still pending request may reach this branch on restart.
            if (output / package).exists():
                state = {"status": "captured", "package": package}
                _write(checkpoint, state)
        if state.get("status") != "captured":
            operation = "чтение статусов и полного журнала договоров"
            if with_drivers:
                operation = "чтение статусов, договоров и справочника водителей"
                options = {"temporary_driver_filters": True} if temporary_driver_filters else {}
                capture = await reader.collect_contract_base(base, with_drivers=True, **options)
                if getattr(capture.lists, "drivers", None) is None:
                    raise ContractSourceError("Справочник водителей не получен для текущего запуска.")
            else:
                capture = await reader.collect_contract_base(base)
            now = _same_day(day)
            operation = "контроль и публикация выгрузок"
            publish_started = time.monotonic()
            manifest = await asyncio.to_thread(
                save_browser_package, output, capture, base=base, now=now, before_publish=remember_target,
            )
            state = {"status": "captured", "package": manifest.parent.name}
            _write(checkpoint, state)
            vehicles, contracts = capture.lists.statuses.witness, capture.lists.contracts.witness
            logger.info(
                "Contract pilot %s: captured msk=%s statuses=%d/%s contracts=%d/%s "
                "browser_s=%.3f publish_s=%.3f", base, now.isoformat(), vehicles.row_count,
                vehicles.count_source, contracts.row_count, contracts.method,
                publish_started - started, time.monotonic() - publish_started,
            )
        operation = "проверка пакета и сохранение результата"
        package = _package_name(state)
        calculated = time.monotonic()
        report = await asyncio.to_thread(
            check_contract_package, output / package / "manifest.json", base=base,
            history=directory / "history.sqlite3", now=_same_day(day), before_commit=check_day,
        )
        check_day()
        _write(output / "report.json", report)
        status = "complete" if report["complete"] else "retry"
        outcome = {"status": status, "package": package, "run_id": report["run_id"]}
        if not report["complete"]:
            # Store only classification codes here, not the contracts in the local report.
            reasons = sorted({issue["reason"] for issue in report["issues"]})
            outcome.update(operation=operation, at_msk=_today().isoformat(), reasons=reasons)
            logger.warning("Contract pilot %s: incomplete reconciliation (%s)", base, ", ".join(reasons))
        _write(checkpoint, outcome)
        logger.info("Contract pilot %s: %s msk=%s calculation_s=%.3f total_s=%.3f",
                    base, status, _today().isoformat(), time.monotonic() - calculated, time.monotonic() - started)
        return report["complete"]
    except (OSError, ValueError, sqlite3.Error, OneCReadError) as exc:
        # A browser exception can contain full URLs and document text. Only
        # errors from the sanitized source/worker contracts may expose details.
        keep_package = (isinstance(state, dict) and state.get("status") in ("publishing", "captured")
                        and isinstance(exc, (OSError, sqlite3.Error)))
        failure = {**(state if keep_package else {"status": "retry"}), "operation": operation,
                   "error": type(exc).__name__, "at_msk": _today().isoformat()}
        if isinstance(exc, (OneCReadError, ContractSourceError, ContractCheckHistoryError)):
            failure["detail"] = str(exc)
        journal_error = exc.__cause__ if isinstance(exc, OneCUnavailableError) else exc
        if isinstance(journal_error, ContractJournalError):
            try:
                source = journal_error.statuses
                failure["statuses"] = await asyncio.to_thread(_keep_verified_statuses, output, source, day, base)
                logger.info("Contract pilot %s: partial statuses saved rows=%d, no pair",
                            base, source.witness.row_count)
            except (OSError, ValueError) as error:
                logger.warning("Contract pilot %s: status evidence not saved (%s)", base, type(error).__name__)
        _write(checkpoint, failure)
        logger.warning("Contract pilot %s: %s (%s) msk=%s elapsed_s=%.3f",
                       base, operation, type(exc).__name__, failure["at_msk"], time.monotonic() - started)
        return False


def export_expiry_report(directory: Path, day: date) -> Path:
    """Render the three committed snapshots for this day, not the latest delta."""
    from zakaz.contract_expiry_excel import build_expiry_workbook

    run = directory / day.isoformat()
    history = ContractCheckHistory(directory / "history.sqlite3")
    results = {}
    for base in BASES:
        state = json.loads((run / base / "state.json").read_text(encoding="utf-8"))
        run_id = state.get("run_id")
        if (state.get("status") != "complete" or not run_id
                or _package_name(state) != f"run-{run_id}"):
            raise ValueError(f"{base}: нет полного отчёта за выбранную дату.")
        entry = history.get_run(base, run_id)
        if (not entry or "drivers" not in entry["exports"]
                or entry["result"]["as_of"] != day.isoformat() or entry["result"]["source"] != run_id):
            raise ValueError(f"{base}: нет проверенной выгрузки водителей для этого отчёта.")
        # Debt notes belong only in the requested workbook. Neither the
        # reconciliation history nor its notifications need a copy of them.
        captured = datetime.fromisoformat(entry["collected_at"]).astimezone(MOSCOW)
        snapshot = read_contract_snapshot(
            run / base / _package_name(state) / "manifest.json", base=base, now=captured,
            not_before=datetime.combine(day, datetime.min.time(), tzinfo=MOSCOW),
        )
        if (snapshot.run_id != run_id or snapshot.drivers is None
                or snapshot.exports["drivers"]["sha256"] != entry["exports"]["drivers"]["sha256"]):
            raise ValueError(f"{base}: справочник не соответствует сохранённому отчёту.")
        attach_driver_details(entry["result"], snapshot.drivers)
        results[base] = entry["result"]
    target = run / f"Договоры_с_истёкшим_сроком_{day:%d.%m.%Y}.xlsx"
    workbook = build_expiry_workbook(results)
    with tempfile.TemporaryDirectory(dir=run, prefix=".expiry-") as staging:
        pending = Path(staging) / target.name
        workbook.save(pending)
        # Publish only a complete file and never replace an operator's copy.
        os.link(pending, target)
    return target


def contract_expiry_xlsx(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    day: Annotated[str, typer.Argument(help="Дата готового прохода с водителями, ГГГГ-ММ-ДД")],
) -> None:
    """Собрать Excel из сохранённой истории без повторного входа в 1С и без рассылки."""
    try:
        output = export_expiry_report(directory.resolve(), date.fromisoformat(day))
    except FileExistsError:
        raise typer.BadParameter("Файл Excel за этот день уже существует.") from None
    except (OSError, ValueError, sqlite3.Error):
        raise typer.BadParameter("Проверьте дату, три отчёта со справочниками и доступ к папке.") from None
    typer.echo(str(output))


def _request_marker(run: Path) -> str | None:
    present = [name for name in _REQUESTS if (run / name).exists()]
    return present[0] if len(present) == 1 and (run / present[0]).is_file() else None


def _pending_request(run: Path) -> str | None:
    if (run / _STARTED_ONCE).exists() or (run / _DAILY).exists():
        return None
    return _request_marker(run)


async def run_requested_pilot(reader, directory: Path, day: date) -> bool:
    run = directory / day.isoformat()
    request = _pending_request(run)
    if request is None or _today().date() != day:
        return False

    once = request != _REQUEST
    with_drivers = request in (_DRIVERS_ONCE, _TEMPORARY_FILTERS_ONCE)
    if once:
        # Keep the claim even when the process crashes before finishing any base.
        try:
            with (run / _STARTED_ONCE).open("xb"):
                pass
        except FileExistsError:
            return False
        if await asyncio.to_thread(_has_day_results, run, day):
            raise ValueError("За эту московскую дату уже есть результаты или материалы сбора.")

    started = time.monotonic()
    results = []
    for base in BASES:
        if _today().date() != day:
            return False
        if once:
            if _request_marker(run) != request:
                return False
        elif _pending_request(run) != _REQUEST:
            return False
        # An inaccessible base must not suppress the other bases' separate local checks.
        try:
            if with_drivers:
                results.append(await _run_base(
                    reader, directory, day, base, with_drivers=True,
                    temporary_driver_filters=request == _TEMPORARY_FILTERS_ONCE,
                ))
            else:
                results.append(await _run_base(reader, directory, day, base))
        except Exception as exc:
            logger.warning("Contract pilot %s: local step failed (%s)", base, type(exc).__name__)
            results.append(False)
    logger.info("Contract pilot: day=%s complete=%d/%d elapsed_s=%.3f", day,
                sum(results), len(BASES), time.monotonic() - started)
    if with_drivers and all(results):
        if _request_marker(run) != request or _today().date() != day:
            return False
        try:
            await asyncio.to_thread(export_expiry_report, directory, day)
        except Exception as exc:
            logger.warning("Contract pilot: local Excel failed (%s), base reports preserved", type(exc).__name__)
            return False
        logger.info("Contract pilot: local Excel ready for %s", day)
    return all(results)


async def contract_pilot_loop(reader, directory: Path) -> None:
    finished = None
    while True:
        day = _today().date()
        delay = 5
        try:
            request = _pending_request(directory / day.isoformat())
            if day != finished and request is not None:
                if await run_requested_pilot(reader, directory, day):
                    finished = day
                elif request == _REQUEST:
                    delay = 120
        except Exception as exc:
            logger.warning("Contract pilot storage unavailable (%s)", type(exc).__name__)
            delay = 120
        await asyncio.sleep(delay)


def contract_collect(
    directory: Annotated[Path, typer.Argument(help="Та же локальная папка, что в ZAKAZ_CONTRACT_CHECK_PILOT_DIR")],
    once: Annotated[bool, typer.Option("--once", help="Один проход за московский день без автоматических повторов")] = False,
    with_drivers: Annotated[bool, typer.Option(
        "--with-drivers", help="Однократно: статусы, договоры, справочники водителей и локальный Excel",
    )] = False,
    temporary_driver_filters: Annotated[bool, typer.Option(
        "--temporary-driver-filters", help="Временно снять и вернуть отборы в своей форме водителей",
    )] = False,
) -> None:
    """Запросить закрытый сбор на сегодня у запущенного бота с поддержкой пилота."""
    try:
        run = request_contract_pilot(
            directory.resolve(), _today().date(), once=once, with_drivers=with_drivers,
            temporary_driver_filters=temporary_driver_filters,
        )
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except OSError:
        typer.echo("Не удалось сохранить запрос. Проверьте доступ к папке пилота.", err=True)
        raise typer.Exit(1) from None
    if temporary_driver_filters:
        typer.echo(f"Запрошен один проход с временным снятием и возвратом отборов водителей в {run}. Без рассылки.")
    elif with_drivers:
        typer.echo(f"Запрошен один проход со справочниками водителей и Excel в {run}. Без рассылки и повторов.")
    elif once:
        typer.echo(f"Однократный запрос сохранён в {run}. Повторов не будет.")
    else:
        typer.echo(f"Запрос сохранён в {run}. Его обработает бот с этой же папкой пилота.")
