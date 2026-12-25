"""One explicit, cancellable auxiliary export. No scheduler, browser startup or retries."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING

from zakaz import repair_period_audit
from zakaz.base_export import ExportError, ExportStore, Period, RegisterSnapshot, _job
from zakaz.maintenance import _publication_owner
from zakaz.one_c_worker import AuxiliaryReadError, OneCBackgroundDeferred, OneCUnavailableError
from zakaz.repair_period_audit import PeriodAudit

if TYPE_CHECKING:
    from zakaz.fleet_sync import CachedHistoryReader


def _previous_attempt(store: ExportStore) -> str | None:
    try:
        return store.snapshot().attempt_id
    except FileNotFoundError:
        return None


def _check_current(store: ExportStore, bound: RegisterSnapshot) -> None:
    current = store.snapshot(require_current=True)
    if (current.attempt_id != bound.attempt_id or current.checked_at != bound.checked_at
            or current.base != bound.base or current.period != bound.period):
        raise ExportError("stale")


def _queue(store: ExportStore, snapshot: RegisterSnapshot):
    _check_current(store, snapshot)
    for_order = {_job(store.base, row): row for row in snapshot.rows if row.plate}
    pending = store.pending_pdfs()
    _check_current(store, snapshot)
    return tuple((job, for_order[job]) for job in pending)


async def collect_period(cached: CachedHistoryReader, directory: Path, base: str, period: Period, *,
                         resume: bool = False) -> PeriodAudit:
    """One pass over one complete register; only an explicit resume reuses that register."""
    if base not in ("Beta", "Gamma"):
        raise ExportError("base")
    if not isinstance(period, Period):
        raise ExportError("period")
    store = ExportStore(directory, base)
    stage = "register"
    try:
        # Distinct from the store's short per-operation lock. Other bases and
        # manual work remain independent while this batch owns its revision.
        with _publication_owner(store.directory / "collection") as acquired:
            if not acquired:
                raise ExportError("busy")
            if resume:
                snapshot = await asyncio.to_thread(store.snapshot, require_current=True)
            else:
                previous = await asyncio.to_thread(_previous_attempt, store)
                async with cached.auxiliary_browser() as stop:
                    snapshot = await cached.reader.export_base_register(store, period, cancelled=stop)
                if snapshot.attempt_id == previous:
                    raise ExportError("stale")
            if snapshot.base != base or snapshot.period != period:
                raise ExportError("period")

            pending = await asyncio.to_thread(_queue, store, snapshot)
            for job, order in pending:
                stage = "pdf"
                # Re-enter the priority gate for every document. A manual order
                # or a busy worker stops this pass, rather than waiting or retrying.
                async with cached.auxiliary_browser() as stop:
                    # The gate itself awaits the order queue. Bind the read
                    # after that await, so even identical keys in a replacement
                    # register cannot be mistaken for this attempt.
                    await asyncio.to_thread(_check_current, store, snapshot)
                    if stop.is_set():
                        raise OneCBackgroundDeferred("Заказ ожидает освобождения браузера.")
                    path = await cached.reader.export_base_pdf(store, job, cancelled=stop)
                stage = "verify_pdf"
                verified = await asyncio.to_thread(store._verified_pdf, job, order)
                if verified is None or verified != path:
                    raise ExportError("verify_pdf")
                await asyncio.to_thread(_check_current, store, snapshot)

            stage = "audit"
            await asyncio.to_thread(_check_current, store, snapshot)
            result = await asyncio.to_thread(repair_period_audit.audit_auxiliary, store, period)
            await asyncio.to_thread(_check_current, store, snapshot)
            if result.base != base or result.period != period or result.checked_at != snapshot.checked_at:
                raise ExportError("stale")
            return result
    except AuxiliaryReadError as error:
        raise ExportError(error.stage) from None
    except OneCBackgroundDeferred:
        raise ExportError("busy") from None
    except OneCUnavailableError:
        raise ExportError("unavailable") from None
    except ExportError as error:
        if str(error) in {"busy", "source", "period", "register", "stale", "verify_pdf", "restore"}:
            raise
        raise ExportError(stage) from None
    except Exception:
        # Neither browser diagnostics nor paths or document text cross this boundary.
        # asyncio.CancelledError deliberately propagates and releases both locks.
        raise ExportError(stage) from None
