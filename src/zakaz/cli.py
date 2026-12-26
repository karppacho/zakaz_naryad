"""Local draft management and 1C inspection commands."""
import asyncio
import getpass
import json
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from decimal import Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from typing import Annotated

import typer

from zakaz.catalog import (
    catalog_report_json,
    enrich_draft,
    import_catalog,
    import_history,
    load_catalog,
    lookup_materials,
    save_snapshot,
)
from zakaz.config import Settings
from zakaz.contract_check import contract_check, contract_pack
from zakaz.contract_check_delivery import contract_pilot_send
from zakaz.contract_check_dispatch import contract_package
from zakaz.contract_check_pilot import contract_collect, contract_expiry_xlsx
from zakaz.contract_check_source import BASES
from zakaz.domain import Draft, validate_draft
from zakaz.drivematics_compare import drivematics_compare
from zakaz.drivematics_import import drivematics_import
from zakaz.drivematics_roster import drivematics_roster_approve, drivematics_roster_show
from zakaz.engine_due_commands import engine_due_send, gps_calibration, maintenance_review
from zakaz.engine_due_daily import engine_due_preview
from zakaz.gearbox_due import gearbox_due_preview
from zakaz.maintenance_monitor import mileage_sync
from zakaz.mileage_check import mileage_check
from zakaz.mileage_commands import mileage_confirm_binding, mileage_daily, mileage_status
from zakaz.mileage_recovery_commands import (
    mileage_accept_history,
    mileage_attest,
    mileage_backfill,
    mileage_review,
)
from zakaz.ocr import OCRFailed, OCRUnavailable
from zakaz.odometer_evidence import odometer_evidence_record, odometer_evidence_show
from zakaz.parser import parse_order
from zakaz.recognition import create_recognizer, draft_from_ocr

app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False,
                  help="Заказ-наряд · локальные черновики")
app.command("contract-pack")(contract_pack)
app.command("contract-check")(contract_check)
app.command("contract-collect")(contract_collect)
app.command("contract-expiry-xlsx")(contract_expiry_xlsx)
app.command("contract-pilot-send")(contract_pilot_send)
app.command("contract-package")(contract_package)
app.command("mileage-sync")(mileage_sync)
app.command("mileage-daily")(mileage_daily)
app.command("mileage-status")(mileage_status)
app.command("mileage-review")(mileage_review)
app.command("mileage-accept-history")(mileage_accept_history)
app.command("mileage-attest")(mileage_attest)
app.command("mileage-backfill")(mileage_backfill)
app.command("gps-calibration")(gps_calibration)
app.command("drivematics-import")(drivematics_import)
app.command("drivematics-compare")(drivematics_compare)
app.command("engine-due-preview")(engine_due_preview)
app.command("engine-due-send")(engine_due_send)
app.command("gearbox-due-preview")(gearbox_due_preview)
app.command("maintenance-review")(maintenance_review)
app.command("odometer-evidence-record")(odometer_evidence_record)
app.command("odometer-evidence-show")(odometer_evidence_show)
app.command("mileage-confirm-binding")(mileage_confirm_binding)
app.command("drivematics-roster-approve")(drivematics_roster_approve)
app.command("drivematics-roster-show")(drivematics_roster_show)
catalog_app = typer.Typer(no_args_is_help=True)
history_app = typer.Typer(no_args_is_help=True)
draft_app = typer.Typer(no_args_is_help=True)
one_c_app = typer.Typer(no_args_is_help=True, help="Проверка снимков и пробное заполнение формы 1С")
app.add_typer(catalog_app, name="catalog")
app.add_typer(history_app, name="history")
app.add_typer(draft_app, name="draft")
app.add_typer(one_c_app, name="one-c")


@app.command("contract-pilot-setup")
def contract_pilot_setup(directory: Annotated[Path, typer.Argument(file_okay=False, exists=True)]) -> None:
    """Сохранить закрытые параметры личного пилота для текущего пользователя Windows. Без отправки."""
    from zakaz.contract_pilot_setup import _SetupError, setup_pilot

    try:
        setup_pilot(directory)
    except _SetupError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    typer.echo("Настройки сохранены для текущего пользователя Windows. Telegram не проверялся. "
               "Отправки не было. Следующий шаг — contract-pilot-check.")


@app.command("contract-pilot-check")
def contract_pilot_check(directory: Annotated[Path, typer.Argument(file_okay=False)]) -> None:
    """Проверить настройки, сегодняшний комплект и квитанции без обращения в Telegram или 1С."""
    from zakaz.contract_check_preflight import check_pilot_readiness

    result = check_pilot_readiness(directory)
    typer.echo("\n".join(result.lines))
    if not result.local_ready:
        raise typer.Exit(1)


@app.command("maintenance-audit")
def maintenance_audit(directory: Annotated[Path, typer.Argument(file_okay=False, exists=True)]) -> None:
    """Сверить основания ТО на проверенной резервной копии без отправки и записи в рабочие базы."""
    import sqlite3

    from sqlalchemy.exc import SQLAlchemyError

    from zakaz.maintenance_audit import audit_backup, format_maintenance_audit

    try:
        audit = audit_backup(directory)
    except (ValueError, OSError, sqlite3.Error, SQLAlchemyError):
        typer.echo("Сверка не завершена. Проверьте резерв, дату полного журнала и утреннюю выгрузку.", err=True)
        raise typer.Exit(1) from None
    typer.echo(format_maintenance_audit(audit))
    if any(audit.reasons.get(key) for key in ("cycle", "interval", "measurement", "path")):
        raise typer.Exit(1)


def _repair_period(since: str, through: str):
    from datetime import date

    from zakaz.base_export import Period

    try:
        return Period(date.fromisoformat(since), date.fromisoformat(through))
    except ValueError:
        raise typer.BadParameter("Укажите даты периода по порядку в формате ГГГГ-ММ-ДД.") from None


@one_c_app.command("request-repairs")
def request_repairs(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    base: Annotated[str, typer.Option(help="Beta или Gamma")],
    since: Annotated[str, typer.Option(help="Первый день, ГГГГ-ММ-ДД")],
    through: Annotated[str, typer.Option(help="Последний день включительно, ГГГГ-ММ-ДД")],
    resume: Annotated[bool, typer.Option("--resume", help="Только недостающие PDF проверенного снимка")] = False,
) -> None:
    """Запросить одно чтение через работающего бота. Без записи в 1С и публикации."""
    from zakaz.base_export_requests import request_collection

    period = _repair_period(since, through)
    try:
        result = request_collection(directory, base, period, resume=resume)
    except (ValueError, OSError):
        typer.echo("Запрос не принят. Проверьте базу, даты и свободный запущенный исполнитель.", err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Запрос зарегистрирован. Это не подтверждение выгрузки. Файл результата: {result.name}")


@one_c_app.command("audit-repairs")
def audit_repairs(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    base: Annotated[str, typer.Option(help="Alpha, Beta или Gamma")],
    since: Annotated[str, typer.Option(help="Первый день, ГГГГ-ММ-ДД")],
    through: Annotated[str, typer.Option(help="Последний день включительно, ГГГГ-ММ-ДД")],
) -> None:
    """Проверить сохранённые наряды и PDF одной базы без подключения к 1С и публикации."""
    import sqlite3

    from zakaz.base_export import ExportError, ExportStore
    from zakaz.repair_period_audit import audit_alpha, audit_auxiliary, format_period_audit

    if base not in BASES:
        raise typer.BadParameter("Укажите Alpha, Beta или Gamma.", param_hint="--base")
    period = _repair_period(since, through)
    try:
        if base == "Alpha":
            result = audit_alpha(directory, period)
        else:
            result = audit_auxiliary(ExportStore(directory, base), period)
    except (OSError, sqlite3.Error, ExportError, ValueError, TypeError, KeyError):
        typer.echo("Сверка не завершена. Проверьте снимок выбранной базы, период и файлы PDF.", err=True)
        raise typer.Exit(1) from None
    typer.echo(format_period_audit(result))
    if not result.complete:
        raise typer.Exit(1)


@one_c_app.command("audit-repair-packages")
def audit_repair_packages(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    since: Annotated[str, typer.Option(help="Первый день, ГГГГ-ММ-ДД")],
    through: Annotated[str, typer.Option(help="Последний день включительно, ГГГГ-ММ-ДД")],
) -> None:
    """Сверить локальные комплекты Beta и Gamma по отдельности, без 1С и публикации."""
    from zakaz.base_export_audit import audit_packages, format_package_audit

    results = audit_packages(directory, _repair_period(since, through))
    for result in results:
        typer.echo(format_package_audit(result))
    if not all(result.complete for result in results):
        raise typer.Exit(1)


@one_c_app.command("current-fleet-export")
def current_fleet_export(
    database: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
    base: Annotated[str, typer.Option()],
) -> None:
    """Вывести сохранённый список актуальных машин одной базы в JSON."""
    from zakaz.engine_due_daily import readonly_sessions
    from zakaz.fleet_store import HistoryStore

    if base not in BASES:
        raise typer.BadParameter("Укажите Alpha, Beta или Gamma.", param_hint="--base")

    async def read():
        async with readonly_sessions(database) as sessions:
            return await HistoryStore(sessions).current_fleet_snapshot(base=base)

    snapshot = asyncio.run(read())
    if snapshot is None:
        typer.echo(f"Для {base} ещё нет подтверждённой выгрузки.", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(snapshot, ensure_ascii=False))


@one_c_app.command("fleet-coverage")
def fleet_coverage(
    database: Annotated[Path, typer.Option(exists=True, dir_okay=False)],
    base: Annotated[str, typer.Option()],
    last_complete: Annotated[bool, typer.Option("--last-complete")] = False,
) -> None:
    """Показать сохранённую ночную сверку с Драйвматикой и СТЕЛС без запросов к сервисам."""
    from zakaz.engine_due_daily import readonly_sessions
    from zakaz.fleet_store import HistoryStore

    if base not in BASES:
        raise typer.BadParameter("Укажите Alpha, Beta или Gamma.", param_hint="--base")

    async def read():
        async with readonly_sessions(database) as sessions:
            store = HistoryStore(sessions)
            report = await store.fleet_coverage(base=base, last_complete=last_complete)
            if report:
                stamp = await store.current_fleet_time(base=base)
                report["matches_current_snapshot"] = bool(stamp and stamp.isoformat() == report.get("captured_at"))
            return report

    result = asyncio.run(read())
    if result is None:
        typer.echo(f"Для {base} запрошенная сверка ещё не сохранена.", err=True)
        raise typer.Exit(1)
    typer.echo(json.dumps(result, ensure_ascii=False))


app.command("mileage-check")(mileage_check)


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as stream:
            temporary = Path(stream.name)
            json.dump(value, stream, ensure_ascii=False, indent=2)
        temporary.chmod(0o600)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _output_draft(draft: Draft, output: Path | None) -> None:
    result = {
        "draft": draft.model_dump(mode="json"),
        "issues": [issue.model_dump() for issue in validate_draft(draft)],
        "one_c_status": "not_used_in_parse",
    }
    if output:
        _write_json(output, result)
        typer.echo(f"Черновик: {output}. Проверок к уточнению: {len(result['issues'])}")
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


def _enrich(draft: Draft, settings: Settings) -> Draft:
    snapshot = load_catalog(settings.catalog_path) if settings.catalog_path.is_file() else None
    return enrich_draft(draft, snapshot)


@catalog_app.command("import")
def catalog_import(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
):
    """Импортировать XLS номенклатуры; локальные ID не являются ссылками 1С."""
    snapshot = import_catalog(file)
    save_snapshot(snapshot, output or Settings().catalog_path)
    typer.echo(catalog_report_json(snapshot))


@catalog_app.command("search")
def catalog_search(article: str):
    """Найти кандидатов по артикулу и наименованию."""
    snapshot = load_catalog(Settings().catalog_path)
    typer.echo(json.dumps([item.model_dump() for item, _ in lookup_materials(snapshot, article)],
                          ensure_ascii=False, indent=2))


@catalog_app.command("sync-db")
def catalog_sync_db(
    kind: Annotated[str, typer.Argument(help="materials или works")],
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    expected_count: Annotated[int | None, typer.Option("--expected-count", min=1,
        help="Число элементов полного списка без отбора в 1С. Без него полнота не подтверждена.")] = None,
):
    """Загрузить в БД штатный список 1С (XLS, CSV UTF-8; для материалов также JSON-снимок)."""
    from zakaz.catalog_store import CatalogStore, load_catalog_export

    try:
        snapshot = load_catalog_export(file, kind)

        async def sync(service):
            return await CatalogStore(service.sessions).replace(kind, snapshot, expected_count=expected_count)

        status = asyncio.run(_with_service(sync))
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps({"kind": kind, "rows": status.count, "complete": status.complete,
                           "source_sha256": status.source_sha256}, ensure_ascii=False))


@catalog_app.command("history-hints")
def catalog_history_hints(source_db: Annotated[Path, typer.Argument(exists=True, dir_okay=False)]):
    """Загрузить названия работ из локальной истории SQLite для подсказок с ручным подтверждением."""
    from sqlite3 import DatabaseError

    from zakaz.catalog_store import CatalogStore, work_hints_from_history

    try:
        snapshot, document_count = work_hints_from_history(source_db)

        async def sync(service):
            return await CatalogStore(service.sessions).replace("works", snapshot, origin="history")

        status = asyncio.run(_with_service(sync))
    except (OSError, ValueError, DatabaseError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    typer.echo(json.dumps({"kind": "works", "origin": "history", "rows": status.count,
                           "documents": document_count, "complete": status.complete}, ensure_ascii=False))


@history_app.command("import")
def history_import(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    database: Annotated[Path | None, typer.Option("--database", exists=True, dir_okay=False,
                        help="Существующая SQLite для записи VIN, в том числе при --output.")] = None,
):
    """Сохранить XLS как JSON и дополнить VIN в журнале бота. Только --output сохраняет отдельный снимок."""
    from sqlalchemy.exc import SQLAlchemyError

    from zakaz.order_vin_import import OrderVinImportError, import_configured_order_vins

    settings = Settings() if output is None else None
    target = output if output is not None else settings.history_path
    if database is not None and database.resolve() == target.resolve():
        raise typer.BadParameter("Для JSON-снимка и базы журнала нужны разные файлы.")
    snapshot = import_history(file)
    _write_json(target, snapshot.model_dump(mode="json"))
    report = snapshot.stats()
    if database is not None or settings is not None:
        try:
            counts = asyncio.run(import_configured_order_vins(
                snapshot, database=database, configured_url=settings.database_url if settings else None,
            ))
        except OrderVinImportError as exc:
            typer.echo(f"JSON-снимок сохранён. {exc}", err=True)
            raise typer.Exit(1) from None
        except (SQLAlchemyError, OSError, ValueError):
            typer.echo("JSON-снимок сохранён. Не удалось обновить VIN в базе журнала.", err=True)
            raise typer.Exit(1) from None
        report["order_vins"] = asdict(counts) if counts is not None else {"status": "register_not_initialized"}
    typer.echo(json.dumps(report, ensure_ascii=False, indent=2))


async def _with_vehicle_archive(operation):
    from zakaz.service import DraftService
    from zakaz.vehicle_attachments import VehicleAttachmentStore

    service = DraftService(Settings())
    try:
        return await operation(VehicleAttachmentStore(service.sessions))
    finally:
        await service.close()


@history_app.command("import-vehicle-files")
def import_vehicle_files(
    manifest: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    reparse: Annotated[bool, typer.Option("--reparse", help="Повторно разобрать ранее сохранённые оригиналы.")] = False,
):
    """Загрузить выгрузку из вкладок «Файлы» автомобилей в БД бота."""
    from zakaz.vehicle_attachment_import import import_manifest

    def report(line, message):
        typer.echo(f"Строка {line}: {message}", err=True)

    counts = asyncio.run(_with_vehicle_archive(lambda store: import_manifest(
        manifest, store, reparse=reparse, report=report)))
    typer.echo(json.dumps(counts, ensure_ascii=False))
    if counts.get("errors"):
        raise typer.Exit(1)


@history_app.command("vehicle-files")
def vehicle_files(vehicle_code: str):
    """Перечислить оригиналы одной карточки автомобиля, включая файлы для ручной сверки."""
    records = asyncio.run(_with_vehicle_archive(lambda store: store.list_for_vehicle(vehicle_code)))
    typer.echo(json.dumps([asdict(item) for item in records], default=str, ensure_ascii=False, indent=2))


@history_app.command("search-vehicle-files")
def search_vehicle_files(
    query: Annotated[str, typer.Argument(help="Часть названия работы, материала или артикула.")] = "",
    vehicle_code: str | None = None, registration: str | None = None, kind: str | None = None,
    amount: str | None = None, total: str | None = None,
    limit: Annotated[int, typer.Option(min=1)] = 100,
):
    """Найти разобранные строки архива по машине, позиции или сумме."""
    if kind is not None and kind not in {"work", "material"}:
        raise typer.BadParameter("Укажите work или material", param_hint="--kind")

    def money(value):
        if value is None:
            return None
        try:
            number = Decimal(value.replace(" ", "").replace(",", "."))
        except InvalidOperation:
            raise typer.BadParameter("Сумма должна быть числом") from None
        if not number.is_finite():
            raise typer.BadParameter("Сумма должна быть конечным числом")
        return number

    amount_filter, total_filter = money(amount), money(total)
    records = asyncio.run(_with_vehicle_archive(lambda store: store.search(
        query, vehicle_code=vehicle_code, registration=registration, kind=kind,
        amount=amount_filter, total=total_filter, limit=limit)))
    typer.echo(json.dumps([asdict(item) for item in records], default=str, ensure_ascii=False, indent=2))


@one_c_app.command("inspect")
def one_c_inspect(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
):
    """Проверить снимок документа 1С; исходные флаги не разрешают запись."""
    from zakaz.onec_snapshot import SnapshotError, load_one_c_snapshot, snapshot_summary

    _separate_output(output, file)
    try:
        result = snapshot_summary(load_one_c_snapshot(file))
    except SnapshotError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    if output:
        _write_json(output, result)
        typer.echo(f"Проверка снимка: {output}")
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


@one_c_app.command("compare")
def one_c_compare(
    snapshot: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    draft: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
    catalog: Annotated[Path | None, typer.Option("--catalog", exists=True, dir_okay=False,
                                                help="Снимок номенклатуры для проверки артикулов")] = None,
):
    """Сопоставить снимок с черновиком для проверки, сохраняя оба исходника."""
    from pydantic import ValidationError

    from zakaz.onec_snapshot import SnapshotError, compare_one_c_snapshot, load_one_c_snapshot

    sources = (snapshot, draft, catalog) if catalog else (snapshot, draft)
    _separate_output(output, *sources)
    try:
        source = load_one_c_snapshot(snapshot)
        if draft.stat().st_size > 2 * 1024 * 1024:
            raise ValueError("draft_size")
        value = json.loads(draft.read_text(encoding="utf-8-sig"))
        if not isinstance(value, dict):
            raise ValueError("draft_shape")
        content = Draft.model_validate(value.get("draft", value))
        result = compare_one_c_snapshot(source, content, catalog=load_catalog(catalog) if catalog else None)
    except SnapshotError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except (OSError, UnicodeError, ValueError, ValidationError, RecursionError):
        typer.echo("Не удалось прочитать корректный файл черновика.", err=True)
        raise typer.Exit(1) from None
    if output:
        _write_json(output, result)
        typer.echo(f"Сверка для проверки: {output}")
    else:
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))


async def _preview_saved_form(settings: Settings, user_id: int, draft_id: str, version: int) -> None:
    from zakaz.one_c_worker import OneCReadError, OneCUnavailableError, _BrowserSession
    from zakaz.service import ConflictError, DraftService

    service = DraftService(settings)

    async def current_draft():
        record = await service.get_draft(user_id, draft_id)
        if record.version != version:
            raise ConflictError(f"Черновик изменился. Актуальная версия: {record.version}.")
        return record.content

    try:
        from zakaz.material_aliases import draft_articles
        from zakaz.one_c_fill import prepare_fill, require_fill_profile
        from zakaz.one_c_fill_form import fill_new_form

        require_fill_profile(await current_draft())
        browser = _BrowserSession(settings.one_c_profile_dir, settings.one_c_helpers_dir, settings.one_c_url)
        # Sync Playwright objects belong to the thread that opened this profile.
        with ThreadPoolExecutor(max_workers=1) as thread:
            run_browser = partial(asyncio.get_running_loop().run_in_executor, thread)
            try:
                try:
                    await run_browser(browser.start)
                except (OneCReadError, ImportError):
                    raise
                except Exception:
                    raise OneCReadError(
                        "Не удалось открыть выделенный профиль Chrome. Проверьте установку браузера "
                        "и не занят ли этот профиль работающим ботом."
                    ) from None
                try:
                    await run_browser(browser._page)
                except OneCUnavailableError:
                    input("Войдите в 1С в открытом Chrome и нажмите Enter здесь. ")
                draft = await current_draft()
                aliases = {} if draft.is_supplier_pdf else await service.material_aliases(draft_articles(draft))
                plan = await asyncio.to_thread(prepare_fill, draft, catalog_path=settings.catalog_path, aliases=aliases)
                result = await run_browser(fill_new_form, browser, plan)
                await current_draft()
                if plan.supplier_pdf:
                    typer.echo(f"По PDF заполняются только общие данные. СТО «{plan.header.station}», ожидаемый итог в 1С — 0 ₽.")
                typer.echo(f"Заполнено полей и строк: {len(result.filled)}.")
                for item in result.filled:
                    typer.echo(f"  {item}")
                for item in result.pending:
                    typer.echo(f"Требует проверки: {item}")
                input("Осмотрите новую форму в Chrome. Нажмите Enter здесь для завершения без сохранения. ")
            finally:
                await run_browser(browser.close)
    finally:
        await service.close()


@one_c_app.command("fill-preview")
def one_c_fill_preview(
    user_id: Annotated[int, typer.Argument(min=1, help="Telegram ID рабочего пользователя")],
    draft_id: Annotated[str, typer.Argument(help="ID сохранённого черновика бота")],
    version: Annotated[int, typer.Argument(min=1, help="Версия черновика")],
):
    """Заполнить новую форму 1С для осмотра в Chrome без сохранения."""
    from zakaz.one_c_worker import OneCReadError
    from zakaz.service import ConflictError, PermissionDenied

    try:
        asyncio.run(_preview_saved_form(Settings(), user_id, draft_id, version))
    except (ConflictError, PermissionDenied, OneCReadError) as error:
        typer.echo(str(error), err=True)
    except ImportError:
        typer.echo("Установите зависимости проекта с дополнительным набором browser.", err=True)
    except EOFError:
        typer.echo("Для осмотра формы запустите команду в интерактивной консоли.", err=True)
    except Exception:
        typer.echo("Не удалось выполнить пробное заполнение. Проверьте ID черновика, базу бота и окно 1С.", err=True)
    else:
        return
    raise typer.Exit(1)


def _separate_output(output: Path | None, *sources: Path) -> None:
    if output is None:
        return
    try:
        if output.resolve() not in {source.resolve() for source in sources}:
            return
    except (OSError, RuntimeError):
        typer.echo("Не удалось проверить путь файла результата.", err=True)
        raise typer.Exit(1) from None
    typer.echo("Для результата выберите отдельный файл: исходные данные сохраняются.", err=True)
    raise typer.Exit(1)


@app.command("parse")
def parse_text(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
):
    """Разобрать UTF-8 текст; этот режим не проверяет качество OCR."""
    draft = parse_order(file.read_text(encoding="utf-8"))
    _output_draft(_enrich(draft, Settings()), output)


@app.command("ocr")
def ocr_image(
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    output: Annotated[Path | None, typer.Option("--output", "-o")] = None,
):
    """Отправить изображение на распознавание настроенному провайдеру."""
    settings = Settings()
    try:
        result = create_recognizer(settings).recognize(file)
    except (OCRUnavailable, OCRFailed) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    draft = draft_from_ocr(result)
    _output_draft(_enrich(draft, settings), output)


@app.command("gemini-check")
def gemini_check():
    """Проверить ключ и доступ к модели Gemini без отправки фото и генерации."""
    from zakaz.gemini import GeminiOCR

    settings = Settings()
    try:
        GeminiOCR(settings.gemini_api_key, settings.gemini_model,
                  settings.ocr_timeout_seconds).check_connection()
    except (OCRFailed, OCRUnavailable) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Ключ принят, модель доступна: {settings.gemini_model}. Фото не отправлялись.")
    typer.echo("Доступность бесплатной квоты проверьте в Google AI Studio для своего проекта.")


@app.command("openai-check")
def openai_check():
    """Проверить ключ и доступ к модели OpenAI без отправки фото и генерации."""
    from zakaz.openai_ocr import OpenAIOCR

    settings = Settings()
    try:
        OpenAIOCR(settings.openai_api_key, settings.openai_model,
                  settings.ocr_timeout_seconds).check_connection()
    except (OCRFailed, OCRUnavailable) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(f"Ключ принят, модель доступна: {settings.openai_model}. Фото не отправлялись.")


async def _with_service(operation):
    from zakaz.service import DraftService

    service = DraftService(Settings())
    try:
        await service.initialize()
        return await operation(service)
    finally:
        await service.close()


@app.command("init-db")
def init_db():
    """Создать локальную схему и первоначальные роли; в PostgreSQL сначала alembic."""
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config("alembic.ini"), "head")

    async def operation(service):
        return None
    asyncio.run(_with_service(operation))
    typer.echo("БД готова.")


@app.command("cleanup")
def cleanup():
    """Удалить истёкшие исходники; структурированные данные и аудит остаются."""
    result = asyncio.run(_with_service(lambda service: service.cleanup_expired()))
    typer.echo(json.dumps(result, ensure_ascii=False))
    if result["failed"]:
        raise typer.Exit(1)


@app.command("bot")
def bot():
    """Запустить Telegram polling (требуются токен, администратор и рабочие ID)."""
    from zakaz.bot import run_bot

    asyncio.run(run_bot(Settings()))


@app.command("setup-token")
def setup_token():
    """Сохранить токен BotFather в .env через скрытый ввод в терминале."""
    from aiogram.utils.token import TokenValidationError, validate_token

    from zakaz.setup import update_env

    if not sys.stdin.isatty():
        typer.echo("Запустите setup-token в интерактивном терминале: ввод токена будет скрыт.", err=True)
        raise typer.Exit(1)
    token = getpass.getpass("Токен из BotFather (ввод скрыт): ").strip()
    try:
        validate_token(token)
    except TokenValidationError:
        typer.echo("Формат токена некорректен; файл не изменён.", err=True)
        raise typer.Exit(1) from None
    update_env(Path(".env"), {"ZAKAZ_BOT_TOKEN": token})
    typer.echo("Токен сохранён в .env. Запустите бота командой uv run zakaz bot.")


@app.command("finish-test")
def finish_test():
    """После теста перевести единственного тестового сотрудника в администратора."""
    from zakaz.setup import update_env

    settings = Settings()
    if not settings.test_mode or len(settings.worker_ids) != 1:
        typer.echo("Команда доступна только для одного настроенного тестового сотрудника.", err=True)
        raise typer.Exit(1)
    user_id = settings.worker_ids[0]
    asyncio.run(_with_service(lambda service: service.finish_test(user_id)))
    update_env(Path(".env"), {
        "ZAKAZ_TEST_MODE": "false",
        "ZAKAZ_ADMIN_ID": str(user_id),
        "ZAKAZ_INITIAL_WORKER_IDS": "",
    })
    typer.echo(f"ID {user_id} переведён в администраторы; рабочие права сняты. Перезапустите бота.")


@draft_app.command("show")
def draft_show(user_id: int, draft_id: str):
    """Показать сохранённый черновик от имени действующего рабочего пользователя."""
    record = asyncio.run(_with_service(lambda service: service.get_draft(user_id, draft_id)))
    _output_draft(record.content, None)


@draft_app.command("replace")
def draft_replace(
    user_id: int,
    draft_id: str,
    version: int,
    file: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
):
    """Заменить черновик из JSON с проверкой версии и аудитом; в 1С не записывает."""
    value = json.loads(file.read_text(encoding="utf-8"))
    draft = Draft.model_validate(value.get("draft", value))
    record = asyncio.run(_with_service(
        lambda service: service.replace_draft(user_id, draft_id, version, draft)
    ))
    _output_draft(record.content, None)


@draft_app.command("confirm-work")
def draft_confirm_work(
    user_id: int, draft_id: str, version: Annotated[int, typer.Argument(min=1)],
    row: Annotated[int, typer.Argument(min=1, help="Номер строки работ в карточке, начиная с 1")],
    name: Annotated[str | None, typer.Option(help="Точное название в справочнике авторабот 1С")] = None,
    included: Annotated[bool | None, typer.Option("--included/--separate", help="Включена в другую работу или оплачивается отдельно")] = None,
):
    """Запомнить подтверждённое решение только для этого оригинала и его владельца."""
    if not name and included is None:
        raise typer.BadParameter("Укажите --name, --included или --separate")

    async def confirm(service):
        source = await service.get_draft(user_id, draft_id)
        if row > len(source.content.works):
            raise typer.BadParameter("Строка работы отсутствует")
        work = source.content.works[row - 1]
        decision = (name if name is not None else work.one_c_name,
                    included if included is not None else work.included_in_other_work)
        return await service.confirm_work_decisions(user_id, draft_id, version, {row - 1: decision})

    record = asyncio.run(_with_service(confirm))
    _output_draft(record.content, None)


def main() -> None:
    # Redirected streams on Windows may use a legacy code page without Cyrillic.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors=stream.errors)
    app()


if __name__ == "__main__":
    main()
