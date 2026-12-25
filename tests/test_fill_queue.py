import asyncio
import threading
from dataclasses import replace
from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_service import service, stored_draft  # noqa: F401

from zakaz.domain import Draft
from zakaz.fill_dispatch import FillQueueRunner
from zakaz.fill_jobs import FillJobStore
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_fill import prepare_fill
from zakaz.one_c_fill_form import FillResult, _NewForm
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import (
    OneCFillWaiting,
    OneCReadWorker,
    OneCUnavailableError,
    _BrowserSession,
)
from zakaz.storage import Base, CurrentFleetVehicleRow, ServiceMeta

CERTIFICATE = "1234567890"


@pytest.fixture
def plan():
    return prepare_fill(Draft(plate="А001ВС77", mileage=700))


@pytest.fixture
async def current_fleet(tmp_path, plan):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'current-fleet.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all,
                                tables=[ServiceMeta.__table__, CurrentFleetVehicleRow.__table__])
        store = HistoryStore(async_sessionmaker(engine))
        await store.replace_current_fleet((FleetVehicle("001", plan.header.plate, registration_certificate=CERTIFICATE),),
                                         started_at=datetime.now(UTC))
        yield store
    finally:
        await engine.dispose()


@pytest.fixture
def bound_plan(plan):
    return replace(plan, header=replace(plan.header, recovered_plate_certificate=CERTIFICATE))


async def test_preview_uses_existing_browser_and_passes_live_cancel_flag(monkeypatch, tmp_path, plan, current_fleet, bound_plan):
    browser = _BrowserSession(tmp_path, tmp_path, "")
    browser.start = Mock()
    browser.close = Mock()
    browser.pump = lambda: threading.Event().wait(0.002)
    result = FillResult(("Пробег",), ("Дата",))
    observed = []

    def fill(source, submitted, *, cancelled):
        observed.append((source, submitted, cancelled.is_set(), threading.get_ident()))
        return result

    monkeypatch.setattr("zakaz.one_c_fill_form.fill_new_form", fill)
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser)
    try:
        assert await CachedHistoryReader(current_fleet, worker).preview_fill(plan) is result
        assert observed == [(browser, bound_plan, False, worker._thread.ident)]
        assert worker._thread.ident != threading.get_ident()
    finally:
        await worker.close()


async def test_save_requests_authorization_on_the_original_loop(monkeypatch, tmp_path, plan, current_fleet, bound_plan):
    browser = _BrowserSession(tmp_path, tmp_path, "")
    browser.start, browser.close = Mock(), Mock()
    browser.pump = lambda: threading.Event().wait(0.002)
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser)
    result = FillResult(("Пробег",), (), "26112080015")
    approved = []

    async def authorize():
        approved.append((asyncio.get_running_loop(), threading.get_ident()))
        return True

    def save(source, supplied, *, authorize_save, cancelled, close_when_finished):
        assert threading.get_ident() == worker._thread.ident and supplied == bound_plan
        assert close_when_finished and source is browser and not cancelled.is_set() and authorize_save()
        return result

    monkeypatch.setattr("zakaz.one_c_test_save.save_new_test_order", save)
    try:
        assert await CachedHistoryReader(current_fleet, worker).save_test_order(plan, authorize) == result
        assert approved == [(asyncio.get_running_loop(), threading.get_ident())]
    finally:
        await worker.close()


async def test_expired_save_cancels_pending_async_permission(tmp_path, plan):
    browser = Mock()
    browser.pump = lambda: threading.Event().wait(0.002)
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser, _preview_timeout=0.3)
    requested, abandoned = asyncio.Event(), asyncio.Event()
    may_click = []

    async def authorize():
        requested.set()
        try:
            await asyncio.Event().wait()
        finally:
            abandoned.set()

    def save(_plan, authorize_save, _cancelled):
        may_click.append(authorize_save())
        return FillResult((), ("Отменено",))

    browser.save_test_order.side_effect = save
    try:
        task = asyncio.create_task(worker.save_test_order(plan, authorize))
        await asyncio.wait_for(requested.wait(), 1)
        with pytest.raises(OneCUnavailableError, match="Истекло время"):
            await task
        await asyncio.wait_for(abandoned.wait(), 1)
    finally:
        await worker.close()
    assert may_click == [False]


@pytest.mark.parametrize("bulk", [False, True])
async def test_busy_cache_rejects_preview_immediately_without_scheduling_it(plan, bulk, current_fleet):
    reader = AsyncMock()
    cache = CachedHistoryReader(current_fleet, reader)
    cache._bulk_scanning = bulk
    async with cache._browser:
        with pytest.raises(OneCFillWaiting, match="сверка|занят"):
            await asyncio.wait_for(cache.preview_fill(plan), 0.3)
    reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("busy", ["read", "pdf"])
async def test_busy_read_returns_fill_to_durable_queue_then_fills_once(service, plan, busy, current_fleet, bound_plan):  # noqa: F811
    _, _, record = await stored_draft(service)
    store = FillJobStore(service.sessions)
    key = (200, record.id, record.version)
    await store.enqueue(*key)
    reader = AsyncMock()
    reader.preview_fill.return_value = FillResult(("Пробег",), ())
    cache = CachedHistoryReader(current_fleet, reader)
    requeued, completed = asyncio.Event(), asyncio.Event()
    observed = []

    async def notify(job):
        if job.state == "queued":
            observed.append(await store.get(*key))
            requeued.set()
        elif job.state == "done":
            completed.set()

    runner = FillQueueRunner(store, AsyncMock(return_value=plan), cache.preview_fill, notify)
    runner.POLL_SECONDS = 0.05
    occupied = cache._background_pdf_browser() if busy == "pdf" else cache._interactive_browser()
    try:
        async with occupied:
            runner.start()
            await asyncio.wait_for(requeued.wait(), 3)
            assert observed[0].state == "queued" and "занят" in observed[0].detail
            reader.preview_fill.assert_not_awaited()
        await asyncio.wait_for(completed.wait(), 3)
        assert (await store.get(*key)).state == "done"
        reader.preview_fill.assert_awaited_once_with(bound_plan)
    finally:
        await runner.close()


def test_fill_waits_for_login_before_looking_for_create():
    browser = Mock()
    browser._page.side_effect = OneCUnavailableError("Войдите в 1С")
    with pytest.raises(OneCFillWaiting, match="Войдите"):
        _NewForm.open(browser)


async def test_failed_browser_start_does_not_admit_fill_job(tmp_path, plan):
    browser = Mock()
    browser.start.side_effect = OSError("private")
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser)
    try:
        with pytest.raises(OneCFillWaiting):
            await worker.preview_fill(plan)
        browser.preview_fill.assert_not_called()
    finally:
        await worker.close()


async def test_browser_error_from_an_admitted_fill_keeps_its_uncertain_outcome(tmp_path, plan, current_fleet):
    browser = Mock()
    browser.pump = lambda: threading.Event().wait(0.002)
    browser.preview_fill.side_effect = OneCUnavailableError("Связь с 1С потеряна после открытия формы.")
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser)
    try:
        with pytest.raises(OneCUnavailableError) as error:
            await CachedHistoryReader(current_fleet, worker).preview_fill(plan)
        assert error.value is browser.preview_fill.side_effect
        assert not isinstance(error.value, OneCFillWaiting)
        browser.preview_fill.assert_called_once()
    finally:
        await worker.close()


async def test_expired_preview_does_not_open_form_later_when_worker_is_ready(tmp_path, plan):
    pump_started, release = threading.Event(), threading.Event()
    browser = Mock()

    def pump():
        pump_started.set()
        release.wait(1)

    browser.pump = pump
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser, _preview_timeout=0.05)
    try:
        await worker.start()
        assert await asyncio.to_thread(pump_started.wait, 1)
        with pytest.raises(OneCFillWaiting, match="ожидания свободного браузера"):
            await worker.preview_fill(plan)
        release.set()
        for _ in range(100):
            if not worker._pending:
                break
            await asyncio.sleep(0.005)
        assert not worker._pending
        browser.preview_fill.assert_not_called()
    finally:
        release.set()
        await worker.close()


async def test_fill_timeout_cancels_inflight_adapter_and_prevents_concurrent_use(tmp_path, plan):
    entered, saw_cancel, release = threading.Event(), threading.Event(), threading.Event()
    browser = Mock()
    browser.pump = lambda: release.wait(0.002)

    def fill(submitted, cancelled):
        assert submitted is plan
        entered.set()
        if cancelled.wait(2):
            saw_cancel.set()
        release.wait(2)

    browser.preview_fill = Mock(side_effect=fill)
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser, _preview_timeout=0.2)
    try:
        task = asyncio.create_task(worker.preview_fill(plan))
        assert await asyncio.to_thread(entered.wait, 1)
        with pytest.raises(OneCUnavailableError, match="Истекло время") as expired:
            await task
        assert not isinstance(expired.value, OneCFillWaiting)
        assert await asyncio.to_thread(saw_cancel.wait, 1)
        with pytest.raises(OneCFillWaiting, match="уже выполняет"):
            await worker.preview_fill(plan)
        browser.preview_fill.assert_called_once()
    finally:
        release.set()
        await worker.close()
