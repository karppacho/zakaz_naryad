"""Verify shutdown and recovery while the saved receipt owns the shared 1C browser."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from test_bot_editing import editing, png_bytes, review_button, wait_fill_job  # noqa: F401
from test_saved_order_pdf_delivery import (
    document,
    eventually,
    media_edits,
    receipt_flow,
    saved_order,
)
from test_test_order_save import save_reader  # noqa: F401

from zakaz.fill_dispatch import FillQueueRunner, NoticeOutcome
from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_worker import OneCReadError


async def test_shutdown_cancels_print_and_restart_drains_fill_queue(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    save_reader.history.side_effect = OneCReadError("Печатная форма ещё недоступна.")
    printing, cancelled = asyncio.Event(), asyncio.Event()

    async def blocked_print(_order, *, saved_order):
        assert saved_order
        printing.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    save_reader.history_order_with_pdf.side_effect = blocked_print
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)
    save_reader.history.side_effect = None
    save_reader.history.return_value = (order,)
    await asyncio.wait_for(printing.wait(), 5)

    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes("black"))
    changed = editing.record.content.model_copy(update={"source_number": "325", "mileage": 234567})
    draft = await editing.service.save_draft(42, batch.id, changed, [page.id])
    store = FillJobStore(editing.service.sessions)
    await store.enqueue(42, draft.id, draft.version)
    await editing.controller.start_fill_queue(editing.bot)

    async def waiting_for_browser():
        queued = await store.get(42, draft.id, draft.version)
        return queued.state == "queued" and "занят" in queued.detail

    await eventually(waiting_for_browser)
    assert not cancelled.is_set()
    save_reader.preview_fill.assert_not_awaited()
    runner = editing.controller.fill_runner
    await asyncio.wait_for(runner.close(), 5)
    assert cancelled.is_set()
    assert len(await store.pending_notices(saved=True)) == 1
    assert not media_edits(editing)

    editing.controller.fill_runner = None
    save_reader.history_order_with_pdf.side_effect = None
    save_reader.history_order_with_pdf.return_value = document(order)
    await editing.controller.start_fill_queue(editing.bot)
    await wait_fill_job(store, draft.id, draft.version, "done")

    async def delivered():
        return media_edits(editing) and not await store.pending_notices(saved=True)

    await eventually(delivered)
    (edit,) = media_edits(editing)
    assert (edit.chat_id, edit.message_id) == (42, editing.save_card.message_id)
    save_reader.preview_fill.assert_awaited_once()
    save_reader.save_test_order.assert_awaited_once()


async def test_busy_fill_queue_does_not_increase_pdf_retry_backoff():
    job = SimpleNamespace(row_id=41, attempt=1)
    pending = AsyncMock(side_effect=lambda **query: [job] if not query["after_id"] else [])
    store = SimpleNamespace(pending_notices=pending, notified=AsyncMock(), release=AsyncMock())
    waiting = asyncio.Event()
    runner = None

    async def notify(_job):
        if not waiting.is_set():
            waiting.set()
            return NoticeOutcome.WAITING_FOR_FILL
        runner.stopping.set()
        runner.pdf_notices.set()
        return True

    runner = FillQueueRunner(store, AsyncMock(), AsyncMock(), notify)
    delivery = asyncio.create_task(runner._deliver(runner.pdf_notices, saved=True))
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        assert not runner.pdf_retries
        store.notified.assert_not_awaited()
        runner.pdf_notices.set()
        await asyncio.wait_for(delivery, 1)
        store.notified.assert_awaited_once_with(job)
    finally:
        runner.stopping.set()
        runner.pdf_notices.set()
        await asyncio.gather(delivery, return_exceptions=True)


async def test_retry_during_failed_delivery_is_not_overwritten_by_backoff():
    job = SimpleNamespace(row_id=41, attempt=1)
    pending = AsyncMock(side_effect=lambda **query: [job] if not query["after_id"] else [])
    store = SimpleNamespace(pending_notices=pending, notified=AsyncMock(), release=AsyncMock())
    failed_attempt, finish_attempt = asyncio.Event(), asyncio.Event()

    async def notify(_job):
        if not failed_attempt.is_set():
            failed_attempt.set()
            await finish_attempt.wait()
            return False
        runner.stopping.set()
        runner.pdf_notices.set()
        return True

    runner = FillQueueRunner(store, AsyncMock(), AsyncMock(), notify)
    delivery = asyncio.create_task(runner._deliver(runner.pdf_notices, saved=True))
    try:
        async with asyncio.timeout(2):
            await failed_attempt.wait()
            runner.retry_pdf_now(job)
            runner.retry_pdf_now(job)
            finish_attempt.set()
            await delivery
        assert not runner.pdf_retries
        store.notified.assert_awaited_once_with(job)
    finally:
        finish_attempt.set()
        runner.stopping.set()
        runner.pdf_notices.set()
        await asyncio.gather(delivery, return_exceptions=True)
