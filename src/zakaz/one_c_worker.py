"""One local browser thread for 1C reads and unsaved form previews."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import logging
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Generator
from concurrent.futures import Future
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import unquote, urlsplit
from weakref import ReferenceType, ref

from zakaz.contract_check_source import BASES, ContractSourceError
from zakaz.domain import normalize_plate, normalize_vehicle_model
from zakaz.one_c_fill_evidence import SaveControl, SavedReadback, observed_mileage
from zakaz.one_c_search import (
    FleetVehicle,
    OrderCandidate,
    plate_matches_query,
    validated_plate,
    validated_plate_query,
    vehicle_display_certificate,
)
from zakaz.onec_snapshot import (
    OneCSnapshot,
    SnapshotDocument,
    load_one_c_snapshot,
    snapshot_mileage,
)

if TYPE_CHECKING:
    from playwright.sync_api import JSHandle, Page

    from zakaz.base_export import ExportStore, PdfJob, Period, RegisterSnapshot
    from zakaz.catalog_store import CatalogKind
    from zakaz.contract_check_browser import ContractFormLease
    from zakaz.contract_check_collection import CollectedContracts
    from zakaz.one_c_fill import FillPlan
    from zakaz.one_c_fill_form import FillResult

_DISPLAY_PLATE = re.compile(r"^\s*([ABEKMHOPCTYXАВЕКМНОРСТУХ]\s*\d{3}\s*[ABEKMHOPCTYXАВЕКМНОРСТУХ]{2}\s*\d{2,3})(?=$|[\s,;/\-])", re.I)
_CLOSE_OWNED_SAVED_TAB = r"""({prefix, number, date, vehicle, ownerId}) => {
    const visible = node => node?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...node.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const matching = selector => [...document.querySelectorAll(selector)].filter(visible);
    const clean = value => (value || '').replace(/\s+/g, ' ').trim();
    const tabs = matching('#openedCell_cont .openedItem.dots.select');
    const titles = matching('.toplineBoxTitle');
    if (tabs.length !== 1 || titles.length !== 1 || matching('#modalSurface').length) return null;
    const [tab] = tabs, [title] = titles;
    if (!/^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(tab.id) ||
        tab.title !== 'Заказ-наряд (создание)' || (ownerId && tab.id !== ownerId)) return null;
    const pageId = /^VW_(page\d+)headerTopLine_title$/.exec(title.id)?.[1];
    const page = pageId && document.getElementById(pageId);
    const heading = clean(title.title);
    const match = /^Заказ-наряд\s+№?\s*([^ ]+)\s+от\s+(\d{2}\.\d{2}\.\d{4}(?: \d{1,2}:\d{2}:\d{2})?)$/.exec(heading);
    const actualDate = match?.[2].replace(/ (\d):/, ' 0$1:');
    const field = document.getElementById(prefix + '_ТС1_i0');
    if (!visible(page) || !page.contains(title) || !page.contains(document.getElementById(prefix + '_container')) ||
        !match || match[1] !== number || (date.length === 10 ? actualDate.split(' ')[0] : actualDate) !== date ||
        clean(tab.innerText) !== heading || !visible(field) || !page.contains(field) || field.value !== vehicle) return null;
    const check = tab[Symbol.for('zakaz.verifiedSavedTab')];
    if (typeof check !== 'function' || check() !== true) return null;
    const buttons = tab.querySelectorAll(':scope > .ico.iHoverRound.openedClose');
    if (buttons.length !== 1) return null;
    if (ownerId) {
        const [button] = buttons;
        if (!visible(button) || button.matches(':disabled,[aria-disabled="true"],.disabled')) return null;
        // Check the ownership receipt and dispatch the native control in one DOM task.
        button.click();
    }
    return tab.id;
}"""
_TAB_LABELS = {"general": "Общие данные", "works": "Автоработы", "materials": "Материалы заказчика",
               "customer_materials": "Материалы заказчика", "sto_materials": "Материалы СТО",
               "sto_on_customer_grid": "Материалы СТО"}
_TAB_PAGES = {"general": "ОбщиеДанные", "works": "Автоработы", "materials": "МатериалыСТО",
              "customer_materials": "МатериалыЗаказчика", "sto_materials": "МатериалыСТО",
              "sto_on_customer_grid": "МатериалыЗаказчика"}
_GRID_ROOTS = {"works": "НеисправностиИРаботы", "materials": "ЗапчастиИМатериалыСобственные",
               "customer_materials": "ЗапчастиИМатериалы", "sto_materials": "ЗапчастиИМатериалыСобственные",
               "sto_on_customer_grid": "ЗапчастиИМатериалы"}
logger = logging.getLogger(__name__)
_TAB_TARGET = r"""({prefix, label, pageName, probe, nativeOnly}) => {
    const roots = ['_container','_Страницы_div','_Страницы'].map(s => '[id="' + prefix + s + '"]');
    const inside = selector => document.querySelectorAll(roots.map(root => root + ' ' + selector).join(','));
    if (!document.querySelector(roots.join(','))) return 'form';
    const blocked = '.grid,[role="grid"],table,[role="table"],[role="toolbar"],' +
        'input:not([type="button"]),textarea,select,[role="textbox"],[contenteditable]:not([contenteditable="false"])';
    const permitted = (node, radio = false) => {
        if ((radio ? node.parentElement : node).closest(blocked)) return false;
        for (let parent = node; parent; parent = parent.parentElement) {
            const owner = /^(form\d+)(?:_|$)/.exec(parent.id);
            if (owner && owner[1] !== prefix) return false;
        }
        return true;
    };
    const visible = node => node.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...node.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const caption = label + '\\s*(?:\\(\\s*\\d+\\s*\\))?';
    const exact = new RegExp('^' + caption + '$');
    const repeated = new RegExp('^(?:' + caption + '\\s*)+$');
    const nativeCaption = tab => {
        const headers = [...tab.querySelectorAll('.tabsItemHeader')].filter(visible);
        const parts = [tab.innerText || ''];
        if (headers.length > 1) return null;
        if (headers.length) {
            const header = headers[0];
            for (const el of [header, ...header.querySelectorAll('*')]) {
                if (!visible(el)) continue;
                for (const pseudo of ['::before', '::after']) {
                    const style = getComputedStyle(el, pseudo);
                    if (style.display === 'none' || style.visibility !== 'visible' || Number(style.opacity) === 0) continue;
                    // Chrome resolves content: attr(...) to a quoted string.
                    const literal = /^"([^"\\]*)"$/.exec(style.content);
                    if (literal) parts.push(literal[1]);
                }
            }
        }
        return parts.join(' ');
    };
    const matches = (node, pattern) => {
        const raw = node.matches('.tabsItem') ? nativeCaption(node)
            : node.matches('input[type="button"]') ? node.value : node.innerText || '';
        if (raw === null) return false;
        const text = raw.replace(/\s+/g,' ').trim();
        const aria = (node.getAttribute('aria-label') || '').replace(/\s+/g,' ').trim();
        return (text || aria) && (!aria || exact.test(aria)) && (!text || pattern.test(text));
    };
    // 1C can keep a hidden copy of the form and repeat its captions within one tab.
    const bars = [...inside('[id="tabHeader_' + prefix + '_Страницы"]')].filter(bar => permitted(bar) && visible(bar));
    if (bars.length) {
        if (bars.length !== 1) return null;
        const tabs = [...bars[0].querySelectorAll('.tabsItem')].filter(tab => permitted(tab) && visible(tab));
        const byId = tabs.filter(tab => tab.id === 'thpage_' + prefix + '_' + pageName);
        const byCaption = tabs.filter(tab => matches(tab, repeated));
        let tab = byId.length === 1 && byCaption.length === 1 && byId[0] === byCaption[0] ? byId[0] : null;
        if (tab && (tab.closest('[aria-disabled="true"]') || tab.querySelector('button,[role="button"],a[href],input:not([type="radio"])'))) tab = null;
        return probe ? {valid:!!tab, ids:byId.length, captions:byCaption.length} : tab;
    }
    if (probe) return 'fallback';
    if (nativeOnly) return null;
    // Older layouts have ordinary caption controls, sometimes in a sibling tab panel.
    const controls = 'button,input[type="button"],[role="button"],[role="tab"],label,a,[onclick]';
    const targets = new Set();
    for (const node of inside(':is(' + controls + ',span,div)')) {
        if (!permitted(node) || !visible(node)) continue;
        const target = node.closest(controls) || node;
        if (!target.closest(roots.join(',')) || !visible(target) || !matches(target, exact)) continue;
        const radio = target.matches('label') && target.control && target.control.type === 'radio';
        if (!target.closest(roots.slice(1).join(',') + ',.tabs,[role="tablist"]') &&
            !target.matches('[role="tab"]') && !(radio && target.closest('fieldset'))) continue;
        if (target.matches('a[href]:not([href^="#"]),[aria-disabled="true"]') || target.disabled ||
            (target.type === 'submit' && target.form) || (target.matches('label') && target.control &&
                (!radio || !permitted(target.control, true) || !target.control.closest(roots.join(','))))) continue;
        if (target === node && !node.matches(controls) && node.children.length) continue;
        targets.add(target);
    }
    return targets.size === 1 ? [...targets][0] : null;
}"""


class OneCReadError(Exception):
    """Only static, user-safe messages may leave the browser thread."""


class AuxiliaryReadError(OneCReadError):
    """Only fixed stages cross the worker boundary, never document text or URLs."""

    def __init__(self, stage: str):
        self.stage = stage if stage in {
            "base", "boundary", "busy", "document", "filtered", "navigation", "obsolete_job",
            "origin", "ownership", "period_or_duplicate", "print", "read", "register", "restore",
            "route", "search", "source", "stale", "verify_pdf",
        } else "read"
        super().__init__(f"Выгрузка не подтверждена. Этап: {self.stage}.")


class _OrderFormLoading(OneCReadError):
    """The register disappeared, but the order editor is not visible yet."""


class SaveRegisterError(OneCReadError):
    def __init__(self, stage: str, detail: str):
        super().__init__(detail)
        self.stage = stage


class OneCUnavailableError(OneCReadError):
    """No connected, authenticated reader was available to verify the current data."""


class FleetSessionUnavailable(OneCUnavailableError):
    """A fixed diagnostic code, never the URL, dialog text or browser exception."""

    def __init__(self, base: str, reason: str, *, loading_tab=None):
        # A retry may only inspect the same tab, and only before navigation began.
        self.loading_tab = ref(loading_tab) if loading_tab is not None else None
        self.reason = reason if reason in {
            "missing_tab", "login_required", "workspace_loading", "blocked_dialog",
            "multiple_sessions", "tab_changed", "restore_required",
        } else "unreadable"
        super().__init__(f"Сеанс {base} недоступен или поверх справочника открыто окно.")


class OneCBackgroundDeferred(OneCUnavailableError):
    """The contract collection owns the browser; background work did not start."""


class OrderVehicleReadError(OneCReadError):
    """Only the fixed operation stage and exception class may leave the internal check."""

    def __init__(self, stage, error):
        self.stage, self.error_type = stage, type(error).__name__
        super().__init__(f"Vehicle reference check failed at {stage} ({self.error_type})")


class OneCFillWaiting(OneCUnavailableError):
    """This preview did not issue the 1C Create command and may be retried."""


class OneCMileageWaiting(OneCFillWaiting):
    """A different editor owns this base until its operator replies or closes it."""


class OneCSavedPdfWaiting(OneCUnavailableError):
    """A saved receipt must wait without changing the open form."""


class _HistoryTablesLoading(OneCReadError):
    def __init__(self, message: str, snapshot: OneCSnapshot):
        super().__init__(message)
        self.snapshot = snapshot


@dataclass(frozen=True)
class HistoryOrderDocument:
    snapshot: OneCSnapshot
    pdf: bytes | None = field(repr=False)
    checked_at: datetime | None = field(default=None, compare=False)


@dataclass
class _PrefetchPdfDiagnostics:
    stage: Literal["tab_prepare", "order_search", "order_list_check", "order_open", "order_read", "print"] = "tab_prepare"
    return_scope: JSHandle | None = None


@dataclass
class FleetReadEvidence:
    """Per-request context, never shared across databases or attempts."""

    source: Literal["xlsx", "text", "grid"] | None = None
    expected_count: int | None = None
    # None: read-only probe; empty: scheduled import with no earlier snapshot.
    previous_codes: frozenset[str] | None = field(default=None, repr=False)
    expected_tab: ReferenceType | None = field(default=None, repr=False)


@dataclass
class _Job:
    plate: str
    operation: Literal[
        "current", "history", "history_pdf", "prefetch_pdf", "plates", "fleet", "register", "preview_fill",
        "save_test_order", "recheck_order", "check_order_vehicle", "export_drivematics", "current_fleet",
        "order_vehicle", "pick_catalog", "verify_register_order",
        "aux_register", "aux_pdf",
    ] = "current"
    selected: OrderCandidate | None = None
    result: Future = field(default_factory=Future)
    cancelled: threading.Event = field(default_factory=threading.Event)
    plan: FillPlan | None = None
    started: bool = False
    authorize_save: Callable[[], bool] | None = None
    refresh_history: bool = False
    saved_order: bool = False
    recheck_number: str | None = None
    fleet_base: str = "Alpha"
    prefer_excel: bool = False
    fleet_evidence: FleetReadEvidence | None = None
    background_history: bool = False
    base: str = "Alpha"
    pick_kind: CatalogKind | None = None
    export_store: ExportStore | None = None
    export_target: Period | PdfJob | None = None

    def __post_init__(self) -> None:
        if self.operation == "pick_catalog" and self.pick_kind not in ("works", "materials"):
            raise OneCReadError("Выберите справочник работ или материалов.")

    @property
    def is_fill(self):
        return self.operation in ("preview_fill", "save_test_order", "recheck_order")

    @property
    def is_background_read(self) -> bool:
        return self.is_auxiliary or self.background_history or self.operation in (
            "fleet", "current_fleet", "register", "prefetch_pdf", "check_order_vehicle", "pick_catalog",
            "verify_register_order",
        )

    @property
    def is_auxiliary(self) -> bool:
        return self.operation in ("aux_register", "aux_pdf")

    @property
    def needs_idle_catalogue_browser(self) -> bool:
        return self.is_auxiliary or self.operation == "pick_catalog" or (
            self.operation == "current_fleet" and self.fleet_base != "Alpha"
        )

    @property
    def order_base(self) -> str:
        if self.operation == "pick_catalog":
            return "Alpha"
        return getattr(self.plan, "target_base", self.base)

    @property
    def browser_base(self) -> str | None:
        if self.operation == "export_drivematics":
            return None
        if self.is_auxiliary:
            return self.export_store.base
        return self.fleet_base if self.operation == "current_fleet" else self.order_base


@dataclass
class _ContractJob:
    base: str
    with_drivers: bool = False
    temporary_driver_filters: bool = False
    result: Future[CollectedContracts] = field(default_factory=Future)
    steps: Generator[None, None, CollectedContracts] | None = None


class OneCReadWorker:
    def __init__(self, profile_dir: Path, helpers_dir: Path, url: str, *,
                 _backend_factory=None, _startup_timeout: float = 45, _request_timeout: float = 60,
                 _history_timeout: float = 120, _fleet_timeout: float = 600, _register_timeout: float = 9000,
                 _preview_timeout: float = 300, fleet_excel_enabled: bool = False):
        self.fleet_excel_enabled = fleet_excel_enabled
        self._factory = _backend_factory or (lambda: _BrowserSession(profile_dir, helpers_dir, url))
        self._startup_timeout, self._request_timeout = _startup_timeout, _request_timeout
        self._history_timeout = _history_timeout
        self._fleet_timeout = _fleet_timeout
        self._register_timeout = _register_timeout
        self._preview_timeout = _preview_timeout
        self._jobs: queue.Queue[_Job] = queue.Queue(maxsize=1)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = None
        self._ready: Future = Future()
        self._pending = False
        self._job: _Job | None = None
        self._foreground_waiters = 0
        self._contract_job: _ContractJob | None = None
        self._abandoned_mileage_forms: dict[str, str] = {}
        self._closed = False
        self._retry_after = 0.0

    async def start(self) -> None:
        with self._lock:
            if self._closed:
                raise OneCUnavailableError("Перезапустите локальный комплект, чтобы открыть 1С.")
            if self._stop.is_set():
                if self._thread is None or self._thread.is_alive() or time.monotonic() < self._retry_after:
                    raise OneCUnavailableError("Браузер 1С недоступен. Повторите запрос позже.")
                self._stop.clear()
                self._ready = Future()
                self._thread = None
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="zakaz-one-c", daemon=True)
                self._thread.start()
        future = asyncio.wrap_future(self._ready)
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            await asyncio.wait_for(asyncio.shield(future), self._startup_timeout)
        except TimeoutError:
            self._stop.set()
            raise OneCUnavailableError("Браузер 1С не открылся вовремя. Закройте прежний комплект и повторите запуск.") from None

    async def read_current(self, expected_plate: str) -> OneCSnapshot:
        return await self._submit(_Job(expected_plate))

    async def history(
        self, plate: str, *, refresh: bool = False, saved_order: bool = False, background: bool = False,
        base: str = "Alpha", probe: bool = False,
    ) -> tuple[OrderCandidate, ...]:
        return await self._submit(_Job(plate, operation="history", refresh_history=refresh, saved_order=saved_order,
                                       background_history=background, base=base), probe=probe)

    async def history_order(self, selected: OrderCandidate, *, base: str = "Alpha") -> OneCSnapshot:
        return await self._submit(_Job(selected.plate, operation="history", selected=selected, base=base))

    async def check_order_vehicle(self, selected: OrderCandidate) -> OneCSnapshot:
        return await self._submit(_Job(selected.plate, operation="check_order_vehicle", selected=selected))

    async def order_vehicle(self, plate: str, *, base: str = "Alpha") -> FleetVehicle:
        return await self._submit(_Job(plate, operation="order_vehicle", base=base))

    async def history_order_with_pdf(
        self, selected: OrderCandidate, *, saved_order: bool = False, base: str = "Alpha",
    ) -> HistoryOrderDocument:
        return await self._submit(_Job(selected.plate, operation="history_pdf", selected=selected,
                                       saved_order=saved_order, base=base))

    async def prefetch_history_order(self, selected: OrderCandidate) -> HistoryOrderDocument:
        return await self._submit(_Job(selected.plate, operation="prefetch_pdf", selected=selected))

    async def search_plates(self, query: str) -> tuple[str, ...]:
        return await self._submit(_Job(query, operation="plates"))

    async def fleet_vehicles(self) -> tuple[FleetVehicle, ...]:
        return await self._submit(_Job("", operation="fleet"))

    async def current_fleet_vehicles(
        self, *, base: str = "Alpha", probe: bool = False, evidence: FleetReadEvidence | None = None,
    ) -> tuple[FleetVehicle, ...]:
        if base not in BASES:
            raise OneCReadError("Выберите Alpha, Beta или Gamma.")
        job = _Job("", operation="current_fleet", fleet_base=base, prefer_excel=probe or self.fleet_excel_enabled,
                   fleet_evidence=evidence)
        return await self._submit(job, probe=probe)

    async def pick_catalog(self, kind: CatalogKind, *, probe: bool = False):
        return await self._submit(_Job("", operation="pick_catalog", pick_kind=kind), probe=probe)

    async def export_drivematics(self) -> tuple[str, bytes]:
        return await self._submit(_Job("", operation="export_drivematics"))

    async def order_register(self, *, probe: bool = False) -> tuple[OrderCandidate, ...]:
        return await self._submit(_Job("", operation="register"), probe=probe)

    async def export_base_register(
        self, store: ExportStore, period: Period, *, cancelled: threading.Event | None = None,
    ) -> RegisterSnapshot:
        """One read in an already running idle browser. Never use the Alpha index."""
        from zakaz.base_export import ExportStore, Period

        if not isinstance(store, ExportStore) or store.base not in ("Beta", "Gamma") or not isinstance(period, Period):
            raise AuxiliaryReadError("base")
        return await self._submit(_Job("", operation="aux_register", export_store=store,
                                       cancelled=cancelled or threading.Event(),
                                       export_target=period), probe=True)

    async def export_base_pdf(
        self, store: ExportStore, job: PdfJob, *, cancelled: threading.Event | None = None,
    ) -> Path:
        """Download a single validated revision; the caller yields between documents."""
        from zakaz.base_export import ExportStore, PdfJob

        if (not isinstance(store, ExportStore) or store.base not in ("Beta", "Gamma")
                or not isinstance(job, PdfJob) or job.key.base != store.base):
            raise AuxiliaryReadError("base")
        return await self._submit(_Job("", operation="aux_pdf", export_store=store,
                                       cancelled=cancelled or threading.Event(),
                                       export_target=job), probe=True)

    async def verify_register_order(self, order: OrderCandidate, *, probe: bool = False) -> bool:
        return await self._submit(_Job("", operation="verify_register_order", selected=order), probe=probe)

    async def preview_fill(self, plan: FillPlan) -> FillResult:
        return await self._submit(_Job("", operation="preview_fill", plan=plan))

    async def save_test_order(self, plan: FillPlan, authorize_save: Callable[[], Awaitable[bool]]) -> FillResult:
        job = _Job("", operation="save_test_order", plan=plan)
        return await self._submit_controlled(job, authorize_save)

    def abandon_mileage_form(self, base: str, token: str) -> None:
        """Tell the owning browser thread to release only this retired mileage hold."""
        with self._lock:
            self._abandoned_mileage_forms[base] = token

    async def recheck_order(self, plan: FillPlan, number: str | None, control: SaveControl) -> FillResult:
        job = _Job("", operation="recheck_order", plan=plan, recheck_number=number)
        return await self._submit_controlled(job, control)

    async def _submit_controlled(self, job: _Job, authorize_save) -> FillResult:
        loop = asyncio.get_running_loop()
        control = authorize_save if isinstance(authorize_save, SaveControl) else None

        def schedule(operation):
            if loop.is_closed():
                operation.close()
                return None
            try:
                return asyncio.run_coroutine_threadsafe(operation, loop)
            except RuntimeError:
                operation.close()
                return None

        async def permitted(evidence):
            if job.cancelled.is_set():
                return False
            return await (control.permit(evidence) if control else authorize_save())

        def request_permission(evidence=None):
            if job.cancelled.is_set() or (future := schedule(permitted(evidence))) is None:
                return False
            try:
                while not job.cancelled.is_set():
                    try:
                        return future.result(timeout=0.1) is True and not job.cancelled.is_set()
                    except TimeoutError:
                        if future.done():
                            return future.result() is True and not job.cancelled.is_set()
                return False
            finally:
                future.cancel()

        def checkpoint(evidence, number):
            future = schedule(control.checkpoint(evidence, number))
            try:
                return future is not None and future.result(timeout=3) is True
            except Exception as error:
                # Leave the checkpoint scheduled on a slow DB; finish also carries the complete result.
                logger.warning("1C save evidence checkpoint deferred (%s)", type(error).__name__)
                return False

        job.authorize_save = (SaveControl(request_permission, checkpoint, control.prior_evidence,
                                          retain_mileage_form=control.retain_mileage_form)
                              if control else request_permission)
        return await self._submit(job)

    def _interrupt_auxiliary_read(self) -> Future | None:
        # Ask the owner to restore its own form; never detach the browser or
        # free the queue slot ourselves. A long cleanup leaves the worker busy.
        with self._lock:
            active = self._job
            if active is None or not active.is_auxiliary:
                return
            active.cancelled.set()
            self._foreground_waiters += 1
            return active.result

    async def _submit(self, job: _Job, *, probe: bool = False):
        if job.order_base not in ("Alpha", "Beta"):
            raise OneCReadError("Для заказ-наряда выберите Alpha или Beta.")
        if not job.is_fill and not job.is_auxiliary and job.operation not in (
            "fleet", "current_fleet", "register", "export_drivematics", "pick_catalog", "verify_register_order",
        ):
            plate = validated_plate_query(job.plate) if job.operation == "plates" else validated_plate(job.plate)
            if plate is None:
                if job.operation == "plates":
                    raise OneCReadError("Укажите три цифры номера автомобиля, например 501 или М501ОТ.")
                if job.operation in ("history", "history_pdf", "prefetch_pdf", "check_order_vehicle"):
                    raise OneCReadError("Укажите полный госномер для истории.")
                raise OneCReadError("Проверьте номер автомобиля в черновике.")
            job.plate = plate
        handback = None
        # Auxiliary directories belong to existing sessions. Even the first
        # scheduled attempt must not start a new browser after a lost worker.
        reuse_only = probe or (job.operation == "current_fleet" and job.fleet_base != "Alpha")
        try:
            if not reuse_only:
                await self.start()
                if not job.is_background_read and job.operation != "export_drivematics":
                    handback = self._interrupt_auxiliary_read()
                    if handback is not None:
                        released = asyncio.wrap_future(handback)
                        released.add_done_callback(lambda done: None if done.cancelled() else done.exception())
                        await asyncio.wait((released,), timeout=min(self._request_timeout, 10))
            with self._lock:
                # Check and claim the slot atomically. The contract check below
                # also defers auxiliary directories for a different base.
                if reuse_only and (
                    self._foreground_waiters or self._pending or (probe and self._contract_job is not None)
                    or self._closed or self._stop.is_set()
                    or self._thread is None or not self._thread.is_alive() or not self._ready.done()
                    or self._ready.cancelled() or self._ready.exception() is not None
                ):
                    raise OneCBackgroundDeferred("Нет свободного сеанса 1С.")
                if self._closed or self._stop.is_set():
                    raise OneCUnavailableError("Перезапустите локальный комплект, чтобы открыть 1С.")
                contract_job = self._contract_job
                # Defer before taking the foreground slot so a later manual order can enter.
                if contract_job is not None and (
                    job.needs_idle_catalogue_browser or (contract_job.base == job.browser_base and job.is_background_read)
                ):
                    logger.info("1C background operation %s deferred during %s contract collection",
                                job.operation, contract_job.base)
                    raise OneCBackgroundDeferred("Плановое чтение 1С отложено до завершения сверки договоров.")
                if self._pending:
                    if job.operation == "pick_catalog":
                        raise OneCBackgroundDeferred("Нет свободного сеанса 1С.")
                    raise OneCReadError("1С уже выполняет проверку. Повторите после её завершения.")
                self._pending = True
                self._job = job
                self._jobs.put_nowait(job)
        except OneCReadError as exc:
            if job.is_fill:
                raise OneCFillWaiting(str(exc)) from None
            raise
        finally:
            if handback is not None:
                with self._lock:
                    self._foreground_waiters -= 1
        future = asyncio.wrap_future(job.result)
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            timeout = self._request_timeout if job.operation == "current" else self._history_timeout
            if job.operation in ("fleet", "current_fleet", "order_vehicle", "pick_catalog"):
                timeout = self._fleet_timeout
            elif job.operation in ("register", "aux_register"):
                timeout = self._register_timeout
            elif job.is_fill:
                timeout = self._preview_timeout
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except (TimeoutError, asyncio.CancelledError) as error:
            with self._lock:
                was_cancelled = job.cancelled.is_set()
                job.cancelled.set()
                # Foreground work waits for real form cleanup, not for the
                # cancellation of the coroutine that requested this export.
                if not job.is_auxiliary:
                    job.result.cancel()
                started = job.started
            if isinstance(error, TimeoutError):
                if job.operation == "prefetch_pdf" and not was_cancelled:
                    logger.info("1C prefetch PDF failed at worker_wait (TimeoutError)")
                if job.is_fill:
                    if not started:
                        raise OneCFillWaiting("Превышено время ожидания свободного браузера 1С.") from None
                    raise OneCUnavailableError("Истекло время пробного заполнения. Проверьте открытую форму в 1С.") from None
                if job.operation == "export_drivematics":
                    raise OneCUnavailableError("Истекло время выгрузки XLSX из Драйвматики. Проверьте вкладку «Машины».") from None
                raise OneCUnavailableError("1С не ответила вовремя. Дождитесь загрузки документа и повторите проверку.") from None
            raise

    async def collect_contract_base(
        self, base: str, *, with_drivers: bool = False, temporary_driver_filters: bool = False,
    ) -> CollectedContracts:
        if base not in BASES:
            raise OneCReadError("Выберите Alpha, Beta или Gamma.")
        if temporary_driver_filters and not with_drivers:
            raise OneCReadError("Изменение отборов допустимо только при сборе справочника водителей.")
        job = _ContractJob(base, with_drivers=with_drivers, temporary_driver_filters=temporary_driver_filters)
        with self._lock:
            # Only the shared worker's owner may start or restart the browser.
            if self._closed or self._stop.is_set() or not self._ready.done() or self._ready.exception():
                raise OneCUnavailableError("Общий браузер 1С недоступен для сверки договоров.")
            if self._contract_job is not None:
                raise OneCReadError("Сверка договоров уже выполняется.")
            self._contract_job = job
        future = asyncio.wrap_future(job.result)
        future.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            with self._lock:
                job.result.cancel()
            raise

    @staticmethod
    def _close_contract_steps(job: _ContractJob) -> Exception | None:
        if job.steps is not None:
            try:
                job.steps.close()
            except (OneCReadError, ContractSourceError) as error:
                return error
            except Exception as error:
                logger.info("1C contract collection cleanup failed (%s)", type(error).__name__)
                return OneCUnavailableError("Не подтверждён возврат к исходной форме 1С.")
        return None

    def _finish_contract_job(
        self, job: _ContractJob, *, result: CollectedContracts | None = None,
        failure: Exception | None = None,
    ) -> Exception | None:
        restore_failure = self._close_contract_steps(job)
        with self._lock:
            self._contract_job = None
            if not job.result.done():
                error = restore_failure or failure
                if error is None:
                    job.result.set_result(result)
                else:
                    job.result.set_exception(error)
        return restore_failure

    def _advance_contract_job(self, backend, job: _ContractJob) -> None:
        result = None
        failure = None
        if not job.result.cancelled():
            try:
                if job.steps is None:
                    self._check_auxiliary_restore(backend, job.base)
                    if self._mileage_form_open(backend, job.base):
                        raise OneCReadError(f"В {job.base} открыт заказ, который ожидает уточнения пробега.")
                    options = {"with_drivers": True} if job.with_drivers else {}
                    if job.temporary_driver_filters:
                        options["temporary_driver_filters"] = True
                    job.steps = backend.collect_contract_base(job.base, **options)
                next(job.steps)
                return
            except StopIteration as finished:
                result = finished.value
            except (OneCReadError, ContractSourceError) as error:
                failure = error
            except Exception as error:
                logger.info("1C contract collection for %s failed (%s)", job.base, type(error).__name__)
                failure = OneCReadError(f"Не удалось прочитать {job.base}. Проверьте вкладку сверки договоров.")
        self._finish_contract_job(job, result=result, failure=failure)

    async def close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            if self._job is not None:
                self._job.cancelled.set()
                self._job.result.cancel()
            if self._contract_job is not None:
                self._contract_job.result.cancel()
            thread = self._thread
        if thread is not None:
            await asyncio.to_thread(thread.join, 15)

    def _mileage_form_open(self, backend, base: str | None, *, continuing: bool = False) -> bool:
        from zakaz.one_c_test_save import drop_held_mileage_form, held_mileage_form_open

        browser = _mileage_browser(backend, base)
        if browser is None:
            return False
        with self._lock:
            token = self._abandoned_mileage_forms.pop(base, None)
        if token is not None:
            drop_held_mileage_form(browser, token)
        return not continuing and held_mileage_form_open(browser)

    @staticmethod
    def _check_auxiliary_restore(backend, base: str | None, *, fill: bool = False) -> None:
        pending = getattr(backend, "_auxiliary_restore_pending", None)
        if not isinstance(pending, dict) or base not in pending:
            return
        try:
            pending[base].verify_restored_origin()
        except Exception:
            unavailable = OneCFillWaiting if fill else OneCUnavailableError
            raise unavailable(f"Верните исходный список заказов {base} после выгрузки.") from None
        del pending[base]

    def _run_job(self, backend, job: _Job, contract_job: _ContractJob | None):
        if job.needs_idle_catalogue_browser:
            with self._lock:
                # A contract request may have arrived after the worker took its queue snapshot.
                if contract_job is not None or self._contract_job is not None:
                    raise OneCBackgroundDeferred("Выгрузка справочника отложена до завершения сверки договоров.")
        self._check_auxiliary_restore(backend, job.browser_base, fill=job.is_fill)
        if job.is_auxiliary:
            return self._run_auxiliary(backend, job)
        base = job.browser_base
        control = job.authorize_save
        continuing = (job.operation == "save_test_order" and isinstance(control, SaveControl)
                      and control.prior_evidence and control.prior_evidence.held_form_token)
        if self._mileage_form_open(backend, base, continuing=bool(continuing)):
            busy = OneCReadError
            if job.saved_order:
                busy = OneCSavedPdfWaiting
            elif job.operation == "pick_catalog":
                busy = OneCBackgroundDeferred
            elif (job.is_fill or job.operation == "order_vehicle"
                  or (job.operation == "history" and base == "Beta" and not job.background_history)):
                # Routing reads the vehicle and Beta history before it requests the form.
                busy = OneCMileageWaiting
            raise busy("Открытый заказ ожидает уточнения пробега. Ответьте на вопрос бота в Telegram.")
        if contract_job is not None and contract_job.base == base and contract_job.steps is not None:
            if job.saved_order:
                raise OneCSavedPdfWaiting(f"Сеанс {base} занят сверкой договоров.")
            restore_failure = self._finish_contract_job(
                contract_job,
                failure=OneCReadError(f"Сверка {base} отложена из-за запроса по заказ-наряду."),
            )
            logger.info("1C %s contract form handback before %s (restored=%s)",
                        base, job.operation, restore_failure is None)
            if restore_failure is not None:
                unavailable = OneCFillWaiting if job.is_fill else OneCUnavailableError
                raise unavailable(f"Верните исходную форму {base} и повторите запрос.")
            if job.cancelled.is_set():
                raise OneCUnavailableError("Запрос в 1С отменён до открытия формы.")

        if job.order_base == "Beta":
            browser = backend.beta_orders()
            unavailable = OneCFillWaiting if job.is_fill else OneCUnavailableError
            with browser.select_page(job.cancelled, unavailable):
                return self._dispatch_job(browser, job)
        return self._dispatch_job(backend, job)

    @staticmethod
    def _run_auxiliary(backend, job: _Job):
        from zakaz.base_export import ExportError
        from zakaz.base_export_browser import fetch_browser_pdf, refresh_browser_register

        # Read-only adapters verify their own page. Do not select or create
        # the Beta order writer, or redirect Gamma to the default page.
        if any(getattr(_mileage_browser(backend, base), "_held_mileage_form", None) is not None
               for base in ("Alpha", "Beta")):
            raise OneCBackgroundDeferred("Заказ ожидает уточнения пробега.")
        if job.cancelled.is_set():
            raise OneCBackgroundDeferred("Фоновая выгрузка уступила место заказу.")
        read = refresh_browser_register if job.operation == "aux_register" else fetch_browser_pdf
        try:
            return read(backend, job.export_store, job.export_target, job.cancelled)
        except ExportError as exc:
            if str(exc) == "restore":
                raise AuxiliaryReadError("restore") from None
            if job.cancelled.is_set() or str(exc) == "cancelled":
                raise OneCBackgroundDeferred("Фоновая выгрузка остановлена.") from None
            raise AuxiliaryReadError(str(exc)) from None

    @staticmethod
    def _dispatch_job(browser, job: _Job):
        if job.saved_order:
            browser.require_saved_pdf_browser_idle()
        if job.operation == "fleet":
            return browser.fleet_vehicles(job.cancelled)
        if job.operation == "current_fleet":
            if job.prefer_excel or job.fleet_evidence is not None:
                return browser.current_fleet_vehicles(
                    job.cancelled, base=job.fleet_base, prefer_excel=job.prefer_excel, evidence=job.fleet_evidence,
                )
            if job.fleet_base == "Alpha":
                return browser.current_fleet_vehicles(job.cancelled)
            return browser.current_fleet_vehicles(job.cancelled, base=job.fleet_base)
        if job.operation == "pick_catalog":
            return browser.pick_catalog(job.cancelled, kind=job.pick_kind)
        if job.operation == "export_drivematics":
            return browser.export_drivematics(job.cancelled)
        if job.operation == "register":
            return browser.order_register(job.cancelled)
        if job.operation == "verify_register_order":
            return browser.verify_register_order(job.selected, job.cancelled)
        if job.operation == "preview_fill":
            return browser.preview_fill(job.plan, job.cancelled)
        if job.operation == "save_test_order":
            return browser.save_test_order(job.plan, job.authorize_save, job.cancelled)
        if job.operation == "recheck_order":
            return browser.recheck_order(job.plan, job.recheck_number, job.authorize_save, job.cancelled)
        if job.operation == "plates":
            return browser.search_plates(job.plate, job.cancelled)
        if job.operation == "history":
            if job.refresh_history:
                return browser.read_history(job.plate, job.selected, job.cancelled, refresh=True)
            return browser.read_history(job.plate, job.selected, job.cancelled)
        if job.operation == "check_order_vehicle":
            return browser.check_order_vehicle(job.plate, job.selected, job.cancelled)
        if job.operation == "order_vehicle":
            return browser.order_vehicle(job.plate, job.cancelled)
        if job.operation == "history_pdf":
            if job.saved_order:
                return browser.read_history_order_with_pdf(job.plate, job.selected, job.cancelled, saved_order=True)
            return browser.read_history_order_with_pdf(job.plate, job.selected, job.cancelled)
        if job.operation == "prefetch_pdf":
            return browser.prefetch_history_order(job.plate, job.selected, job.cancelled)
        return browser.read_current(job.plate, job.cancelled)

    def _run(self) -> None:
        backend = None
        try:
            backend = self._factory()
            backend.start()
            self._ready.set_result(None)
            while not self._stop.is_set():
                with self._lock:
                    contract_job = self._contract_job
                try:
                    # The queue wakes immediately for foreground work. The wait also
                    # limits DOM polling while a background report is still loading.
                    job = (self._jobs.get(timeout=0.025) if contract_job is not None
                           else self._jobs.get_nowait())
                except queue.Empty:
                    with self._lock:
                        if self._pending:
                            continue
                        contract_job = self._contract_job
                    if contract_job is None:
                        backend.pump()
                    else:
                        self._advance_contract_job(backend, contract_job)
                    continue
                failure = None
                result = None
                try:
                    with self._lock:
                        job.started = not job.cancelled.is_set()
                    if job.started:
                        result = self._run_job(backend, job, contract_job)
                    elif job.is_auxiliary:
                        failure = OneCBackgroundDeferred("Фоновая выгрузка отменена до открытия формы.")
                except OneCReadError as error:
                    failure = error
                except Exception as error:
                    if job.operation != "register":
                        logger.info("1C operation %s failed (%s)", job.operation, type(error).__name__)
                    if job.operation == "recheck_order":
                        frame = error.__traceback__
                        site = "browser"
                        while frame:
                            if frame.tb_frame.f_globals.get("__name__", "").startswith("zakaz."):
                                site = f"{frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"
                            frame = frame.tb_next
                        logger.info("1C saved order recheck interrupted at %s", site)
                        failure = OneCReadError("Не удалось прочитать сохранённый заказ. Проверьте журнал и общие данные в 1С.")
                    elif job.is_fill:
                        failure = OneCReadError("Не удалось завершить пробное заполнение. Проверьте открытую форму в 1С.")
                    elif job.operation == "export_drivematics":
                        failure = OneCReadError("Не удалось выгрузить XLSX из Драйвматики. Проверьте вкладку «Машины».")
                    else:
                        failure = OneCReadError("Не удалось прочитать 1С. Проверьте открытый экран и повторите запрос.")
                        if job.operation == "register":
                            from zakaz.one_c_register import register_failure_stage

                            failure.register_stage = register_failure_stage(error)
                # The next request may arrive as soon as the future is resolved.
                with self._lock:
                    self._pending = False
                    self._job = None
                    if not job.result.done():
                        if failure is None:
                            job.result.set_result(result)
                        else:
                            job.result.set_exception(failure)
        except Exception:
            if not self._ready.done():
                self._ready.set_exception(OneCUnavailableError("Не удалось открыть браузер 1С. Закройте прежний комплект и повторите запуск."))
        finally:
            with self._lock:
                self._stop.set()
                contract_job = self._contract_job
                self._contract_job = None
                if contract_job is not None and not contract_job.result.done():
                    contract_job.result.set_exception(OneCUnavailableError(
                        "Общий браузер 1С закрыт во время сверки договоров.",
                    ))
                if not self._jobs.empty():
                    job = self._jobs.get_nowait()
                    if not job.result.done():
                        unavailable = OneCFillWaiting if job.is_fill else OneCUnavailableError
                        job.result.set_exception(unavailable("Браузер 1С закрыт. Перезапустите локальный комплект."))
                self._pending = False
                self._job = None
                self._retry_after = time.monotonic() + 60
            if contract_job is not None:
                self._close_contract_steps(contract_job)
            if backend is not None:
                try:
                    backend.close()
                except Exception:
                    pass


def _order_tabs(page, launcher):
    selector = '#openedCell_cont .openedItem.dots[id^="openedCell_cmd_"]'
    # Include hidden tabs: an already open, scrolled-out order belongs to its user.
    return {frame: set(frame.locator(selector).evaluate_all("els=>els.map(e=>e.id)"))
            for frame in page.frames if launcher.allowed_url(frame.url)
            and frame.locator("#openedCell_cont").count() == 1}


def _load_helpers(directory: Path):
    directory = directory.resolve()
    modules = []
    for name in ("grid_reader", "document_reader", "launch_1c"):
        path = directory / f"{name}.py"
        if not path.is_file() or path.is_symlink():
            raise OneCReadError("Полностью распакуйте локальный комплект с файлами чтения 1С.")
        module_name = name if name == "grid_reader" else f"_zakaz_worker_{name}"
        spec = importlib.util.spec_from_file_location(module_name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        modules.append(module)
    return modules[1], modules[2]


def _contract_failure_site(error: BaseException) -> str:
    # Browser exceptions can contain form values, URLs and action traces.
    frame = error.__traceback__
    while frame and frame.tb_next:
        frame = frame.tb_next
    name = type(error).__name__
    if frame is None:
        return name
    return f"{name} at {frame.tb_frame.f_code.co_name}:{frame.tb_lineno}"


def _mileage_browser(backend, base: str | None):
    if base == "Alpha":
        return backend
    if base == "Beta":
        return getattr(backend, "_beta_orders", None)
    return None


def _auxiliary_fleet_page(context, base: str, cancelled: threading.Event, evidence: FleetReadEvidence | None):
    """Inspect an existing workspace. Never log in, reload or switch tabs."""
    from zakaz.contract_check_browser import contract_tab_state

    if cancelled.is_set():
        raise OneCBackgroundDeferred("Фоновое чтение справочника отменено.")
    tabs = [(page, contract_tab_state(page, base=base)) for page in context.pages]
    if any(state == "unreadable" for _, state in tabs):
        raise FleetSessionUnavailable(base, "unreadable")
    candidates = [(page, state) for page, state in tabs if state in ("ready", "workspace_loading")]
    if len(candidates) > 1:
        raise FleetSessionUnavailable(base, "multiple_sessions")
    if not candidates:
        login = any(state == "login_required" for _, state in tabs)
        raise FleetSessionUnavailable(base, "login_required" if login else "missing_tab")
    page, state = candidates[0]
    if evidence is not None and evidence.expected_tab is not None and page is not evidence.expected_tab():
        raise FleetSessionUnavailable(base, "tab_changed")
    if state == "workspace_loading":
        raise FleetSessionUnavailable(base, state, loading_tab=page)
    return page


class _FleetReadScope:
    """Keep catalogue reads scoped to one already-open 1C session."""

    def __init__(self, page, base, login_url):
        self.origin = urlsplit(page.url)
        self.base = base
        self.login_url = login_url
        self.turn_unconfirmed = False
        self.navigation_guard = None

    def allowed_url(self, url: str) -> bool:
        address = urlsplit(url)
        return (address.scheme == self.origin.scheme and address.netloc == self.origin.netloc
                and address.path.casefold().startswith(f"/{self.base.casefold()}/"))

    def collect_report(self, page) -> None:
        from zakaz.contract_check_browser import contract_tab_state

        state = contract_tab_state(page, base=self.base)
        if state != "ready":
            raise FleetSessionUnavailable(self.base, state)
        for frame in page.frames:
            if self.allowed_url(frame.url):
                if self.login_url(frame.url):
                    raise FleetSessionUnavailable(self.base, "login_required")
                if frame.locator("#modalSurface:visible").count():
                    raise FleetSessionUnavailable(self.base, "blocked_dialog")
        if self.navigation_guard is not None and not self.navigation_guard.evaluate("nav => nav.stillReading()"):
            self.turn_unconfirmed = True
            raise OneCReadError("Форма «Автомобили» изменилась во время фонового чтения.")


def _browser_launch_options(chrome: Path | None) -> dict:
    """Keep Playwright's standard viewport for both Alpha and isolated exports."""
    options = dict(headless=False, ignore_https_errors=False, accept_downloads=False,
                   chromium_sandbox=True)
    if chrome:
        options.update(channel="chrome", executable_path=str(chrome))
        if os.name == "nt":
            # UI Automation must see the first publication even when login ends
            # on a different Chrome tab. Do not select or focus the user's tab.
            options["args"] = ["--force-renderer-accessibility"]
    return options


class _BrowserSession:
    base = "Alpha"

    def __init__(self, profile_dir: Path, helpers_dir: Path, url: str):
        self.profile_dir, self.helpers_dir, self.url = Path(profile_dir), Path(helpers_dir), url
        self.context = self.playwright = None
        self._drivematics_page = None
        self._contract_restore_pending: dict[str, tuple[Page, ContractFormLease]] = {}
        self._auxiliary_restore_pending: dict[str, object] = {}
        self._prefetch_return_unconfirmed = False
        self._beta_orders: _BetaOrderSession | None = None
        self._use_native_contract_pager = False
        self._pump_failures = 0

    def start(self) -> None:
        from playwright.sync_api import sync_playwright

        self.document, self.launcher = _load_helpers(self.helpers_dir)
        self.url = self.url or self.launcher.ONE_C_URL
        if not self.launcher.allowed_url(self.url) or self.launcher.login_url(self.url):
            raise OneCReadError("Проверьте адрес базы 1С в настройках локального комплекта.")
        profile = self.profile_dir.resolve()
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app and profile.is_relative_to((Path(local_app) / "Google/Chrome/User Data").resolve()):
            raise OneCReadError("Для 1С нужен отдельный профиль комплекта, а не личный профиль Chrome.")
        profile.mkdir(parents=True, exist_ok=True)
        browser_env = {key: value for key, value in os.environ.items()
                       if not key.upper().startswith(("ZAKAZ_", "AWS_", "AZURE_"))
                       and key.upper() not in {"GEMINI_API_KEY", "GOOGLE_API_KEY", "OPENAI_API_KEY",
                                               "GH_TOKEN", "GITHUB_TOKEN", "DEBUG", "PWDEBUG"}}
        self.playwright = sync_playwright().start()
        chrome = self.launcher.find_chrome()
        self.context = self.playwright.chromium.launch_persistent_context(
            str(profile), env=browser_env, **_browser_launch_options(chrome),
        )
        self._use_native_contract_pager = os.name == "nt" and chrome is not None
        self.context.set_default_timeout(8000)
        pages = [page for page in self.context.pages if not page.is_closed()]
        if not any(self.launcher.allowed_url(page.url) for page in pages):
            page = next((tab for tab in pages if tab.url == "about:blank"), None)
            if page is None:
                page = self.context.new_page()
            try:
                page.goto(self.url, wait_until="domcontentloaded", timeout=15000)
            except Exception:
                # Keep the window open for the user to see network/TLS/login status.
                pass

    def pump(self) -> None:
        pages = [page for page in self.context.pages if not page.is_closed()]
        if not pages:
            raise OneCUnavailableError("Браузер 1С закрыт. Перезапустите локальный комплект.")
        try:
            pages[-1].wait_for_timeout(100)
            self._pump_failures = 0
        except Exception:
            self._pump_failures += 1
            if self._pump_failures >= 3 or not any(not page.is_closed() for page in self.context.pages):
                raise OneCUnavailableError("Браузер 1С закрыт. Перезапустите локальный комплект.") from None

    def _page(self):
        pages = [page for page in self.context.pages
                 if not page.is_closed() and self.launcher.allowed_url(page.url)]
        documents = [page for page in pages if not self.launcher.login_url(page.url)]
        if len(documents) > 1:
            documents = [page for page in documents if not self._confirmed_login_screen(page)]
        if len(documents) > 1:
            raise OneCReadError("Оставьте одну вкладку браузера с нужным заказ-нарядом 1С.")
        if not documents:
            raise OneCUnavailableError("Войдите в 1С в открытом Chrome и откройте нужный заказ-наряд.")
        page = documents[0]
        self._require_contract_restore(page)
        try:
            self.launcher.collect_report(page)
        except getattr(self.launcher, "AuthenticationRequired", ()):
            raise OneCUnavailableError("Войдите в 1С в открытом Chrome и откройте нужный заказ-наряд.") from None
        except Exception:
            raise OneCReadError("Войдите в 1С в открытом Chrome и откройте нужный заказ-наряд.") from None
        return page

    def _confirmed_login_screen(self, page: Page) -> bool:
        try:
            if page.locator("#authWindow:visible").count():
                return True
        except Exception:
            pass
        try:
            self.launcher.collect_report(page)
        except getattr(self.launcher, "AuthenticationRequired", ()):
            return True
        except Exception:
            # An unreadable second tab still makes the choice ambiguous.
            pass
        return False

    def beta_orders(self) -> _BetaOrderSession:
        if self._beta_orders is None:
            self._beta_orders = _BetaOrderSession(self)
        return self._beta_orders

    def _native_contract_turn(
        self, base: str, kind: str, grid_id: str, direction: str,
    ) -> Generator[None, None, None]:
        yield from self._native_contract_action(base, kind, grid_id, direction)

    def _native_contract_format(
        self, base: str, kind: str, grid_id: str, dialog_prefix: str, caller_tab_id: str,
    ) -> Generator[None, None, None]:
        yield from self._native_contract_action(
            base, kind, grid_id, "format", "-DialogPrefix", dialog_prefix, "-CallerId", caller_tab_id,
        )

    def _native_contract_caption(
        self, base: str, kind: str, grid_id: str, dialog_prefix: str, caller_tab_id: str,
    ) -> Generator[None, None, bool]:
        try:
            return (yield from self._native_contract_action(
                base, kind, grid_id, "caption", "-DialogPrefix", dialog_prefix,
                "-CallerId", caller_tab_id, "-ProbeOnly",
            ))
        except (ContractSourceError, OSError):
            return False

    def _native_contract_action(
        self, base: str, kind: str, grid_id: str, direction: str, *details: str,
    ) -> Generator[None, None, bool]:
        operations = {
            "format": ("открытие выбора формата 1С", "format dropdown", b"invoked"),
            "caption": ("чтение заголовка диалога 1С", "caption probe", b"ready"),
        }
        action, log_action, expected = operations.get(direction, ("перелистывание списка 1С", "page turn", b"invoked"))
        before_dispatch_error: type[ContractSourceError] = ContractSourceError
        if direction == "format":
            from zakaz.contract_check_browser import NativeExportNotDispatched

            before_dispatch_error = NativeExportNotDispatched
        script = self.helpers_dir.resolve() / "contract_pager.ps1"
        if not script.is_file() or script.is_symlink():
            raise before_dispatch_error(f"В комплекте не найден помощник: {action}.")
        system_root = os.environ.get("SystemRoot")
        if not system_root:
            raise before_dispatch_error(f"Не удалось найти Windows PowerShell: {action}.")
        powershell = Path(system_root) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        try:
            child = subprocess.Popen(
                [str(powershell), "-NoProfile", "-NonInteractive", "-File", str(script),
                 "-OwnerPid", str(os.getpid()), "-ProfilePath", str(self.profile_dir.resolve()),
                 "-Base", base, "-Form", kind, "-GridId", grid_id, "-Direction", direction, *details],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except OSError:
            raise before_dispatch_error(f"Не удалось запустить штатное {action}.") from None

        deadline = time.monotonic() + 10
        with child:
            try:
                while child.poll() is None:
                    if time.monotonic() >= deadline:
                        raise ContractSourceError(f"Штатное {action} не подтвердило переход вовремя.")
                    yield
                output, _ = child.communicate()
            finally:
                if child.poll() is None:
                    child.kill()
        status = output.strip()
        if child.returncode or status != expected:
            before_dispatch = {
                b"bad-arguments", b"owner-unavailable", b"browser-unavailable", b"uia-unavailable",
                b"document-unavailable", b"form-unavailable", b"control-unavailable", b"format-caller-unavailable",
                b"format-dialog-unavailable", b"format-editor-unavailable", b"format-target-unavailable",
                b"format-popup-present", b"format-target-changed", b"format-focus-or-input-changed",
                b"format-tab-unavailable", b"caption-scope-unavailable",
            }
            known = before_dispatch | {
                b"turn-unconfirmed", b"foreground-changed", b"browser-tab-changed", b"format-invoke-unconfirmed",
            }
            logger.info("Contract pilot %s: native %s %s", base, log_action,
                        status.decode("ascii") if status in known else "failed")
            failure = before_dispatch_error if child.returncode == 1 and status in before_dispatch else ContractSourceError
            raise failure(f"Штатное {action} не подтвердило переход.")
        return True

    def collect_contract_base(
        self, base: str, *, with_drivers: bool = False, temporary_driver_filters: bool = False,
    ) -> Generator[None, None, CollectedContracts]:
        from zakaz.contract_check_browser import (
            ContractJournalError,
            contract_tab_signed_in,
            preserve_contract_form,
        )
        from zakaz.contract_check_collection import collect_contract_base

        if base not in BASES:
            raise OneCReadError("Выберите Alpha, Beta или Gamma.")
        pages = [page for page in self.context.pages if contract_tab_signed_in(page, base=base)]
        if not pages:
            raise OneCUnavailableError(f"Откройте {base} и войдите в базу в текущем Chrome.")
        if len(pages) != 1:
            raise OneCUnavailableError(f"Для сверки откройте только один рабочий сеанс {base}.")
        page = pages[0]
        self._require_contract_restore(page, base=base)
        native = {}
        if self._use_native_contract_pager:
            native = {
                "native_turn": self._native_contract_turn, "native_format": self._native_contract_format,
                "native_caption": self._native_contract_caption,
            }
        lease = preserve_contract_form(page, base=base, url=f"https://one-c.example.invalid:8443/{base}/ru/", **native)
        journal_error: ContractJournalError | None = None
        try:
            if temporary_driver_filters and with_drivers:
                lease.allow_temporary_driver_filters = True
            collection = (collect_contract_base(page, base, with_drivers=True)
                          if with_drivers else collect_contract_base(page, base))
            with closing(collection) as steps:
                while True:
                    lease.before_step()
                    try:
                        next(steps)
                    except StopIteration as finished:
                        lease.after_step()
                        return finished.value
                    lease.after_step()
                    yield
        except Exception as error:
            if isinstance(error, ContractJournalError):
                journal_error = error
            logger.info("1C contract collection failed for %s (%s)", base, _contract_failure_site(error))
            if error.__suppress_context__ and error.__context__ is not None:
                logger.info("1C contract collection underlying failure for %s (%s)",
                            base, _contract_failure_site(error.__context__))
            raise
        finally:
            restore_started = time.monotonic()
            try:
                lease.restore()
                lease.verify_origin()
            except Exception as error:
                self._contract_restore_pending[base] = (page, lease)
                logger.info("1C original form restoration failed for %s (%s)", base, _contract_failure_site(error))
                if getattr(lease, "driver_filters_pending", False):
                    raise OneCUnavailableError(
                        f"{base}: не подтверждён возврат отборов водителей. Проверьте их перед закрытием формы."
                    ) from journal_error
                raise OneCUnavailableError(f"Верните исходную форму {base} и повторите запрос.") from journal_error
            finally:
                logger.info("Contract pilot %s: restore elapsed_s=%.3f verified=%s", base,
                            time.monotonic() - restore_started, base not in self._contract_restore_pending)

    def _require_contract_restore(self, page: Page, *, base: str = "Alpha") -> None:
        restore_pending = getattr(self, "_contract_restore_pending", None)
        pending = restore_pending.get(base) if restore_pending is not None else None
        if pending is None:
            return
        prior_page, lease = pending
        if prior_page is not page:
            raise OneCUnavailableError(f"Верните исходную форму {base} и повторите запрос.")
        try:
            lease.verify_restored_origin()
        except Exception:
            raise OneCUnavailableError(f"Верните исходную форму {base} и повторите запрос.") from None
        del restore_pending[base]

    def _page_and_form(self):
        page = self._page()
        forms = []
        for frame in page.frames:
            if not self.launcher.allowed_url(frame.url):
                continue
            meta = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
            prefix = meta.get("form_prefix") if isinstance(meta, dict) else None
            if isinstance(prefix, str) and re.fullmatch(r"form\d+", prefix):
                forms.append((frame, prefix))
        if len(forms) != 1:
            error = OneCReadError if forms else _OrderFormLoading
            raise error("Откройте один заказ-наряд в 1С и закройте всплывающие окна.")
        return page, *forms[0]

    def _history_material_sections(self, frame, prefix):
        kinds = ("materials", "customer_materials", "sto_materials", "sto_on_customer_grid")
        probes = {kind: frame.evaluate(_TAB_TARGET, {"prefix": prefix, "label": _TAB_LABELS[kind],
                                                     "pageName": _TAB_PAGES[kind], "probe": True})
                  for kind in kinds}
        if all(p == "fallback" for p in probes.values()):
            return ("materials",)
        if all(isinstance(p, dict) for p in probes.values()):
            groups = tuple(kind for kind in kinds if probes[kind]["valid"])
            ids = {_TAB_PAGES[kind] for kind in groups}
            labels = {_TAB_LABELS[kind] for kind in groups}
            # Both known configurations use the same two page IDs and grids, but
            # can exchange the customer and workshop captions. Account for every
            # observed ID and caption exactly once before opening any material tab.
            if groups and len(groups) == len(ids) == len(labels) and all(
                p["ids"] == int(_TAB_PAGES[kind] in ids) and p["captions"] == int(_TAB_LABELS[kind] in labels)
                for kind, p in probes.items()
            ):
                return groups
        raise OneCReadError("Не удалось однозначно определить вкладки материалов выбранного заказа.")

    def _tab(self, page, frame, prefix: str, label: str, kind: str, cancelled: threading.Event,
             *, required_fields=None) -> None:
        if _TAB_LABELS.get(kind) != label:
            raise OneCReadError("Эта команда не относится к чтению вкладок заказ-наряда.")
        if cancelled.is_set():
            raise OneCReadError("Проверка 1С отменена. Повторите её из карточки черновика.")
        request = {"prefix": prefix, "label": label, "pageName": _TAB_PAGES[kind]}
        if kind in ("customer_materials", "sto_materials", "sto_on_customer_grid"):
            request["nativeOnly"] = True
        result = frame.evaluate_handle(_TAB_TARGET, request)
        try:
            target = result.as_element()
            if target is None:
                if result.json_value() == "form":
                    raise OneCReadError("Не удалось определить форму заказ-наряда 1С.")
                raise OneCReadError("Не удалось найти нужную вкладку документа. Откройте обычную форму заказ-наряда.")
            target.click(timeout=5000)
        finally:
            result.dispose()
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline and not cancelled.is_set():
            self.launcher.collect_report(page)
            meta = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
            if not isinstance(meta, dict) or meta.get("form_prefix") != prefix:
                raise OneCReadError("Форма 1С изменилась. Откройте нужный заказ-наряд и повторите проверку.")
            if kind == "general":
                fields = self.document.REQUIRED_FIELDS if required_fields is None else required_fields
                ready = fields.issubset(meta.get("general", {}))
            else:
                suffix = _GRID_ROOTS[kind]
                target = frame.locator(f'[id="{prefix}_{suffix}"]:visible')
                ready = target.count() == 1
            if ready:
                return
            page.wait_for_timeout(100)
        raise OneCReadError("Вкладка 1С не загрузилась вовремя. Дождитесь загрузки и повторите проверку.")

    def _read_section(self, page, frame, prefix, session, directory, kind, cancelled) -> Path:
        label = _TAB_LABELS[kind]
        self._tab(page, frame, prefix, label, kind, cancelled, required_fields=session.required_fields)
        deadline = time.monotonic() + 5
        while not cancelled.is_set():
            try:
                return session.save_current(page, directory, self.launcher.collect_report,
                                            self.launcher.allowed_url, expected_section=kind)
            except self.document.SectionLoading:
                if time.monotonic() >= deadline:
                    raise
                page.wait_for_timeout(150)
        raise OneCReadError("Проверка 1С отменена. Повторите её из карточки черновика.")

    def _export_options(self):
        if not self._use_native_contract_pager:
            return {}
        return {"native_format": self._native_contract_format, "native_caption": self._native_contract_caption}

    def fleet_vehicles(self, cancelled: threading.Event) -> tuple[FleetVehicle, ...]:
        from zakaz.one_c_fleet import fleet_vehicles

        return fleet_vehicles(self._page(), self.launcher, cancelled, **self._export_options())

    def current_fleet_vehicles(
        self, cancelled: threading.Event, *, base: str = "Alpha", prefer_excel: bool = False,
        evidence: FleetReadEvidence | None = None,
    ) -> tuple[FleetVehicle, ...]:
        from zakaz.one_c_fleet import fleet_vehicles

        if base == "Alpha":
            page = self._page()
        else:
            page = _auxiliary_fleet_page(self.context, base, cancelled, evidence)
            try:
                self._require_contract_restore(page, base=base)
            except OneCUnavailableError:
                raise FleetSessionUnavailable(base, "restore_required") from None
        source = _FleetReadScope(page, base, self.launcher.login_url)
        if base != "Alpha":
            source.collect_report(page)
            if cancelled.is_set():
                raise OneCBackgroundDeferred("Фоновое чтение справочника отменено.")
        return fleet_vehicles(page, source, cancelled, current=True, background=True,
                              prefer_excel=prefer_excel, evidence=evidence, **self._export_options())

    def pick_catalog(self, cancelled: threading.Event, *, kind: CatalogKind):
        from .one_c_pick_catalog import read_pick_catalog

        page = self._page()
        scope = _FleetReadScope(page, "Alpha", self.launcher.login_url)
        return read_pick_catalog(page, scope, cancelled, kind=kind, **self._export_options())

    def export_drivematics(self, cancelled: threading.Event) -> tuple[str, bytes]:
        from zakaz.drivematics_browser import CARS_URL, DrivematicsExportError, export_cars_xlsx

        if cancelled.is_set():
            raise OneCReadError("Выгрузка Драйвматики отменена.")
        self._open_drivematics_cars(CARS_URL)
        if cancelled.is_set():
            raise OneCReadError("Выгрузка Драйвматики отменена.")
        try:
            return export_cars_xlsx(self.context)
        except DrivematicsExportError as error:
            raise OneCReadError(str(error)) from None

    def _open_drivematics_cars(self, cars_url: str) -> None:
        pages = [page for page in self.context.pages if not page.is_closed()]
        if any(page.url == cars_url for page in pages):
            return

        cars = urlsplit(cars_url)
        drivematics_open = False
        login_open = False
        login_hosts = {"passport.yandex.ru", "id.yandex.ru"}
        for page in pages:
            address = urlsplit(page.url)
            if address.scheme == cars.scheme and address.netloc == cars.netloc:
                drivematics_open = True
            elif address.scheme == "https" and address.netloc in login_hosts:
                login_open = True

        if drivematics_open:
            raise OneCReadError("Откройте раздел «Машины» в существующей вкладке Драйвматики и повторите выгрузку.")
        if login_open:
            raise OneCReadError("Завершите вход в Драйвматику в открытом браузере и повторите выгрузку.")

        page = self._drivematics_page
        if page not in pages or page.url != "about:blank":
            page = self.context.new_page()
        self._drivematics_page = page
        page.goto(cars_url, wait_until="domcontentloaded", timeout=15000)
        address = urlsplit(page.url)
        if address.scheme == "https" and address.netloc in login_hosts:
            raise OneCReadError("Завершите вход в Драйвматику в открытом браузере и повторите выгрузку.")

    def preview_fill(self, plan: FillPlan, cancelled: threading.Event) -> FillResult:
        from zakaz.one_c_fill_form import fill_new_form

        if cancelled.is_set():
            raise OneCReadError("Пробное заполнение отменено.")
        return fill_new_form(self, plan, cancelled=cancelled)

    def save_test_order(self, plan: FillPlan, authorize_save: Callable[[], bool], cancelled: threading.Event) -> FillResult:
        from zakaz.one_c_test_save import save_new_test_order

        return save_new_test_order(self, plan, authorize_save=authorize_save, cancelled=cancelled,
                                   close_when_finished=True)

    def recheck_order(self, plan: FillPlan, number: str | None, control: SaveControl, cancelled: threading.Event):
        from zakaz.one_c_recheck import recheck_order

        return recheck_order(self, plan, number, control, cancelled)

    def snapshot_orders_before_save(self, plate: str, cancelled: threading.Event) -> frozenset[str] | None:
        from zakaz.one_c_fill_form import _check_open_orders
        from zakaz.one_c_list import find_orders

        page = self._page()
        _check_open_orders(page, self.launcher)
        if any(frame.locator("#modalSurface:visible").count() for frame in page.frames
               if self.launcher.allowed_url(frame.url)):
            return None
        choices = find_orders(page, self.launcher, plate, cancelled, refresh=True)
        if not choices.complete_for(plate):
            return None
        numbers = frozenset(row.number for row in choices.candidates)
        return numbers if len(numbers) == len(choices.candidates) else None

    @contextmanager
    def open_saved_order_at(self, plate: str, document_date: str, before: frozenset[str],
                            cancelled: threading.Event):
        """Reopen one register row using the exact pre-click timestamp, not a guessed number."""
        from zakaz.one_c_fill_form import _NewForm
        from zakaz.one_c_list import find_orders, open_order

        page = self._page()
        try:
            choices = find_orders(page, self.launcher, plate, cancelled, refresh=True)
        except OneCReadError as exc:
            raise SaveRegisterError("fresh_register", "Не удалось обновить журнал заказов 1С.") from exc
        if not choices.complete_for(plate):
            raise SaveRegisterError("fresh_register", "Свежий журнал не подтвердил полный список заказов по госномеру.")
        timestamp = datetime.strptime(document_date, "%d.%m.%Y %H:%M:%S")
        matches = [row for row in choices.candidates if " " in row.date and row.sort_key()[0] == timestamp]
        day = document_date.split()[0]
        if (len(matches) != 1 or matches[0].number in before
                or any(row.date == day for row in choices.candidates)
                or sum(row.number == matches[0].number for row in choices.candidates) != 1):
            raise SaveRegisterError(
                "register_candidate", "Журнал 1С не подтвердил единственный новый заказ с точным временем и госномером.")
        candidate = matches[0]
        with self._background_order_tab(candidate, cancelled):
            try:
                previous = _order_tabs(page, self.launcher)
                open_order(page, self.launcher, candidate, cancelled, expected_choices=choices)
                opened_page, frame, prefix = self._page_and_form()
                raw = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
                heading = self.document._identity(raw, history=True)
            except Exception as exc:
                raise SaveRegisterError("register_identity", "Не удалось подтвердить карточку кандидата из журнала.") from exc
            native = raw.get("native_heading")
            if (opened_page is not page or heading.get("identity_verified") is not True
                    or heading["form_prefix"] != prefix or not isinstance(native, dict)
                    or not candidate.matches_heading(heading["number"], heading["date"])):
                raise SaveRegisterError("register_identity", "Открытая форма не подтверждает строку журнала 1С.")
            root = frame.locator(f'[id="{prefix}_container"]:visible')
            page_id = root.evaluate("el => el.closest('[id^=page]')?.id", timeout=1000)
            tab_id = native.get("tab_id")
            if (not re.fullmatch(r"page\d+", page_id or "")
                    or not re.fullmatch(r"openedCell_cmd_[a-fA-F0-9-]{36}", tab_id or "")
                    or tab_id in previous.get(frame, set())):
                raise SaveRegisterError("register_identity", "Не подтверждена активная вкладка сохранённого заказа.")
            yield _NewForm(page, frame, prefix, tab_id, page_id, cancelled), candidate

    def read_saved_order_fields(
        self, selected: OrderCandidate, vehicle, cancelled: threading.Event, *,
        inspect_card=None, expected_maintenance: bool | None = None,
    ) -> SavedReadback | tuple[SavedReadback, bool]:
        from zakaz.one_c_list import (
            IncompleteOrderNumberResult,
            OrderListNotReady,
            OrderNumberNotVisible,
            find_orders,
            find_single_order_number,
            open_order,
            open_verified_row,
        )

        if cancelled.is_set():
            raise OneCReadError("Повторное чтение сохранённого заказа отменено.")
        with self._background_order_tab(selected, cancelled) as page:
            def guard():
                if cancelled.is_set():
                    raise OneCReadError("Повторное чтение сохранённого заказа отменено.")
                if any(frame.locator("#modalSurface:visible").count() for frame in page.frames
                       if self.launcher.allowed_url(frame.url)):
                    raise OneCReadError("1С открыла дополнительное окно перед повторным чтением.")

            def lookup_number():
                # Retry only a read of the same, already assigned number. Do not retry
                # a row click, ambiguous result, changed vehicle, or any Save command.
                transient = (OrderNumberNotVisible, IncompleteOrderNumberResult, OrderListNotReady, TimeoutError)
                for attempt, delay_ms in enumerate((0, 600, 1500)):
                    guard()
                    if attempt:
                        page.wait_for_timeout(delay_ms)
                        guard()
                        if self._page() is not page or _order_tabs(page, self.launcher) != previous:
                            raise OneCReadError("Перед повторным поиском изменились вкладки 1С.")
                    try:
                        if not attempt and inspect_card is None:
                            return find_single_order_number(page, self.launcher, selected, cancelled)
                        return find_single_order_number(page, self.launcher, selected, cancelled, refresh=True)
                    except Exception as exc:
                        # Playwright is optional, with its own TimeoutError type.
                        retry = isinstance(exc, transient) or type(exc).__name__ == "TimeoutError"
                        if not retry or attempt == 2 or cancelled.is_set():
                            raise
                        logger.info("1C saved order register lookup deferred (attempt=%d, reason=%s)",
                                    attempt + 1, type(exc).__name__)

            def open_selected():
                guard()
                if re.fullmatch(r"[0-9]{11}", selected.number) and " " in selected.date:
                    field, chunk, index = lookup_number()
                    guard()
                    open_verified_row(page, self.launcher, field, selected.number, chunk, index, cancelled)
                    return
                choices = find_orders(page, self.launcher, selected.plate, cancelled, refresh=True)
                matches = [row for row in choices.candidates if selected.matches_heading(row.number, row.date)]
                if not choices.complete_for(selected.plate) or len(matches) != 1:
                    raise OneCReadError("Не подтверждена единственная строка записанного заказа в журнале 1С.")
                open_order(page, self.launcher, matches[0], cancelled, expected_choices=choices)

            def wait_for_card(read):
                # Once the row was activated, only wait for the renderer. A second
                # lookup could open another card while this one is still loading.
                for poll in range(11):
                    guard()
                    try:
                        return read()
                    except _OrderFormLoading:
                        if poll == 10 or self._page() is not page:
                            raise
                        page.wait_for_timeout(250)

            previous = _order_tabs(page, self.launcher)
            open_selected()
            if inspect_card is not None:
                # Never repeat a callback that can make a change. Only poll the opening form.
                opened = wait_for_card(self._page_and_form)
                guard()
                return inspect_card(page, opened, previous)
            if wait_for_card(lambda: self._close_reactivated_saved_order(selected, cancelled)):
                previous = _order_tabs(page, self.launcher)
                open_selected()
            return wait_for_card(lambda: self._vehicle_order_form(
                page, selected, cancelled, saved_vehicle=vehicle, previous_tabs=previous,
                expected_maintenance=expected_maintenance,
            ))

    def order_register(self, cancelled: threading.Event) -> tuple[OrderCandidate, ...]:
        from zakaz.one_c_register import order_register

        return order_register(self._page(), self.launcher, cancelled, include_unindexed=True, **self._export_options())

    def verify_register_order(self, order: OrderCandidate, cancelled: threading.Event) -> bool:
        from zakaz.one_c_list import OrderNumberNotVisible, find_single_order_number

        if cancelled.is_set():
            raise OneCReadError("Проверка заказ-наряда в журнале отменена.")
        page = self._page()
        try:
            find_single_order_number(page, self.launcher, order, cancelled, refresh=True)
        except OrderNumberNotVisible:
            return False
        return True

    def search_plates(self, query: str, cancelled: threading.Event) -> tuple[str, ...]:
        from zakaz.one_c_list import find_plates

        matches = set()
        for value in find_plates(self._page(), self.launcher, query, cancelled):
            plate = validated_plate(value)
            if not plate or not plate_matches_query(plate, query):
                raise OneCReadError("Не удалось подтвердить номера машин из списка 1С. Повторите поиск.")
            matches.add(plate)
        return tuple(sorted(matches))

    def require_saved_pdf_browser_idle(self) -> None:
        from zakaz.one_c_fill_form import _check_open_orders

        page = self._page()
        if any(frame.locator("#modalSurface:visible").count() for frame in page.frames
               if self.launcher.allowed_url(frame.url)):
            raise OneCSavedPdfWaiting("Во вкладке 1С открыто дополнительное окно.")
        try:
            _check_open_orders(page, self.launcher)
        except OneCReadError as error:
            raise OneCSavedPdfWaiting(str(error)) from None

    def read_history(self, plate: str, selected: OrderCandidate | None,
                     cancelled: threading.Event, *, for_pdf: bool = False,
                     refresh: bool = False, saved_order: bool = False,
                     prefetch: _PrefetchPdfDiagnostics | None = None) -> OneCSnapshot | tuple[OrderCandidate, ...]:
        from zakaz.one_c_list import find_orders, open_order

        if prefetch is not None:
            prefetch.stage = "order_search"
        if cancelled.is_set():
            raise OneCReadError("Поиск в 1С отменён. Повторите запрос истории.")
        page = self._page()
        if prefetch is not None:
            choices = find_orders(page, self.launcher, plate, cancelled, refresh=refresh, wait_for_ready=True,
                                  visible_only=self._prefetch_return_unconfirmed)
        else:
            choices = (find_orders(page, self.launcher, plate, cancelled, refresh=True) if refresh
                       else find_orders(page, self.launcher, plate, cancelled))
        if prefetch is not None:
            prefetch.stage = "order_list_check"
        if not choices.complete_for(plate):
            raise OneCReadError("Не удалось прочитать полный список заказ-нарядов этой машины. Повторите запрос истории.")
        if prefetch is not None:
            self._prefetch_return_unconfirmed = False
        if selected is None:
            return tuple(sorted(choices.candidates, key=OrderCandidate.sort_key, reverse=True))
        if selected not in choices.candidates:
            raise OneCReadError("Выбранная строка списка изменилась. Запросите историю заново.")
        if cancelled.is_set():
            raise OneCReadError("Поиск в 1С отменён. Повторите запрос истории.")
        if prefetch is not None:
            prefetch.stage = "order_open"
        if prefetch is not None:
            open_order(page, self.launcher, selected, cancelled, expected_choices=choices, prefetch=prefetch)
        else:
            open_order(page, self.launcher, selected, cancelled, expected_choices=choices)
        if saved_order and self._close_reactivated_saved_order(selected, cancelled):
            open_order(page, self.launcher, selected, cancelled, expected_choices=choices)
        if prefetch is not None:
            prefetch.stage = "order_read"
        return self.read_current(plate, cancelled, expected=selected, for_pdf=for_pdf)

    def order_vehicle(self, plate: str, cancelled: threading.Event) -> FleetVehicle:
        from zakaz.one_c_order_vehicle import read_order_vehicle

        return read_order_vehicle(self, plate, cancelled)

    def _close_reactivated_saved_order(self, selected: OrderCandidate, cancelled: threading.Event) -> bool:
        if cancelled.is_set():
            return False
        page, frame, prefix = self._page_and_form()
        metadata = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
        if metadata.get("form_prefix") != prefix or metadata.get("native_heading") != "conflict":
            return False
        vehicle = metadata.get("general", {}).get("vehicle", "")
        matched = _DISPLAY_PLATE.match(vehicle)
        if not matched or normalize_plate(matched[1]) != selected.plate:
            return False
        date = selected.sort_key()[0].strftime("%d.%m.%Y" if " " not in selected.date else "%d.%m.%Y %H:%M:%S")
        parameters = {"prefix": prefix, "number": selected.number, "date": date, "vehicle": vehicle, "ownerId": None}
        tab_id = frame.evaluate(_CLOSE_OWNED_SAVED_TAB, parameters)
        if not tab_id:
            return False
        owner = frame.locator(f'#openedCell_cont #{tab_id}.openedItem.select[title="Заказ-наряд (создание)"]:visible')
        try:
            if not owner.locator(":scope > .ico.iHoverRound.openedClose").is_visible():
                owner.hover(timeout=2000)
            if cancelled.is_set() or page.is_closed() or not self.launcher.allowed_url(frame.url):
                return False
            if frame.evaluate(_CLOSE_OWNED_SAVED_TAB, {**parameters, "ownerId": tab_id}) != tab_id:
                return False
            frame.locator(f'#openedCell_cont [id="{tab_id}"]').wait_for(state="detached", timeout=3000)
        except Exception as error:
            raise OneCReadError("Не удалось закрыть прежнюю вкладку записанного заказа для повторного чтения.") from error
        return True

    def prefetch_history_order(self, plate: str, selected: OrderCandidate | None,
                               cancelled: threading.Event) -> HistoryOrderDocument:
        diagnostics = _PrefetchPdfDiagnostics()
        try:
            with self._background_order_tab(selected, cancelled, prefetch=diagnostics):
                return self.read_history_order_with_pdf(plate, selected, cancelled, prefetch=diagnostics)
        except Exception as error:
            substage = getattr(error, "order_search_stage", None)
            if substage is not None:
                logger.info("1C prefetch PDF search substage %s (%s)", substage, type(error).__name__)
            logger.info("1C prefetch PDF failed at %s (%s)", diagnostics.stage, type(error).__name__)
            raise

    def check_order_vehicle(self, plate: str, selected: OrderCandidate | None,
                            cancelled: threading.Event) -> OneCSnapshot:
        from zakaz.one_c_list import find_orders, open_order

        if selected is None or selected.plate != plate or not re.search(r" [0-9]{1,2}:[0-9]{2}:[0-9]{2}\Z", selected.date):
            raise OneCReadError("Выберите заказ-наряд с полным номером и временем.")
        stage = "list"
        try:
            with self._background_order_tab(selected, cancelled) as page:
                try:
                    choices = find_orders(page, self.launcher, plate, cancelled)
                    if not choices.complete:
                        raise OneCReadError("Список заказов машины прочитан не полностью.")
                except OneCUnavailableError:
                    raise
                except Exception as error:
                    # The optional Playwright package has its own TimeoutError class.
                    if (cancelled.is_set() or not re.fullmatch(r"[0-9]{11}", selected.number)
                            or not (isinstance(error, OneCReadError) or type(error).__name__ == "TimeoutError")):
                        raise
                    from zakaz.one_c_list import find_single_order_number, open_verified_row

                    stage = "number_search"
                    field, chunk, index = find_single_order_number(page, self.launcher, selected, cancelled)
                    stage = "number_open"
                    open_verified_row(page, self.launcher, field, selected.number, chunk, index, cancelled)
                else:
                    matches = [row for row in choices.candidates if row.plate == plate
                               and selected.matches_heading(row.number, row.date)]
                    if not choices.complete_for(plate) or len(matches) != 1:
                        raise OneCReadError("Не удалось однозначно определить строку заказа.")
                    live = matches[0]
                    if selected.mileage is not None and live.mileage not in (None, selected.mileage):
                        raise OneCReadError("Пробег строки заказа изменился.")
                    stage = "open"
                    open_order(page, self.launcher, live, cancelled, expected_choices=choices)
                stage = "form"
                return self._vehicle_order_form(page, selected, cancelled)
        except OneCUnavailableError:
            raise
        except Exception as exc:
            logger.info("1C vehicle check failed at %s (%s)", stage, type(exc).__name__)
            raise OrderVehicleReadError(stage, exc) from None

    def _vehicle_order_form(self, page, order, cancelled, *, saved_vehicle=None, previous_tabs=None,
                            expected_maintenance: bool | None = None):
        active_page, frame, prefix = self._page_and_form()
        if active_page is not page:
            raise OneCReadError("Открылась другая страница 1С.")

        def capture():
            raw = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
            heading = self.document._identity(raw, history=True)
            if (heading["form_prefix"] != prefix or heading.get("identity_verified") is not True
                    or (saved_vehicle is not None and heading.get("identity_method") != "native_active_heading")
                    or not order.matches_heading(heading["number"], heading["date"])):
                raise OneCReadError("Не подтверждён заголовок выбранного заказа.")
            return (raw.get("native_heading") or {}).get("tab_id"), raw["general"]

        needed = {"vehicle", "mileage"} if order.mileage is not None else {"vehicle"}
        if saved_vehicle is not None:
            needed |= {"mileage", "model", "status"}
        tab_id, fields = capture()
        if previous_tabs is not None and (not re.fullmatch(r"openedCell_cmd_[a-fA-F0-9-]{36}", tab_id or "")
                                         or tab_id in previous_tabs.get(frame, set())):
            raise OneCReadError("Не подтверждено повторное открытие сохранённого заказа.")
        if not needed <= fields.keys():
            self._tab(page, frame, prefix, _TAB_LABELS["general"], "general", cancelled, required_fields=needed)
            new_id, fields = capture()
            if new_id != tab_id:
                raise OneCReadError("Изменилась вкладка выбранного заказа.")
        if cancelled.is_set() or self._page_and_form() != (page, frame, prefix):
            raise OneCReadError("Форма выбранного заказа недоступна.")
        final_id, final = capture()
        if final_id != tab_id or any(fields.get(k) != final.get(k) for k in needed):
            raise OneCReadError("Реквизиты открытого заказа изменились во время чтения.")
        vehicle = final.get("vehicle")
        if saved_vehicle is not None:
            from zakaz.one_c_fill_form import _vehicle_presentation
            from zakaz.one_c_fill_maintenance import maintenance_marks_match

            if (_vehicle_presentation(vehicle or "") != saved_vehicle.presentation
                    or normalize_vehicle_model(final.get("model")) != saved_vehicle.model):
                raise OneCReadError("Транспортное средство записанного заказа изменилось.")
            if expected_maintenance is not None and not maintenance_marks_match(frame, prefix, expected_maintenance):
                raise OneCReadError("В повторно открытом заказ-наряде не совпали отметки ТО.")
            return SavedReadback(observed_mileage(final.get("mileage")), final.get("status", "").strip() or None)
        else:
            mileage = snapshot_mileage(final.get("mileage")) if order.mileage is not None else None
            if not vehicle_display_certificate(order.plate, vehicle) or (order.mileage is not None and mileage != order.mileage):
                raise OneCReadError("Реквизиты машины не соответствуют заказу.")
        return OneCSnapshot(document=SnapshotDocument(number=order.number, date=order.date),
                            vehicle_display=vehicle, plate=order.plate, mileage=mileage, source_identity_verified=True)

    @contextmanager
    def _background_order_tab(self, selected: OrderCandidate | None, cancelled: threading.Event,
                              *, prefetch: _PrefetchPdfDiagnostics | None = None):
        if selected is None or cancelled.is_set():
            raise OneCReadError("Фоновое получение заказ-наряда отменено.")
        page = self._page()
        previous = _order_tabs(page, self.launcher)
        clean_up = True
        try:
            yield page
        except Exception:
            # A failed search or list check has not tried to open a document.
            clean_up = prefetch is None or prefetch.stage in {"order_open", "order_read", "print"}
            raise
        finally:
            scope = prefetch.return_scope if prefetch is not None else None
            if scope is not None:
                self._prefetch_return_unconfirmed = True
            if clean_up:
                try:
                    active_page, frame, _ = self._page_and_form()
                    if active_page is page and frame in previous and self.launcher.allowed_url(frame.url):
                        outcome = self._close_prefetched_tab(frame, selected, previous[frame],
                                                             confirmed_close=scope is not None)
                        if scope is not None:
                            if outcome == "closed":
                                from zakaz.one_c_list import _wait_for_prefetch_return

                                outcome = _wait_for_prefetch_return(page, scope, cancelled)
                            self._prefetch_return_unconfirmed = outcome != "ready"
                            if outcome != "ready":
                                logger.info("1C prefetch PDF return not confirmed (%s)", outcome)
                    elif scope is not None:
                        logger.info("1C prefetch PDF return not confirmed (session_changed)")
                except Exception as error:
                    logger.info("1C prefetch tab cleanup unavailable (%s)", type(error).__name__)
            if scope is not None:
                try:
                    scope.dispose()
                except Exception as error:
                    logger.info("1C prefetch list reference unavailable (%s)", type(error).__name__)

    def _close_prefetched_tab(self, frame, selected, previous, *, confirmed_close=False):
        if confirmed_close and frame.locator(
            "#editDropDown:visible, [aria-modal='true']:visible, [role='dialog']:visible, "
            "[id$='_SpreadsheetDocument']:visible"
        ).count():
            return "print_window_blocked"
        if frame.locator("#modalSurface:visible,.toplineBoxTitle[title$=' *']:visible").count():
            return "card_blocked"
        metadata = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
        active = self.document._identity(metadata, history=True)
        if (active["identity_method"] != "native_active_heading"
                or not selected.matches_heading(active["number"], active["date"])):
            return "card_changed"
        native = metadata["native_heading"]
        tab_id = native.get("tab_id")
        if tab_id in previous or not re.fullmatch(r"openedCell_cmd_[a-fA-F0-9-]{36}", tab_id or ""):
            return "card_not_owned"
        # Bind to the exact new, selected tab; switching to another one will invalidate this locator.
        title = json.dumps(native["tab_title"], ensure_ascii=False)
        owner = frame.locator(f"#openedCell_cont #{tab_id}.openedItem.select[title={title}]:visible")
        target = owner.locator(":scope > .ico.iHoverRound.openedClose")
        if target.count() != 1:
            return "card_close_unavailable"
        if not target.is_visible():
            owner.hover(timeout=2000)
        if not target.is_visible():
            return "card_close_unavailable"
        target.click(timeout=2500)
        tab = frame.locator(f"#openedCell_cont #{tab_id}") if confirmed_close else owner
        tab.wait_for(state="hidden", timeout=3000)
        return "closed"

    def read_history_order_with_pdf(self, plate: str, selected: OrderCandidate | None,
                                    cancelled: threading.Event, *, saved_order: bool = False,
                                    prefetch: _PrefetchPdfDiagnostics | None = None) -> HistoryOrderDocument:
        if selected is None:
            raise OneCReadError("Выберите заказ-наряд в истории автомобиля.")
        if saved_order:
            with self._background_order_tab(selected, cancelled):
                return self._read_history_order_pdf(plate, selected, cancelled, saved_order=True)
        return self._read_history_order_pdf(plate, selected, cancelled, saved_order=False, prefetch=prefetch)

    def _read_history_order_pdf(self, plate: str, selected: OrderCandidate, cancelled: threading.Event,
                                *, saved_order: bool,
                                prefetch: _PrefetchPdfDiagnostics | None = None) -> HistoryOrderDocument:
        loading_error = None
        try:
            if prefetch is not None:
                snapshot = self.read_history(plate, selected, cancelled, for_pdf=True, prefetch=prefetch)
            elif saved_order:
                snapshot = self.read_history(plate, selected, cancelled, for_pdf=True, saved_order=True)
            else:
                snapshot = self.read_history(plate, selected, cancelled, for_pdf=True)
        except _HistoryTablesLoading as error:
            snapshot = error.snapshot
            loading_error = str(error)
        if not isinstance(snapshot, OneCSnapshot):
            raise OneCReadError("Не удалось прочитать выбранный заказ-наряд. Повторите запрос истории.")
        if cancelled.is_set():
            raise OneCReadError("Поиск в 1С отменён. Повторите запрос истории.")
        if prefetch is not None:
            prefetch.stage = "print"
        print_error = None
        try:
            from zakaz.one_c_pdf import export_history_pdf

            pdf = export_history_pdf(self, selected, cancelled)
        except Exception as error:
            print_error = type(error).__name__
            if prefetch is None:
                logger.info("1C history PDF export failed (%s)", print_error)
            pdf = None
        if prefetch is not None and pdf is None:
            logger.info("1C prefetch PDF failed at %s (%s)", prefetch.stage, print_error or "no_pdf")
        if cancelled.is_set():
            raise OneCReadError("Поиск в 1С отменён. Повторите запрос истории.")
        if loading_error and not pdf:
            raise OneCReadError(loading_error)
        return HistoryOrderDocument(snapshot, pdf)

    def read_current(self, plate: str, cancelled: threading.Event, *,
                     expected: OrderCandidate | None = None, for_pdf: bool = False) -> OneCSnapshot:
        stage = "выбор документа"
        try:
            page, frame, prefix = self._page_and_form()
            metadata = frame.evaluate(self.document.DOCUMENT_READ_SCRIPT)
            if expected is not None:
                heading = self.document._identity(metadata, history=True)
                if not expected.matches_heading(heading["number"], heading["date"]):
                    raise OneCReadError("Открылась другая карточка 1С. Вернитесь в список и повторите поиск.")
            groups = self._history_material_sections(frame, prefix) if expected is not None else ("materials",)
            session = self.document.DocumentReadSession(metadata, history=expected is not None, material_sections=groups)
            with tempfile.TemporaryDirectory(prefix="zakaz-one-c-") as directory:
                stage = _TAB_LABELS["general"]
                path = self._read_section(page, frame, prefix, session, Path(directory), "general", cancelled)
                partial = json.loads(path.read_text(encoding="utf-8"))
                display = partial.get("sections", {}).get("general", {}).get("fields", {}).get("vehicle", "")
                matched = _DISPLAY_PLATE.match(display) if isinstance(display, str) else None
                if matched is None or normalize_plate(matched[1]) != plate:
                    raise OneCReadError("В 1С открыта другая машина. Откройте заказ-наряд автомобиля из черновика и повторите проверку.")
                loading = {}
                sections = ("works", *groups)
                for position, kind in enumerate(sections):
                    stage = _TAB_LABELS[kind]
                    try:
                        path = self._read_section(page, frame, prefix, session, Path(directory), kind, cancelled)
                    except self.document.SectionLoading as error:
                        if not (expected is not None and heading.get("identity_verified") is True
                                and partial["document"].get("identity_verified") is True):
                            raise
                        loading[kind] = f"Сверка остановлена на этапе «{stage}». {error.bot_message}"
                        if not for_pdf:
                            # The ordinary read still stops at the first unavailable table. Preserve only
                            # the verified vehicle identity in its exception; no print or extra tab reads.
                            loading.update(dict.fromkeys(sections[position + 1:], loading[kind]))
                            break
                stage = "проверка прочитанных данных"
                if expected is not None and groups != self._history_material_sections(frame, prefix):
                    raise OneCReadError("Набор вкладок материалов изменился. Запросите историю заново.")
                snapshot = load_one_c_snapshot(path, history=expected is not None, loading_tables=frozenset(loading))
                if expected and not expected.matches_snapshot(snapshot):
                    raise OneCReadError("Данные открытого заказа отличаются от выбранной строки. Повторите поиск из списка.")
                if loading:
                    if self._page_and_form() != (page, frame, prefix):
                        raise OneCReadError("Форма заказ-наряда изменилась. Повторите запрос истории.")
                    active = self.document._identity(frame.evaluate(self.document.DOCUMENT_READ_SCRIPT), history=True)
                    if (active.get("identity_verified") is not True or active.get("form_prefix") != prefix
                            or active["number"] != snapshot.document.number
                            or active["date"] != snapshot.document.date):
                        raise OneCReadError("Данные открытого заказа отличаются от выбранной строки. Повторите поиск из списка.")
                    raise _HistoryTablesLoading(next(iter(loading.values())), snapshot)
                return snapshot
        except OneCReadError:
            raise
        except self.document.DocumentReadBlocked as error:
            logger.info("1C read blocked at %s (%s)", stage, type(error).__name__)
            raise OneCReadError(f"Сверка остановлена на этапе «{stage}». {error.bot_message}") from None
        except Exception as error:
            logger.info("1C read failed at %s (%s)", stage, type(error).__name__)
            raise OneCReadError(f"Не удалось прочитать заказ-наряд на этапе «{stage}». Проверьте открытую форму и повторите сверку.") from None

    def close(self) -> None:
        try:
            if self.context is not None:
                self.context.close()
        finally:
            if self.playwright is not None:
                self.playwright.stop()


class _BetaOrderLauncher:
    """Use the Beta session with the existing form and list readers."""

    def __init__(self, url: str, launcher):
        self._origin = urlsplit(url)
        self._control_script = launcher.CONTROL_SCRIPT
        self.login_url = launcher.login_url

    def allowed_url(self, url: str) -> bool:
        try:
            address = urlsplit(url)
            path = unquote(address.path)
        except ValueError:
            return False
        return (address.scheme == self._origin.scheme
                and address.netloc.lower() == self._origin.netloc.lower()
                and address.path.casefold().startswith("/beta/")
                and address.path.count("/") == path.count("/")
                and "\\" not in path and not {".", ".."}.intersection(path.split("/")))

    def collect_report(self, page: Page) -> None:
        from zakaz.contract_check_browser import contract_tab_signed_in

        unavailable = "Войдите в Beta в открытом Chrome и откройте нужный заказ-наряд."
        if not self.allowed_url(page.url) or not contract_tab_signed_in(page, base="Beta"):
            raise OneCUnavailableError(unavailable)
        readable = False
        for frame in page.frames:
            if not self.allowed_url(frame.url):
                continue
            if self.login_url(frame.url):
                raise OneCUnavailableError(unavailable)
            result = frame.evaluate(self._control_script)
            if result.get("authentication"):
                raise OneCUnavailableError(unavailable)
            readable |= bool(result.get("controls") or result.get("layout") or result.get("columns"))
        if not readable or not contract_tab_signed_in(page, base="Beta"):
            raise OneCUnavailableError(unavailable)


class _BetaOrderSession(_BrowserSession):
    base = "Beta"

    def __init__(self, parent: _BrowserSession):
        super().__init__(parent.profile_dir, parent.helpers_dir, parent.url)
        self.parent = parent
        self.context, self.document = parent.context, parent.document
        self._selected_page: Page | None = None

    @contextmanager
    def select_page(self, cancelled: threading.Event, unavailable):
        from zakaz.contract_check_browser import contract_tab_signed_in

        pages = [page for page in self.context.pages if contract_tab_signed_in(page, base=self.base)]
        if len(pages) != 1:
            raise unavailable("Откройте один авторизованный сеанс Beta в текущем Chrome.")
        if cancelled.is_set():
            raise unavailable("Запрос в 1С отменён до открытия формы.")
        page = pages[0]
        try:
            self.parent._require_contract_restore(page, base=self.base)
        except OneCUnavailableError as error:
            raise unavailable(str(error)) from None
        self.launcher = _BetaOrderLauncher(self.parent.url, self.parent.launcher)
        self._selected_page = page
        try:
            held = getattr(self, "_held_mileage_form", None)
            if held is not None:
                if held.form.page is not page or not self.launcher.allowed_url(held.form.frame.url):
                    raise unavailable("Откройте исходную форму заказа Beta, которая ожидает уточнения пробега.")
                self._page()
            yield
        finally:
            self._selected_page = None

    def _page(self):
        page = self._selected_page
        if page is None:
            raise OneCUnavailableError("Запрос по заказ-наряду Beta не выбрал вкладку браузера.")
        self.launcher.collect_report(page)
        return page
