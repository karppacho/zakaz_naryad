"""Read the current Beta/Gamma order list on the existing worker thread.

No session creation, foreground selection, write commands or Alpha fallback.
Start from an empty native home or an already open, unfiltered first page.
"""

from __future__ import annotations

import re
import threading
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from zakaz.base_export import ExportError, ExportStore, OrderKey, PdfJob, Period, RegisterSnapshot
from zakaz.base_export_forms import (
    PrintedOrder,
    RegisterDocument,
    Tab,
    _recent_span,
    fetch_pdf,
    refresh_register,
)
from zakaz.contract_check_browser import (
    _NATIVE_HOME,
    _address_matches,
    contract_tab_signed_in,
)
from zakaz.one_c_list import (
    _BLOCKED,
    _SEARCH,
    _check_cancelled,
    _list_field,
    _scan,
    find_single_order_number,
    open_verified_row,
)
from zakaz.one_c_pdf import export_history_pdf
from zakaz.one_c_register import (
    _clear_bot_search,
    _parse_register,
    _read_source,
    export_order_journal,
)
from zakaz.one_c_worker import _BrowserSession, _FleetReadScope, _order_tabs, _OrderFormLoading

_SELECTED = "#openedCell_cont .openedItem.dots.select:visible"
_TAB_ID = re.compile(r"openedCell_cmd_[a-fA-F0-9-]{36}")
_DIRTY = '.toplineBoxTitle[title$=" *"]:visible, #openedCell_cont .openedItem[title$=" *"]'

# The 1C menu can redraw or remain under an overlay after its text appears.
# Retain the first exact node, not its index among all visible menu items.
_HOME_MENU = r"""home => {
    const visible = el => el.isConnected && el.getClientRects().length &&
        getComputedStyle(el).visibility === 'visible';
    const shown = selector => [...document.querySelectorAll(selector)].filter(visible);
    const clean = s => (s || '').replace(/\s+/g, ' ').trim();
    const names = ['Автосервис', 'Заказ-наряд'];
    const selectors = ['#themesCellLimiter .themeBox .themeBoxName', '.functionItem > .functionItemBox'];
    const matches = i => shown(selectors[i]).filter(el => clean(el.innerText) === names[i]);
    let interrupted = false, bound = null, step = 0;
    const notice = e => { if (e.isTrusted) interrupted = true; };
    const events = ['pointerdown', 'keydown', 'beforeinput', 'change', 'wheel'];
    for (const event of events) document.addEventListener(event, notice, true);
    const safe = () => !interrupted && visible(home) && home.classList.contains('select') &&
        document.getElementById('openedCell_cmd_HOME') === home &&
        !document.querySelector('#openedCell_cont .openedItem:not(#openedCell_cmd_HOME)') &&
        !shown('#modalSurface,#authWindow,#editDropDown,[aria-modal=true],[role=dialog],' +
            'input[type=password], input:focus, textarea:focus, [contenteditable=true]:focus').length;
    return {
        advance: () => {
            if (step > 1 || !safe()) return 'blocked';
            const targets = matches(step);
            if (!bound && !targets.length) return 'loading';
            bound ??= targets[0];
            const current = () => {
                const list = matches(step);
                return safe() && list.length === 1 && list[0] === bound &&
                    !bound.closest(':disabled,[aria-disabled=true],.disabled,[inert],a[href],label') &&
                    !(bound instanceof HTMLButtonElement && bound.form && bound.type === 'submit');
            };
            if (!current() || (!step && matches(1).length)) return 'blocked';
            bound.scrollIntoView({block:'nearest',inline:'nearest',behavior:'instant'});
            const r = bound.getBoundingClientRect();
            const x = r.left + r.width / 2, y = r.top + r.height / 2;
            const hit = document.elementFromPoint(x, y);
            if (!hit || !bound.contains(hit)) return 'covered';
            const nested = hit.closest('button,input,select,a[href],[role=button]');
            if (nested && nested !== bound && bound.contains(nested)) return 'blocked';
            const opts = {view:window, bubbles:true, cancelable:true, composed:true,
                clientX:x, clientY:y, button:0, detail:1};
            for (const [type, buttons] of [['pointerdown',1],['mousedown',1],['pointerup',0],
                ['mouseup',0],['click',0]]) {
                // Some builds act on press. Stop as soon as the target changes.
                if (!current() || !bound.contains(hit) || document.elementFromPoint(x, y) !== hit) break;
                hit.dispatchEvent(type.startsWith('pointer')
                    ? new PointerEvent(type, {...opts, buttons, pointerId:1, pointerType:'mouse', isPrimary:true})
                    : new MouseEvent(type, {...opts, buttons}));
            }
            bound = null;
            return ++step === 1 ? 'menu' : 'sent';
        },
        dispose: () => { for (const event of events) document.removeEventListener(event, notice, true); },
    };
}"""


class _BrowserForm:
    """A narrowly scoped read port; only the common reader's non-writing helpers are borrowed."""

    _page_and_form = _BrowserSession._page_and_form

    def __init__(self, backend, store: ExportStore, cancelled: threading.Event, job: PdfJob | None = None):
        if store.base not in {"Beta", "Gamma"}:
            raise ExportError("base")
        if cancelled.is_set():
            raise ExportError("cancelled")
        self.backend, self.store, self.cancelled, self.job = backend, store, cancelled, job
        self.base = store.base
        self.page = self.owner = self.order = self.order_tab = None
        self.filter_token = None
        self.opening_home = False
        self.launcher = self
        self.started = False
        pending = getattr(backend, "_auxiliary_restore_pending", {})
        if self.base in pending:
            pending[self.base].verify_restored_origin()
            del pending[self.base]

    def _select(self):
        pages = [page for page in self.backend.context.pages
                 if not page.is_closed() and _address_matches(page.url, self.base)]
        if len(pages) != 1 or not contract_tab_signed_in(pages[0], base=self.base):
            raise ExportError("route")
        return pages[0]

    def allowed_url(self, url: str) -> bool:
        # The native download endpoint may have a different path, never a different base.
        try:
            address = urlsplit(url)
            path = unquote(address.path, errors="strict")
        except ValueError:
            return False
        return (address.scheme == self.origin.scheme and address.netloc.lower() == self.origin.netloc.lower()
                and address.path.casefold().startswith(f"/{self.base.casefold()}/")
                and address.path.count("/") == path.count("/") and "\\" not in path
                and "%" not in path and not {".", ".."}.intersection(path.split("/")))

    def login_url(self, url: str) -> bool:
        return self.backend.launcher.login_url(url)

    def _check_route(self, page) -> None:
        if (page is not self.page or self._select() is not page or page.url != self.url
                or page.locator(_BLOCKED).count() or page.locator(_DIRTY).count()):
            raise ExportError("route")

    def collect_report(self, page) -> None:
        self._check_route(page)
        self.backend._require_contract_restore(page, base=self.base)

    def _page(self):
        self.collect_report(self.page)
        return self.page

    def _list(self):
        self._page()
        return self._list_field()

    def _list_field(self):
        page = self.page
        if (not self.field.is_visible() or page.locator(_SEARCH).count() != 1
                or not self.field.evaluate("el => el.isConnected && document.getElementById(el.id) === el")
                or not self.list_tab.evaluate("el => el.isConnected && el.classList.contains('select')")
                or page.locator(_SELECTED).count() != 1
                or page.locator(_SELECTED).get_attribute("id") != self.tab_id):
            raise ExportError("ownership")
        return page.locator(_SEARCH)

    def verify_restored_origin(self) -> None:
        """Check the original browser page, 1C tab and list without navigating or clearing anything."""
        try:
            if self.opening_home:
                # The failed opening may already have changed the fragment.
                self.url = self.home_url
                self._require_home()
                return
            self._check_route(self.page)
            self._list_field()
            if (self.list_tab.get_attribute("title") != self.first["title"]
                    or self.field.input_value() or _order_tabs(self.page, self) != self.previous
                    or _scan(self.field, "", "register", attempt=self.filter_token) != self.first):
                raise ExportError("restore")
        except Exception:
            raise ExportError("restore") from None

    def verify_release(self) -> None:
        if not self.started:
            return
        try:
            self.verify_restored_origin()
        except ExportError:
            if not hasattr(self.backend, "_auxiliary_restore_pending"):
                self.backend._auxiliary_restore_pending = {}
            self.backend._auxiliary_restore_pending[self.base] = self
            raise

    def _require_home(self):
        page = self._page()
        home = page.locator(f"{_NATIVE_HOME}.select:visible .openedHomeTitle")
        headings = page.locator(".toplineBoxTitle:visible")
        if (home.count() != 1 or " ".join(home.text_content().split()) != "Начальная страница"
                or headings.count() > 1 or (headings.count() and
                    (headings.get_attribute("title") or headings.inner_text()).strip() != "Начальная страница")
                or page.locator("#openedCell_cmd_HOME").count() != 1
                or page.locator("#openedCell_cont").count() > 1
                or page.locator("#openedCell_cont .openedItem:not(#openedCell_cmd_HOME)").count()
                or page.locator(_SEARCH).count()
                or page.locator("input:focus, textarea:focus, [contenteditable=true]:focus, "
                                "#editDropDown:visible").count()):
            raise ExportError("origin")

    def _navigate_home(self):
        from playwright.sync_api import Error as BrowserError

        page = self.page
        self._require_home()
        nav = page.locator(f"{_NATIVE_HOME}.select:visible").evaluate_handle(_HOME_MENU)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                _check_cancelled(self.cancelled)
                self._check_route(page)
                state = nav.evaluate("nav => nav.advance()")
                if state == "sent":
                    return
                if state == "menu":
                    deadline = time.monotonic() + 15
                elif state not in {"covered", "loading"}:
                    raise ExportError("ownership")
                page.wait_for_timeout(150)
            raise ExportError("navigation")
        finally:
            with suppress(BrowserError):
                nav.evaluate("nav => nav.dispose()")
                nav.dispose()

    def _open_from_home(self):
        page = self.page
        self._require_home()
        # state() has not returned yet, so the common session cannot restore
        # an interrupted opening. Block subsequent reads until HOME is proven.
        self.home_url = self.url
        self.opening_home = True
        self.backend._auxiliary_restore_pending[self.base] = self
        self.filter_token = uuid4().hex
        scope = _FleetReadScope(page, self.base, self.login_url)
        _list_field(page, scope, self.cancelled, verify_filter_refresh=True,
                    register_attempt=self.filter_token, protect_search=True, home_transition=self._navigate_home)
        # 1C may change the URL fragment when opening the journal, never the base.
        if (not self.allowed_url(page.url)
                or page.locator("#openedCell_cont .openedItem:not(#openedCell_cmd_HOME)").count() != 1):
            raise ExportError("origin")
        self.url = page.url
        self._page()

    def _reuse_filter_proof(self):
        proof = getattr(self.backend, "_auxiliary_filter_proofs", {}).get(self.base)
        if proof is not None:
            attempt, source = proof
            if (self.store.directory != source.store.directory or self.page is not source.page
                    or self.tab_id != source.tab_id or self.store.snapshot(require_current=True).attempt_id != attempt):
                raise ExportError("ownership")
            source.verify_restored_origin()
            self.filter_token = source.filter_token

    def _bind(self):
        _check_cancelled(self.cancelled)
        self.page = self._select()
        self.url = self.page.url
        self.origin = urlsplit(self.url)
        self.document = self.backend.document
        page = self._page()
        selected, field = page.locator(_SELECTED), page.locator(_SEARCH)
        from_home = self.job is None and not selected.count() and not field.count()
        if from_home:
            self._open_from_home()
        if selected.count() != 1 or field.count() != 1:
            raise ExportError("origin")
        self.list_tab = selected.element_handle(timeout=1500)
        self.tab_id = self.list_tab.get_attribute("id")
        if (not _TAB_ID.fullmatch(self.tab_id or "") or selected.get_attribute("title") not in
                {"Заказ-наряд", "Заказ-наряды"} or field.input_value()
                or field.evaluate("e => e === document.activeElement")):
            raise ExportError("origin")
        self.field = field.element_handle(timeout=1500)
        if self.job is not None:
            self._reuse_filter_proof()
        self.first = self._sample()
        if from_home and not self.first["atStart"]:
            self.first = self._turn(self.first, "В начало")
        if not self.first["atStart"] or self.first["title"] != selected.get_attribute("title"):
            raise ExportError("origin")
        self.previous = _order_tabs(page, self)
        if self.tab_id not in self.previous.get(page.main_frame, set()):
            raise ExportError("origin")
        if from_home:
            _check_cancelled(self.cancelled)
            self.opening_home = False
            del self.backend._auxiliary_restore_pending[self.base]

    def _sample(self, *, cleanup=False):
        self._list()
        sample = _read_source(self.page, self.field, threading.Event() if cleanup else self.cancelled, self.filter_token)
        if (sample.get("hiddenFilters") or sample.get("retainedToday")) and not (
            self.filter_token and sample["hiddenFilters"] == 1 and sample["retainedToday"] is True
        ):
            raise ExportError("filtered")
        return sample

    def _tab(self, *args, **kwargs):
        # The initial read may reveal the general fields. Later identity checks,
        # including cancellation cleanup, must never switch tabs to recover them.
        if self.order_tab is not None:
            raise ExportError("document")
        return _BrowserSession._tab(self, *args, **kwargs)

    def _confirmed_order(self):
        page = self._page()
        selected = page.locator(_SELECTED)
        if selected.count() != 1:
            raise ExportError("ownership")
        initial = self.order_tab is None
        node = selected.element_handle(timeout=1500) if initial else self.order_node
        tab_id = node.get_attribute("id")
        if (not _TAB_ID.fullmatch(tab_id or "") or tab_id in self.previous[page.main_frame]
                or not initial and self.order_tab != tab_id):
            raise ExportError("ownership")
        # Cancellation stops the first read and all printing, not a read-only
        # recheck of the exact card we already verified and must now release.
        snapshot = _BrowserSession._vehicle_order_form(
            self, page, self.order, self.cancelled if initial else threading.Event(), previous_tabs=self.previous,
        )
        if (not snapshot.source_identity_verified or not self.order.matches_snapshot(snapshot)
                or not node.evaluate("""(node, id) => node.isConnected && document.getElementById(id) === node
                    && node.classList.contains('select')""", tab_id)):
            raise ExportError("document")
        self.order_tab, self.order_node = tab_id, node
        return tab_id

    def state(self) -> Tab:
        if self.page is None:
            self._bind()
        if self.order is not None:
            if self.order_tab is None:
                # An interrupted first verification cannot give cleanup ownership.
                raise ExportError("restore")
            return Tab(self.base, self.url, self.tab_id, self._confirmed_order(), "order", True, True,
                       self.owner, self.job.key)
        self._list()
        return Tab(self.base, self.url, self.tab_id, self.first["prefix"], "register", True, True, self.owner)

    def open_register(self, attempt_id: str, period: Period) -> None:
        self.owner, self.period = attempt_id, period

    def _pager(self, title):
        prefix = self.first["prefix"]
        return self.page.locator(f'#vertButtonScroll_{prefix}_Список .turn[title="{title}"]:visible')

    def _turn(self, before, title, *, cleanup=False):
        self._list()
        button = self._pager(title)
        if (button.count() != 1 or "disabled" in (button.get_attribute("class") or "").split()
                or _scan(self.field, "", "register", attempt=self.filter_token) != before):
            raise ExportError("boundary")
        if not cleanup:
            _check_cancelled(self.cancelled)
        # A busy client can take longer than 3.5 s to acknowledge a dispatched
        # click. Give that single action time; never replay an uncertain turn.
        button.click(timeout=15000)
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            current = self._sample(cleanup=cleanup)
            if current != before:
                return current
        raise ExportError("boundary")

    def read_register(self) -> RegisterDocument:
        first = self.first

        def check_source():
            self._list()
            if _scan(self.field, "", "register", attempt=self.filter_token) != first:
                raise ExportError("source")

        def validate(text, columns):
            rows = _parse_register(text, first, self.cancelled, selected_columns=columns, include_unindexed=True)
            return text, rows

        _check_cancelled(self.cancelled)
        check_source()
        self.started = True
        text, rows = export_order_journal(
            self.page, first, self.cancelled, base=self.base, check_source=check_source,
            validate=validate, **self.backend._export_options(),
        )
        check_source()
        # Check both physical endpoints, plus every row from the newest edge
        # through the older boundary. Without proven ordering use all pages.
        span = _recent_span(rows, self.period)
        recent = (span is not None and len(rows) - len(span) > len(first["rows"])
                  and self._pager("В конец").count() == 1
                  and (span.step > 0 or self._pager("Предыдущая страница").count() == 1))
        reverse = recent and span.step < 0
        missing = {(rows[i].plate, rows[i].number, rows[i].date) for i in span} if recent else set()
        pages, seen = [], set()

        def remember(current):
            keys = {(row["plate"], row["number"], row["date"]) for row in current["rows"]}
            if (len(keys) != len(current["rows"]) or (pages and not keys - seen)
                    or (pages and current["atStart"])):
                raise ExportError("boundary")
            seen.update(keys)
            missing.difference_update(keys)
            pages.append(current)

        current = first
        remember(current)
        if reverse:
            current = self._turn(current, "В конец")
            if not current["atEnd"]:
                raise ExportError("boundary")
            remember(current)
        while missing or (not recent and not current["atEnd"]):
            current = self._turn(current, "Предыдущая страница" if reverse else "Следующая страница")
            remember(current)
        if reverse:
            # RegisterDocument stores the samples in native file order.
            pages[1:] = reversed(pages[1:])
        elif not current["atEnd"]:
            remember(self._turn(current, "В конец"))
        return RegisterDocument(self.base, self.owner, self.period, datetime.now(UTC), text,
                                first, pages[-1], len(seen), full_list=True, intermediate=tuple(pages[1:-1]),
                                recent_only=recent)

    def _clear_search(self):
        field = self._list()
        if field.input_value():
            if not field.evaluate("""el => {
                const owner = el[Symbol.for('zakaz.orderListRead')];
                return owner?.monitoringInput && owner.plate === el.value;
            }"""):
                raise ExportError("ownership")
            _clear_bot_search(self.page, field, threading.Event())

    def find_order(self, attempt_id: str, key: OrderKey) -> None:
        order = self.store._current_order(self.job)
        if self.job.key != key or not order.plate:
            raise ExportError("document")
        if self._sample() != self.first:
            raise ExportError("source")
        _check_cancelled(self.cancelled)
        self.started = True
        try:
            field, chunk, index = find_single_order_number(
                self.page, self, order, self.cancelled, refresh=True,
            )
            self._list()
            if _order_tabs(self.page, self) != self.previous:
                raise ExportError("ownership")
            open_verified_row(self.page, self, field, order.number, chunk, index, self.cancelled)
        except Exception:
            # Never close a tab just because the list disappeared.
            if self.field.is_visible():
                self._clear_search()
            raise
        self.owner, self.order = attempt_id, order
        # A disappearing list does not imply the native card has finished
        # rendering. Poll only that card, without dispatching a second search.
        for poll in range(11):
            _check_cancelled(self.cancelled)
            try:
                self._confirmed_order()
                break
            except _OrderFormLoading:
                if poll == 10:
                    raise
                self.page.wait_for_timeout(250)

    def print_order(self) -> PrintedOrder:
        _check_cancelled(self.cancelled)
        self._confirmed_order()
        _check_cancelled(self.cancelled)
        data = export_history_pdf(self, self.order, self.cancelled)
        _check_cancelled(self.cancelled)
        self._confirmed_order()
        return PrintedOrder(self.job.key, self.owner, data)

    def restore(self, original: Tab, attempt_id: str) -> None:
        if original.tab_id != self.tab_id or self.owner != attempt_id:
            raise ExportError("ownership")
        if not self.started:
            # Reserving a reader is not a licence to undo a user's page turn.
            self.owner = None
            return
        if self.order is not None:
            self._confirmed_order()
            frame = self.page.main_frame
            _BrowserSession._close_prefetched_tab(self, frame, self.order, self.previous[frame])
            self.order = None
            self._clear_search()
        current = self._sample(cleanup=True)
        if not current["atStart"]:
            current = self._turn(current, "В начало", cleanup=True)
        if current != self.first or _order_tabs(self.page, self) != self.previous:
            raise ExportError("restore")
        self.owner = None


def refresh_browser_register(backend, store: ExportStore, period: Period,
                             cancelled: threading.Event) -> RegisterSnapshot:
    """Use only the worker's existing browser and an isolated export store."""
    form = _BrowserForm(backend, store, cancelled)
    snapshot = refresh_register(store, form, period, cancelled=cancelled)
    getattr(backend, "_auxiliary_filter_proofs", {}).pop(store.base, None)
    # PDF jobs have their own attempt IDs. Only the exact validated journal
    # can reuse the DOM proof that this worker removed the default Today filter.
    if form.first.get("retainedToday"):
        if not hasattr(backend, "_auxiliary_filter_proofs"):
            backend._auxiliary_filter_proofs = {}
        backend._auxiliary_filter_proofs[store.base] = (snapshot.attempt_id, form)
    return snapshot


def fetch_browser_pdf(backend, store: ExportStore, job: PdfJob, cancelled: threading.Event) -> Path:
    return fetch_pdf(store, _BrowserForm(backend, store, cancelled, job), job, cancelled=cancelled)
