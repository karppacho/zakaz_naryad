"""Reproduce a private contract digest from three exact local runs. No network or writes."""

import hashlib
import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from openpyxl.utils.exceptions import IllegalCharacterError
from openpyxl.writer.excel import ExcelWriter

from zakaz.contract_check import contract_export_coverage
from zakaz.contract_check_access import ContractAccess
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_report import format_case_lines
from zakaz.contract_check_rules import reconcile_contracts
from zakaz.contract_check_source import (
    BASES,
    DIRECT_EXPORT_METHODS,
    MOSCOW,
    read_contract_snapshot,
)
from zakaz.contract_drivers import attach_driver_details
from zakaz.contract_expiry_excel import build_expiry_workbook

_HASH = re.compile("[0-9a-f]{64}")


@dataclass(frozen=True)
class ContractPackage:
    day: date
    run_ids: dict[str, str]
    access_fingerprint: str
    open_count: int
    new_count: int
    changed_count: int
    unchanged_count: int
    closed_count: int
    text: str = field(repr=False)
    caption: str = field(repr=False)
    documents: tuple[tuple[str, bytes], ...] = field(repr=False)
    baseline: str = field(repr=False)


def _verified_result(
    directory: Path, day: date, base: str, run_id: str, history: ContractCheckHistory, enrich: bool,
) -> dict:
    folder = directory / day.isoformat() / base
    package = f"run-{run_id}"
    state = json.loads((folder / "state.json").read_text(encoding="utf-8"))
    if (not isinstance(state, dict) or state.get("status") != "complete"
            or state.get("package") != package or state.get("run_id") != run_id):
        raise ValueError("Нет подтверждённого запуска.")
    entry = history.get_run(base, run_id)
    if not entry:
        raise ValueError("Нет сохранённого результата.")
    captured = datetime.fromisoformat(entry["collected_at"])
    if captured.utcoffset() is None or captured.astimezone(MOSCOW).date() != day:
        raise ValueError("Неверная дата сбора.")
    snapshot = read_contract_snapshot(
        folder / package / "manifest.json", base=base, now=captured,
        not_before=datetime.combine(day, time.min, tzinfo=MOSCOW),
    )
    if (snapshot.run_id != run_id or snapshot.captured_at != captured
            or snapshot.deadline_source != "journal" or snapshot.drivers is None
            or any(snapshot.exports[kind]["proof"]["method"] != method
                   for kind, method in DIRECT_EXPORT_METHODS.items())
            or entry["exports"] != contract_export_coverage(snapshot, day.isoformat())):
        raise ValueError("Источники не соответствуют истории.")
    # The per-file checksums do not cover the separately persisted result_json.
    # Never use the most recent delta, or a stale/edited result with valid input files.
    result = entry["result"]
    if result.get("complete") is not True or result != reconcile_contracts(
        base=base, as_of=day, source=run_id, status_rows=snapshot.status_rows,
        contract_rows=snapshot.contract_rows, deadline_source=snapshot.deadline_source,
    ):
        raise ValueError("Сохранённый расчёт не подтверждён.")
    if enrich:
        attach_driver_details(result, snapshot.drivers)
    return result


def _token(base: str, value: str) -> str:
    return hashlib.sha256(f"{base}:{value}".encode()).hexdigest()


def _previous_cases(previous: str | None, chat_id: int, day: date) -> dict:
    if previous is None:
        return {}
    try:
        data = json.loads(previous)
        if (data["schema"] != 1 or type(data["chat_id"]) is not int or data["chat_id"] != chat_id
                or date.fromisoformat(data["day"]) >= day or not isinstance(data["cases"], dict)):
            raise ValueError
        for key, evidence in data["cases"].items():
            if (not isinstance(evidence, list) or len(evidence) != 2
                    or not all(_HASH.fullmatch(value) for value in [key, *evidence])):
                raise ValueError
        return data["cases"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("Некорректная квитанция предыдущей выдачи этому получателю.") from None


def _workbook(results: dict, day: date, access: ContractAccess) -> bytes:
    workbook = build_expiry_workbook(
        results, include_work_conditions=access.include_work_conditions,
        include_debt_comment=access.include_debt_comment,
    )
    # The delivery receipt pins the bytes. A retry must not change the checksum
    # just because openpyxl used the current time for core properties or ZIP members.
    stamp = datetime.combine(day, time.min)
    workbook.properties.created = workbook.properties.modified = stamp
    raw, output = BytesIO(), BytesIO()
    with ZipFile(raw, "w") as archive:
        ExcelWriter(workbook, archive).write_data()
    with ZipFile(raw) as source, ZipFile(output, "w") as target:
        for name in source.namelist():
            target.writestr(ZipInfo(name, stamp.timetuple()[:6]), source.read(name), ZIP_DEFLATED)
    return output.getvalue()


def build_contract_package(
    directory: Path, day: date, *, run_ids: Mapping[str, str], access: ContractAccess,
    previous: str | None = None, include_xlsx: bool = False,
) -> ContractPackage:
    """Use only the last *confirmed delivery* baseline for this chat, never the latest collection."""
    if not isinstance(access, ContractAccess) or type(include_xlsx) is not bool:
        raise ValueError("Нужны подтверждённые права и состав комплекта.")
    if include_xlsx and not access.full_scope:
        raise ValueError("Общий Excel доступен только при полном доступе ко всем трём базам.")
    if (type(day) is not date or not isinstance(run_ids, Mapping) or set(run_ids) != set(BASES)
            or not all(isinstance(v, str) and _HASH.fullmatch(v) for v in run_ids.values())):
        raise ValueError("Нужны дата МСК и три точных идентификатора запусков.")
    run_ids = dict(run_ids)
    previous_cases = _previous_cases(previous, access.chat_id, day)
    history = ContractCheckHistory(directory / "history.sqlite3")
    results = {}
    for base in BASES:
        try:
            results[base] = _verified_result(directory, day, base, run_ids[base], history, include_xlsx)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError):
            raise ValueError(f"{base}: не подтверждены источники и результат за {day}.") from None

    # Prior receipts include only then-visible cases. Check today's scope on both
    # sides before comparing. A missing or transferred vehicle is not a resolution.
    routes = {_token(grant.base, division) for grant in access.columns for division in grant.divisions}
    cases = {}
    lines = []
    new = changed = closed = 0
    for base, result in results.items():
        for row in result["vehicles"]:
            if not access.allows(base, row["division"]):
                continue
            key = _token(base, row["plate"])
            prior = previous_cases.get(key)
            if prior and base not in access.bases and prior[0] not in routes:
                prior = None
            if row["outcome"] == "ok":
                closed += int(prior is not None)
                continue
            cases[key] = [_token(base, row["division"]), row["fingerprint"]]
            if not prior:
                new += 1
                label = "Новый случай"
            elif prior[1] != row["fingerprint"]:
                changed += 1
                label = "Изменился"
            else:
                continue
            lines.extend(["", *format_case_lines(f"{base} · {label}", row)])

    unchanged = len(cases) - new - changed
    summary = (
        f"Сверка договоров · {day:%d.%m.%Y}\n"
        f"Открытых случаев: {len(cases)}. Новых: {new}. Изменилось: {changed}. "
        f"Прежних без изменений: {unchanged}. Закрыто: {closed}."
    )
    text = "\n".join([summary, *lines])
    documents = []
    caption = text
    if len(text.encode("utf-16-le")) // 2 > (1024 if include_xlsx else 4096):
        documents.append((f"contract-check-{day}.txt", text.encode("utf-8")))
        caption = summary
    if include_xlsx:
        try:
            workbook = _workbook(results, day, access)
        except (ValueError, OSError, IllegalCharacterError) as error:
            # openpyxl exceptions may contain the rejected cell's entire value.
            raise ValueError(f"Не удалось собрать Excel ({type(error).__name__}).") from None
        documents.append((f"Договоры_с_истёкшим_сроком_{day:%d.%m.%Y}.xlsx", workbook))
    baseline = json.dumps({
        "schema": 1, "day": day.isoformat(), "chat_id": access.chat_id, "cases": cases,
    }, sort_keys=True)
    return ContractPackage(
        day=day, run_ids=run_ids, access_fingerprint=access.fingerprint,
        open_count=len(cases), new_count=new, changed_count=changed, unchanged_count=unchanged,
        closed_count=closed, text=text, caption=caption, documents=tuple(documents), baseline=baseline,
    )
