"""One-off auxiliary reads: synthetic worker, real isolated snapshots and PDF receipts."""

import asyncio
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from test_base_export import DAY, PERIOD, Form, values
from test_one_c_pdf import printed_form

from zakaz import repair_period_audit
from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_batch import collect_period
from zakaz.base_export_forms import fetch_pdf, refresh_register
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_worker import AuxiliaryReadError

ROWS = (values("101"), values("102"), values("103"))


class Reader:
    def __init__(self, rows=ROWS):
        self.rows = rows
        self.calls = []
        self.after_pdf = None

    async def export_base_register(self, store, period, *, cancelled=None):
        self.calls.append("register")
        form = Form(store.base)
        form.rows = self.rows
        return refresh_register(store, form, period)

    async def export_base_pdf(self, store, job, *, cancelled=None):
        self.calls.append(job.key.number)
        form = Form(store.base)
        form.pdf = printed_form(f"ЗАКАЗ-НАРЯД № {job.key.number} от {DAY:%d.%m.%Y}",
                                f"Гос. №: {job.key.plate}", store.base)
        path = fetch_pdf(store, form, job)
        if self.after_pdf:
            self.after_pdf(store, job, path)
        return path


def cached_reader(reader, **kwargs):
    return CachedHistoryReader(None, reader, **kwargs)


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
async def test_fresh_batch_releases_browser_per_operation_and_audits_off_loop(tmp_path, base, monkeypatch):
    reader = Reader()
    busy = AsyncMock(return_value=False)
    cached = cached_reader(reader, fill_queue_busy=busy)
    probe = cached._probe_browser
    observed = []

    @asynccontextmanager
    async def observe():
        async with probe():
            before = len(reader.calls)
            yield
            assert len(reader.calls) == before + 1
            observed.append(reader.calls[-1])

    original = repair_period_audit.audit_auxiliary
    loop_thread = threading.get_ident()

    def audit(store, period):
        assert threading.get_ident() != loop_thread and not cached._browser.locked()
        return original(store, period)

    monkeypatch.setattr(cached, "_probe_browser", observe)
    monkeypatch.setattr(repair_period_audit, "audit_auxiliary", audit)
    result = await collect_period(cached, tmp_path, base, PERIOD)
    assert result.complete and result.base == base and result.period == PERIOD
    assert (result.indexed, result.verified, result.vehicles) == (3, 3, 1)
    assert observed == reader.calls == ["register", "101", "102", "103"]
    assert busy.await_count == 4 and not cached._browser.locked()
    assert await collect_period(cached, tmp_path, base, PERIOD, resume=True) == result
    assert reader.calls == observed and busy.await_count == 4
    await collect_period(cached, tmp_path, base, PERIOD)
    assert reader.calls == ["register", "101", "102", "103", "register"]


async def test_unknown_plate_is_incomplete_not_a_pdf_search(tmp_path):
    reader = Reader((values(), values("102", plate="без номера"), values("103")))
    report = await collect_period(cached_reader(reader), tmp_path, "Beta", PERIOD)
    assert reader.calls == ["register", "101", "103"]
    assert not report.complete and (report.unindexed, report.indexed, report.verified) == (1, 2, 2)


@pytest.mark.parametrize("base", ["Alpha", "unknown", "../Gamma"])
async def test_invalid_base_declined_before_storage_or_browser(tmp_path, base):
    reader = Reader()
    with pytest.raises(ExportError, match="^base$"):
        await collect_period(cached_reader(reader), tmp_path, base, PERIOD)
    assert not reader.calls and not list(tmp_path.iterdir())


@pytest.mark.parametrize("problem", ["absent", "wrong_period", "failed", "tampered"])
async def test_resume_never_replaces_invalid_or_stale_snapshot(tmp_path, problem):
    reader = Reader()
    store = ExportStore(tmp_path, "Beta")
    period = PERIOD
    if problem != "absent":
        refresh_register(store, Form(store.base), PERIOD)
    if problem == "wrong_period":
        period = Period(DAY, DAY + timedelta(days=1))
    elif problem == "failed":
        with pytest.raises(ExportError):
            refresh_register(store, Form("Gamma"), PERIOD)
    elif problem == "tampered":
        path = store.directory / "register.json"
        path.write_bytes(path.read_bytes() + b" ")
    with pytest.raises(ExportError, match="period|register"):
        await collect_period(cached_reader(reader), tmp_path, store.base, period, resume=True)
    assert not reader.calls


async def test_yields_to_manual_order_then_explicit_resume_only_fetches_remaining_files(tmp_path):
    reader = Reader()
    busy = AsyncMock(side_effect=[False, False, True, False, False])
    cache = cached_reader(reader, fill_queue_busy=busy)
    with pytest.raises(ExportError, match="^busy$"):
        await collect_period(cache, tmp_path, "Beta", PERIOD)
    assert reader.calls == ["register", "101"] and not cache._browser.locked()
    result = await collect_period(cache, tmp_path, "Beta", PERIOD, resume=True)
    assert result.complete and reader.calls == ["register", "101", "102", "103"]


@pytest.mark.parametrize("outcome", ["restore", "timeout", "wrong_receipt", "cancelled"])
async def test_first_failure_stops_without_retry_or_sensitive_error_text(tmp_path, outcome):
    reader = Reader()
    cache = cached_reader(reader)
    original = reader.export_base_pdf

    async def fail(store, job, *, cancelled=None):
        if job.key.number == "101":
            return await original(store, job)
        reader.calls.append(job.key.number)
        if outcome == "restore":
            raise AuxiliaryReadError("restore")
        if outcome == "timeout":
            raise TimeoutError("private browser payload")
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return next((store.directory / "pdf").glob("*.pdf"))

    reader.export_base_pdf = fail
    with pytest.raises(asyncio.CancelledError if outcome == "cancelled" else ExportError) as caught:
        await collect_period(cache, tmp_path, "Beta", PERIOD)
    assert "private" not in str(caught.value)
    if outcome == "restore":
        assert str(caught.value) == "restore"
    assert reader.calls == ["register", "101", "102"] and not cache._browser.locked()
    store = ExportStore(tmp_path, "Beta")
    assert [job.key.number for job in store.pending_pdfs()] == ["102", "103"]
    reader.export_base_pdf = original
    assert (await collect_period(cache, tmp_path, "Beta", PERIOD, resume=True)).complete
    assert reader.calls == ["register", "101", "102", "102", "103"]


@pytest.mark.parametrize("during", ["before_pdf", "after_pdf", "audit"])
async def test_another_snapshot_with_identical_keys_cannot_finish_this_run(tmp_path, monkeypatch, during):
    reader = Reader()
    store = ExportStore(tmp_path, "Gamma")

    def change():
        refresh_register(store, Form(store.base, *ROWS), PERIOD)

    async def queue_busy():
        if during == "before_pdf" and reader.calls == ["register"]:
            change()
        return False

    if during == "after_pdf":
        reader.after_pdf = lambda *_: change()
    if during == "audit":
        original = repair_period_audit.audit_auxiliary

        def swap_after_read(store, period):
            report = original(store, period)
            change()
            return report

        monkeypatch.setattr(repair_period_audit, "audit_auxiliary", swap_after_read)
    with pytest.raises(ExportError, match="^stale$"):
        await collect_period(cached_reader(reader, fill_queue_busy=queue_busy), tmp_path, store.base, PERIOD)
    count = {"before_pdf": 0, "after_pdf": 1, "audit": 3}[during]
    assert reader.calls == ["register", "101", "102", "103"][:1 + count]


async def test_concurrent_batch_cannot_take_over_one_base_while_other_base_is_independent(tmp_path):
    reader = Reader()
    first = reader.export_base_register
    entered, finish = asyncio.Event(), asyncio.Event()

    async def wait(store, period, *, cancelled=None):
        entered.set()
        await finish.wait()
        return await first(store, period)

    reader.export_base_register = wait
    task = asyncio.create_task(collect_period(cached_reader(reader), tmp_path, "Beta", PERIOD))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = Reader()
        with pytest.raises(ExportError, match="^busy$"):
            await collect_period(cached_reader(second), tmp_path, "Beta", PERIOD)
        assert not second.calls
        assert (await collect_period(cached_reader(second), tmp_path, "Gamma", PERIOD)).complete
    finally:
        finish.set()
        await task


@pytest.mark.parametrize("old_result", [True, False])
async def test_failed_or_replayed_fresh_register_never_uses_last_good_as_new(tmp_path, old_result):
    reader = Reader()
    store = ExportStore(tmp_path, "Beta")
    previous = await reader.export_base_register(store, PERIOD)
    reader.calls.clear()
    reader.export_base_register = AsyncMock(return_value=previous)
    if not old_result:
        reader.export_base_register.side_effect = TimeoutError("private register contents")
    with pytest.raises(ExportError, match="^stale$" if old_result else "^register$"):
        await collect_period(cached_reader(reader), tmp_path, store.base, PERIOD)
    reader.export_base_register.assert_awaited_once()
    assert not reader.calls and store.snapshot() == previous


async def test_task_cancellation_during_pdf_releases_browser_and_batch_claim(tmp_path):
    reader = Reader()
    cache = cached_reader(reader)
    original = reader.export_base_pdf
    started = asyncio.Event()

    async def hold(store, job, *, cancelled=None):
        if job.key.number == "102":
            started.set()
            await asyncio.Event().wait()
        return await original(store, job)

    reader.export_base_pdf = hold
    task = asyncio.create_task(collect_period(cache, tmp_path, "Gamma", PERIOD))
    await asyncio.wait_for(started.wait(), 5)
    assert cache._browser.locked()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not cache._browser.locked() and reader.calls == ["register", "101"]
    reader.export_base_pdf = original
    report = await collect_period(cache, tmp_path, "Gamma", PERIOD, resume=True)
    assert report.complete and reader.calls == ["register", "101", "102", "103"]


async def test_deleted_pdf_at_audit_is_partial_and_not_automatically_retried(tmp_path, monkeypatch):
    original = repair_period_audit.audit_auxiliary
    reader = Reader()

    def remove_one(store, period):
        next((store.directory / "pdf").glob("*.pdf")).unlink()
        return original(store, period)

    monkeypatch.setattr(repair_period_audit, "audit_auxiliary", remove_one)
    result = await collect_period(cached_reader(reader), tmp_path, "Gamma", PERIOD)
    assert not result.complete and (result.indexed, result.verified) == (3, 2)
    assert reader.calls == ["register", "101", "102", "103"]


async def test_explicit_empty_source_needs_no_pdf_and_still_goes_through_audit(tmp_path):
    reader = Reader(())
    result = await collect_period(cached_reader(reader), tmp_path, "Beta", PERIOD)
    assert result.complete and result.indexed == result.verified == result.unindexed == 0
    assert reader.calls == ["register"]
