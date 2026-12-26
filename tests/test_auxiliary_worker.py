"""An auxiliary read must borrow the existing broker, never a write session."""

import asyncio
import threading
import time
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zakaz import base_export_browser as adapter
from zakaz.base_export import ExportError, ExportStore, OrderKey, PdfJob, Period
from zakaz.base_export_batch import collect_period
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_worker import (
    AuxiliaryReadError,
    OneCBackgroundDeferred,
    OneCFillWaiting,
    OneCReadError,
    OneCReadWorker,
    OneCUnavailableError,
)

PERIOD = Period(date(2026, 12, 21), date(2026, 12, 22))


def job(base):
    return PdfJob(OrderKey(base, "А123ВС00", "26122280001", "22.12.2026 12:00:00"), "revision")


@pytest.fixture
async def broker(tmp_path):
    backend = SimpleNamespace(
        start=Mock(), close=Mock(), pump=lambda: time.sleep(0.004),
        beta_orders=Mock(side_effect=AssertionError("write route")),
        order_register=Mock(side_effect=AssertionError("Alpha")),
        read_current=Mock(return_value="manual"),
    )
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend)
    try:
        yield worker, backend
    finally:
        await worker.close()
        backend.beta_orders.assert_not_called()
        backend.order_register.assert_not_called()


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
async def test_auxiliary_exports_share_worker_without_starting_or_writing(broker, tmp_path, monkeypatch, base):
    worker, backend = broker
    store = ExportStore(tmp_path, base)
    with pytest.raises(OneCBackgroundDeferred):
        await worker.export_base_register(store, PERIOD)
    backend.start.assert_not_called()
    await worker.start()
    seen = []

    def capture(browser, directory, request, cancelled):
        assert browser is backend and directory is store and not cancelled.is_set()
        seen.append((threading.get_ident(), request))
        return "handled"

    monkeypatch.setattr(adapter, "refresh_browser_register", capture)
    monkeypatch.setattr(adapter, "fetch_browser_pdf", capture)
    assert await worker.export_base_register(store, PERIOD) == "handled"
    assert await worker.export_base_pdf(store, job(base)) == "handled"
    assert seen == [(worker._thread.ident, PERIOD), (worker._thread.ident, job(base))]
    assert worker._thread.ident != threading.get_ident()
    backend.start.assert_called_once()
    with pytest.raises(OneCReadError):
        await worker.history("А123ВС00", base="Gamma")
    with pytest.raises(OneCReadError):
        await worker.export_base_register(ExportStore(tmp_path, "Alpha"), PERIOD)
    with pytest.raises(OneCReadError):
        await worker.export_base_pdf(store, job("Beta" if base == "Gamma" else "Gamma"))
    assert len(seen) == 2


@pytest.mark.parametrize("block", ["engine", "beta", "contract"])
async def test_auxiliary_read_defers_to_held_order_or_contract(broker, tmp_path, monkeypatch, block):
    worker, backend = broker
    grab = Mock()
    monkeypatch.setattr(adapter, "refresh_browser_register", grab)
    await worker.start()
    held = SimpleNamespace(_held_mileage_form=object())
    if block == "engine":
        backend._held_mileage_form = held._held_mileage_form
    elif block == "beta":
        backend._beta_orders = held
    else:
        ready, resume = threading.Event(), threading.Event()

        def collect(*args, **kwargs):
            ready.set()
            resume.wait(5)
            yield
            return "finished"

        backend.collect_contract_base = collect
        task = asyncio.create_task(worker.collect_contract_base("Alpha"))
        assert await asyncio.to_thread(ready.wait, 2)
    try:
        with pytest.raises(OneCBackgroundDeferred):
            await worker.export_base_register(ExportStore(tmp_path, "Gamma"), PERIOD)
        grab.assert_not_called()
    finally:
        if block == "contract":
            resume.set()
            assert await task == "finished"


async def test_real_request_cancels_auxiliary_read_before_taking_the_browser(broker, tmp_path, monkeypatch):
    worker, backend = broker
    await worker.start()
    started, cleaned = threading.Event(), threading.Event()

    def grab(browser, directory, period, cancelled):
        started.set()
        assert cancelled.wait(4)
        cleaned.set()
        raise ExportError("cancelled")

    def foreground(*args):
        assert cleaned.is_set()
        return "order"

    backend.read_current = foreground
    monkeypatch.setattr(adapter, "refresh_browser_register", grab)
    store = ExportStore(tmp_path, "Beta")
    active = asyncio.create_task(worker.export_base_register(store, PERIOD))
    assert await asyncio.to_thread(started.wait, 2)
    with pytest.raises(OneCBackgroundDeferred):
        await worker.export_base_pdf(store, job(store.base))
    assert await worker.read_current("А123ВС00") == "order"
    with pytest.raises(OneCBackgroundDeferred):
        await active


@pytest.mark.parametrize("for_fill", [True, False])
async def test_manual_order_interrupts_batch_at_outer_cache_lock(broker, tmp_path, monkeypatch, for_fill):
    worker, backend = broker
    await worker.start()
    cache = CachedHistoryReader(Mock(), worker)
    entered, cleaned = threading.Event(), threading.Event()

    def interruptible(browser, store, period, stop):
        entered.set()
        if not stop.wait(3):
            raise AssertionError("manual request did not interrupt the batch")
        cleaned.set()
        raise ExportError("cancelled")

    monkeypatch.setattr(adapter, "refresh_browser_register", interruptible)
    task = asyncio.create_task(collect_period(cache, tmp_path, "Beta", PERIOD))
    try:
        assert await asyncio.to_thread(entered.wait, 2)
        async with cache._interactive_browser(for_fill=for_fill):
            assert cleaned.is_set()
            assert await worker.read_current("А123ВС00") == "manual"
    finally:
        with pytest.raises(ExportError, match="^busy$"):
            await task
    backend.read_current.assert_called_once()


@pytest.mark.parametrize("stage", ["search", "print", "PRIVATE TEXT"])
async def test_auxiliary_error_never_exposes_native_exception(broker, tmp_path, monkeypatch, stage):
    worker, _ = broker
    await worker.start()
    monkeypatch.setattr(adapter, "fetch_browser_pdf", Mock(side_effect=ExportError(stage)))
    with pytest.raises(OneCReadError) as error:
        await worker.export_base_pdf(ExportStore(tmp_path, "Gamma"), job("Gamma"))
    assert "PRIVATE" not in str(error.value)
    assert error.value.stage == (stage if stage != "PRIVATE TEXT" else "read")


async def test_manual_request_before_export_starts_never_returns_false_success(broker, tmp_path, monkeypatch):
    worker, backend = broker
    ready, resume = threading.Event(), threading.Event()

    def pump():
        ready.set()
        resume.wait(4)
        time.sleep(0.004)

    backend.pump = pump
    grab = Mock()
    monkeypatch.setattr(adapter, "refresh_browser_register", grab)
    await worker.start()
    try:
        assert await asyncio.to_thread(ready.wait, 2)
        active = asyncio.create_task(worker.export_base_register(ExportStore(tmp_path, "Gamma"), PERIOD))
        await asyncio.sleep(0)
        assert worker._job is not None
        cancelled = worker._job.cancelled
        manual = asyncio.create_task(worker.read_current("А123ВС00"))
        assert await asyncio.to_thread(cancelled.wait, 1)
        resume.set()
        assert await asyncio.wait_for(manual, 2) == "manual"
        with pytest.raises(OneCBackgroundDeferred):
            await asyncio.wait_for(active, 2)
        grab.assert_not_called()
    finally:
        resume.set()


async def test_timeout_keeps_browser_reserved_until_cleanup(broker, tmp_path, monkeypatch):
    worker, _ = broker
    worker._register_timeout = 0.1
    await worker.start()
    cancelled, resume = threading.Event(), threading.Event()

    def grab(browser, directory, period, stop):
        if stop.wait(3):
            cancelled.set()
        resume.wait(3)
        raise ExportError("cancelled")

    monkeypatch.setattr(adapter, "refresh_browser_register", grab)
    store = ExportStore(tmp_path, "Gamma")
    try:
        with pytest.raises(OneCUnavailableError):
            await worker.export_base_register(store, PERIOD)
        assert await asyncio.to_thread(cancelled.wait, 1)
        with pytest.raises(OneCBackgroundDeferred):
            await worker.export_base_register(store, PERIOD)
    finally:
        resume.set()


async def test_cancelled_caller_does_not_release_browser_before_actual_cleanup(broker, tmp_path, monkeypatch):
    worker, backend = broker
    await worker.start()
    entered, restoring, resume = threading.Event(), threading.Event(), threading.Event()

    def read(browser, store, period, stop):
        entered.set()
        assert stop.wait(3)
        restoring.set()
        assert resume.wait(4)
        raise ExportError("cancelled")

    monkeypatch.setattr(adapter, "refresh_browser_register", read)
    store = ExportStore(tmp_path, "Beta")
    task = asyncio.create_task(worker.export_base_register(store, PERIOD))
    assert await asyncio.to_thread(entered.wait, 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await asyncio.to_thread(restoring.wait, 1)
    manual = asyncio.create_task(worker.read_current("А123ВС00"))
    try:
        await asyncio.sleep(0.06)
        assert not manual.done()
        backend.read_current.assert_not_called()
        with pytest.raises(OneCBackgroundDeferred):
            await worker.export_base_register(store, PERIOD)
    finally:
        resume.set()
        assert await asyncio.wait_for(manual, 2) == "manual"


async def test_interrupted_restore_protects_only_affected_base_until_original_is_verified(
    broker, tmp_path, monkeypatch,
):
    worker, backend = broker
    await worker.start()
    entered = threading.Event()
    proof = Mock()
    proof.verify_restored_origin.side_effect = ExportError("private")

    def read(browser, store, request, stop):
        entered.set()
        assert stop.wait(3)
        browser._auxiliary_restore_pending = {store.base: proof}
        raise ExportError("restore")

    monkeypatch.setattr(adapter, "refresh_browser_register", read)
    store = ExportStore(tmp_path, "Beta")
    task = asyncio.create_task(worker.export_base_register(store, PERIOD))
    assert await asyncio.to_thread(entered.wait, 1)
    assert await worker.read_current("А123ВС00") == "manual"
    with pytest.raises(AuxiliaryReadError) as error:
        await task
    assert error.value.stage == "restore"
    with pytest.raises(OneCFillWaiting):
        await worker.preview_fill(SimpleNamespace(target_base="Beta"))
    with pytest.raises(OneCReadError, match="Beta"):
        await worker.collect_contract_base("Beta")
    with pytest.raises(OneCReadError, match="Beta"):
        await worker.history("А123ВС00", base="Beta")
    assert "Beta" in backend._auxiliary_restore_pending
    proof.verify_restored_origin.side_effect = None
    monkeypatch.setattr(adapter, "refresh_browser_register", lambda *_: "restored")
    assert await worker.export_base_register(store, PERIOD) == "restored"
    assert backend._auxiliary_restore_pending == {}
