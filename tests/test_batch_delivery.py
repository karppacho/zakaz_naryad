import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Message, Update, User
from test_bot_editing import editing, png_bytes, preview, review_button  # noqa: F401
from test_supplier_pdf import ORDER, supplier_order_bytes

from zakaz.batch_delivery import BatchDelivery
from zakaz.bot import BotController
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.intake import IntakeProcessor
from zakaz.ocr import OCRResult
from zakaz.service import DraftService
from zakaz.storage import BatchDeliveryRow


def sent_cards(flow):
    return [msg for _, msg in flow.bot.responses
            if isinstance(msg, Message) and msg.reply_markup
            and any(b.text == "✅ Передать в 1С" for row in msg.reply_markup.inline_keyboard for b in row)]


def button_data(card, label):
    assert card.reply_markup, card.text
    buttons = [button.callback_data for row in card.reply_markup.inline_keyboard
               for button in row if label in button.text]
    assert len(buttons) == 1, (label, card.reply_markup)
    return buttons[0]


async def start_batch_with_question(flow, monkeypatch, question_kind, *, following):
    ctrl, service = flow.controller, flow.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    store = CatalogStore(service.sessions)
    if question_kind == "work":
        names = ["ремонт", "Замена воздушного фильтра", "Замена салонного фильтра"]
        items = [CatalogItem(id=f"work-{index}", name=name) for index, name in enumerate(names)]
        await store.replace("works", CatalogSnapshot(source_sha256="3" * 64, items=items),
                            expected_count=len(items))
        article, work_name = "FILTER-1", "Замена фильтра"
    else:
        items = [CatalogItem(id="air-filters", code="C1", name="Фильтр воздушный - ASIN.FA2518")]
        await store.replace("materials", CatalogSnapshot(source_sha256="4" * 64, items=items),
                            expected_count=len(items))
        article, work_name = "FA258", "ремонт"
    photo_draft = Draft(
        source_number="304", plate="М123ВС00", mileage=123456, total=100,
        works=[WorkLine(name=work_name, quantity=1, price=100, amount=100, part_codes=[article])],
        materials=[MaterialProposal(name=f"Фильтр ({article})", article=article, source_work=0,
                                    quantity=1, unit="шт")],
    )
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, png_bytes("black"))
    for number in following:
        order = supplier_order_bytes(ORDER.replace("100-ТЕСТ", number))
        await service.add_page(42, batch.id, order, f"{number}.pdf")
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.return_value = OCRResult("", engine="openai:test", draft=photo_draft)
    await flow.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    source = next(record for record in await service.list_drafts(42, batch.id)
                  if record.content.source_number == "304")
    _, prompt = flow.bot.responses[-1]
    assert "304" in prompt.text
    expected_prefix = "wc:d:" if question_kind == "work" else "ma:"
    assert button_data(prompt, "Отложить заказ").startswith(expected_prefix)
    return batch, source, prompt


@pytest.mark.parametrize("question_kind", ["work", "material"])
async def test_deferring_active_order_shows_next_and_keeps_draft(
    editing, preview, monkeypatch, question_kind,  # noqa: F811
):
    batch, source, prompt = await start_batch_with_question(
        editing, monkeypatch, question_kind, following=["101-ТЕСТ", "102-ТЕСТ"],
    )
    ctrl, service = editing.controller, editing.service
    defer = button_data(prompt, "Отложить заказ")
    await editing.callback(defer, message=prompt)
    following, = sent_cards(editing)
    assert "101-ТЕСТ" in following.text
    assert await ctrl._fill_store().list_for_owner(42) == []
    assert await service.get_draft(42, source.id) == source

    await editing.callback(defer, message=prompt)
    assert sent_cards(editing) == [following]
    await editing.callback(review_button(following), message=following)
    _, final = sent_cards(editing)
    assert "102-ТЕСТ" in final.text
    await editing.callback(review_button(final), message=final)
    assert sent_cards(editing) == [following, final]
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None
    assert len(await ctrl._fill_store().list_for_owner(42)) == 2

    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    with monkeypatch.context() as patch:
        patch.setattr(ctrl.settings, "auto_submit", True)
        submit = AsyncMock(wraps=ctrl.prepared_cards.auto_submit)
        patch.setattr(ctrl.prepared_cards, "auto_submit", submit)
        await editing.callback(button_data(menu, "Продолжить обработку"), message=menu)
        await asyncio.gather(*ctrl.tasks.values())
    assert (await service.get_batch(42, batch.id)).state == "drafts_available"
    assert all(call.args[2].id != source.id for call in submit.await_args_list)
    assert sent_cards(editing) == [following, final]
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None

    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    await editing.callback(button_data(menu, "№304"), message=menu)
    _, reopened = editing.bot.responses[-1]
    assert "304" in reopened.text
    assert button_data(reopened, "Отложить заказ")
    if question_kind == "work":
        await editing.callback(button_data(reopened, "Замена воздушного фильтра"), message=reopened)
        _, confirmation = editing.bot.responses[-1]
        await editing.callback(button_data(confirmation, "Только для этого заказа"), message=confirmation)
    else:
        await editing.callback(button_data(reopened, "Подтвердить и запомнить"), message=reopened)
    _, _, ready = sent_cards(editing)
    assert "304" in ready.text
    await editing.callback(review_button(ready), message=ready)
    assert len(await ctrl._fill_store().list_for_owner(42)) == 3


@pytest.mark.parametrize("question_kind", ["work", "material"])
async def test_old_deferral_does_not_skip_repeated_photo_in_new_batch(
    editing, preview, monkeypatch, question_kind,  # noqa: F811
):
    original_batch, source, original_prompt = await start_batch_with_question(
        editing, monkeypatch, question_kind, following=["101-ТЕСТ"],
    )
    controller, service = editing.controller, editing.service
    old_defer = button_data(original_prompt, "Отложить заказ")
    await editing.callback(old_defer, message=original_prompt)
    first, = sent_cards(editing)
    assert "101-ТЕСТ" in first.text

    new_batch = await service.create_batch(42)
    await service.add_page(42, new_batch.id, png_bytes("black"))
    order = supplier_order_bytes(ORDER.replace("100-ТЕСТ", "201-ТЕСТ"))
    await service.add_page(42, new_batch.id, order, "201.pdf")
    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    reply_count = len(editing.bot.responses)
    await editing.callback(button_data(menu, "Начать обработку"), message=menu)
    await asyncio.gather(*controller.tasks.values())
    controller.processor.ocr.recognize.assert_called_once()
    assert source.id in {draft.id for draft in await service.list_drafts(42, new_batch.id)}
    new_prompt, = [message for _, message in editing.bot.responses[reply_count:]
                   if isinstance(message, Message) and message.reply_markup
                   and any(button.text == "Отложить заказ"
                           for row in message.reply_markup.inline_keyboard for button in row)]
    assert "304" in new_prompt.text
    # An edited Telegram message keeps its ID even though the markup is new.
    new_prompt = new_prompt.model_copy(update={"message_id": original_prompt.message_id})
    new_defer = button_data(new_prompt, "Отложить заказ")
    assert new_defer != old_defer

    call_count = len(editing.bot.calls)
    await editing.callback(old_defer, message=original_prompt)
    assert sent_cards(editing) == [first]
    assert not any(isinstance(method, EditMessageText) and method.message_id == new_prompt.message_id
                   for method in editing.bot.calls[call_count:])
    async with service.sessions() as session:
        assert (await session.get(BatchDeliveryRow, new_batch.id)).shown_draft_id == source.id
        original_cursor = (await session.get(BatchDeliveryRow, original_batch.id)).shown_draft_id
        assert original_cursor != source.id

    await editing.callback(new_defer, message=new_prompt)
    _, second = sent_cards(editing)
    assert "201-ТЕСТ" in second.text
    async with service.sessions() as session:
        assert (await session.get(BatchDeliveryRow, original_batch.id)).shown_draft_id == original_cursor
    assert not await controller._fill_store().list_for_owner(42)


@pytest.mark.parametrize("question_kind", ["work", "material"])
@pytest.mark.parametrize("recovery", ["same_button", "restart"])
async def test_failed_next_card_delivery_recovers_from_button_or_restart(
    editing, preview, monkeypatch, question_kind, recovery,  # noqa: F811
):
    _, _, prompt = await start_batch_with_question(editing, monkeypatch, question_kind, following=["101-ТЕСТ"])
    ctrl = editing.controller
    bot_class = type(editing.bot)
    handle_method = bot_class.__call__
    attempted = []

    async def fail_on_next(bot, method, request_timeout=None):
        if isinstance(method, SendMessage) and "101-ТЕСТ" in method.text:
            attempted.append(method)
            raise TelegramBadRequest(method=method, message="Synthetic delivery failure")
        return await handle_method(bot, method, request_timeout)

    calls_before = len(editing.bot.calls)
    defer = button_data(prompt, "Отложить заказ")
    with monkeypatch.context() as patch:
        patch.setattr(bot_class, "__call__", fail_on_next)
        await editing.callback(defer, message=prompt)
    assert len(attempted) == 1
    assert sent_cards(editing) == []
    assert await ctrl._fill_store().list_for_owner(42) == []
    assert not any(isinstance(method, EditMessageText) and method.message_id == prompt.message_id
                   for method in editing.bot.calls[calls_before:])

    if recovery == "same_button":
        await editing.callback(defer, message=prompt)
        following, = sent_cards(editing)
        assert "101-ТЕСТ" in following.text
        await editing.callback(defer, message=prompt)
        assert sent_cards(editing) == [following]
        return

    reopened_service = DraftService(ctrl.settings)
    restarted = BotController(reopened_service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
    try:
        await restarted.batch_delivery.restore(editing.bot)
        following, = sent_cards(editing)
        assert "101-ТЕСТ" in following.text
        await restarted.batch_delivery.restore(editing.bot)
        assert sent_cards(editing) == [following]
    finally:
        await restarted.close()
        await reopened_service.close()


async def test_failed_deferral_confirmation_keeps_the_delivered_card(editing, preview, monkeypatch):  # noqa: F811
    _, _, prompt = await start_batch_with_question(editing, monkeypatch, "material", following=["101-ТЕСТ"])
    bot_class = type(editing.bot)
    handle_method = bot_class.__call__
    failed_edits = []

    async def fail_on_confirmation(bot, method, request_timeout=None):
        if isinstance(method, EditMessageText) and method.message_id == prompt.message_id:
            failed_edits.append(method)
            raise TelegramBadRequest(method=method, message="Synthetic confirmation failure")
        return await handle_method(bot, method, request_timeout)

    monkeypatch.setattr(bot_class, "__call__", fail_on_confirmation)
    reply_count = len(editing.bot.responses)
    defer = button_data(prompt, "Отложить заказ")
    await editing.callback(defer, message=prompt)
    await editing.callback(defer, message=prompt)
    assert len(failed_edits) == 1
    following, = sent_cards(editing)
    assert "101-ТЕСТ" in following.text
    assert [message for method, message in editing.bot.responses[reply_count:]
            if isinstance(method, SendMessage)] == [following]


async def test_deferring_manually_opened_draft_leaves_other_batch_in_place(
    editing, preview, monkeypatch,  # noqa: F811
):
    queued, source, prompt = await start_batch_with_question(editing, monkeypatch, "work", following=["101-ТЕСТ"])
    service = editing.service
    manual = await service.create_batch(42)
    image = await service.add_page(42, manual.id, png_bytes("red"))
    await service.add_page(42, manual.id, supplier_order_bytes(ORDER.replace("100-ТЕСТ", "201-ТЕСТ")), "201.pdf")
    draft = source.content.model_copy(update={"source_number": "305"})
    other = await service.save_draft(42, manual.id, draft, [image.id])
    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    await editing.callback(button_data(menu, "№305"), message=menu)
    _, manual_prompt = editing.bot.responses[-1]
    assert "305" in manual_prompt.text
    await editing.callback(button_data(manual_prompt, "Отложить заказ"), message=manual_prompt)
    assert not sent_cards(editing)
    assert await service.get_draft(42, other.id) == other
    async with service.sessions() as session:
        assert (await session.get(BatchDeliveryRow, queued.id)).shown_draft_id == source.id
        assert await session.get(BatchDeliveryRow, manual.id) is None

    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    await editing.callback(button_data(menu, "Продолжить обработку"), message=menu)
    await asyncio.gather(*editing.controller.tasks.values())
    _, first = editing.bot.responses[-1]
    assert "305" in first.text
    assert button_data(first, "Отложить заказ")
    assert not sent_cards(editing)

    await editing.callback(button_data(prompt, "Отложить заказ"), message=prompt)
    following, = sent_cards(editing)
    assert "101-ТЕСТ" in following.text


async def test_mixed_batch_presents_one_card_per_submission_and_recovers_after_restart(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, supplier_order_bytes(), "first.pdf")
    await service.add_page(42, batch.id, png_bytes("black"))
    await service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("100-ТЕСТ", "101-ТЕСТ")), "last.pdf")
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.return_value = OCRResult("", engine="openai:test", draft=Draft(
        source_number="304", plate="М123ВС00", mileage=123456, total=100,
        works=[WorkLine(name="ремонт", quantity=1, price=100, amount=100)],
    ))

    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    first, = sent_cards(editing)
    assert "100-ТЕСТ" in first.text and len(await service.list_drafts(42, batch.id)) == 3
    await editing.callback(review_button(first), message=first)
    _, second = sent_cards(editing)
    assert "304" in second.text
    await editing.callback(review_button(first), message=first)
    assert len(sent_cards(editing)) == 2

    # The queue transaction committed but the process died before sending the next card.
    with monkeypatch.context() as patch:
        patch.setattr(ctrl.batch_delivery, "after_submission", AsyncMock())
        await editing.callback(review_button(second), message=second)
    ctrl.batch_delivery = BatchDelivery(ctrl)
    await ctrl.batch_delivery.restore(editing.bot)
    _, _, third = sent_cards(editing)
    assert "101-ТЕСТ" in third.text
    await ctrl.batch_delivery.restore(editing.bot)
    assert len(sent_cards(editing)) == 3
    await editing.callback(review_button(third), message=third)
    assert len(sent_cards(editing)) == 3
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None
    ctrl.processor.ocr.recognize.assert_called_once()


async def test_submit_during_recognition_and_resume_unfinished_batch_after_restart(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, supplier_order_bytes(), "first.pdf")
    last = await service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("100-ТЕСТ", "101-ТЕСТ")), "last.pdf")
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    pending = asyncio.Event()
    save = service.save_draft

    async def pause_on_last(owner, batch_id, draft, pages):
        if pages == [last.id]:
            pending.set()
            await asyncio.Event().wait()
        return await save(owner, batch_id, draft, pages)

    with monkeypatch.context() as patch:
        patch.setattr(service, "save_draft", pause_on_last)
        await editing.callback(f"process:{batch.id}")
        await asyncio.wait_for(pending.wait(), timeout=5)
        assert (await service.get_batch(42, batch.id)).state == "processing"
        first, = sent_cards(editing)
        await editing.callback(review_button(first), message=first)
        assert len(sent_cards(editing)) == 1
        await ctrl.close()
    assert (await service.get_batch(42, batch.id)).state == "interrupted"
    assert len(await service.list_drafts(42, batch.id)) == 1
    ctrl.batch_delivery = BatchDelivery(ctrl)
    await ctrl.batch_delivery.restore(editing.bot)
    await asyncio.gather(*ctrl.tasks.values())
    assert (await service.get_batch(42, batch.id)).state == "drafts_available"
    assert len(await service.list_drafts(42, batch.id)) == 2
    _, second = sent_cards(editing)
    assert "101-ТЕСТ" in second.text


async def test_partial_failure_releases_batch_after_last_available_submission(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, supplier_order_bytes(), "ok.pdf")
    missing = await service.add_page(42, batch.id, png_bytes())
    missing.path.unlink()
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    assert (await service.get_batch(42, batch.id)).state == "error"
    first, = sent_cards(editing)
    await editing.callback(review_button(first), message=first)
    assert len(sent_cards(editing)) == 1
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None


@pytest.mark.parametrize("outcome", ["failed", "uncertain"])
async def test_background_result_updates_only_first_receipt_while_next_order_is_open(
    editing, preview, monkeypatch, outcome,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, supplier_order_bytes(), "first.pdf")
    await service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("100-ТЕСТ", "101-ТЕСТ")), "next.pdf")
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    with monkeypatch.context() as patch:
        patch.setattr(ctrl, "start_fill_queue", AsyncMock())
        await editing.callback(f"process:{batch.id}")
        await asyncio.gather(*ctrl.tasks.values())
        first, = sent_cards(editing)
        await editing.callback(review_button(first), message=first)
    _, second = sent_cards(editing)
    assert first.message_id != second.message_id
    baseline = len(editing.bot.calls)

    store = ctrl._fill_store()
    job = await store.claim("test-worker")
    assert await store.begin(job, "test-worker")
    if outcome == "uncertain":
        assert await store.authorize_save(job, "test-worker")
    assert await store.finish(job, "test-worker", outcome, "Проверка результата")
    # A fresh controller has only the persistent queue and receipt address.
    restarted = BotController(service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
    try:
        await restarted.start_fill_queue(editing.bot)
        async with asyncio.timeout(5):
            while await store.pending_notices():
                await asyncio.sleep(0.01)
    finally:
        await restarted.close()
    methods = editing.bot.calls[baseline:]
    assert not any(isinstance(m, SendMessage) for m in methods)
    update, = [m for m in methods if isinstance(m, EditMessageText)]
    assert (update.chat_id, update.message_id) == (42, first.message_id)
    assert "100-ТЕСТ" in update.text
    if outcome == "uncertain":
        assert any(b.text == "Указать номер из 1С" for row in update.reply_markup.inline_keyboard for b in row)


async def test_unaddressed_legacy_status_stays_available_in_queue_without_chat_notification(
    editing, preview,  # noqa: F811
):
    ctrl, record = editing.controller, editing.record
    store = ctrl._fill_store()
    await store.enqueue(42, record.id, record.version)
    job = await store.claim("test-worker")
    assert await store.finish(job, "test-worker", "failed", "Проверка старого задания")
    baseline = len(editing.bot.calls)
    await ctrl.start_fill_queue(editing.bot)
    async with asyncio.timeout(5):
        while await store.pending_notices():
            await asyncio.sleep(0.01)
    assert not any(isinstance(m, (SendMessage, EditMessageText)) for m in editing.bot.calls[baseline:])
    await editing.text("Очередь 1С")
    queue = editing.bot.responses[-1][1]
    assert record.content.source_number in queue.text
    await editing.callback(queue.reply_markup.inline_keyboard[0][0].callback_data, message=queue)
    assert "Проверка старого задания" in editing.bot.responses[-1][1].text


@pytest.mark.parametrize("error", ["message is not modified", "message to edit not found"])
async def test_retried_or_removed_receipt_never_posts_an_additional_message(editing, preview, error):  # noqa: F811
    ctrl, record = editing.controller, editing.record
    store = ctrl._fill_store()
    job = await store.enqueue(42, record.id, record.version)
    await ctrl.fill_status_messages.receipt(editing.card.as_(editing.bot), job, record, replace=True)
    claimed = await store.claim("test-worker")
    assert await store.finish(claimed, "test-worker", "failed", "Проверка")
    pending, = await store.pending_notices()
    offline = AsyncMock()
    offline.edit_message_text.side_effect = TelegramBadRequest(
        method=EditMessageText(text="test", chat_id=42, message_id=editing.card.message_id),
        message=error,
    )
    await ctrl.fill_status_messages.deliver(offline, pending)
    offline.edit_message_text.assert_awaited_once()
    offline.send_message.assert_not_awaited()
    assert await store.notified(pending)
    assert not await store.pending_notices()


async def test_manual_batch_resume_reopens_current_photo_version_after_restart(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    batch = await service.create_batch(42)
    await service.add_page(42, batch.id, png_bytes("black"))
    await service.add_page(42, batch.id, supplier_order_bytes(), "following.pdf")
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.return_value = OCRResult("", engine="openai:test", draft=Draft(
        source_number="326", plate="М123ВС00", mileage=123456, total=100,
        works=[WorkLine(name="ремонт", quantity=1, price=100, amount=100)],
    ))
    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    old_card, = sent_cards(editing)
    record, following = await service.list_drafts(42, batch.id)
    assert record.content.source_number == "326"
    edited = await service.replace_draft(
        42, record.id, record.version, record.content.model_copy(update={"mileage": 123987}),
    )
    assert edited.version == 2
    assert "123456" in "".join(old_card.text.split())
    unrelated = await service.get_draft(42, editing.record.id)

    ctrl.settings.auto_submit = True
    restarted = BotController(service, ctrl.settings, one_c_reader=ctrl.one_c_reader)
    restarted.processor = IntakeProcessor(service, ctrl.settings)
    restarted.processor.ocr = Mock()
    monkeypatch.setattr(restarted, "start_fill_queue", AsyncMock())
    dispatcher = Dispatcher()
    dispatcher.include_router(restarted.router)
    worker = User(id=42, is_bot=False, first_name="Manager")
    try:
        for update_id in (101, 103):
            await dispatcher.feed_update(editing.bot, Update(update_id=update_id, message=Message(
                message_id=10000 + update_id, date=old_card.date, chat=old_card.chat,
                from_user=worker, text="Черновики",
            )))
            _, menu = editing.bot.responses[-1]
            start = button_data(menu, "Продолжить обработку")
            baseline = len(sent_cards(editing))
            await dispatcher.feed_update(editing.bot, Update(update_id=update_id + 1, callback_query=CallbackQuery(
                id=f"resume-{update_id}", from_user=worker,
                chat_instance="private", message=menu, data=start,
            )))
            await asyncio.gather(*restarted.tasks.values())
            shown, = sent_cards(editing)[baseline:]
            assert "326" in shown.text
            assert "123987" in "".join(shown.text.split())
            assert review_button(shown) != review_button(old_card)
        assert await restarted._fill_store().list_for_owner(42) == []
        assert await service.list_drafts(42, batch.id) == [edited, following]
        assert await service.get_draft(42, unrelated.id) == unrelated
        ctrl.processor.ocr.recognize.assert_called_once()
        restarted.processor.ocr.recognize.assert_not_called()
        restarted.start_fill_queue.assert_not_awaited()
        preview.assert_not_awaited()
    finally:
        await restarted.close()
        await dispatcher.storage.close()


@pytest.mark.parametrize(("outcome", "earlier_uncertain", "edited_after_save"), [
    ("failed", False, False),
    ("uncertain", False, False),
    ("done", False, False),
    pytest.param("failed", True, False, id="failed-before-uncertain"),
    pytest.param("uncertain", False, True, id="uncertain-previous-version"),
])
async def test_manual_batch_resume_reports_existing_job_state_without_resubmitting(
    editing, preview, monkeypatch, outcome, earlier_uncertain, edited_after_save,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    store = ctrl._fill_store()
    unrelated = await store.enqueue(42, editing.record.id, editing.record.version)
    unrelated_claim = await store.claim("test-worker")
    assert unrelated_claim.row_id == unrelated.row_id
    assert await store.finish(unrelated_claim, "test-worker", "failed", "Ошибка в другой пачке")

    async def finish_test_save(state, detail):
        card = sent_cards(editing)[-1]
        await editing.callback(review_button(card), message=card)
        job = await store.claim("test-worker")
        assert job.mode == "test_save"
        assert await store.begin(job, "test-worker")
        if state in {"uncertain", "done"}:
            assert await store.authorize_save(job, "test-worker")
        assert await store.finish(job, "test-worker", state, detail,
                                  saved_number="000701" if state == "done" else None)
        return job

    batch = await service.create_batch(42)
    if earlier_uncertain:
        first_pdf = supplier_order_bytes(ORDER.replace("100-ТЕСТ", "099-ТЕСТ"))
        await service.add_page(42, batch.id, first_pdf, "first.pdf")
    await service.add_page(42, batch.id, supplier_order_bytes(), "selected.pdf")
    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    if earlier_uncertain:
        await finish_test_save("uncertain", "Сначала отправленный заказ")
    await editing.text("Черновики")
    _, original_menu = editing.bot.responses[-1]
    job = await finish_test_save(outcome, "Результат выбранной пачки")
    if edited_after_save:
        old = await service.get_draft(42, job.draft_id)
        current = await service.replace_draft(
            42, old.id, old.version, old.content.model_copy(update={"mileage": 123987}),
        )
        assert current.version == job.version + 1
    before_jobs = await store.list_for_owner(42)
    before_drafts = await service.list_drafts(42, batch.id)

    ctrl.settings.auto_submit = True
    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    if outcome == "done":
        assert not any("100-ТЕСТ" in button.text for row in menu.reply_markup.inline_keyboard for button in row)
        menu = original_menu
    baseline = len(editing.bot.calls)
    starts = ctrl.start_fill_queue.await_count
    await editing.callback(button_data(menu, "Продолжить обработку"), message=menu)
    await asyncio.gather(*ctrl.tasks.values())

    calls = editing.bot.calls[baseline:]
    responses = [m for m in calls if isinstance(m, (SendMessage, EditMessageText))]
    assert all("Ошибка в другой пачке" not in m.text for m in responses)
    assert all("Сначала отправленный заказ" not in m.text for m in responses)
    if outcome == "done":
        assert any(isinstance(m, AnswerCallbackQuery) and "обработан" in (m.text or "").lower() for m in calls)
        assert not any(isinstance(m, (DeleteMessage, EditMessageText)) and m.message_id == menu.message_id
                       for m in calls)
        await editing.callback(button_data(menu, "100-ТЕСТ"), message=menu)
        assert any("000701" in m.text for m in editing.bot.calls[baseline:] if isinstance(m, (SendMessage, EditMessageText)))
    else:
        status, = [m for m in responses if "Результат выбранной пачки" in m.text]
        assert ("Версия 1" if edited_after_save else "100-ТЕСТ") in status.text
        labels = {b.text for row in status.reply_markup.inline_keyboard for b in row}
        if outcome == "failed":
            assert "Повторить тестовую запись" in labels
        else:
            assert "Указать номер из 1С" in labels
            assert not any("Повторить" in label for label in labels)
    assert await store.list_for_owner(42) == before_jobs
    assert await service.list_drafts(42, batch.id) == before_drafts
    assert ctrl.start_fill_queue.await_count == starts
    preview.assert_not_awaited()


async def test_manual_batch_resume_recognizes_only_the_unprocessed_photo(editing):  # noqa: F811
    ctrl, service = editing.controller, editing.service
    batch = await service.create_batch(42)
    parsed = await service.add_page(42, batch.id, png_bytes("black"))
    pending = await service.add_page(42, batch.id, png_bytes("blue"))
    first = await service.save_draft(
        42, batch.id, editing.record.content.model_copy(update={"source_number": "327"}), [parsed.id],
    )
    assert (await service.get_batch(42, batch.id)).state == "drafts_available"
    ctrl.processor = IntakeProcessor(service, ctrl.settings)
    ctrl.processor.ocr = Mock()
    ctrl.processor.ocr.recognize.return_value = OCRResult("", engine="openai:test", draft=Draft(
        source_number="328", plate="М123ВС00", mileage=123456, total=100,
        works=[WorkLine(name="ремонт", quantity=1, price=100, amount=100)],
    ))

    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    await editing.callback(button_data(menu, "Продолжить обработку"), message=menu)
    await asyncio.gather(*ctrl.tasks.values())

    ctrl.processor.ocr.recognize.assert_called_once_with(pending.path)
    first_after, second = await service.list_drafts(42, batch.id)
    assert first_after == first
    assert second.content.source_number == "328" and second.content.pages == [pending.id]
    assert await ctrl._fill_store().list_for_owner(42) == []
