import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from zakaz import contract_check_browser, contract_check_collection
from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import (
    OneCFillWaiting,
    OneCReadError,
    OneCReadWorker,
    OneCUnavailableError,
    _BrowserSession,
)

ORIGIN = "https://one-c.example.invalid:8443"


class Page:
    def __init__(self, base="Alpha", *, url=None, form="original", signed_in=True):
        self.url = url if url is not None else f"{ORIGIN}/{base}/ru/"
        self.form = form
        self.signed_in = signed_in
        self.auth_window = False
        self.modal = False
        self.closed = False
        self.restores = []

    def is_closed(self):
        return self.closed

    def locator(self, selector):
        assert selector == "#authWindow:visible"
        return SimpleNamespace(count=lambda: int(self.auth_window))

    def goto(self, *_args, **_kwargs):
        pytest.fail("Contract collection tried to navigate an existing tab")

    def bring_to_front(self):
        pytest.fail("Contract collection tried to change the active browser tab")


class Context:
    def __init__(self, *pages):
        self.pages = list(pages)

    def new_page(self):
        pytest.fail("Contract collection tried to create a second browser tab")


class AuthenticationRequired(Exception):
    pass


class Lease:
    """Fake the browser-layer contract, including an independently changing operator form."""

    def __init__(self, page, *, base, url):
        assert page.url.split("#")[0] == url
        if page.modal:
            raise ContractSourceError("Сверка отложена из-за открытого диалога")
        self.page = page
        self.base = base
        self.origin = self.expected = page.form

    def before_step(self):
        if self.page.form != self.expected or not signed_in(self.page, base=self.base):
            raise ContractSourceError("Активную форму поменял оператор")

    def after_step(self):
        if self.page.form in ("statuses", "contracts"):
            self.expected = self.page.form

    def restore(self):
        if self.page.modal:
            raise ContractSourceError("Диалог мешает возврату")
        if not signed_in(self.page, base=self.base) or self.page.form not in (self.origin, self.expected):
            raise ContractSourceError("Нельзя менять выбранную оператором форму")
        self.page.restores.append(self.origin)
        self.page.form = self.origin

    def verify_origin(self):
        if self.page.modal or not signed_in(self.page, base=self.base) or self.page.form != self.origin:
            raise ContractSourceError("Исходная форма не подтверждена")

    verify_restored_origin = verify_origin


def signed_in(page, *, base):
    return page.signed_in and not page.is_closed() and page.url.split("#")[0] == f"{ORIGIN}/{base}/ru/"


@pytest.fixture(autouse=True)
def supported_forms(monkeypatch):
    monkeypatch.setattr(contract_check_browser, "contract_tab_signed_in", signed_in, raising=False)
    monkeypatch.setattr(contract_check_browser, "preserve_contract_form", Lease, raising=False)


class Browser(_BrowserSession):
    def __init__(self, tmp_path, *pages):
        super().__init__(tmp_path, tmp_path, f"{ORIGIN}/Alpha/ru/")
        self.context = Context(*pages)
        self.launcher = SimpleNamespace(
            allowed_url=lambda url: url.startswith(f"{ORIGIN}/Alpha/"),
            login_url=lambda url: "/login/" in url,
            collect_report=self.collect_report,
            AuthenticationRequired=AuthenticationRequired,
        )
        self.idle = threading.Event()
        self.started_on = None
        self.closed = False
        self.read_forms = []
        self.writes = []
        self.preview_calls = 0

    def start(self):
        self.started_on = threading.get_ident()

    def pump(self):
        self.idle.wait(0.001)

    @staticmethod
    def collect_report(page):
        if not page.signed_in:
            raise AuthenticationRequired

    def read_current(self, _plate, _cancelled):
        assert threading.get_ident() == self.started_on
        page = self._page()
        self.read_forms.append(page.form)
        return page

    def preview_fill(self, _plan, _cancelled):
        self.preview_calls += 1
        try:
            page = self._page()
        except OneCReadError as error:
            raise OneCFillWaiting(str(error)) from None
        self.writes.append(page.form)
        return page

    def close(self):
        self.closed = True


def worker(tmp_path, backend):
    return OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend)


def run_steps(steps):
    with pytest.raises(StopIteration) as finished:
        while True:
            next(steps)
    return finished.value.value


def test_reuses_each_authorized_base_and_ignores_login_tabs(tmp_path, monkeypatch):
    pages = [Page(base, form=f"{base}-form") for base in ("Alpha", "Beta", "Gamma")]
    login = Page(url=f"{ORIGIN}/Beta/login/Index", signed_in=False)
    login_at_base_address = Page("Gamma", signed_in=False)
    backend = Browser(tmp_path, login, *pages, login_at_base_address)

    def capture(page, base):
        page.form = "statuses"
        yield
        page.form = "contracts"
        return page, base

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    for base, page in zip(("Alpha", "Beta", "Gamma"), pages, strict=True):
        assert run_steps(backend.collect_contract_base(base)) == (page, base)
        assert page.form == f"{base}-form"
        assert page.restores == [f"{base}-form"]
    assert backend._page() is pages[0]
    assert not login.restores
    assert not login_at_base_address.restores


@pytest.mark.parametrize("url", [
    "https://one-c.example.invalid/Beta/ru/",
    "http://one-c.example.invalid:8443/Beta/ru/",
    "https://one-c.example.invalid:8443/Gamma/ru/#Beta",
    "https://one-c.example.invalid:8443/Beta-other/ru/",
    "https://one-c.example.invalid:8443/Beta/../Gamma/ru/",
    "https://fake@one-c.example.invalid:8443/Beta/ru/",
    "https://one-c.example.invalid.evil.example:8443/Beta/ru/",
])
def test_no_matching_session_means_no_navigation_and_no_collection(tmp_path, url):
    backend = Browser(tmp_path, Page(url=url))

    with pytest.raises(OneCUnavailableError, match="Откройте Beta и войдите"):
        run_steps(backend.collect_contract_base("Beta"))


def test_two_authorized_tabs_for_one_base_are_ambiguous(tmp_path):
    backend = Browser(tmp_path, Page("Beta"), Page("Beta"))

    with pytest.raises(OneCUnavailableError, match="только один рабочий сеанс Beta"):
        run_steps(backend.collect_contract_base("Beta"))


@pytest.mark.parametrize("auth_window", [False, True])
def test_order_page_ignores_only_confirmed_login_on_the_same_alpha_route(tmp_path, auth_window):
    working = Page()
    login = Page(signed_in=auth_window)
    login.auth_window = auth_window
    backend = Browser(tmp_path, working, login)

    assert backend._page() is working
    login.signed_in = True
    login.auth_window = False
    with pytest.raises(OneCReadError, match="Оставьте одну вкладку"):
        backend._page()


def test_preexisting_modal_defers_collection_without_taking_over(tmp_path):
    page = Page("Beta")
    page.modal = True
    backend = Browser(tmp_path, page)

    with pytest.raises(ContractSourceError, match="диалога"):
        run_steps(backend.collect_contract_base("Beta"))

    assert page.modal and not page.restores


def test_capture_error_restores_original_form(tmp_path, monkeypatch):
    page = Page()
    backend = Browser(tmp_path, page)

    def capture(page, _base):
        page.form = "statuses"
        yield
        raise ContractSourceError("Отчёт ещё формируется")

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    with pytest.raises(ContractSourceError, match="формируется"):
        run_steps(backend.collect_contract_base("Alpha"))
    assert page.form == "original"
    assert backend._page() is page


def test_capture_and_restore_failures_are_distinguished_without_document_data(tmp_path, monkeypatch, caplog):
    page = Page()
    backend = Browser(tmp_path, page)

    def failed_capture(page, _base):
        page.form = "statuses"
        yield
        page.modal = True
        raise ContractSourceError("private-document-value")

    caplog.set_level("INFO", logger="zakaz.one_c_worker")
    monkeypatch.setattr(contract_check_collection, "collect_contract_base", failed_capture)
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        run_steps(backend.collect_contract_base("Alpha"))

    assert "contract collection failed for Alpha (ContractSourceError at failed_capture:" in caplog.text
    assert "original form restoration failed for Alpha (ContractSourceError at restore:" in caplog.text
    assert "private-document-value" not in caplog.text
    assert page.restores == []
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        backend._page()


@pytest.mark.parametrize("base", ["Alpha", "Beta", "Gamma"])
def test_login_loss_requires_verified_return_before_next_capture(tmp_path, monkeypatch, base):
    page = Page(base)
    backend = Browser(tmp_path, page)
    calls = []

    def interrupted(page, _base):
        calls.append(_base)
        page.form = "statuses"
        yield
        page.signed_in = False
        raise ContractSourceError("Сеанс прерван")

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", interrupted)
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        run_steps(backend.collect_contract_base(base))
    page.signed_in = True
    page.form = "operator-form"
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        run_steps(backend.collect_contract_base(base))
    assert page.form == "operator-form" and calls == [base]
    page.form = "original"
    backend._require_contract_restore(page, base=base)
    assert base not in backend._contract_restore_pending


def test_operator_takeover_stops_collection_without_replacing_their_form(tmp_path, monkeypatch):
    page = Page()
    backend = Browser(tmp_path, page)

    def capture(page, _base):
        page.form = "statuses"
        yield
        pytest.fail("Collection ran after the operator changed the current form")

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    steps = backend.collect_contract_base("Alpha")
    next(steps)
    page.form = "operator-selected-form"
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        next(steps)
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        backend._page()
    assert page.form == "operator-selected-form"
    assert page.restores == []
    page.form = "original"
    assert backend._page() is page


@pytest.mark.parametrize("modal", [False, True])
async def test_manual_job_preempts_alpha_and_only_proceeds_after_confirmed_restore(
    tmp_path, monkeypatch, modal,
):
    page = Page(form="original-order-tab-and-fields")
    backend = Browser(tmp_path, page)
    reader = worker(tmp_path, backend)
    entered, release = threading.Event(), threading.Event()

    def capture(page, _base):
        assert threading.get_ident() == backend.started_on
        page.form = "statuses"
        page.modal = modal
        entered.set()
        assert release.wait(5)
        yield
        pytest.fail("A foreground order did not preempt the same-page collection")

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    collection = asyncio.create_task(reader.collect_contract_base("Alpha"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        manual = asyncio.create_task(reader.preview_fill(None) if modal else reader.read_current("А123ВС000"))
        async with asyncio.timeout(2):
            while reader._job is None:
                await asyncio.sleep(0)
        release.set()
        if modal:
            with pytest.raises(OneCFillWaiting, match="Верните исходную форму"):
                await asyncio.wait_for(manual, 2)
            with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
                await asyncio.wait_for(collection, 2)
            assert backend.preview_calls == 0
            with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
                await reader.read_current("А123ВС000")
            with pytest.raises(OneCFillWaiting, match="Верните исходную форму"):
                await reader.preview_fill(None)
            assert backend.writes == []
            assert page.form == "statuses" and page.modal
            page.modal = False
            page.form = "original-order-tab-and-fields"
            assert await reader.read_current("А123ВС000") is page
        else:
            assert await asyncio.wait_for(manual, 2) is page
            with pytest.raises(OneCReadError, match="Сверка Alpha отложена"):
                await asyncio.wait_for(collection, 2)
        assert backend.read_forms == ["original-order-tab-and-fields"]
    finally:
        release.set()
        await reader.close()


@pytest.mark.parametrize("base", ["Alpha", "Beta", "Gamma"])
async def test_catalogue_defers_and_running_contract_collection_finishes(tmp_path, monkeypatch, base):
    page = Page()
    backend = Browser(tmp_path, page)
    reader = worker(tmp_path, backend)
    entered, release = threading.Event(), threading.Event()
    result = object()

    def capture(tab, _base):
        tab.form = "statuses"
        entered.set()
        assert release.wait(5)
        yield
        return result

    def unexpected(*args, **kwargs):
        pytest.fail("The catalogue was read while the contract job was active")

    monkeypatch.setattr(backend, "current_fleet_vehicles", unexpected)
    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    collection = asyncio.create_task(reader.collect_contract_base("Alpha"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        with pytest.raises(OneCUnavailableError, match="до завершения сверки договоров"):
            await asyncio.wait_for(reader.current_fleet_vehicles(base=base), 1)
        assert not collection.done()
        release.set()
        assert await asyncio.wait_for(collection, 2) is result
        assert page.form == "original" and page.restores == ["original"]

        def after_collection(_cancelled, **_kwargs):
            assert page.form == "original"
            return (base,)

        monkeypatch.setattr(backend, "current_fleet_vehicles", after_collection)
        assert await reader.current_fleet_vehicles(base=base) == (base,)
    finally:
        release.set()
        await reader.close()


@pytest.mark.parametrize("operation", [
    "current_fleet", "fleet", "register", "prefetch_pdf", "history", "check_order_vehicle",
])
async def test_scheduled_alpha_work_defers_without_blocking_a_later_manual_pdf(
    tmp_path, monkeypatch, operation,
):
    page = Page()
    backend = Browser(tmp_path, page)
    reader = worker(tmp_path, backend)
    entered, release = threading.Event(), threading.Event()
    order = OrderCandidate("TEST-1", "01.01.2026", "А123ВС000")

    def capture(tab, _base):
        tab.form = "statuses"
        entered.set()
        assert release.wait(5)
        yield
        pytest.fail("The later manual PDF request did not preempt collection")

    def manual_pdf(_plate, selected, _cancelled):
        assert selected is order
        assert backend._page().form == "original"
        assert page.restores == ["original"]
        return "manual-pdf"

    def unexpected(*_args, **_kwargs):
        pytest.fail("Scheduled work ran during contract collection")

    scheduled = {
        "current_fleet": (reader.current_fleet_vehicles, "current_fleet_vehicles"),
        "fleet": (reader.fleet_vehicles, "fleet_vehicles"),
        "register": (reader.order_register, "order_register"),
        "prefetch_pdf": (lambda: reader.prefetch_history_order(order), "prefetch_history_order"),
        "history": (lambda: reader.history(order.plate, background=True), "read_history"),
        "check_order_vehicle": (lambda: reader.check_order_vehicle(order), "check_order_vehicle"),
    }
    request, backend_method = scheduled[operation]
    monkeypatch.setattr(backend, backend_method, unexpected)
    monkeypatch.setattr(backend, "read_history_order_with_pdf", manual_pdf)
    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    collection = asyncio.create_task(reader.collect_contract_base("Alpha"))
    manual = None
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        with pytest.raises(OneCUnavailableError, match="до завершения сверки договоров"):
            await asyncio.wait_for(request(), 1)
        assert not collection.done()
        manual = asyncio.create_task(reader.history_order_with_pdf(order))
        async with asyncio.timeout(2):
            while reader._job is None and not manual.done():
                await asyncio.sleep(0)
        release.set()
        assert await asyncio.wait_for(manual, 2) == "manual-pdf"
        with pytest.raises(OneCReadError, match="Сверка Alpha отложена"):
            await asyncio.wait_for(collection, 2)
    finally:
        release.set()
        await reader.close()
        await asyncio.gather(collection, *([manual] if manual is not None else []), return_exceptions=True)


def test_new_alpha_page_does_not_clear_unconfirmed_original_form(tmp_path, monkeypatch):
    original, replacement = Page(), Page()
    backend = Browser(tmp_path, original)

    def capture(page, _base):
        page.form = "statuses"
        yield
        page.modal = True
        raise ContractSourceError("Сверка не завершена")

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
        run_steps(backend.collect_contract_base("Alpha"))

    backend.context.pages = [replacement]
    for _ in range(2):
        with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
            backend._page()
    backend.context.pages = [original]
    original.modal = False
    original.form = "original"
    assert backend._page() is original


@pytest.mark.parametrize("modal", [False, True])
async def test_cancel_during_step_restores_same_form_or_blocks_later_read(tmp_path, monkeypatch, modal):
    page = Page()
    backend = Browser(tmp_path, page)
    entered, release, cleaned = threading.Event(), threading.Event(), threading.Event()
    reader = worker(tmp_path, backend)

    def capture(page, _base):
        try:
            page.form = "statuses"
            page.modal = modal
            entered.set()
            assert release.wait(5)
            yield
            pytest.fail("Collection continued after cancel")
        finally:
            assert threading.get_ident() == backend.started_on
            cleaned.set()

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    collection = asyncio.create_task(reader.collect_contract_base("Alpha"))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        collection.cancel()
        with pytest.raises(asyncio.CancelledError):
            await collection
        release.set()
        assert await asyncio.to_thread(cleaned.wait, 2)
        if modal:
            with pytest.raises(OneCUnavailableError, match="Верните исходную форму"):
                await asyncio.wait_for(reader.read_current("А123ВС000"), 2)
            assert backend.read_forms == [] and page.restores == []
            page.modal = False
            page.form = "original"
        assert await asyncio.wait_for(reader.read_current("А123ВС000"), 2) is page
        assert backend.read_forms == ["original"]
        assert page.restores == ([] if modal else ["original"])
        assert not backend.closed and not page.closed
    finally:
        release.set()
        await reader.close()


async def test_manual_order_wakes_broker_before_background_beta_report_is_ready(tmp_path, monkeypatch):
    primary = Page()
    backend = Browser(tmp_path, primary, Page("Beta"))
    reporting, available = threading.Event(), threading.Event()
    polls = []
    reader = worker(tmp_path, backend)

    def capture(page, _base):
        page.form = "statuses"
        while not available.is_set():
            polls.append(time.monotonic())
            if len(polls) >= 3:
                reporting.set()
            yield
        return "report"

    def current_fleet(_cancelled):
        assert primary.form == "original"
        return "alpha-catalogue"

    monkeypatch.setattr(backend, "current_fleet_vehicles", current_fleet)
    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    collection = asyncio.create_task(reader.collect_contract_base("Beta"))
    try:
        assert await asyncio.to_thread(reporting.wait, 2)
        assert await asyncio.wait_for(reader.current_fleet_vehicles(), 1) == "alpha-catalogue"
        assert await asyncio.wait_for(reader.read_current("А123ВС000"), 1) is primary
        assert not collection.done()
        assert polls[2] - polls[0] >= 0.035
        available.set()
        assert await asyncio.wait_for(collection, 2) == "report"
    finally:
        available.set()
        await reader.close()


async def test_unexpected_collection_error_preserves_browser_and_retry(tmp_path, monkeypatch):
    primary = Page()
    backend = Browser(tmp_path, primary, Page("Gamma"))
    reader = worker(tmp_path, backend)

    def capture(page, base):
        page.form = "statuses"
        yield
        if base == "Alpha":
            raise RuntimeError("private browser trace")
        return base

    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    try:
        with pytest.raises(OneCReadError, match="Не удалось прочитать Alpha") as failed:
            await reader.collect_contract_base("Alpha")
        assert "private" not in str(failed.value)
        assert not backend.closed
        assert await reader.collect_contract_base("Gamma") == "Gamma"
        assert await reader.read_current("А123ВС000") is primary
        assert backend.read_forms == ["original"]
    finally:
        await reader.close()


async def test_filter_permission_is_scoped_to_one_driver_job(tmp_path, monkeypatch):
    browser = Browser(tmp_path, Page())
    reader = worker(tmp_path, browser)
    leases = []

    def preserve(*args, **kwargs):
        lease = Lease(*args, **kwargs)
        leases.append(lease)
        return lease

    def capture(page, base, *, with_drivers):
        assert with_drivers and leases[-1].page is page
        yield
        return getattr(leases[-1], "allow_temporary_driver_filters", False)

    monkeypatch.setattr(contract_check_browser, "preserve_contract_form", preserve)
    monkeypatch.setattr(contract_check_collection, "collect_contract_base", capture)
    await reader.start()
    try:
        with pytest.raises(OneCReadError):
            await reader.collect_contract_base("Alpha", temporary_driver_filters=True)
        assert not leases
        assert await reader.collect_contract_base("Alpha", with_drivers=True, temporary_driver_filters=True)
        assert not await reader.collect_contract_base("Alpha", with_drivers=True)
        assert len(leases) == 2
    finally:
        await reader.close()


async def test_unavailable_broker_does_not_start_browser_for_collector(tmp_path):
    backend = Browser(tmp_path)
    reader = worker(tmp_path, backend)

    with pytest.raises(OneCUnavailableError, match="Общий браузер"):
        await reader.collect_contract_base("Alpha")

    assert backend.started_on is None
