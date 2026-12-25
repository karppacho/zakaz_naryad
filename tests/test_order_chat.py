"""A processed batch leaves the worker's photos followed by one bot message per order."""
import asyncio
import io
from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.methods import DeleteMessages, EditMessageText, SendMessage
from aiosqlite import Cursor
from PIL import Image
from test_bot_albums import albums  # noqa: F401
from test_bot_editing import editing, preview  # noqa: F401
from test_supplier_pdf import supplier_order_bytes

from zakaz.bot import BotController
from zakaz.domain import Draft, WorkLine
from zakaz.intake import IntakeProcessor
from zakaz.ocr import OCRResult
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.service import PHOTO_ALREADY_SAVED, ConflictError, DraftService
from zakaz.storage import Batch


def photo_bytes(shade):
    image = io.BytesIO()
    Image.new("RGB", (50, 50), (shade, 90, 160)).save(image, format="PNG")
    return image.getvalue()


def order(number, *, mileage=123456):
    return OCRResult("", engine="openai:test", draft=Draft(
        source_number=number, plate="М123ВС77", mileage=mileage, total=100,
        works=[WorkLine(name="ремонт", quantity=1, price=100, amount=100)],
    ))


def replies_to(flow, photo):
    return [(method, result) for method, result in flow.bot.responses
            if isinstance(method, SendMessage) and method.reply_parameters
            and method.reply_parameters.message_id == photo]


def deleted(flow):
    return {item for method in flow.bot.calls if isinstance(method, DeleteMessages) for item in method.message_ids}


def labels(message):
    return [button.text for row in (message.reply_markup.inline_keyboard if message.reply_markup else ())
            for button in row]


async def processed(flow, pages, results, *, auto_submit=True):
    ctrl, service = flow.controller, flow.service
    ctrl.settings.auto_submit = auto_submit
    batch = await service.create_batch(42)
    for message_id, (data, name) in pages.items():
        await service.add_page(42, batch.id, data, name, telegram_message=(42, message_id))
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.side_effect = results
    await flow.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    return batch


async def test_clean_orders_answer_their_photos_and_only_a_question_gets_a_card(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    batch = await processed(editing, {
        501: (supplier_order_bytes(), "first.pdf"),
        502: (photo_bytes(10), "clean.jpg"),
        503: (photo_bytes(20), "no-mileage.jpg"),
    }, [order("304"), order("305", mileage=None)])

    # Each order answers its own photo; nothing waits for a confirmation tap.
    (_, pdf_result), = replies_to(editing, 501)
    (_, photo_result), = replies_to(editing, 502)
    assert "100-ТЕСТ" in pdf_result.text and "в очереди на запись в 1С" in pdf_result.text
    assert "304" in photo_result.text and not labels(photo_result)
    store = ctrl._fill_store()
    drafts = {record.content.source_number: record for record in await service.list_drafts(42, batch.id)}
    assert await store.get(42, drafts["304"].id, drafts["304"].version, mode="test_save")
    assert await store.get(42, drafts["305"].id, drafts["305"].version, mode="test_save") is None
    # The receipt that became the progress line is gone.
    assert editing.card.message_id in deleted(editing)

    (_, card), = replies_to(editing, 503)
    assert "305" in card.text
    assert labels(card) == ["✏️ Исправить", "🤖 Обработать фото ещё раз"]

    # Correcting the order redraws its card in place and removes the question and the answer.
    await editing.callback(f"edit:{drafts['305'].id}:{drafts['305'].version}", message=card)
    await editing.callback(editing.bot.last_button("Пробег"), message=card)
    prompt = editing.bot.last_prompt()
    await editing.text("123000", reply_to=prompt, message_id=9001)
    redrawn = [result for method, result in editing.bot.responses
               if isinstance(method, EditMessageText) and method.message_id == card.message_id]
    assert "✅ Передать в 1С" in labels(redrawn[-1])
    assert {prompt.message_id, 9001} <= deleted(editing)

    await editing.callback(editing.bot.last_button("Передать в 1С"), message=redrawn[-1])
    result = editing.bot.responses[-1][1]
    assert result.message_id == card.message_id and "305" in result.text and "очереди" in result.text
    # The worker's chat holds one bot message per order, each quoting its photo;
    # every other message the bot sent along the way has been removed.
    assert len(replies_to(editing, 503)) == 1
    others = {result.message_id for method, result in editing.bot.responses
              if isinstance(method, SendMessage) and not method.reply_parameters}
    assert others <= deleted(editing)


async def test_without_1c_a_clean_order_is_saved_and_answered_at_once(editing):  # noqa: F811
    batch = await processed(editing, {601: (photo_bytes(30), "clean.jpg")}, [order("306")])
    (_, result), = replies_to(editing, 601)
    assert result.text.startswith("✅") and "306" in result.text and "сохранены в боте" in result.text
    record, = await editing.service.list_drafts(42, batch.id)
    assert record.reviewed_version == record.version


@pytest.mark.parametrize("auto_submit", [True, False])
async def test_exact_repeat_answers_its_own_photo_with_the_original_1c_number(
    editing, preview, monkeypatch, auto_submit,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    store = ctrl._fill_store()
    previous_photo = photo_bytes(35)
    previous_ocr = order("314")
    previous_ocr.draft.source_date = date(2026, 12, 2)

    original_batch = await service.create_batch(42)
    original_page = await service.add_page(42, original_batch.id, previous_photo, "original.jpg")
    original = await service.save_draft(42, original_batch.id, previous_ocr.draft, [original_page.id])
    edited = previous_ocr.draft.model_copy(update={"source_number": "316"})
    original = await service.replace_draft(42, original.id, original.version, edited)
    plan = PLAN.dump_python(prepare_fill(original.content, test_save=True), mode="json")
    await service.review_draft(42, original.id, original.version, enqueue_preview=True, test_save=True, prepared_plan=plan)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker") and await store.authorize_save(claimed, "worker")
    assert await store.finish(claimed, "worker", "done", "Записано", saved_number="26120480005")
    async with service.sessions.begin() as session:
        (await session.get(Batch, original_batch.id)).state = "archived"

    batch = await processed(editing, {
        508: (previous_photo, "repeated.jpg"), 652: (photo_bytes(36), "different.jpg"),
    }, [order("321")], auto_submit=auto_submit)
    assert ctrl.processor.ocr.recognize.call_count == 1
    (_, repeated), = replies_to(editing, 508)
    assert repeated.text.startswith("✅")
    assert "Это фото уже использовалось при записи" in repeated.text and "26120480005" in repeated.text
    assert labels(repeated) == []
    jobs = {job.draft_id: job for job in await store.list_for_owner(42)}
    records = await service.list_drafts(42, batch.id)
    receipt, = [record for record in records if record.state == PHOTO_ALREADY_SAVED]
    new_order, = [record for record in records if record.content.source_number == "321"]
    result = jobs[receipt.id]
    assert result.state == "duplicate" and result.saved_number is None and not result.commit_started
    if auto_submit:
        (_, different), = replies_to(editing, 652)
        assert "№ 321" in different.text and "26120480005" not in different.text
        assert jobs[new_order.id].state == "queued"
    else:
        assert new_order.id not in jobs
    assert receipt.content.source_number is None and not receipt.content.works
    assert not receipt.test_save_eligible
    with pytest.raises(ConflictError):
        await service.replace_draft(42, receipt.id, receipt.version, edited)
    with pytest.raises(ConflictError):
        await store.enqueue(42, receipt.id, receipt.version)
    with pytest.raises(ConflictError):
        await service.review_draft(42, receipt.id, receipt.version, enqueue_preview=True, test_save=True)

    await service.initialize(recover_interrupted=True)
    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    assert len(replies_to(editing, 508)) == 1
    assert ctrl.processor.ocr.recognize.call_count == 1


async def test_saved_photo_reply_retries_after_restart_without_1c(editing, monkeypatch):  # noqa: F811
    ctrl, service, telegram = editing.controller, editing.service, editing.bot
    original_photo = photo_bytes(37)
    original = order("316").draft
    original.source_date = date(2026, 12, 3)
    original_batch = await service.create_batch(42)
    page = await service.add_page(42, original_batch.id, original_photo, "original.jpg")
    saved = await service.save_draft(42, original_batch.id, original, [page.id])
    plan = PLAN.dump_python(prepare_fill(saved.content, test_save=True), mode="json")
    store = ctrl._fill_store()
    await service.review_draft(42, saved.id, saved.version, enqueue_preview=True, test_save=True, prepared_plan=plan)
    job = await store.claim("worker")
    assert await store.begin(job, "worker") and await store.authorize_save(job, "worker")
    assert await store.finish(job, "worker", "done", "Записано", saved_number="26120380054")
    async with service.sessions.begin() as session:
        (await session.get(Batch, original_batch.id)).state = "archived"

    failed_sends = 0
    send = type(telegram).__call__

    async def fail_twice(instance, method, request_timeout=None):
        nonlocal failed_sends
        if (failed_sends < 2 and isinstance(method, SendMessage) and method.reply_parameters
                and method.reply_parameters.message_id == 661):
            failed_sends += 1
            raise TimeoutError("network disconnected")
        return await send(instance, method, request_timeout)

    monkeypatch.setattr(type(telegram), "__call__", fail_twice)
    await processed(editing, {661: (original_photo, "repeated.jpg")}, [])
    await ctrl.fill_status_messages.deliver_pending_saved_photos(telegram)
    assert failed_sends == 2 and replies_to(editing, 661) == []
    assert len(await store.pending_notices(photo_receipts=True)) == 1
    assert await store.pending_notices() == []

    await service.initialize(recover_interrupted=True)
    restarted = BotController(service, ctrl.settings)
    await restarted.fill_status_messages.deliver_pending_saved_photos(telegram)
    await restarted.fill_status_messages.deliver_pending_saved_photos(telegram)
    (_, reply), = replies_to(editing, 661)
    assert "Это фото уже использовалось при записи" in reply.text and "26120380054" in reply.text
    assert await store.pending_notices(photo_receipts=True) == []
    assert restarted.fill_runner is None and await store.claim("must-remain-empty") is None


async def test_unreadable_photo_is_answered_with_a_retry(editing):  # noqa: F811
    await processed(editing, {
        701: (photo_bytes(40), "fine.jpg"), 702: (photo_bytes(50), "blurred.jpg"),
    }, [order("307"), RuntimeError("Не прочитано")])
    (_, fine), = replies_to(editing, 701)
    (method, failure), = replies_to(editing, 702)
    assert "307" in fine.text
    assert failure.text.startswith("⚠️") and labels(failure) == ["Повторить распознавание"]
    assert method.reply_markup.inline_keyboard[0][0].callback_data.startswith("process:")


async def test_uploaded_album_remembers_each_photo_message(albums):  # noqa: F811
    await albums.upload()
    await albums.upload()
    await albums.settle()
    batch, = await albums.service.list_batches(42)
    assert sorted((await albums.service.page_messages(42, batch.id)).values()) == [1, 2]


def answers(bot, photo):
    return [call for call in bot.calls if isinstance(call, SendMessage) and call.reply_parameters
            and call.reply_parameters.message_id == photo]


async def recognised(flow, expected):
    """Wait for recognition and delivery to finish."""
    ctrl = flow.controller
    async with asyncio.timeout(5):
        while ctrl.processor.ocr.recognize.call_count != expected or ctrl.tasks or ctrl.auto_starts:
            await asyncio.sleep(0.02)


def reads(flow, results):
    ctrl = flow.controller
    ctrl.settings.auto_submit = True
    ctrl.settings.auto_start_seconds = 0.15
    ctrl.processor = IntakeProcessor(flow.service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.side_effect = results


async def test_album_is_recognised_without_a_start_button(albums):  # noqa: F811
    reads(albums, [order("801"), order("802")])
    await albums.upload()
    await albums.upload()
    await recognised(albums, 2)

    receipt, = [call for call in albums.bot.calls if isinstance(call, SendMessage) and "Принято" in call.text]
    assert receipt.reply_markup is None and "несколько секунд" in receipt.text
    batch, = await albums.service.list_batches(42)
    assert batch.state != "collecting"
    (first,), (second,) = answers(albums.bot, 1), answers(albums.bot, 2)
    assert "801" in first.text and "802" in second.text
    assert all("сохранены в боте" in call.text for call in (first, second))


def pause_receipt_read(monkeypatch, receipt_task):
    read_started = asyncio.Event()
    allow_read = asyncio.Event()
    fetchall = Cursor.fetchall

    async def pause_fetchall(cursor):
        # SQLite has executed the SELECT and still holds the read cursor.
        if asyncio.current_task() is receipt_task:
            read_started.set()
            await allow_read.wait()
        return await fetchall(cursor)

    monkeypatch.setattr(Cursor, "fetchall", pause_fetchall)
    return read_started, allow_read


async def test_photo_arrives_during_album_receipt_database_read(albums, monkeypatch):  # noqa: F811
    reads(albums, [order("801"), order("802")])
    ctrl = albums.controller
    await albums.upload()
    album, = ctrl.album_receipts.values()
    first_receipt = album.task
    read_started, allow_read = pause_receipt_read(monkeypatch, first_receipt)
    next_photo_registered = asyncio.Event()
    begin_album = ctrl._begin_album

    def register_next_photo(message, user_id):
        receipt = begin_album(message, user_id)
        next_photo_registered.set()
        return receipt

    monkeypatch.setattr(ctrl, "_begin_album", register_next_photo)
    async with asyncio.timeout(5):
        await read_started.wait()
        async with asyncio.TaskGroup() as uploads:
            uploads.create_task(albums.upload())
            try:
                await next_photo_registered.wait()
            finally:
                allow_read.set()
        await first_receipt

    await recognised(albums, 2)
    receipt, = [call for call in albums.bot.calls if isinstance(call, SendMessage) and "Принято" in call.text]
    assert receipt.text.startswith("Принято фото: 2.")
    assert answers(albums.bot, 1) and answers(albums.bot, 2)


async def test_restart_after_close_during_album_receipt_database_read(albums, monkeypatch):  # noqa: F811
    ctrl = albums.controller
    await albums.upload()
    album, = ctrl.album_receipts.values()
    read_started, allow_read = pause_receipt_read(monkeypatch, album.task)
    async with asyncio.timeout(5):
        await read_started.wait()
        shutdown = asyncio.create_task(ctrl.close())
        try:
            await asyncio.sleep(0)
        finally:
            allow_read.set()
        await shutdown
    assert not album.task.cancelled()
    assert not any(isinstance(call, SendMessage) for call in albums.bot.calls)
    await albums.service.close()

    restarted = DraftService(ctrl.settings)
    try:
        await restarted.initialize(recover_interrupted=True)
        async with restarted.engine.connect() as connection:
            assert (await connection.exec_driver_sql("PRAGMA integrity_check")).scalar_one() == "ok"
        batch, = await restarted.list_batches(42)
        stored, = await restarted.list_pages(42, batch.id)
        original = albums.bot.images["file-1"]
        assert stored.path.read_bytes() == original
        replay = await restarted.add_page(42, batch.id, original)
        added = await restarted.add_page(42, batch.id, photo_bytes(100))
        assert replay.duplicate and replay.id == stored.id
        assert {page.id for page in await restarted.list_pages(42, batch.id)} == {stored.id, added.id}
    finally:
        await restarted.close()


async def test_each_new_photo_puts_the_start_off(albums, monkeypatch):  # noqa: F811
    reads(albums, [order("803"), order("804")])
    ctrl = albums.controller
    first_delay_elapsed = asyncio.Event()
    second_delay_elapsed = asyncio.Event()
    delays = iter((first_delay_elapsed, second_delay_elapsed))
    auto_start = ctrl._auto_start

    async def start_on_signal(user_id, batch_id, upload, _delay):
        await next(delays).wait()
        await auto_start(user_id, batch_id, upload, delay=0)

    monkeypatch.setattr(ctrl, "_auto_start", start_on_signal)
    await albums.upload(group=None)
    first_timer, = ctrl.auto_starts.values()
    download_started = asyncio.Event()
    first_timer_waiting = asyncio.Event()
    allow_download = asyncio.Event()
    download = albums.bot.download
    upload_lock, = ctrl.upload_locks.values()
    acquire = upload_lock.acquire

    async def pause_download(*args, **kwargs):
        download_started.set()
        await allow_download.wait()
        return await download(*args, **kwargs)

    async def observe_lock():
        if asyncio.current_task() is first_timer:
            first_timer_waiting.set()
        return await acquire()

    monkeypatch.setattr(albums.bot, "download", pause_download)
    monkeypatch.setattr(upload_lock, "acquire", observe_lock)
    async with asyncio.timeout(5):
        async with asyncio.TaskGroup() as uploads:
            uploads.create_task(albums.upload(group=None))
            try:
                await download_started.wait()
                first_delay_elapsed.set()
                await first_timer_waiting.wait()
            finally:
                allow_download.set()

    second_timer, = ctrl.auto_starts.values()
    assert second_timer is not first_timer
    await asyncio.wait({first_timer}, timeout=5)
    assert first_timer.cancelled() and not ctrl.tasks
    assert not ctrl.processor.ocr.recognize.called
    second_delay_elapsed.set()
    await recognised(albums, 2)

    batch, = await albums.service.list_batches(42)
    assert len(await albums.service.list_pages(42, batch.id)) == 2
    receipts = [call for call in albums.bot.calls
                if isinstance(call, (SendMessage, EditMessageText)) and (call.text or "").startswith("Принято")]
    assert receipts[-1].text.startswith("Принято фото: 2.") and all(call.reply_markup is None for call in receipts)
    assert answers(albums.bot, 1) and answers(albums.bot, 2)


async def test_photo_sent_after_the_start_opens_a_new_batch(albums):  # noqa: F811
    reads(albums, [order("805"), order("806")])
    await albums.upload(group=None)
    await recognised(albums, 1)
    await albums.upload(group=None)
    await recognised(albums, 2)

    batches = await albums.service.list_batches(42)
    assert len(batches) == 2 and all(batch.state != "collecting" for batch in batches)
    assert "806" in answers(albums.bot, 2)[0].text


@pytest.mark.parametrize("repeat_same_image", [True, False])
async def test_discrepancy_blocks_archived_repeat_without_a_successful_photo_receipt(
    editing, repeat_same_image,  # noqa: F811
):
    from zakaz.one_c_fill_evidence import SaveEvidence

    ctrl, service = editing.controller, editing.service
    store = ctrl._fill_store()
    photo = photo_bytes(44)
    content = order("316").draft
    content.source_date = date(2026, 12, 3)
    original_batch = await service.create_batch(42)
    original_page = await service.add_page(42, original_batch.id, photo, "source.jpg")
    original = await service.save_draft(42, original_batch.id, content, [original_page.id])
    prepared = prepare_fill(original.content, test_save=True)
    plan = PLAN.dump_python(prepared, mode="json")
    await service.review_draft(42, original.id, original.version, enqueue_preview=True, test_save=True, prepared_plan=plan)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker")
    evidence = SaveEvidence(
        planned_mileage=prepared.header.mileage, before_click_mileage=prepared.header.mileage,
        readback_mileage=prepared.header.mileage - 1, document_date=prepared.header.date.isoformat(),
    )
    number = "26120380154"
    assert await store.authorize_save(claimed, "worker", evidence=evidence)
    assert await store.finish(claimed, "worker", "discrepancy", "", saved_number=number, evidence=evidence)
    original_job = await store.get(42, original.id, original.version, mode="test_save")
    assert original_job.state == "discrepancy" and original_job.saved_number == number
    assert [job.row_id for job in await store.pending_notices(saved=False)] == [original_job.row_id]
    assert not original_job.pdf_receipt and not await store.pending_notices(saved=True)

    exact_while_open_batch = await service.create_batch(42)
    open_repeat = await service.add_page(42, exact_while_open_batch.id, photo, "repeat.jpg")
    attached = await service.reuse_photo_draft(42, exact_while_open_batch.id, open_repeat.id)
    assert attached.id == original.id and attached.reused

    async with service.sessions.begin() as session:
        (await session.get(Batch, original_batch.id)).state = "archived"
    repeat_batch = await service.create_batch(42)
    repeat_photo = photo if repeat_same_image else photo_bytes(53)
    repeated_page = await service.add_page(42, repeat_batch.id, repeat_photo, "again.jpg", telegram_message=(42, 680))
    assert await service.reuse_photo_draft(42, repeat_batch.id, repeated_page.id) is None
    repeated = await service.save_draft(42, repeat_batch.id, content, [repeated_page.id], photo_source=content)
    assert repeated.id != original.id and repeated.state != PHOTO_ALREADY_SAVED
    await service.review_draft(42, repeated.id, repeated.version, enqueue_preview=True, test_save=True, prepared_plan=plan)
    blocked = await store.get(42, repeated.id, repeated.version, mode="test_save")
    assert blocked.state == "failed" and blocked.saved_number is None and not blocked.commit_started
    assert number not in blocked.detail
    assert not await store.pending_notices(saved=True)
    assert not await store.pending_notices(photo_receipts=True)
    assert not await store.claim("must-not-write")
