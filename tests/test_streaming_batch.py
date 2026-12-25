import asyncio
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import DeleteMessages, EditMessageText, SendMessage
from test_batch_delivery import button_data, sent_cards, start_batch_with_question
from test_bot_editing import editing, preview, review_button  # noqa: F401
from test_order_chat import order, photo_bytes
from test_work_suggest import FakeModel

from zakaz import batch_delivery
from zakaz.bot import BotController
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.domain import WorkLine
from zakaz.intake import IntakeProcessor
from zakaz.service import utcnow
from zakaz.storage import BatchDeliveryRow, BatchReviewDraft, FillJobRow
from zakaz.work_suggest import WorkSuggester


def questions(flow):
    return [result for method, result in flow.bot.responses if isinstance(method, SendMessage)
            and result.reply_markup and any(button.text == "Отложить заказ"
                for row in result.reply_markup.inline_keyboard for button in row)]


def order_with_question(number):
    result = order(number)
    result.draft.works = [WorkLine(name="Замена фильтра", quantity=1, price=100, amount=100)]
    return result


async def configure(flow, monkeypatch):
    ctrl, service = flow.controller, flow.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    names = ["ремонт", "Замена воздушного фильтра", "Замена салонного фильтра"]
    await CatalogStore(service.sessions).replace(
        "works", CatalogSnapshot(source_sha256="3" * 64, items=[
            CatalogItem(id=f"work-{index}", name=name) for index, name in enumerate(names)
        ]), expected_count=len(names),
    )
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    orders = {}
    ctrl.processor.ocr.recognize.side_effect = orders.__getitem__
    return orders


async def add_photos(flow, orders, photos):
    batch = await flow.service.create_batch(42)
    for shade, message_id, result in photos:
        page = await flow.service.add_page(42, batch.id, photo_bytes(shade), telegram_message=(42, message_id))
        orders[page.path] = result
    return batch


async def launch(flow, batch, *, message=None):
    await flow.callback(f"process:{batch.id}", message=message or flow.card)
    return flow.controller.tasks[batch.id]


@pytest.mark.parametrize("restart_during_hint", [False, True])
async def test_work_hint_does_not_hold_recognition_of_the_next_photo(
    editing, preview, monkeypatch, restart_during_hint,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    batch = await add_photos(editing, orders, [
        (10, 801, order_with_question("801")), (20, 802, order("802")),
    ])
    model = FakeModel()
    model_started = asyncio.Event()
    release_model = Event()
    second_saved = asyncio.Event()
    loop = asyncio.get_running_loop()
    save_draft = service.save_draft

    def wait_for_model(payload):
        loop.call_soon_threadsafe(model_started.set)
        assert release_model.wait(15)
        return model(payload)

    async def record_saved(owner, batch_id, draft, *args, **kwargs):
        record = await save_draft(owner, batch_id, draft, *args, **kwargs)
        if draft.source_number == "802":
            second_saved.set()
        return record

    monkeypatch.setattr(service, "work_suggester", WorkSuggester(wait_for_model, service.sessions))
    monkeypatch.setattr(service, "save_draft", record_saved)
    task = await launch(editing, batch)
    try:
        await asyncio.wait_for(model_started.wait(), timeout=10)
        await asyncio.wait_for(second_saved.wait(), timeout=10)
        assert not questions(editing)
        assert not await ctrl._fill_store().list_for_owner(42)
        if restart_during_hint:
            await ctrl.close()
            assert task.cancelled()
            assert (await service.get_batch(42, batch.id)).state == "interrupted"
    finally:
        release_model.set()

    restarted = None
    try:
        if restart_during_hint:
            restarted = BotController(service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
            monkeypatch.setattr(restarted, "start_fill_queue", AsyncMock())
            restarted.processor = IntakeProcessor(service, ctrl.settings)
            restarted.processor.ocr = Mock()
            await restarted.batch_delivery.restore(editing.bot)
            task, = restarted.tasks.values()
        await asyncio.wait_for(task, timeout=10)
        first, = questions(editing)
        assert "801" in first.text
        assert any("предлагает бот" in button.text for row in first.reply_markup.inline_keyboard for button in row)
        job, = await ctrl._fill_store().list_for_owner(42)
        assert (await service.get_draft(42, job.draft_id)).content.source_number == "802"
        assert model.requests == 1
        if restarted is not None:
            assert not restarted.processor.ocr.recognize.called
    finally:
        if restarted is not None:
            await restarted.close()


async def test_one_batch_with_forty_questions_delivers_one_at_a_time(editing, preview, monkeypatch):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    batch = await add_photos(editing, orders, [
        (number - 790, number, order_with_question(str(number))) for number in range(840, 800, -1)
    ])
    last_photo = asyncio.Event()
    finish_last_photo = asyncio.Event()

    async def hold_final_photo(path, result, catalog):
        if result.draft.source_number == "840":
            last_photo.set()
            await finish_last_photo.wait()
        return result

    monkeypatch.setattr(ctrl.processor, "_refine_openai_photo", hold_final_photo)
    work = await launch(editing, batch)
    await asyncio.wait_for(last_photo.wait(), timeout=40)
    first, = questions(editing)
    assert "801" in first.text
    assert not work.done()
    assert len(await service.list_drafts(42, batch.id)) == 39

    await editing.callback(button_data(first, "Замена воздушного фильтра"), message=first)
    _, confirm = editing.bot.responses[-1]
    await editing.callback(button_data(confirm, "Только для этого заказа"), message=confirm)
    ready, = sent_cards(editing)
    assert "801" in ready.text
    await editing.callback(review_button(ready), message=ready)
    for number in range(802, 804):
        shown = questions(editing)
        assert len(shown) == number - 800
        assert str(number) in shown[-1].text
        await editing.callback(button_data(shown[-1], "Отложить заказ"), message=shown[-1])
    assert not work.done()

    finish_last_photo.set()
    await asyncio.wait_for(work, timeout=10)
    assert len(questions(editing)) == 4
    for number in range(804, 841):
        shown = questions(editing)
        assert len(shown) == number - 800
        assert str(number) in shown[-1].text
        await editing.callback(button_data(shown[-1], "Отложить заказ"), message=shown[-1])
    assert len(questions(editing)) == 40
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None
    job, = await ctrl._fill_store().list_for_owner(42)
    assert (await service.get_draft(42, job.draft_id)).content.source_number == "801"


async def test_streams_forty_photos_across_batches_in_telegram_order(editing, preview, monkeypatch):  # noqa: F811
    ctrl = editing.controller
    ctrl.settings.auto_submit = True
    ctrl.settings.ocr_concurrency = 2
    orders = await configure(editing, monkeypatch)
    older = await add_photos(editing, orders, [
        (12, 802, order_with_question("802")), (11, 801, order_with_question("801")),
        *((number - 790, number, order(str(number))) for number in range(803, 821)),
    ])
    newer = await add_photos(editing, orders, [
        (41, 821, order_with_question("821")),
        *((number - 780, number, order(str(number))) for number in range(822, 841)),
    ])
    first_ocr = asyncio.Event()
    let_first_ocr_finish = asyncio.Event()
    third_ocr = asyncio.Event()
    let_third_ocr_finish = asyncio.Event()

    async def hold_ocr(path, result, catalog):
        if result.draft.source_number == "801":
            first_ocr.set()
            await let_first_ocr_finish.wait()
        if result.draft.source_number == "803":
            third_ocr.set()
            await let_third_ocr_finish.wait()
        return result

    monkeypatch.setattr(ctrl.processor, "_refine_openai_photo", hold_ocr)
    old_work = await launch(editing, older)
    await asyncio.wait_for(first_ocr.wait(), timeout=10)
    new_work = await launch(editing, newer, message=editing.card.model_copy(update={"message_id": 101}))
    await asyncio.wait_for(new_work, timeout=30)
    assert not old_work.done()
    assert not questions(editing)
    assert len(await ctrl._fill_store().list_for_owner(42, limit=40)) == 19

    let_first_ocr_finish.set()
    await asyncio.wait_for(third_ocr.wait(), timeout=10)
    first, = questions(editing)
    assert "801" in first.text
    source = next(record for record in await editing.service.list_drafts(42, older.id)
                  if record.content.source_number == "801")
    main_card_id = ctrl.order_chat.card(42, source.id)
    await editing.callback(button_data(first, "Отложить заказ"), message=first)
    _, second = questions(editing)
    assert "802" in second.text
    assert not old_work.done()

    let_third_ocr_finish.set()
    await asyncio.wait_for(old_work, timeout=30)
    assert questions(editing) == [first, second]
    assert len(await ctrl._fill_store().list_for_owner(42, limit=40)) == 37
    assert not any(isinstance(method, DeleteMessages) and
                   ({first.message_id, second.message_id, main_card_id} & set(method.message_ids))
                   for method in editing.bot.calls)
    assert not any(isinstance(method, EditMessageText) and method.message_id in (second.message_id, main_card_id)
                   and (method.text or "").startswith("Распознаю") for method in editing.bot.calls)

    await editing.callback(button_data(second, "Отложить заказ"), message=second)
    _, _, third = questions(editing)
    assert "821" in third.text
    assert ctrl.processor.ocr.recognize.call_count == 40


async def test_unclassified_first_draft_holds_its_place_after_a_temporary_failure(editing, preview, monkeypatch):  # noqa: F811
    ctrl = editing.controller
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    batch = await add_photos(editing, orders, [
        (10, 801, order_with_question("801")), (20, 802, order_with_question("802")),
    ])
    attempts = []
    auto_submit = ctrl.prepared_cards.auto_submit

    async def temporarily_unavailable(message, owner, record):
        attempts.append(record.content.source_number)
        if attempts == ["801"]:
            raise RuntimeError("Synthetic preparation failure")
        if record.content.source_number == "802":
            assert not questions(editing)
        return await auto_submit(message, owner, record)

    monkeypatch.setattr(ctrl.prepared_cards, "auto_submit", temporarily_unavailable)
    await (await launch(editing, batch))
    first, = questions(editing)
    assert "801" in first.text
    assert attempts == ["801", "802", "801"]


@pytest.mark.parametrize("state,prior_version,reserved", [
    ("cancelled", False, False), ("failed", True, False), ("uncertain", True, True), ("done", True, True),
])
async def test_stream_handles_existing_jobs_for_the_current_draft(
    editing, preview, monkeypatch, state, prior_version, reserved,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    source = order_with_question("801")
    batch = await add_photos(editing, orders, [(10, 801, source)])
    page, = await service.list_pages(42, batch.id)
    ready = await service.save_draft(42, batch.id, source.draft, [page.id])
    version = ready.version
    if prior_version:
        ready = await service.replace_draft(42, ready.id, version, ready.content.model_copy(update={"mileage": 9999}))
        assert ready.version != version
    async with service.sessions.begin() as session:
        now = utcnow()
        session.add(FillJobRow(
            owner_id=42, draft_id=ready.id, version=version, mode="test_save", state=state,
            attempt=1, detail="", pending_notice=False, queued_at=now, updated_at=now,
            save_key="reserved" if reserved else None, saved_number="990" if state == "done" else None,
        ))

    # A fully recognised batch reopens synchronously. Exercise the interrupted worker.
    await service.set_batch_state(42, batch.id, "interrupted")
    await (await launch(editing, batch))
    if reserved:
        assert not questions(editing)
    else:
        prompt, = questions(editing)
        assert "801" in prompt.text
    assert (await service.get_batch(42, batch.id)).state == "drafts_available"
    assert not ctrl.processor.ocr.recognize.called


@pytest.mark.parametrize("auto_submit", [False, True])
async def test_reprocessing_one_photo_skips_a_queue_cancellation(editing, preview, monkeypatch, auto_submit):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = auto_submit
    orders = await configure(editing, monkeypatch)
    source = order("801")
    batch = await add_photos(editing, orders, [(10, 801, source)])
    page, = await service.list_pages(42, batch.id)
    record = await service.save_draft(42, batch.id, source.draft, [page.id])
    await service.review_draft(42, record.id, record.version, enqueue_preview=True, test_save=True)
    store = ctrl._fill_store()
    await store.clear_queue(42, (await store.preview_clear(42)).token)
    if not auto_submit:
        # A switch to preview mode must not bring the same cleared draft back.
        ctrl.settings.one_c_write_enabled = False

    show = AsyncMock(wraps=ctrl._show_draft)
    monkeypatch.setattr(ctrl, "_show_draft", show)
    await service.set_batch_state(42, batch.id, "interrupted")
    await (await launch(editing, batch))

    show.assert_not_awaited()
    ctrl.start_fill_queue.assert_not_awaited()
    if not auto_submit:
        edits = [method.text for method in editing.bot.calls if isinstance(method, EditMessageText)
                 and method.message_id == editing.card.message_id]
        assert edits[-1] == "Обработка завершена. Черновик доступен в разделе «Черновики»."
    job = await store.get(42, record.id, record.version, mode="test_save")
    assert job.state == "cancelled" and job.attempt == 1
    assert not ctrl.processor.ocr.recognize.called
    edited = await service.replace_draft(42, record.id, record.version, record.content.model_copy(update={"mileage": 9999}))
    assert edited.version > record.version
    async with service.sessions() as session:
        assert await session.scalar(ctrl.batch_delivery._next(batch.id, 42, None)) == edited.id


async def test_clearing_already_queued_order_does_not_hold_a_newer_batch(editing, preview, monkeypatch):  # noqa: F811
    ctrl = editing.controller
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    old = await add_photos(editing, orders, [(10, 801, order("801")), (20, 802, order_with_question("802"))])
    new = await add_photos(editing, orders, [(30, 803, order_with_question("803"))])
    await (await launch(editing, old))
    first, = questions(editing)
    assert "802" in first.text
    store = ctrl._fill_store()
    await store.clear_queue(42, (await store.preview_clear(42)).token)

    await (await launch(editing, new, message=editing.card.model_copy(update={"message_id": 101})))
    assert questions(editing) == [first]
    await editing.callback(button_data(first, "Отложить заказ"), message=first)
    _, second = questions(editing)
    assert "803" in second.text


@pytest.mark.parametrize("persisted", [False, True])
async def test_failed_older_batch_releases_a_finished_newer_batch(editing, preview, monkeypatch, persisted):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    ctrl.settings.ocr_concurrency = 2
    orders = await configure(editing, monkeypatch)
    old = await add_photos(editing, orders, [(10, 801, order_with_question("801"))])
    new = await add_photos(editing, orders, [(20, 802, order_with_question("802"))])
    paused = asyncio.Event()
    fail = asyncio.Event()

    if persisted:
        auto_submit = ctrl.prepared_cards.auto_submit

        async def fail_classification(message, owner, record):
            if record.content.source_number == "801":
                paused.set()
                await fail.wait()
                raise RuntimeError("Synthetic preparation failure")
            return await auto_submit(message, owner, record)

        monkeypatch.setattr(ctrl.prepared_cards, "auto_submit", fail_classification)
    else:
        async def fail_intake(path, result, catalog):
            if result.draft.source_number == "801":
                paused.set()
                await fail.wait()
                raise PermissionError("Synthetic image read failure")
            return result

        monkeypatch.setattr(ctrl.processor, "_refine_openai_photo", fail_intake)

    old_work = await launch(editing, old)
    await asyncio.wait_for(paused.wait(), timeout=10)
    await (await launch(editing, new, message=editing.card.model_copy(update={"message_id": 101})))
    assert not questions(editing)
    fail.set()
    await asyncio.wait_for(old_work, timeout=10)
    prompt, = questions(editing)
    assert "802" in prompt.text
    assert (await service.get_batch(42, old.id)).state == "error"
    drafts = await service.list_drafts(42, old.id)
    assert len(drafts) == int(persisted)
    if persisted:
        async with service.sessions() as session:
            assert await session.get(BatchDeliveryRow, old.id) is not None
            assert await session.get(BatchReviewDraft, (old.id, drafts[0].id)) is None


async def test_restart_classifies_saved_draft_before_recognizing_next_photo(editing, preview, monkeypatch):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    batch = await add_photos(editing, orders, [(10, 801, order_with_question("801")), (20, 802, order("802"))])
    saved = asyncio.Event()

    async def stop_after_saving(message, owner, record):
        saved.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(ctrl.prepared_cards, "auto_submit", stop_after_saving)
    await launch(editing, batch)
    await asyncio.wait_for(saved.wait(), timeout=10)
    await ctrl.close()
    assert (await service.get_batch(42, batch.id)).state == "interrupted"
    assert [record.content.source_number for record in await service.list_drafts(42, batch.id)] == ["801"]
    assert not questions(editing)
    assert ctrl.processor.ocr.recognize.call_count == 1

    restarted = BotController(service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
    monkeypatch.setattr(restarted, "start_fill_queue", AsyncMock())
    restarted.processor = IntakeProcessor(service, ctrl.settings)
    restarted.processor.ocr = Mock()
    next_photo = asyncio.Event()
    continue_ocr = asyncio.Event()

    async def wait_on_second_photo(path, result, catalog):
        next_photo.set()
        await continue_ocr.wait()
        return result

    restarted.processor.ocr.recognize.side_effect = orders.__getitem__
    monkeypatch.setattr(restarted.processor, "_refine_openai_photo", wait_on_second_photo)
    try:
        await restarted.batch_delivery.restore(editing.bot)
        task, = restarted.tasks.values()
        await asyncio.wait_for(next_photo.wait(), timeout=10)
        first, = questions(editing)
        assert "801" in first.text
        assert not task.done()
        continue_ocr.set()
        await asyncio.wait_for(task, timeout=10)
        assert restarted.processor.ocr.recognize.call_count == 1
        job, = await restarted._fill_store().list_for_owner(42)
        assert (await service.get_draft(42, job.draft_id)).content.source_number == "802"
        assert questions(editing) == [first]
    finally:
        await restarted.close()


async def test_new_upload_waits_for_interrupted_legacy_batch_during_restore(editing, preview, monkeypatch):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    previous = await add_photos(editing, orders, [(10, 801, order_with_question("801")), (20, 802, order("802"))])
    await service.set_batch_state(42, previous.id, "interrupted", sequential=True)
    current = await add_photos(editing, orders, [(30, 803, order_with_question("803"))])

    await (await launch(editing, current))
    assert not questions(editing)
    async with service.sessions() as session:
        assert not (await session.get(BatchDeliveryRow, previous.id)).streaming
    await ctrl.batch_delivery.restore(editing.bot)
    old_work, = ctrl.tasks.values()
    await asyncio.wait_for(old_work, timeout=10)
    async with service.sessions() as session:
        assert (await session.get(BatchDeliveryRow, previous.id)).streaming
    first, = questions(editing)
    assert "801" in first.text
    await editing.callback(button_data(first, "Отложить заказ"), message=first)
    _, second = questions(editing)
    assert "803" in second.text


@pytest.mark.parametrize("restart", [False, True])
async def test_partially_delivered_question_reuses_primary_card(editing, preview, monkeypatch, restart):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    ctrl.settings.auto_submit = True
    orders = await configure(editing, monkeypatch)
    batch = await add_photos(editing, orders, [(10, 801, order_with_question("801"))])
    method_call = type(editing.bot).__call__
    fail = True

    async def temporary_failure(bot, method, request_timeout=None):
        if fail and isinstance(method, SendMessage) and "Какая работа указана на фото?" in method.text:
            raise TelegramNetworkError(method=method, message="Synthetic question delivery failure")
        return await method_call(bot, method, request_timeout)

    monkeypatch.setattr(type(editing.bot), "__call__", temporary_failure)
    monkeypatch.setattr(batch_delivery, "_RETRY_DELAY", 0.1 if not restart else 60)
    await (await launch(editing, batch))
    record, = await service.list_drafts(42, batch.id)
    async with service.sessions() as session:
        ready = await session.get(BatchReviewDraft, (batch.id, record.id))
        assert ready.message_id is not None
        assert (await session.get(BatchDeliveryRow, batch.id)).shown_draft_id is None
    assert not questions(editing)
    if restart:
        await ctrl.close()
        fail = False
        restored = BotController(service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
        try:
            await restored.batch_delivery.restore(editing.bot)
            await restored.batch_delivery.restore(editing.bot)
        finally:
            await restored.close()
    else:
        fail = False
        await asyncio.wait_for(asyncio.gather(*ctrl.batch_delivery.retries.values()), timeout=5)
    prompt, = questions(editing)
    assert "801" in prompt.text
    primary = [method for method in editing.bot.calls if isinstance(method, SendMessage)
               and method.reply_parameters and method.reply_parameters.message_id == 801]
    assert len(primary) == 1
    assert any(isinstance(method, EditMessageText) and method.message_id == ready.message_id
               for method in editing.bot.calls)
    assert ctrl.processor.ocr.recognize.call_count == 1


@pytest.mark.parametrize("action", ["defer", "submit"])
async def test_finishing_legacy_batch_releases_already_recognized_stream(editing, preview, monkeypatch, action):  # noqa: F811
    ctrl = editing.controller
    if action == "submit":
        _, _, prompt = await start_batch_with_question(editing, monkeypatch, "work", following=["101-ТЕСТ"])
        await editing.callback(button_data(prompt, "Отложить заказ"), message=prompt)
        active, = sent_cards(editing)
        advance = review_button(active)
        orders = await configure(editing, monkeypatch)
    else:
        orders = await configure(editing, monkeypatch)
        previous = await add_photos(editing, orders, [
            (10, 801, order_with_question("801")), (20, 802, order("802")),
        ])
        pages = await editing.service.list_pages(42, previous.id)
        pages[-1].path.unlink()
        await (await launch(editing, previous))
        active, = questions(editing)
        advance = button_data(active, "Отложить заказ")

    ctrl.settings.auto_submit = True
    current = await add_photos(editing, orders, [(30, 803, order_with_question("803"))])
    await (await launch(editing, current, message=editing.card.model_copy(update={"message_id": 101})))
    assert not any("803" in question.text for question in questions(editing))
    assert not ctrl.tasks

    await editing.callback(advance, message=active)
    _, released = questions(editing)
    assert "803" in released.text
