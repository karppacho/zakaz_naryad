"""Read-only, per-base checks of previously produced local repair packages."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from zakaz.base_export import ExportError, ExportStore, Period, RegisterSnapshot
from zakaz.base_export_report import ReportControls
from zakaz.repair_period_audit import PeriodAudit, audit_auxiliary, format_period_audit
from zakaz.telematics_schedule import MOSCOW


@dataclass(frozen=True)
class PackageAudit:
    base: str
    period: Period
    register: PeriodAudit | None
    controls: ReportControls | None
    issue: str = ""

    @property
    def complete(self) -> bool:
        return bool(self.register and self.register.complete and self.controls and not self.issue)


def _read_controls(store: ExportStore, snapshot: RegisterSnapshot) -> ReportControls:
    # Never parse arbitrary workbooks. A matching digest binds the on-disk bytes
    # to the exact book which was reopened and checked before atomic replacement.
    path = store.directory / "report.attempt.json"
    receipt = path.read_bytes()
    state = json.loads(receipt)
    if (not isinstance(state, dict) or state.pop("status") != "complete"
            or state.pop("stage") is not None or state["base"] != store.base or not state["attempt_id"]):
        raise ExportError("report")
    digest = state.pop("sha256")
    if digest != hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest():
        raise ExportError("receipt")
    controls = ReportControls.model_validate(state["controls"])
    started = datetime.fromisoformat(state["started_at"])
    if (started.utcoffset() is None or started > datetime.now(UTC)
            or max(controls.fleet_at, controls.archive_at, snapshot.checked_at) > started
            or controls.register_id != snapshot.attempt_id
            or controls.register_sha256 != hashlib.sha256((store.directory / "register.json").read_bytes()).hexdigest()
            or controls.workbook_sha256 != hashlib.sha256((store.directory / "repairs.xlsx").read_bytes()).hexdigest()
            or path.read_bytes() != receipt):
        raise ExportError("stale")
    return controls


_INVALID = (OSError, ValueError, TypeError, KeyError, AttributeError, ArithmeticError, ExportError)


def _audit(store: ExportStore, period: Period) -> PackageAudit:
    base = store.base
    try:
        snapshot = store.snapshot(require_current=True)
        register = audit_auxiliary(store, period)
        if snapshot.checked_at != register.checked_at or snapshot.checked_at > datetime.now(UTC):
            raise ExportError("stale")
    except _INVALID:
        return PackageAudit(base, period, None, None, "Нет подтверждённого журнала за выбранный период.")
    try:
        checks = _read_controls(store, snapshot)
        if store.snapshot(require_current=True).attempt_id != snapshot.attempt_id:
            raise ExportError("stale")
    except _INVALID:
        return PackageAudit(base, period, register, None, "Книга и контрольная запись текущего журнала не подтверждены.")

    issues = []
    if not register.complete:
        issues.append("Не подтверждена полнота журнала и PDF.")
    if checks.archive_period != period or checks.archive_at.astimezone(MOSCOW).date() <= period.last:
        issues.append("Не подтверждено покрытие архива за весь период.")
    if checks.unmatched or checks.archive_unmatched or checks.review:
        issues.append("Остались спорные строки.")
    return PackageAudit(base, period, register, checks, " ".join(issues))


def audit_packages(directory: Path, period: Period) -> tuple[PackageAudit, ...]:
    """Keep the other base's result even when one package is missing or corrupted."""
    return tuple(_audit(ExportStore(directory, base), period) for base in ("Beta", "Gamma"))


def format_package_audit(result: PackageAudit) -> str:
    lines = [format_period_audit(result.register) if result.register else
             f"{result.base}: {result.period.first:%d.%m.%Y}–{result.period.last:%d.%m.%Y} включительно."]
    if checks := result.controls:
        lines.extend((
            f"Справочник от {checks.fleet_at.astimezone(MOSCOW):%d.%m.%Y %H:%M:%S} МСК: {checks.cars} карточек. "
            f"Нарядов без однозначной машины и модели: {checks.unmatched}.",
            f"Архив от {checks.archive_at.astimezone(MOSCOW):%d.%m.%Y %H:%M:%S} МСК: {checks.archive} вложений, "
            f"без однозначной карточки: {checks.archive_unmatched}, дублей: {checks.duplicates}, "
            f"совпало с журналом: {checks.matched}, дополнено сумм: {checks.filled}.",
            f"«Ремонты 1С»: 5 колонок, {checks.rows} строк, {checks.amount:.2f} ₽. "
            f"Без суммы: {checks.blank}, с нулём: {checks.zero}, на сверку: {checks.review}.",
        ))
    lines.append("Локальная сверка комплекта пройдена." if result.complete else f"Комплект не подтверждён. {result.issue}")
    return "\n".join(lines)
