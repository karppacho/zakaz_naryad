"""Exercise the shared browser queue with an in-memory browser context."""

import asyncio
import sys
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from test_one_c_worker import Backend, has_started, worker

from zakaz.one_c_worker import OneCReadError, _BrowserSession

CARS_URL = "https://drivematics.yandex.ru/cars"
LOGIN_URL = "https://passport.yandex.ru/auth"
ONE_C_URL = "https://one-c.invalid/alpha"
REPORT = ("Машины.xlsx", b"synthetic report")


class Page:
    def __init__(self, url, *, redirect=None):
        self.url = url
        self.redirect = redirect
        self.navigations = []

    def is_closed(self):
        return False

    def goto(self, url, **_kwargs):
        self.navigations.append(url)
        self.url = self.redirect or url


class Context:
    def __init__(self, *pages, redirect=None):
        self.pages = list(pages)
        self.created = []
        self.redirect = redirect

    def new_page(self):
        page = Page("about:blank", redirect=self.redirect)
        self.pages.append(page)
        self.created.append(page)
        return page


class ExportError(ValueError):
    pass


@pytest.fixture
def export_helper(monkeypatch):
    helper = ModuleType("zakaz.drivematics_browser")
    helper.CARS_URL = CARS_URL
    helper.DrivematicsExportError = ExportError
    monkeypatch.setitem(sys.modules, helper.__name__, helper)
    return helper


def browser(context):
    session = _BrowserSession(Path("unused-profile"), Path("unused-helpers"), ONE_C_URL)
    session.context = context
    return session


async def test_export_uses_existing_cars_context_on_the_worker_thread(export_helper):
    one_c = Page(ONE_C_URL)
    cars = Page(CARS_URL)
    context = Context(one_c, cars, Page(LOGIN_URL))
    backend = Backend()
    backend.export_drivematics = browser(context).export_drivematics
    calls = []

    def export(source):
        assert source is context
        calls.append(threading.get_ident())
        return REPORT

    export_helper.export_cars_xlsx = export
    reader = worker(backend)
    try:
        assert await reader.export_drivematics() == REPORT
    finally:
        await reader.close()

    assert calls == [backend.calls[0][1]]
    assert calls[0] != threading.get_ident()
    assert not context.created and not cars.navigations and not one_c.navigations


async def test_busy_browser_does_not_open_a_tab_for_export(export_helper):
    one_c = Page(ONE_C_URL)
    context = Context(one_c)
    backend = Backend(block=True)
    backend.export_drivematics = browser(context).export_drivematics
    export_helper.export_cars_xlsx = lambda _context: REPORT
    reader = worker(backend)
    read_order = asyncio.create_task(reader.read_current("А123ВС000"))
    try:
        await has_started(backend)
        with pytest.raises(OneCReadError, match="уже выполняет"):
            await reader.export_drivematics()
        assert not context.created
        backend.release.set()
        await read_order
        assert await reader.export_drivematics() == REPORT
    finally:
        backend.release.set()
        await reader.close()

    assert [page.navigations for page in context.created] == [[CARS_URL]]
    assert not one_c.navigations


async def test_cancelled_export_waiting_for_worker_is_not_started(export_helper, monkeypatch):
    context = Context(Page(ONE_C_URL))
    backend = Backend()
    backend.export_drivematics = browser(context).export_drivematics
    export_helper.export_cars_xlsx = lambda _context: pytest.fail("cancelled export ran")
    pump_started, release_pump, queue_drained = (threading.Event() for _ in range(3))
    original_pump = backend.pump

    def hold_worker():
        if not pump_started.is_set():
            pump_started.set()
            release_pump.wait(5)
        else:
            queue_drained.set()
            original_pump()

    backend.pump = hold_worker
    reader = worker(backend)
    put_nowait = reader._jobs.put_nowait
    admitted = asyncio.Event()

    def signal_admission(job):
        put_nowait(job)
        admitted.set()

    monkeypatch.setattr(reader._jobs, "put_nowait", signal_admission)
    try:
        await reader.start()
        assert await asyncio.to_thread(pump_started.wait, 2)
        request = asyncio.create_task(reader.export_drivematics())
        await asyncio.wait_for(admitted.wait(), 2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        release_pump.set()
        assert await asyncio.to_thread(queue_drained.wait, 2)
    finally:
        release_pump.set()
        await reader.close()

    assert not context.created


@pytest.mark.parametrize("login_already_open", [False, True])
def test_repeated_export_waits_in_single_yandex_login_tab(export_helper, login_already_open):
    one_c = Page(ONE_C_URL)
    login = Page(LOGIN_URL)
    context = Context(one_c, login, redirect=LOGIN_URL) if login_already_open else Context(one_c, redirect=LOGIN_URL)
    session = browser(context)
    export_helper.export_cars_xlsx = lambda _context: pytest.fail("export ran before login")

    for _ in range(2):
        with pytest.raises(OneCReadError, match="Завершите вход"):
            session.export_drivematics(threading.Event())

    if login_already_open:
        assert not context.created and not login.navigations
    else:
        login, = context.created
        assert login.navigations == [CARS_URL]
    login.url = CARS_URL
    export_helper.export_cars_xlsx = lambda _context: REPORT
    assert session.export_drivematics(threading.Event()) == REPORT
    assert len(context.created) == int(not login_already_open)
    assert not one_c.navigations


def test_existing_drivematics_tab_is_preserved_until_user_opens_cars(export_helper):
    one_c = Page(ONE_C_URL)
    unrelated = Page("https://drivematics.yandex.ru.example/other")
    drivematics = Page("https://drivematics.yandex.ru/dashboard")
    context = Context(one_c, unrelated, drivematics)
    session = browser(context)
    export_helper.export_cars_xlsx = lambda _context: pytest.fail("export ran on another portal page")

    for _ in range(2):
        with pytest.raises(OneCReadError, match="Откройте раздел «Машины»"):
            session.export_drivematics(threading.Event())
    assert drivematics.url == "https://drivematics.yandex.ru/dashboard"

    drivematics.url = CARS_URL
    export_helper.export_cars_xlsx = lambda _context: REPORT
    assert session.export_drivematics(threading.Event()) == REPORT
    assert not context.created and all(not page.navigations for page in context.pages)


@pytest.mark.parametrize(
    ("restored_urls", "expected_urls", "navigated_index"),
    [
        ((CARS_URL,), (CARS_URL, ONE_C_URL), 1),
        ((CARS_URL, "about:blank"), (CARS_URL, ONE_C_URL), 1),
        (("about:blank",), (ONE_C_URL,), 0),
        ((), (ONE_C_URL,), 0),
        ((CARS_URL, ONE_C_URL), (CARS_URL, ONE_C_URL), None),
    ],
)
def test_browser_start_preserves_restored_pages_and_uses_blank_bootstrap(
    tmp_path, monkeypatch, restored_urls, expected_urls, navigated_index
):
    original_pages = [Page(url) for url in restored_urls]
    context = Context(*original_pages)
    context.set_default_timeout = lambda _timeout: None
    context.close = lambda: None
    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=lambda *_args, **_kwargs: context),
        stop=lambda: None,
    )
    playwright = ModuleType("playwright")
    playwright.__path__ = []
    api = ModuleType("playwright.sync_api")
    api.sync_playwright = lambda: SimpleNamespace(start=lambda: driver)
    monkeypatch.setitem(sys.modules, "playwright", playwright)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    launcher = SimpleNamespace(
        ONE_C_URL=ONE_C_URL,
        allowed_url=lambda url: url == ONE_C_URL,
        login_url=lambda _url: False,
        find_chrome=lambda: None,
    )
    monkeypatch.setattr("zakaz.one_c_worker._load_helpers", lambda _path: (object(), launcher))

    session = _BrowserSession(tmp_path / "profile", tmp_path, ONE_C_URL)
    try:
        session.start()
        assert tuple(page.url for page in context.pages) == expected_urls
        assert context.pages[: len(original_pages)] == original_pages
        assert len(context.created) == len(expected_urls) - len(original_pages)
        assert [page.navigations for page in context.pages] == [
            [ONE_C_URL] if index == navigated_index else [] for index in range(len(expected_urls))
        ]
    finally:
        session.close()


async def test_export_error_is_safe_and_releases_worker(export_helper):
    backend = Backend()
    backend.export_drivematics = browser(Context(Page(CARS_URL))).export_drivematics
    errors = iter((ExportError("Повторите скачивание."), RuntimeError("synthetic-secret")))

    def fail(_context):
        raise next(errors)

    export_helper.export_cars_xlsx = fail
    reader = worker(backend)
    try:
        with pytest.raises(OneCReadError, match="Повторите скачивание"):
            await reader.export_drivematics()
        with pytest.raises(OneCReadError, match="Не удалось выгрузить XLSX") as error:
            await reader.export_drivematics()
        assert "synthetic-secret" not in str(error.value)
        export_helper.export_cars_xlsx = lambda _context: REPORT
        assert await reader.export_drivematics() == REPORT
    finally:
        await reader.close()
