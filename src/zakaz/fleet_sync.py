"""Serve indexed vehicle history and reconcile it with the read-only 1C session."""

from __future__ import annotations

import asyncio
import calendar
import logging
import threading
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from sqlalchemy.exc import SQLAlchemyError

from zakaz.catalog_store import CatalogKind, CatalogStatus, CatalogStore
from zakaz.contract_check_source import BASES
from zakaz.maintenance_review import pending_maintenance_orders
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import OrderCandidate, OrderChoices, _order_date_key, validated_plate
from zakaz.one_c_worker import (
    FleetReadEvidence,
    FleetSessionUnavailable,
    HistoryOrderDocument,
    OneCBackgroundDeferred,
    OneCFillWaiting,
    OneCReadError,
    OneCReadWorker,
    OneCSavedPdfWaiting,
    OneCUnavailableError,
)
from zakaz.order_vin_queue import latest_old_orders_without_vin

if TYPE_CHECKING:
    from zakaz.domain import Draft
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_fill import FillPlan, OrderRoute
    from zakaz.one_c_fill_form import FillResult

logger = logging.getLogger(__name__)
_SYNC_TIME_MSK = time(22)
_SYNC_END_MSK = time(3)
_MOSCOW = ZoneInfo("Europe/Moscow")
_FILL_QUEUE_RETRY_SECONDS = 30
_NIGHT_RECHECK_SECONDS = 15 * 60
_NIGHT_PDF_LIMIT = 120
_NIGHT_PDF_SECONDS = 2700
_PDF_FAILURE_LIMIT = 3
_PDF_RECOVERY_DELAY = timedelta(minutes=15)
_REGISTER_STAGES = frozenset({
    "availability", "export", "comparison", "history", "extra_history", "plate_recheck",
    "number_check", "number_limit", "export_row_unverified", "old_order_visible",
    "unindexed_number", "plate_change_unverified", "duplicate_time", "store",
})
_REGISTER_CHECK_LIMIT = 24  # Bound extra browser requests across the entire export.
_PICK_READ_STAGES = {"navigation", "filters", "toggle", "grid", "output", "parse", "compare-grid", "turn", "restore"}


class _FillQueueBusy(OneCBackgroundDeferred):
    """A durable fill job has priority over the next scheduled fleet read."""


def _pick_catalog_confirmed(status: CatalogStatus | None, cutoff: datetime) -> bool:
    return status is not None and status.complete and status.origin == "list" and status.imported_at >= cutoff


def pick_catalog_read_failure_stage(error: Exception) -> str:
    stage = getattr(error, "catalog_stage", None)
    return stage if type(stage) is str and stage in _PICK_READ_STAGES else "read"


def seconds_until_background_window(now: datetime | None = None) -> float:
    """Fleet scans and archive work share the half-open 22:00–03:00 Moscow window."""
    local = (now or datetime.now(_MOSCOW)).astimezone(_MOSCOW)
    if local.time() >= _SYNC_TIME_MSK or local.time() < _SYNC_END_MSK:
        return 0
    return (datetime.combine(local.date(), _SYNC_TIME_MSK, tzinfo=_MOSCOW) - local).total_seconds()


def _require_night_window() -> None:
    if seconds_until_background_window():
        raise OneCBackgroundDeferred("Плановая сверка 1С продолжится после 22:00 МСК.")


def _night_budget() -> float:
    now = datetime.now(_MOSCOW)
    if seconds_until_background_window(now):
        return 0
    end_day = now.date() + timedelta(days=now.time() >= _SYNC_TIME_MSK)
    return (datetime.combine(end_day, _SYNC_END_MSK, tzinfo=_MOSCOW) - now).total_seconds()


async def _night_read(read, *args, **kwargs):
    """Cancel only the in-flight browser read at 03:00, never a cache transaction."""
    remaining = _night_budget()
    if remaining <= 0:
        raise OneCBackgroundDeferred("Плановая сверка 1С продолжится после 22:00 МСК.")
    deadline = asyncio.timeout(remaining)
    try:
        async with deadline:
            return await read(*args, **kwargs)
    except TimeoutError:
        if not deadline.expired():
            raise
        raise OneCBackgroundDeferred("Ночная сверка 1С приостановлена до 22:00 МСК.") from None


def pdf_date_window(now: datetime) -> tuple[date, date]:
    """Inclusive dates of orders to prefetch, by the Moscow calendar."""
    today = now.astimezone(_MOSCOW).date()
    year, zero_based_month = divmod(today.year * 12 + today.month - 1 - 3, 12)
    month = zero_based_month + 1
    return date(year, month, min(today.day, calendar.monthrange(year, month)[1])), today


def _saved_order_on_day(orders: tuple[OrderCandidate, ...], plate: str, number: str,
                        day: date) -> OrderCandidate | None:
    matching = []
    for order in orders:
        if (order.plate, order.number) != (plate, number):
            continue
        try:
            if order.sort_key()[0].date() == day:
                matching.append(order)
        except ValueError:
            return None
    return matching[0] if len(matching) == 1 else None


def _matches_saved_values(order: OrderCandidate, mileage: int | None, total: Decimal | None) -> bool:
    return ((mileage is None or order.mileage is None or order.mileage == mileage)
            and (total is None or order.total is None or order.total == total))


async def _verified_saved_pdf(order: OrderCandidate, document: HistoryOrderDocument | None,
                              mileage: int | None, route: OrderRoute | None = None) -> bytes | None:
    if (document is None or not document.pdf or not document.snapshot.source_identity_verified
            or not order.matches_snapshot(document.snapshot)
            or (mileage is not None and document.snapshot.mileage not in (None, mileage))):
        return None
    if route:
        from zakaz.one_c_search import vehicle_display_certificate

        snapshot = document.snapshot
        certificate = vehicle_display_certificate(order.plate, snapshot.vehicle_display)
        if (certificate and certificate != route.target_certificate
                or route.vin and any(v and v != route.vin for v in (order.vin, snapshot.vin))
                or not certificate and (not route.vin or snapshot.vin != route.vin)):
            return None
    try:
        await asyncio.to_thread(_verify_pdf, document.pdf, order)
    except ValueError:
        return None
    return document.pdf


@dataclass
class SyncStats:
    vehicles: int = 0
    orders: int = 0
    pdfs: int = 0
    failures: int = 0
    index_complete: bool = False
    current_catalogue_complete: bool = False
    pdf_retry_in: float = 0


class CachedHistoryReader:
    def __init__(self, store: HistoryStore, reader: OneCReadWorker, *, reports_db: Path | None = None,
                 fill_queue_busy: Callable[[], Awaitable[bool]] | None = None, multi_base: bool = False,
                 pick_catalogs_enabled: bool = False):
        self.store = store
        self.reader = reader
        # Only order processing is restricted to Alpha. Other 1C jobs still use every base.
        self.multi_base = multi_base
        self.pick_catalogs_enabled = pick_catalogs_enabled
        self.reports_db = reports_db
        self._fill_queue_busy = fill_queue_busy
        # The worker accepts one job. Queue only the current source operation,
        # so an employee waits at most for the current read, never for a whole fleet.
        self._browser = asyncio.Lock()
        self._auxiliary_cancel: threading.Event | None = None
        self._waiting_sessions: dict[str, str] = {}
        self._session_night: datetime | None = None
        self._pdf_retry_at: dict[tuple[str, str, str], float] = {}
        # Only the scheduler releases the separate archive loop, after all night sources.
        self._pdf_ready_day: date | None = None
        self._pdf_failures = 0
        self._attempt_day: date | None = None
        self._pdf_attempts = 0
        self._register_retry_at = 0.0
        self._register_lock = asyncio.Lock()
        self._bulk_scanning = False
        self._prefetching_pdf = False

    async def history_time(self, plate: str) -> datetime | None:
        return await self.store.history_time(plate)

    async def document_time(self, order: OrderCandidate) -> datetime | None:
        previous = await self.store.snapshot(order)
        return previous[1] if previous else None

    @asynccontextmanager
    async def _interactive_browser(self, *, for_fill: bool = False, for_saved_pdf: bool = False):
        unavailable = (OneCFillWaiting if for_fill else
                       OneCSavedPdfWaiting if for_saved_pdf else OneCUnavailableError)
        if self._bulk_scanning:
            raise unavailable("Идёт сверка с 1С по расписанию. Повторите запрос немного позже.")
        auxiliary = self._auxiliary_cancel
        if auxiliary is not None:
            # The cache lock is outside the browser worker. Signal the active
            # export before waiting here, or a manual request cannot reach it.
            auxiliary.set()
        if for_fill and auxiliary is None and self._browser.locked():
            raise OneCFillWaiting("Сеанс 1С занят. Повторите запрос немного позже.")
        # A native printout may occupy the browser for the worker's full 120 seconds.
        # Queue the employee directly on the fair lock before the next background file.
        timeout = 120 if self._prefetching_pdf else 10
        try:
            async with asyncio.timeout(0 if for_fill and auxiliary is None else timeout):
                await self._browser.acquire()
        except TimeoutError:
            if for_fill:
                raise OneCFillWaiting("Сеанс 1С занят. Повторите запрос немного позже.") from None
            raise unavailable("1С уже выполняет другое чтение. Повторите запрос немного позже.") from None
        try:
            yield
        finally:
            self._browser.release()

    @asynccontextmanager
    async def _background_pdf_browser(self):
        async with self._browser:
            self._prefetching_pdf = True
            try:
                yield
            finally:
                self._prefetching_pdf = False

    async def search_plates(self, query: str) -> tuple[str, ...]:
        plates, complete = await self.store.search_plates_with_coverage(query)
        if complete and plates:
            return plates
        # The current directory or complete register may still be loading, or the vehicle may
        # have been added to 1C since the overnight scan.
        async with self._interactive_browser():
            live = await self.reader.search_plates(query)
            return tuple(sorted(set(plates).union(live)))

    async def read_current(self, plate: str):
        async with self._interactive_browser():
            return await self.reader.read_current(plate)

    async def check_order_vehicle(self, order: OrderCandidate):
        # Acquire the fair browser lock for just this order. A queued interactive read gets the next turn.
        async with self._background_pdf_browser():
            return await _night_read(self.reader.check_order_vehicle, order)

    async def check_order_vehicle_print(self, order: OrderCandidate):
        async with self._background_pdf_browser():
            return await _night_read(self.reader.prefetch_history_order, order)

    async def check_vehicle_directory(self):
        return await self._bulk_read(self.reader.current_fleet_vehicles)

    async def prepare_supplier_history(self, draft: Draft) -> Draft:
        """Preserve the source when the browser is busy; never estimate from the wrong journal."""
        if not self.multi_base:
            # DraftService refreshes mileage from the local Alpha index after validating ownership.
            if draft.order_history_base == "Alpha":
                return draft
            if draft.pdf_mileage_adjustment:
                raise OneCReadError("Пробег рассчитан по истории другой базы. Уточните пробег по данным Alpha.")
            return draft.model_copy(update={"order_history_base": "Alpha", "photo_mileage_basis": None,
                                            "photo_mileage_confirmation": None})
        from zakaz.order_route import read_route, route_base
        from zakaz.order_route_history import beta_basis

        pending = draft.model_copy(update={"order_history_base": "unconfirmed", "photo_mileage_basis": None})
        if not draft.source_date or not validated_plate(draft.plate):
            return pending
        try:
            async with self._interactive_browser(for_fill=True):
                route = await read_route(self.reader, draft.plate, draft.model, draft.vin)
                base = route_base(route)
                basis = await beta_basis(self.reader, self.store, route, draft) if base == "Beta" else None
        except (OneCReadError, ValueError, TimeoutError) as exc:
            logger.info("Order mileage lookup deferred (%s)", type(exc).__name__)
            return pending
        return pending.model_copy(update={"order_history_base": base, "photo_mileage_basis": basis})

    async def route_order(self, plan: FillPlan, draft: Draft) -> FillPlan:
        from zakaz.order_route import routed_plan, validate_route
        from zakaz.order_route_history import check_history

        if not self.multi_base:
            self._require_active_base(plan.target_base)
            validate_route(plan, draft)
            await check_history(self.reader, self.store, plan, draft)
            return plan
        async with self._interactive_browser(for_fill=True):
            routed = await routed_plan(self.reader, plan, draft)
            await check_history(self.reader, self.store, routed, draft)
            return routed

    async def preview_fill(self, plan: FillPlan) -> FillResult:
        async with self._interactive_browser(for_fill=True):
            return await self.reader.preview_fill(await self._bind_current_vehicle(plan))

    async def save_test_order(self, plan: FillPlan, authorize_save: Callable[[], Awaitable[bool]]) -> FillResult:
        async with self._interactive_browser(for_fill=True):
            return await self.reader.save_test_order(await self._bind_current_vehicle(plan), authorize_save)

    def abandon_mileage_form(self, base: str, token: str) -> None:
        if abandon := getattr(self.reader, "abandon_mileage_form", None):
            abandon(base, token)

    async def recheck_order(self, plan: FillPlan, number: str | None, control) -> FillResult:
        async with self._interactive_browser(for_fill=True):
            return await self.reader.recheck_order(await self._bind_current_vehicle(plan), number, control)

    def _require_active_base(self, base: str) -> None:
        if not self.multi_base and base != "Alpha":
            raise OneCReadError("Обработка Beta приостановлена. Заказ остаётся в исходной базе.")

    async def _bind_current_vehicle(self, plan: FillPlan) -> FillPlan:
        from zakaz.order_route import validate_route

        self._require_active_base(plan.target_base)
        validate_route(plan)
        if plan.route:
            return replace(plan, header=replace(
                plan.header, recovered_plate_certificate=plan.route.target_certificate,
            ))
        plate = plan.header.plate
        if not plate or validated_plate(plate) != plate:
            raise OneCReadError("Для подбора машины нужен полный госномер.")
        certificates = await self.store.current_vehicle_certificates(plate)
        if certificates is None:
            raise OneCReadError("Актуальный справочник автомобилей 1С ещё не подтверждён.")
        if len(certificates) != 1 or not certificates[0]:
            raise OneCReadError("По полному госномеру не найдена единственная актуальная карточка с СТС в 1С.")
        certificate = certificates[0]
        if plan.header.recovered_plate_certificate not in (None, certificate):
            raise OneCReadError("СТС в плане отличается от актуальной карточки 1С. Проверьте черновик.")
        return replace(plan, header=replace(plan.header, recovered_plate_certificate=certificate))

    async def history(self, plate: str) -> tuple[OrderCandidate, ...]:
        orders, _ = await self.history_with_time(plate)
        return orders

    async def history_with_time(self, plate: str) -> tuple[tuple[OrderCandidate, ...], datetime | None]:
        cached = await self.store.history_with_time(plate)
        if cached is not None:
            return cached
        async with self._interactive_browser():
            cached = await self.store.history_with_time(plate)
            if cached is not None:
                return cached
            return await self._read_history(plate)

    async def _read_history(self, plate: str) -> tuple[tuple[OrderCandidate, ...], datetime]:
        """Caller holds the browser lock."""
        started = datetime.now(UTC)
        orders = await self.reader.history(plate)
        await self.store.save_history(plate, orders, started_at=started)
        return orders, started

    async def history_order_with_pdf(self, order: OrderCandidate) -> HistoryOrderDocument:
        cached = await self.store.document(order)
        if cached is not None:
            return cached
        try:
            return await self._read_document(order, use_cache=True)
        except OneCUnavailableError:
            previous = await self.store.snapshot(order)
            if previous is None:
                raise
            snapshot, checked = previous
            return HistoryOrderDocument(snapshot, pdf=None, checked_at=checked)

    async def saved_order_pdf(self, plate: str, number: str, *, day: date, mileage: int | None,
                              total: Decimal | None = None,
                              base: str = "Alpha", route: OrderRoute | None = None,
                              on_phase: Callable[[str], Awaitable[None]] | None = None,
                              ) -> tuple[OrderCandidate, bytes] | None:
        """Find the confirmed saved order without updating the indexed vehicle history."""
        async def phase(name: str) -> None:
            if on_phase is not None:
                await on_phase(name)

        self._require_active_base(base)
        canonical = validated_plate(plate)
        if canonical is None or not number:
            return None
        await phase("cached_lookup")
        from zakaz.order_route import route_base

        if (base not in ("Alpha", "Beta") or (base == "Beta" and not route)
                or route and (route.plate != canonical or route_base(route) != base)):
            raise OneCReadError("Не подтверждена база сохранённого заказ-наряда.")
        # The existing local search index contains Alpha documents only.
        cached_orders = await self.store.orders_by_number(canonical, number) if base == "Alpha" else ()
        cached = _saved_order_on_day(cached_orders, canonical, number, day)
        if cached is not None and _matches_saved_values(cached, mileage, total):
            await phase("verification")
            if pdf := await _verified_saved_pdf(cached, await self.store.document(cached), mileage, route):
                return cached, pdf

        await phase("browser_wait")
        async with self._interactive_browser(for_saved_pdf=True):
            await phase("search")
            options = {"base": base} if base == "Beta" else {}
            live = await self.reader.history(canonical, refresh=True, saved_order=True, **options)
            order = _saved_order_on_day(live, canonical, number, day)
            if order is None or not _matches_saved_values(order, mileage, total):
                return None
            await phase("print")
            document = await self.reader.history_order_with_pdf(order, saved_order=True, **options)
        await phase("verification")
        pdf = await _verified_saved_pdf(order, document, mileage, route)
        return (order, pdf) if pdf is not None else None

    async def _read_document(self, order: OrderCandidate, *, use_cache: bool = False) -> HistoryOrderDocument:
        async with self._interactive_browser() if use_cache else self._background_pdf_browser():
            if use_cache:
                cached = await self.store.document(order)
                if cached is not None:
                    return cached
            return await self._fetch_document(order, interactive=use_cache)

    async def _fetch_document(self, order: OrderCandidate, *, interactive: bool,
                              scheduled: bool = False) -> HistoryOrderDocument:
        """Caller holds the shared browser lock."""
        started = datetime.now(UTC)
        if interactive:
            result = await self.reader.history_order_with_pdf(order)
        else:
            await self.store.require_pdf_space()
            result = (await _night_read(self.reader.prefetch_history_order, order) if scheduled
                      else await self.reader.prefetch_history_order(order))
            if result.pdf is not None:
                await self.store.require_pdf_space(len(result.pdf))
        if result.pdf is not None and not await self.store.save_document(order, result, started_at=started):
            raise OneCReadError("Данные заказа изменились. Откройте историю заново.")
        if result.pdf is None:
            await self.store.save_snapshot(order, result.snapshot, started_at=started)
        return replace(result, checked_at=started)

    async def sync_vehicle(self, plate: str, *, pdf_limit: int = 5) -> SyncStats:
        """Import one complete history and prefetch its latest documents for a pilot."""
        async with self._browser:
            orders, _ = await self._read_history(plate)
        stats = SyncStats(vehicles=1, orders=len(orders), index_complete=True)
        times = await self.store.document_times(plate)
        for order in orders[:max(0, pdf_limit)]:
            if (order.number, order.date) not in times:
                await self._prefetch(order, stats, scheduled=False)
        return stats

    async def _record_pdf_failure(self, stats: SyncStats, *, probe: bool) -> None:
        self._pdf_failures += 1
        if probe or self._pdf_failures >= _PDF_FAILURE_LIMIT:
            until = datetime.now(UTC) + _PDF_RECOVERY_DELAY
            await self.store.set_pdf_pause_until(until)
            stats.pdf_retry_in = _PDF_RECOVERY_DELAY.total_seconds()
            logger.warning("Background PDF queues paused until %s (failed_probe=%s)", until.isoformat(), probe)

    async def _prefetch(self, order: OrderCandidate, stats: SyncStats, *, observed: datetime | None = None,
                        scheduled: bool = True, vin_before: date | None = None) -> None:
        key = (order.plate, order.number, order.date)
        async with self._background_pdf_browser():
            if scheduled:
                if seconds_until_background_window():
                    return
                await self._require_scheduled_read()
            pause = await self.store.pdf_pause_until() if scheduled else None
            if pause is not None and datetime.now(UTC) < pause:
                stats.pdf_retry_in = max(1, (pause - datetime.now(UTC)).total_seconds())
                return
            if pause is None and self._pdf_retry_at.get(key, 0) > monotonic():
                return
            if vin_before is not None:
                eligible = await latest_old_orders_without_vin(self.store.sessions, vin_before, plate=order.plate)
                if not eligible or (eligible[0].number, eligible[0].date) != (order.number, order.date):
                    return
                order = eligible[0]
            # An interactive request or another batch can fill the gap while we wait.
            current = await self.store.document_time(order)
            if current is not None and (observed is None or current > observed):
                return
            # The shared lock serializes both queues. Reserve the probe durably
            # before touching 1C so even a restart cannot repeat it immediately.
            if pause is not None:
                await self.store.set_pdf_pause_until(datetime.now(UTC) + _PDF_RECOVERY_DELAY)
            try:
                result = await self._fetch_document(order, interactive=False, scheduled=scheduled)
            except OneCBackgroundDeferred:
                if pause is not None:
                    await self.store.set_pdf_pause_until(pause)
                raise
            except OneCUnavailableError:
                if scheduled:
                    await self._record_pdf_failure(stats, probe=pause is not None)
                raise
            except OneCReadError:
                result = None
            if result is None or result.pdf is None:
                stats.failures += 1
                self._pdf_retry_at[key] = monotonic() + 3600
                if scheduled:
                    await self._record_pdf_failure(stats, probe=pause is not None)
            else:
                stats.pdfs += 1
                self._pdf_retry_at.pop(key, None)
                if scheduled:
                    self._pdf_failures = 0
                    if pause is not None:
                        await self.store.set_pdf_pause_until(None)
                        logger.info("Background PDF probe succeeded; both queues resumed")

    async def _maintenance_pdf_candidates(self, now: datetime) -> tuple[OrderCandidate, ...]:
        if self.reports_db is not None:
            from zakaz.engine_due_daily import readonly_sessions

            try:
                async with readonly_sessions(self.reports_db) as reports:
                    return await pending_maintenance_orders(self.store.sessions, reports, now=now)
            except SQLAlchemyError:
                logger.warning("PDF prefetch could not read Drivematics maintenance candidates")
        try:
            return await pending_maintenance_orders(self.store.sessions, now=now)
        except SQLAlchemyError:
            logger.warning("PDF prefetch could not read STELS maintenance candidates")
            return ()

    async def has_night_pair(self, cutoff: datetime) -> bool:
        fleet = await self.store.current_fleet_time()
        register = await self.store.register_time(require_complete=True)
        return fleet is not None and register is not None and cutoff <= fleet <= register

    def night_pdfs_ready(self, now: datetime | None = None) -> bool:
        return self._pdf_ready_day == _last_due_day(now or datetime.now(_MOSCOW), _MOSCOW)

    async def backfill_recent_pdfs(self, *, limit: int = 5) -> SyncStats:
        """Share one night-time PDF quota between maintenance, routine cache misses and older VINs."""
        now = datetime.now(UTC)
        pause = await self.store.pdf_pause_until()
        if pause is not None and now < pause:
            return SyncStats(pdf_retry_in=(pause - now).total_seconds())
        since, through = pdf_date_window(now)
        rows = await self.store.prefetch_rows(since=since, through=through)
        missing = [(order, stamp) for order, stamp in rows if stamp is None]
        older = await latest_old_orders_without_vin(self.store.sessions, since)
        budget = min(5, max(0, limit))
        maintenance = await self._maintenance_pdf_candidates(now) if budget else ()
        priority = next((order for order in maintenance
                         if self._pdf_retry_at.get((order.plate, order.number, order.date), 0) <= monotonic()), None)
        if priority is not None:
            missing = [(order, stamp) for order, stamp in missing if order != priority]
            older = [order for order in older if order != priority]
        stats = SyncStats(orders=len(missing) + len(older) + int(priority is not None))
        if priority is not None:
            # A cached printout can predate the authoritative register. Use the
            # existing single maintenance slot, unless someone refreshed it meanwhile.
            await self._prefetch(priority, stats, observed=now)
            if stats.pdf_retry_in:
                return stats
            budget -= 1
        recent = self._pdf_queue(missing, now)
        available = [order for order in older if (order.plate, order.number, order.date) not in self._pdf_retry_at]
        # A failed document normally waits an hour. If no fresh candidate
        # remains, allow exactly one due probe within the existing batch quota,
        # including a cached document due for review after the main quota ran out.
        if pause is not None and budget and not (priority or recent or available):
            fallback = self._pdf_queue(rows, now, recovery=True)
            if fallback:
                order, observed = fallback[0]
                await self._prefetch(order, stats, observed=observed)
            elif maintenance:
                await self._prefetch(maintenance[0], stats, observed=now)
            elif older:
                await self._prefetch(older[0], stats, vin_before=since)
            return stats
        recent = recent[:max(0, budget - bool(available))]
        for order, _ in recent:
            await self._prefetch(order, stats)
            if stats.pdf_retry_in:
                return stats
        for order in available[:budget - len(recent)]:
            await self._prefetch(order, stats, vin_before=since)
            if stats.pdf_retry_in:
                break
        return stats

    @asynccontextmanager
    async def auxiliary_browser(self):
        if self._auxiliary_cancel is not None:
            raise OneCBackgroundDeferred("Общий браузер занят выгрузкой.")
        stop = self._auxiliary_cancel = threading.Event()
        try:
            async with self._probe_browser():
                if stop.is_set():
                    raise OneCBackgroundDeferred("Сначала нужно завершить заполнение заказа.")
                yield stop
        finally:
            self._auxiliary_cancel = None

    @asynccontextmanager
    async def _probe_browser(self):
        if self._browser.locked() or self._bulk_scanning or self._prefetching_pdf:
            raise OneCBackgroundDeferred("Общий браузер занят.")
        async with self._browser:
            if self._fill_queue_busy is not None and await self._fill_queue_busy():
                raise OneCBackgroundDeferred("Сначала нужно завершить заполнение заказа.")
            yield

    async def probe_current_fleet(self, *, base: str):
        """One explicit read only, outside the scheduler and with no snapshot replacement."""
        async with self._probe_browser():
            evidence = FleetReadEvidence()
            vehicles = await self.reader.current_fleet_vehicles(base=base, probe=True, evidence=evidence)
            return vehicles, evidence

    async def probe_pick_catalog(self, kind: CatalogKind):
        """One explicit read of a Alpha selection list, without importing it."""
        async with self._probe_browser():
            return await self.reader.pick_catalog(kind, probe=True)

    async def ensure_pick_catalogs(self, *, cutoff: datetime) -> None:
        await self._sync_pick_catalogs(cutoff=cutoff, explicit=False)

    async def import_pick_catalogs_once(self) -> dict:
        """Only for an explicitly claimed local request; never run the scheduler or start a browser."""
        if not self.pick_catalogs_enabled:
            raise ValueError("Справочники подбора 1С отключены.")
        return await self._sync_pick_catalogs(cutoff=datetime.now(UTC), explicit=True)

    async def _sync_pick_catalogs(self, *, cutoff: datetime, explicit: bool) -> dict:
        catalog = CatalogStore(self.store.sessions)
        results: dict[str, dict] = {kind: {"skipped": True} for kind in ("works", "materials")}
        for kind in ("works", "materials"):
            stage = "store"
            try:
                if _pick_catalog_confirmed(await catalog.status(kind), cutoff):
                    continue
                async with self._probe_browser() if explicit else self._fleet_browser():
                    if _pick_catalog_confirmed(await catalog.status(kind), cutoff):
                        continue
                    if not explicit:
                        await self._require_scheduled_read()
                    self._bulk_scanning = True
                    try:
                        started = datetime.now(UTC)
                        stage = "read"
                        if explicit:
                            result = await self.reader.pick_catalog(kind, probe=True)
                        else:
                            result = await _night_read(self.reader.pick_catalog, kind)
                        stage = "store"
                        status = await catalog.replace_verified_list(
                            kind, result.rows, expected_count=result.expected_count, started_at=started,
                        )
                    finally:
                        self._bulk_scanning = False
                if explicit:
                    if status.imported_at != started or not _pick_catalog_confirmed(status, cutoff):
                        results[kind] = {"skipped": True, "stage": "store"}
                        continue
                    results[kind] = {"count": status.count, "imported_at": status.imported_at.isoformat()}
                if _pick_catalog_confirmed(status, cutoff):
                    logger.info("1C fleet Alpha selection catalogue %s confirmed: %d rows", kind, status.count)
            except OneCBackgroundDeferred:
                if explicit:
                    results[kind] = {"deferred": True, "stage": "availability"}
                    break
                raise
            except Exception as exc:
                if stage == "read":
                    stage = pick_catalog_read_failure_stage(exc)
                # The Windows console hides the text of warnings. Emit only fixed codes here.
                category = "OneCReadError" if isinstance(exc, OneCReadError) else "error"
                logger.info("1C fleet Alpha selection catalogue %s not confirmed: stage=%s (%s)",
                            kind, stage, category)
                if explicit:
                    results[kind] = {"error": type(exc).__name__, "stage": stage}
                    if stage == "restore":
                        break
        return results

    async def _read_night_catalogue(self, base: str, *, expected_tab=None):
        if not self.reader.fleet_excel_enabled:
            if base == "Alpha":
                return await _night_read(self.reader.current_fleet_vehicles)
            if expected_tab is None:
                return await _night_read(self.reader.current_fleet_vehicles, base=base)
            evidence = FleetReadEvidence(expected_tab=expected_tab)
        else:
            previous = await self.store.current_fleet_snapshot(base=base)
            codes = frozenset(row["code"] for row in previous["vehicles"]) if previous else frozenset()
            evidence = FleetReadEvidence(previous_codes=codes, expected_tab=expected_tab)
        await self._require_scheduled_read()
        return await _night_read(self.reader.current_fleet_vehicles, base=base, evidence=evidence)

    async def ensure_current_fleet(self, *, cutoff: datetime | None = None) -> bool:
        """Refresh only the active vehicle directory through the already shared worker."""
        stamp = await self.store.current_fleet_time()
        if stamp is not None and (cutoff is None or stamp >= cutoff):
            return True
        async with self._fleet_browser():
            stamp = await self.store.current_fleet_time()
            if stamp is not None and (cutoff is None or stamp >= cutoff):
                return True
            await self._require_scheduled_read()
            self._bulk_scanning = True
            try:
                started = datetime.now(UTC)
                fleet = await self._read_night_catalogue("Alpha")
                await self.store.replace_current_fleet(fleet, started_at=started)
                logger.info("Current 1C vehicle directory for Alpha confirmed: %d rows", len(fleet))
            except OneCBackgroundDeferred:
                raise
            except (OneCReadError, ValueError) as exc:
                logger.warning("Current 1C vehicle directory not confirmed (%s); keeping the previous snapshot",
                               type(exc).__name__)
                return False
            finally:
                self._bulk_scanning = False
        return True

    async def ensure_auxiliary_fleets(self, *, cutoff: datetime) -> None:
        if self._session_night != cutoff:
            self._waiting_sessions.clear()
            self._session_night = cutoff
        for base in BASES:
            if base == "Alpha":
                continue
            try:
                stamp = await self.store.current_fleet_time(base=base)
            except (ValueError, SQLAlchemyError) as exc:
                logger.warning("Current 1C vehicle directory for %s: timestamp unavailable (%s)",
                               base, type(exc).__name__)
                continue
            if stamp is not None and stamp >= cutoff:
                self._waiting_sessions.pop(base, None)
                continue
            try:
                await self._refresh_auxiliary_fleet(base, cutoff)
            except _FillQueueBusy:
                raise
            except FleetSessionUnavailable as exc:
                if self._waiting_sessions.get(base) != exc.reason:
                    logger.warning("1C %s directory waiting for session: reason=%s", base, exc.reason)
                self._waiting_sessions[base] = exc.reason
            except (OneCReadError, ValueError, SQLAlchemyError) as exc:
                logger.info("Current 1C vehicle directory for %s not confirmed (%s)", base, type(exc).__name__)

    async def _refresh_auxiliary_fleet(self, base: str, cutoff: datetime) -> None:
        expected_tab = None
        while True:
            async with self._fleet_browser():
                stamp = await self.store.current_fleet_time(base=base)
                if stamp is not None and stamp >= cutoff:
                    self._waiting_sessions.pop(base, None)
                    return
                self._bulk_scanning = True
                try:
                    started = datetime.now(UTC)
                    fleet = await self._read_night_catalogue(base, expected_tab=expected_tab)
                except FleetSessionUnavailable as exc:
                    if expected_tab is not None or exc.loading_tab is None:
                        raise
                    expected_tab = exc.loading_tab
                else:
                    await self.store.replace_current_fleet(fleet, started_at=started, base=base)
                    if self._waiting_sessions.pop(base, None) is not None:
                        logger.info("1C %s session recovered; current directory saved", base)
                    logger.info("Current 1C vehicle directory for %s confirmed: %d rows", base, len(fleet))
                    return
                finally:
                    self._bulk_scanning = False
            # One passive wait before any navigation. Release the worker and the
            # cache lock; recheck fills, the 03:00 cutoff and tab identity on return.
            await asyncio.sleep(2)

    async def sync_fleet(self, day: date, *, pdf_limit: int = _NIGHT_PDF_LIMIT,
                         index_seconds: float = 5400, pdf_seconds: float = _NIGHT_PDF_SECONDS,
                         catalogue_confirmed: bool | None = None, defer_pdfs: bool = False) -> SyncStats:
        """Index a complete register before warming documents. A source error never empties the cache."""
        _require_night_window()
        zone = ZoneInfo("Europe/Moscow")
        now = datetime.now(zone)
        due_day = _last_due_day(now, zone)
        cutoff = datetime.combine(max(day, due_day), _SYNC_TIME_MSK, tzinfo=zone)
        if self._attempt_day != due_day:
            self._attempt_day = due_day
            self._pdf_attempts = 0
        await self.store.prune_expired()
        if catalogue_confirmed is None:
            catalogue_confirmed = await self.ensure_current_fleet(cutoff=cutoff)
        stats = SyncStats(current_catalogue_complete=catalogue_confirmed)
        if not stats.current_catalogue_complete:
            stats.failures += 1
        # A recovered catalogue can be newer than a journal we already read this
        # night. The repairs report needs both, in capture order.
        catalogue_stamp = await self.store.current_fleet_time() if catalogue_confirmed else None
        register_cutoff = max(cutoff, catalogue_stamp) if catalogue_stamp is not None else cutoff
        stamp = await self.store.register_time(require_complete=True)
        if stamp is None or stamp < register_cutoff:
            stamp = await self._refresh_register(stats, index_seconds)
        stats.index_complete = stamp is not None and stamp >= register_cutoff
        # The checkpoint describes the validated pair, not the independent PDF cache.
        # A deferred print or shutdown at 03:00 must not undo a successful night.
        paired = stats.index_complete and stats.current_catalogue_complete
        if paired:
            await self.store.set_sync_day(_last_due_day(stamp, zone), review_pdfs=pdf_limit > 0)
        stats.vehicles = len(await self.store.indexed_plates())
        if not defer_pdfs:
            await self._review_pdfs(stats, due_day, pdf_limit=pdf_limit, pdf_seconds=pdf_seconds)
        return stats

    async def _review_pdfs(self, stats: SyncStats, day: date, *, pdf_limit: int = _NIGHT_PDF_LIMIT,
                           pdf_seconds: float = _NIGHT_PDF_SECONDS) -> None:
        pause = await self.store.pdf_pause_until()
        if pause is not None and datetime.now(UTC) < pause:
            stats.pdf_retry_in = max(1, (pause - datetime.now(UTC)).total_seconds())
            return
        rows = await self.store.prefetch_rows()
        stats.orders = len(rows)
        if not (stats.index_complete and stats.current_catalogue_complete and pdf_limit):
            return
        now = datetime.now(_MOSCOW)
        remaining = max(0, pdf_limit - self._pdf_attempts)
        if remaining:
            _require_night_window()
            deadline = monotonic() + pdf_seconds
            for order, observed in self._pdf_queue(rows, now, recovery=pause is not None)[:remaining]:
                if monotonic() >= deadline or seconds_until_background_window():
                    return  # Keep the pending review across interruption or restart.
                before = stats.pdfs + stats.failures
                await self._prefetch(order, stats, observed=observed)
                if stats.pdfs + stats.failures > before:
                    self._pdf_attempts += 1
                if stats.pdf_retry_in:
                    return
        # A cooldown, even if it hides every remaining row, is not completion.
        if seconds_until_background_window() or await self.store.pdf_pause_until() is not None:
            return
        if self._pdf_attempts >= pdf_limit or (not stats.failures and not self._pdf_retry_at):
            await self.store.finish_pdf_review(day)

    async def import_register_once(self) -> dict:
        """One operator request, without catalogue scans, day checkpoint, PDF warm-up or retries."""
        report = {"complete": False}
        try:
            await self._import_register(5400, report, explicit=True)
        except OneCBackgroundDeferred:
            report["deferred"] = True
        except Exception as exc:
            # Browser and storage exceptions may contain private order data.
            report["error"] = type(exc).__name__
        return report

    async def _refresh_register(self, stats: SyncStats, index_seconds: float) -> datetime | None:
        if monotonic() < self._register_retry_at:
            return None
        report = {"complete": False}
        started = monotonic()

        def log_failure(reason: str, error: Exception | None = None) -> None:
            from zakaz.one_c_register import register_failure_stage

            stage = report.get("stage")
            if type(stage) is not str or stage not in _REGISTER_STAGES:
                stage = "unknown"
            if stage == "export" and error is not None:
                stage = register_failure_stage(error)
            logger.info("1C Alpha register not confirmed: stage=%s reason=%s elapsed_s=%.1f",
                        stage, reason, monotonic() - started)

        try:
            stamp = await self._import_register(index_seconds, report, explicit=False)
            if stamp is not None:
                logger.info("1C Alpha register confirmed: %s", report)
                return stamp
            log_failure("incomplete")
        except OneCBackgroundDeferred:
            raise
        except OneCUnavailableError as exc:
            log_failure("unavailable", exc)
            raise
        except (OneCReadError, ValueError) as exc:
            log_failure("rejected", exc)
        except Exception as exc:
            log_failure("error", exc)
            raise
        # Do not replace a failed export with a scan of all past vehicle histories.
        stats.failures += 1
        self._register_retry_at = monotonic() + 2 * 3600
        return None

    async def _import_register(self, seconds: float, report: dict, *, explicit: bool) -> datetime | None:
        from collections import Counter

        from zakaz.one_c_register import CompleteRegister

        report["stage"] = "availability"
        if self._register_lock.locked():
            raise OneCBackgroundDeferred("Уже идёт сверка журнала 1С.")
        async with self._register_lock:
            started = datetime.now(UTC)
            report["stage"] = "export"
            if explicit:
                async with self._probe_browser():
                    self._bulk_scanning = True
                    try:
                        orders = await self.reader.order_register(probe=True)
                    finally:
                        self._bulk_scanning = False
            else:
                orders = await self._bulk_read(self.reader.order_register)
            unindexed = {o.number for o in orders if not o.plate}
            # Count rows, not unique document numbers: numbers can recur on other dates.
            unindexed_by_day = (Counter(o.sort_key()[0].date() for o in orders if not o.plate)
                                if isinstance(orders, CompleteRegister) else None)
            indexed = tuple(o for o in orders if o.plate)
            report.update(indexed=len(indexed), unindexed=len(orders) - len(indexed))
            orders = indexed
            if not orders:
                raise OneCReadError("Пустой журнал Alpha не подтверждает историю заказов.")
            report["stage"] = "comparison"
            plates = await self.store.current_fleet_plates()
            if not await self._confirm_register(orders, plates, started, seconds, report, explicit=explicit,
                                                unindexed=unindexed, unindexed_by_day=unindexed_by_day):
                return None
            stamp = await self.store.register_time(require_complete=True)
            if stamp != started:
                return None
            report.update(complete=True, stage="confirmed", register_at=stamp.isoformat())
            return stamp

    async def _register_read(self, read, *args, explicit: bool, **kwargs):
        # Yield the browser between every check, including a recheck of the same vehicle.
        if explicit:
            async with self._probe_browser():
                return await read(*args, probe=True, **kwargs)
        async with self._fleet_browser():
            return await _night_read(read, *args, **kwargs)

    async def _register_plate(
        self, plate: str, expected: dict[tuple[str, str], OrderCandidate], removed: list[tuple[str, str]],
        deadline: float, report: dict, *, explicit: bool,
    ) -> tuple[bool, tuple[OrderCandidate, ...]]:
        async def read_plate():
            checked = await self._register_read(self.reader.history, plate, explicit=explicit,
                                                background=True, refresh=True)
            if not OrderChoices(checked, True).complete_for(plate):
                raise OneCReadError("Не удалось подтвердить историю машины.")
            return {(o.number, _order_date_key(o.date)): o for o in checked}

        report["stage"] = "history"
        present = await read_plate()
        report["checked_plates"] += 1
        report["matched_hours"] += sum(o.date != expected[key].date for key, o in present.items()
                                       if key in expected)
        if expected.keys() == present.keys():
            return True, ()
        report["register_only"] += len(expected.keys() - present.keys())
        report["history_only"] += len(present.keys() - expected.keys())
        # Positive evidence of an extra document must never be overridden by
        # an empty result from another search. Keep the existing partial path.
        if extras := present.keys() - expected.keys():
            report["stage"] = "extra_history"
            return False, tuple(present[k] for k in extras)

        if monotonic() >= deadline:
            return False, ()
        report["stage"] = "plate_recheck"
        present = await read_plate()
        report["rechecked_plates"] += 1
        if extras := present.keys() - expected.keys():
            report["stage"] = "extra_history"
            return False, tuple(present[k] for k in extras)
        if expected.keys() == present.keys():
            return True, ()

        # A literal plate filter may omit rows. Require a *positive* independent
        # match for every omission. For actual removals also cross-check the
        # old number: not visible alone is never evidence of deletion.
        report["stage"] = "number_check"
        omitted = [expected[k] for k in sorted(expected.keys() - present.keys())]
        if len(omitted) + len(removed) + report["number_checks"] > _REGISTER_CHECK_LIMIT:
            report["stage"] = "number_limit"
            return False, ()
        checks = [(o, True) for o in omitted]
        for number, day in removed:
            previous = await self.store.orders_by_number(plate, number)
            matching = [o for o in previous if o.date == day]
            if len(matching) != 1:
                return False, ()
            checks.append((matching[0], False))
        for order, must_exist in checks:
            if monotonic() >= deadline or " " not in order.date or len(order.number) != 11 or not order.number.isdigit():
                return False, ()
            report["number_checks"] += 1
            found = await self._register_read(self.reader.verify_register_order, order, explicit=explicit)
            if found is not must_exist:
                report["stage"] = "export_row_unverified" if must_exist else "old_order_visible"
                return False, ()
            report["verified_rows" if must_exist else "missing_cross_checks"] += 1
        return True, ()

    async def _confirm_register(self, orders: tuple[OrderCandidate, ...], plates: tuple[str, ...],
                                started: datetime, seconds: float, report: dict, *, explicit: bool,
                                unindexed: set[str], unindexed_by_day: dict[date, int] | None = None) -> bool:
        coverage = {} if unindexed_by_day is None else {"unindexed_by_day": unindexed_by_day}
        missing = await self.store.missing_register_plates(orders, started_at=started)
        report.update(missing_keys=sum(map(len, missing.values())), affected_plates=len(missing),
                      checked_plates=0, plate_changes=0, matched_hours=0, rechecked_plates=0,
                      register_only=0, history_only=0, number_checks=0, verified_rows=0, missing_cross_checks=0)
        if not missing:
            report["stage"] = "store"
            return await self.store.save_register(orders, plates, started_at=started, **coverage)
        # Verify only vehicles whose stored document IDs would disappear.
        # Failures cannot authorise removal.
        merged = {(o.plate, o.number, o.date): o for o in orders}
        if len(merged) != len(orders):
            raise OneCReadError("В реестре 1С повторяются записи.")
        # A document can follow its vehicle to another registration. A search
        # under the old plate alone cannot prove that the new row is its replacement.
        by_document = {(o.number, _order_date_key(o.date)): o for o in orders}
        numbers = {o.number for o in orders}
        removed = {plate: [] for plate in missing}
        for plate, lost in missing.items():
            for _, number, day in lost:
                if number in unindexed:
                    report["stage"] = "unindexed_number"
                    return False
                replacement = by_document.get((number, _order_date_key(day)))
                if replacement is None:
                    if number in numbers and any(o.number == number and o.plate != plate for o in orders):
                        report["stage"] = "plate_change_unverified"
                        return False
                    removed[plate].append((number, day))
                    continue
                if replacement.plate == plate:
                    # Only the hour padding changed. Retain the database key and PDF.
                    original = (plate, number, replacement.date)
                    if original not in merged or (plate, number, day) in merged:
                        report["stage"] = "duplicate_time"
                        return False
                    merged[plate, number, day] = replace(merged.pop(original), date=day)
                    report["matched_hours"] += 1
                    continue
                previous = await self.store.orders_by_number(plate, number)
                if not (" " in day and replacement.vin and any(
                    o.date == day and o.vin == replacement.vin for o in previous
                )):
                    report["stage"] = "plate_change_unverified"
                    return False
                report["plate_changes"] += 1
        by_plate = {plate: {} for plate in missing}
        for order in merged.values():
            if order.plate in by_plate:
                by_plate[order.plate][order.number, _order_date_key(order.date)] = order
        confirmed = set()
        mixed_plates = set()
        consistent = True
        report["stage"] = "history"
        deadline = monotonic() + seconds
        for plate, lost in missing.items():
            if monotonic() >= deadline:
                consistent = False
                break
            try:
                agrees, extras = await self._register_plate(
                    plate, by_plate[plate], removed[plate], deadline, report, explicit=explicit,
                )
            except OneCBackgroundDeferred:
                # This scan never reached the source; keep the previously verified register.
                raise
            except OneCUnavailableError:
                if explicit:
                    raise
                consistent = False
                break
            except OneCReadError:
                if explicit:
                    raise
                consistent = False
                continue
            if agrees:
                confirmed.update(lost)
                continue
            consistent = False
            if explicit:
                break
            mixed_plates.add(plate)
            # Never overwrite the seven-column export with a narrower projection.
            for order in extras:
                merged.setdefault((order.plate, order.number, order.date), order)
        if explicit and not consistent:
            return False
        report["stage"] = "store"
        return await self.store.save_register(tuple(merged.values()), plates,
                                              started_at=started, confirmed_missing=frozenset(confirmed),
                                              consistent=consistent, mixed_plates=frozenset(mixed_plates), **coverage)

    async def _require_scheduled_read(self) -> None:
        if self._fill_queue_busy is not None and await self._fill_queue_busy():
            raise _FillQueueBusy("Плановое чтение 1С отложено до освобождения очереди заполнения.")
        _require_night_window()

    @asynccontextmanager
    async def _fleet_browser(self):
        await self._require_scheduled_read()
        async with self._browser:
            # A waiting read can cross 03:00 or be overtaken by a fill job.
            await self._require_scheduled_read()
            yield

    async def _bulk_read(self, read):
        async with self._fleet_browser():
            self._bulk_scanning = True
            try:
                return await _night_read(read)
            finally:
                self._bulk_scanning = False

    def _pdf_queue(self, rows: list[tuple[OrderCandidate, datetime | None]],
                   now: datetime, *, recovery: bool = False) -> list[tuple[OrderCandidate, datetime | None]]:
        since, through = pdf_date_window(now)
        clock = monotonic()
        self._pdf_retry_at = {key: until for key, until in self._pdf_retry_at.items() if until > clock}
        missing, review, retry = [], [], []
        positions: dict[str, int] = {}
        dated = ((order.sort_key(), order, stamp) for order, stamp in rows)
        for (when, _), order, stamp in sorted(dated, key=lambda row: row[0], reverse=True):
            if not since <= when.date() <= through:
                continue
            index = positions.get(order.plate, 0)
            positions[order.plate] = index + 1
            key = (order.plate, order.number, order.date)
            if stamp is not None and now - stamp < timedelta(days=1 if index < 5 else 7):
                continue
            if key in self._pdf_retry_at:
                if recovery:
                    retry.append((order, stamp))
            elif stamp is None:
                missing.append((order, stamp))
            else:
                review.append((order, stamp))
        # A changed header clears its PDF. Other corrections can affect only the
        # materials, so revisit saved documents once missing files have had priority.
        return missing + sorted(review, key=lambda row: row[1]) or retry[:1]


def _last_due_day(now: datetime, zone: ZoneInfo) -> date:
    local = now.astimezone(zone)
    return local.date() if local.time() >= _SYNC_TIME_MSK else local.date() - timedelta(days=1)


async def _night_catalogues(cached: CachedHistoryReader, cutoff: datetime, reconcile, *,
                            index_day: date | None = None) -> SyncStats:
    """Read the register immediately after Alpha, before navigating to other lists."""
    cached._pdf_ready_day = None
    confirmed = False
    try:
        confirmed = await cached.ensure_current_fleet(cutoff=cutoff)
    except _FillQueueBusy:
        raise
    except Exception as exc:
        logger.warning("Alpha current fleet will retry (%s)", type(exc).__name__)
    stats = SyncStats(current_catalogue_complete=confirmed)
    # A restored or subsequently refreshed directory can invalidate a previously
    # completed night. Repair the pair without reopening a finished PDF review.
    if (index_day is None and confirmed and await cached.store.last_sync_day() == cutoff.date()
            and not await cached.has_night_pair(cutoff)):
        index_day = cutoff.date()
    if index_day is not None:
        try:
            stats = await cached.sync_fleet(index_day, catalogue_confirmed=confirmed, defer_pdfs=True)
        except _FillQueueBusy:
            raise
        except Exception:
            # Even a failed register must not starve independent sources. Never run on cancellation.
            await cached._require_scheduled_read()
            await _night_extras(cached, cutoff, reconcile)
            raise
    await _night_extras(cached, cutoff, reconcile)
    # Restore a completed night after restart, but never trust a day marker alone.
    if (confirmed and await cached.store.last_sync_day() == cutoff.date()
            and await cached.has_night_pair(cutoff)):
        cached._pdf_ready_day = cutoff.date()
    return stats


async def _night_extras(cached: CachedHistoryReader, cutoff: datetime, reconcile) -> None:
    try:
        await cached.ensure_auxiliary_fleets(cutoff=cutoff)
    except _FillQueueBusy:
        raise
    except Exception as exc:
        logger.warning("1C auxiliary fleet sync will retry (%s)", type(exc).__name__)
    if reconcile is not None:
        await cached._require_scheduled_read()
        try:
            await reconcile(cached.store, cutoff)
        except Exception as exc:
            logger.warning("Fleet coverage will retry (%s)", type(exc).__name__)
    if cached.pick_catalogs_enabled:
        try:
            await cached.ensure_pick_catalogs(cutoff=cutoff)
        except _FillQueueBusy:
            raise
        except OneCBackgroundDeferred:
            # Preserve the completed index, but respect fill priority and the 03:00 deadline.
            await cached._require_scheduled_read()


async def run_scheduled_sync(cached: CachedHistoryReader, *, resume_at: datetime | None = None,
                             clock=None, sleep=asyncio.sleep, reconcile=None) -> None:
    """Resume unfinished scans only inside the Moscow night window, including after restart."""
    zone = ZoneInfo("Europe/Moscow")
    clock = clock or (lambda: datetime.now(zone))
    pause_announced = False
    fill_queue_announced = False
    while True:
        delay = _NIGHT_RECHECK_SECONDS
        deferred_for_fill = False
        try:
            now = clock().astimezone(zone)
            boundary = datetime.combine(now.date(), _SYNC_TIME_MSK, tzinfo=zone)
            first = await cached.store.scheduled_from((boundary + timedelta(days=now > boundary)).date())
            last = await cached.store.last_sync_day()
            target = max(first, last + timedelta(days=1)) if last is not None else first
            due = _last_due_day(now, zone)
            paused = resume_at is not None and now < resume_at
            until_open = seconds_until_background_window(now)
            if paused:
                if not pause_announced:
                    logger.info("1C fleet sync paused until %s", resume_at.astimezone(zone).isoformat())
                    pause_announced = True
                delay = (resume_at - now).total_seconds()
            elif until_open:
                # No daytime bootstrap, recovery scan or auxiliary catalogue refresh.
                delay = until_open
            else:
                cutoff = datetime.combine(due, _SYNC_TIME_MSK, tzinfo=zone)
                # Resume a deferred PDF review without exporting an already current register.
                if last == due and await cached.store.pending_pdf_review(due):
                    target = due
                stats = await _night_catalogues(cached, cutoff, reconcile,
                                                index_day=target if target <= due else None)
                if target <= due:
                    if cached.night_pdfs_ready(now) and await cached.store.pending_pdf_review(due):
                        # Do not let a 45-minute PDF batch hide a recovered session.
                        # Yield between documents; the per-night quota and pause stay in effect.
                        if cached._waiting_sessions:
                            started = monotonic()
                            try:
                                await cached._review_pdfs(stats, due, pdf_seconds=_NIGHT_RECHECK_SECONDS)
                            finally:
                                delay = max(1, _NIGHT_RECHECK_SECONDS - (monotonic() - started))
                        else:
                            await cached._review_pdfs(stats, due)
                        if stats.pdf_retry_in:
                            delay = min(delay, stats.pdf_retry_in)
                    logger.info("1C fleet sync: vehicles=%d pdf_review_rows=%d saved_pdfs=%d failures=%d "
                                "complete=%s current=%s scope=Alpha waiting_sessions=%s",
                                stats.vehicles, stats.orders, stats.pdfs, stats.failures, stats.index_complete,
                                stats.current_catalogue_complete, ",".join(sorted(cached._waiting_sessions)) or "-")
                    if (stats.index_complete and (await cached.store.last_sync_day() or date.min) >= target
                            and not await cached.store.pending_pdf_review(due)):
                        delay = 1  # Re-evaluate the persisted completion marker and current clock.
                else:
                    delay = max(1, (datetime.combine(target, _SYNC_TIME_MSK, tzinfo=zone) - now).total_seconds())
        except _FillQueueBusy:
            deferred_for_fill = True
        except OneCBackgroundDeferred:
            pass
        except Exception as exc:
            # Keep the last committed index across a lost session, sleep, or DB restart.
            logger.warning("1C fleet sync will retry (%s)", type(exc).__name__)
        if deferred_for_fill:
            if not fill_queue_announced:
                logger.info("1C fleet sync deferred while the fill queue is active")
            delay = _FILL_QUEUE_RETRY_SECONDS
        fill_queue_announced = deferred_for_fill
        await sleep(min(delay, _NIGHT_RECHECK_SECONDS))
