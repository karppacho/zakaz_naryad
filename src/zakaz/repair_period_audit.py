"""Compare the period of the actual order register and verified PDFs, without the attachment archive."""

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from zakaz.base_export import ExportError, ExportStore, Period, _job
from zakaz.fleet_store import (
    _CANDIDATE,
    _MERGED,
    _REGISTER,
    _REGISTER_ATTEMPT,
    _REGISTER_PARTIAL,
    REGISTER_UNINDEXED_BY_DAY,
    unindexed_in_period,
)
from zakaz.one_c_pdf import _verify_pdf
from zakaz.telematics_schedule import MOSCOW
from zakaz.verified_backup import verified_backup


@dataclass(frozen=True)
class PeriodAudit:
    base: str
    period: Period
    checked_at: datetime
    indexed: int
    vehicles: int
    verified: int
    unindexed: int | None
    zero: int
    blank: int
    amount: Decimal

    @property
    def complete(self) -> bool:
        # Even a perfectly matched index is not evidence that omitted rows
        # belonged to another period or that the last day was already over.
        return (self.verified == self.indexed and self.unindexed == 0
                and self.checked_at.astimezone(MOSCOW).date() > self.period.last)


def _summarize(base, period, checked_at, rows, unindexed) -> PeriodAudit:
    seen, vehicles = set(), set()
    amount = Decimal(0)
    zero = blank = verified = 0
    for order, pdf_ok in rows:
        day, number = order.sort_key()
        key = (order.plate, number, day)
        if not number or not order.plate or key in seen or not period.first <= day.date() <= period.last:
            raise ValueError("Нет однозначного ключа заказа за период.")
        seen.add(key)
        vehicles.add(order.plate)
        verified += int(pdf_ok)
        if order.total is None:
            blank += 1
        else:
            if not order.total.is_finite():
                raise ValueError("Неверная сумма в журнале.")
            zero += int(order.total == 0)
            amount += order.total
    return PeriodAudit(base, period, checked_at, len(seen), len(vehicles), verified,
                       unindexed, zero, blank, amount)


def _index_rows(db, period):
    # The timestamp in order_date is the local document time, not the
    # export time or the time that the cached PDF was last refreshed.
    for plate, number, stamp, summary in db.execute(
        "SELECT plate, number, order_date, summary FROM fleet_orders"
    ):
        order = _CANDIDATE.validate_json(summary)
        if (plate, number, stamp) != (order.plate, order.number, order.date):
            raise ValueError("Индекс и сохранённая строка не совпали.")
        if not period.first <= order.sort_key()[0].date() <= period.last:
            continue
        data = db.execute(
            "SELECT pdf FROM fleet_orders WHERE plate=? AND number=? AND order_date=?",
            (plate, number, stamp),
        ).fetchone()[0]
        if data:
            try:
                _verify_pdf(data, order)
            except ValueError:
                data = None
        yield order, bool(data)


def audit_alpha(backup: Path, period: Period) -> PeriodAudit:
    with verified_backup(backup) as workspace, closing(sqlite3.connect(
        (workspace / "zakaz.db").as_uri() + "?mode=ro", uri=True,
    )) as db:
        meta = dict(db.execute("SELECT key,value FROM service_meta WHERE key IN (?,?,?,?) OR instr(key,?)=1",
                               (_REGISTER, _REGISTER_ATTEMPT, _REGISTER_PARTIAL, REGISTER_UNINDEXED_BY_DAY, _MERGED)))
        stamp = meta.get(_REGISTER)
        if (not stamp or stamp != meta.get(_REGISTER_ATTEMPT)
                or _REGISTER_PARTIAL in meta or any(key.startswith(_MERGED) for key in meta)):
            raise ValueError("Нет полного подтверждённого журнала Alpha.")
        checked_at = datetime.fromisoformat(stamp)
        if checked_at.utcoffset() is None:
            raise ValueError("Не подтверждено время журнала.")
        missing = unindexed_in_period(meta.get(REGISTER_UNINDEXED_BY_DAY), checked_at, period.first, period.last)
        return _summarize("Alpha", period, checked_at, _index_rows(db, period), missing)


def audit_auxiliary(store: ExportStore, period: Period) -> PeriodAudit:
    if store.base not in ("Beta", "Gamma"):
        raise ExportError("base")
    snapshot = store.snapshot(require_current=True)
    if snapshot.period != period:
        raise ExportError("period")

    def rows():
        for order in snapshot.rows:
            if order.plate:
                yield order, store._verified_pdf(_job(store.base, order), order) is not None

    result = _summarize(store.base, period, snapshot.checked_at, rows(),
                        sum(not order.plate for order in snapshot.rows))
    if store.snapshot(require_current=True).attempt_id != snapshot.attempt_id:
        raise ExportError("stale")
    return result


def format_period_audit(audit: PeriodAudit) -> str:
    missing = "неизвестно" if audit.unindexed is None else str(audit.unindexed)
    status = "подтверждена по снимку" if audit.complete else "не подтверждена"
    return "\n".join((
        f"{audit.base}: {audit.period.first:%d.%m.%Y}–{audit.period.last:%d.%m.%Y} включительно. "
        f"Журнал от {audit.checked_at.astimezone(MOSCOW):%d.%m.%Y %H:%M:%S} МСК.",
        f"В индексе: {audit.indexed}, машин: {audit.vehicles}. PDF по номеру, дате и машине: "
        f"{audit.verified} из {audit.indexed}. Без распознанного номера машины: {missing}.",
        f"Сумма по заполненным строкам индекса: {audit.amount:.2f} ₽. "
        f"Без суммы: {audit.blank}, с нулём: {audit.zero}. Архив вложений не включён.",
        f"Полнота периода: {status}.",
    ))
