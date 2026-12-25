import sys
import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from zakaz import one_c_fill_form, one_c_list, one_c_pdf, one_c_recheck, one_c_test_save
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import (
    OneCFillWaiting,
    OneCMileageWaiting,
    OneCReadError,
    OneCReadWorker,
    OneCSavedPdfWaiting,
    OneCUnavailableError,
    _BetaOrderLauncher,
    _BrowserSession,
    _ContractJob,
    _Job,
)

ORIGIN = "https://one-c.example.invalid:8443"
PLATE = "А123ВС799"
ORDER = OrderCandidate("26121580001", "15.12.2026 10:00:00", PLATE)


class Page:
    def __init__(self, base, *, url=None, signed_in=True):
        self.url = url or f"{ORIGIN}/{base}/ru/"
        self.signed_in = signed_in
        self.frames = [self]
        self.evaluated = []

    def is_closed(self):
        return False

    def locator(self, selector):
        return SimpleNamespace(count=lambda: {
            "#themesCellLimiter:visible": int(self.signed_in),
            'input[type="password"]:visible, #authWindow:visible': int(not self.signed_in),
            "#modalSurface:visible": 0,
        }[selector])

    def evaluate(self, script):
        self.evaluated.append(script)
        return dict(controls=["workspace"]) if script == "controls" else dict(form_prefix="form1")


@pytest.fixture
def browser(tmp_path):
    alpha, beta = Page("Alpha"), Page("Beta")
    session = _BrowserSession(tmp_path, tmp_path, alpha.url)
    session.context = SimpleNamespace(pages=[alpha, beta])
    session.document = SimpleNamespace(DOCUMENT_READ_SCRIPT="document")
    session.launcher = SimpleNamespace(
        allowed_url=lambda url: url.startswith(f"{ORIGIN}/Alpha/"),
        login_url=lambda url: "/login/" in url,
        collect_report=lambda page: None,
        CONTROL_SCRIPT="controls",
    )
    session.start = lambda: None
    session.pump = lambda: threading.Event().wait(0.001)
    session.close = lambda: None
    return session


def worker(browser):
    return OneCReadWorker(browser.profile_dir, browser.helpers_dir, browser.url, _backend_factory=lambda: browser)


@pytest.mark.parametrize("base", ["Alpha", "Beta"])
async def test_worker_routes_all_order_operations_and_form_reads(browser, monkeypatch, base):
    expected_page = next(page for page in browser.context.pages if f"/{base}/" in page.url)
    wrong_page = next(page for page in browser.context.pages if page is not expected_page)
    expected_page.frames.append(wrong_page)
    called = []
    original_launcher = browser.launcher

    def route(session, *args, **kwargs):
        assert threading.current_thread().name == "zakaz-one-c"
        assert session.base == base
        assert session._page_and_form() == (expected_page, expected_page, "form1")
        assert session.launcher.allowed_url(f"{ORIGIN}/{base}/ru/files/print.pdf")
        assert not session.launcher.allowed_url(wrong_page.url)
        assert browser.launcher is original_launcher
        called.append((args, kwargs))
        return expected_page

    monkeypatch.setattr(one_c_fill_form, "fill_new_form", route)
    monkeypatch.setattr(one_c_test_save, "save_new_test_order", route)
    monkeypatch.setattr(one_c_recheck, "recheck_order", route)
    monkeypatch.setattr(_BrowserSession, "read_history", route)
    monkeypatch.setattr(_BrowserSession, "read_history_order_with_pdf", route)
    monkeypatch.setattr(_BrowserSession, "require_saved_pdf_browser_idle", lambda session: route(session))
    monkeypatch.setitem(sys.modules, "zakaz.one_c_order_vehicle", SimpleNamespace(read_order_vehicle=route))

    reader = worker(browser)
    plan = SimpleNamespace(target_base=base)
    try:
        assert await reader.preview_fill(plan) is expected_page
        assert await reader.save_test_order(plan, lambda: None) is expected_page
        assert await reader.recheck_order(plan, ORDER.number, lambda: None) is expected_page
        assert await reader.history(PLATE, refresh=True, base=base) is expected_page
        assert await reader.history_order(ORDER, base=base) is expected_page
        assert await reader.history_order_with_pdf(ORDER, saved_order=True, base=base) is expected_page
        assert await reader.order_vehicle(PLATE, base=base) is expected_page
    finally:
        await reader.close()
    assert len(called) == 8
    assert called[3][1] == dict(refresh=True)
    assert called[6][1] == dict(saved_order=True)
    assert called[-1][0][0] == PLATE
    assert not wrong_page.evaluated


@pytest.mark.parametrize("beta_tabs", [
    [],
    [Page("Beta", signed_in=False)],
    [Page("Beta"), Page("Beta")],
    [Page("Beta", url=f"{ORIGIN}/Beta-Test/ru/")],
    [Page("Beta", url="https://one-c.example.invalid.attacker.invalid:8443/Beta/ru/")],
    [Page("Beta", url="https://one-c.example.invalid:8444/Beta/ru/")],
])
async def test_beta_never_falls_back_to_alpha(browser, monkeypatch, beta_tabs):
    browser.context.pages[1:] = beta_tabs
    monkeypatch.setattr(one_c_list, "find_orders", lambda *_args, **_kwargs: pytest.fail("Unsafe order lookup"))
    reader = worker(browser)
    try:
        with pytest.raises(OneCUnavailableError, match="авторизованный сеанс Beta"):
            await reader.history(PLATE, base="Beta")
        with pytest.raises(OneCFillWaiting, match="авторизованный сеанс Beta"):
            await reader.preview_fill(SimpleNamespace(target_base="Beta"))
        with pytest.raises(OneCReadError, match="выберите Alpha или Beta"):
            await reader.history(PLATE, base="Gamma")
    finally:
        await reader.close()


def test_beta_does_not_replace_selected_page_during_a_job(browser):
    beta = browser.context.pages[1]
    session = browser.beta_orders()
    with session.select_page(threading.Event(), OneCUnavailableError):
        assert session._page() is beta
        beta.url = f"{ORIGIN}/Gamma/ru/"
        browser.context.pages.append(Page("Beta"))
        with pytest.raises(OneCUnavailableError):
            session._page()


def test_beta_rejects_foreign_or_rewritten_paths(browser):
    launcher = _BetaOrderLauncher(browser.url, browser.launcher)
    assert launcher.allowed_url(f"{ORIGIN}/Beta/ru/download.pdf?token=short-lived")
    for url in (
        f"{ORIGIN}/Beta-other/ru/", f"{ORIGIN}/Beta/../Alpha/ru/", f"{ORIGIN}/Beta/%2e%2e/Alpha/ru/",
        f"{ORIGIN}/Beta/..%2fAlpha/ru/", f"{ORIGIN}/Beta/%5cAlpha/ru/",
        "https://someone@one-c.example.invalid:8443/Beta/ru/", "https://one-c.example.invalid:8444/Beta/ru/",
    ):
        assert not launcher.allowed_url(url)


@pytest.mark.parametrize("occupied_base", ["Alpha", "Beta"])
def test_waiting_mileage_blocks_only_its_base(browser, monkeypatch, occupied_base):
    alpha_page, beta_page = browser.context.pages
    occupied = browser if occupied_base == "Alpha" else browser.beta_orders()
    monkeypatch.setattr(one_c_test_save, "held_mileage_form_open", lambda browser: browser is occupied)
    monkeypatch.setattr(_BrowserSession, "read_history", lambda session, *_args: session._page())
    reader = worker(browser)
    with pytest.raises(OneCSavedPdfWaiting, match="уточнения пробега"):
        reader._run_job(browser, _Job(PLATE, operation="history", base=occupied_base, saved_order=True), None)
    with pytest.raises(OneCMileageWaiting):
        reader._run_job(browser, _Job(PLATE, operation="order_vehicle", base=occupied_base), None)
    if occupied_base == "Beta":
        with pytest.raises(OneCMileageWaiting):
            reader._run_job(browser, _Job(PLATE, operation="history", base="Beta", refresh_history=True), None)
    free_base, free_page = ("Beta", beta_page) if occupied_base == "Alpha" else ("Alpha", alpha_page)
    assert reader._run_job(browser, _Job(PLATE, operation="history", base=free_base), None) is free_page


@pytest.mark.parametrize("busy_base", ["Alpha", "Beta"])
def test_orders_wait_for_contract_handback_only_in_same_base(browser, monkeypatch, busy_base):
    monkeypatch.setattr(_BrowserSession, "read_history", lambda session, *_args: session._page())
    released = []

    def collect():
        try:
            yield
        finally:
            released.append(busy_base)

    active = _ContractJob(busy_base, steps=collect())
    next(active.steps)
    reader = worker(browser)
    other_base = "Beta" if busy_base == "Alpha" else "Alpha"
    assert f"/{other_base}/" in reader._run_job(browser, _Job(PLATE, operation="history", base=other_base), active).url
    assert not released
    with pytest.raises(OneCSavedPdfWaiting, match=busy_base):
        reader._run_job(browser, _Job(PLATE, operation="history", base=busy_base, saved_order=True), active)
    assert not released
    assert f"/{busy_base}/" in reader._run_job(browser, _Job(PLATE, operation="history", base=busy_base), active).url
    assert released == [busy_base]


class PrintLocator:
    def __init__(self, selector):
        self.selector = selector

    def count(self):
        return int("SpreadsheetDocument" not in self.selector)

    def filter(self, **_kwargs):
        return self

    def input_value(self):
        return "Документ PDF (*.pdf)"

    def get_attribute(self, attribute):
        if attribute == "id":
            return "form2_FileType_i0" if "FileType_i0" in self.selector else "VW_page12headerTopLine_title"
        return "Заказ-наряд" if "title" in self.selector else "Закрыть"

    def click(self, **_kwargs):
        pass

    def hover(self, **_kwargs):
        pass

    def wait_for(self, **_kwargs):
        pass


@pytest.mark.parametrize(("base", "download_base", "accepted"), [
    ("Beta", "Beta", True), ("Beta", "Alpha", False), ("Beta", "Beta-other", False),
    ("Alpha", "Alpha", True), ("Alpha", "Beta", False),
])
def test_native_pdf_fetch_stays_in_the_selected_base(browser, monkeypatch, base, download_base, accepted):
    page = next(page for page in browser.context.pages if f"/{base}/" in page.url)
    launcher = _BetaOrderLauncher(browser.url, browser.launcher) if base == "Beta" else browser.launcher
    download = SimpleNamespace(suggested_filename="order.pdf", url=f"{ORIGIN}/{download_base}/ru/order.pdf")
    page.expect_download = lambda **_kwargs: nullcontext(SimpleNamespace(value=download))
    frame = SimpleNamespace(url=page.url, locator=PrintLocator)
    fetched = []

    def evaluate(script, arg=None):
        if script == one_c_pdf._FETCH_FILE:
            fetched.append(arg["url"])
            return "dGVzdA=="

    frame.evaluate = evaluate
    document = SimpleNamespace(DOCUMENT_READ_SCRIPT="read", _identity=lambda *_args, **_kwargs: {
        "number": ORDER.number, "date": ORDER.date,
    })
    scoped = SimpleNamespace(launcher=launcher, document=document, _page_and_form=lambda: (page, frame, "form1"))
    monkeypatch.setattr(one_c_pdf, "_verify_pdf", lambda *_args: None)
    if accepted:
        assert one_c_pdf.export_history_pdf(scoped, ORDER, threading.Event()) == b"test"
        assert fetched == [download.url]
    else:
        with pytest.raises(ValueError, match="Unexpected print download"):
            one_c_pdf.export_history_pdf(scoped, ORDER, threading.Event())
        assert not fetched
