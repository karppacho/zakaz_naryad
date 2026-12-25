"""A cleared 1C job may only be resubmitted from a freshly opened draft."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message
from test_batch_delivery import button_data, sent_cards
from test_bot_editing import editing, prepared_card, preview, review_button  # noqa: F401
from test_bot_menu import click
from test_supplier_pdf import ORDER, supplier_order_bytes

from zakaz.batch_delivery import BatchDelivery
from zakaz.storage import BatchDeliveryRow, BatchReviewDraft, FillQueueArchive, FillStatusMessage


def review_offers(flow):
    return [message for _, message in flow.bot.responses
            if isinstance(message, Message) and message.text and message.text.startswith("Готово к проверке") and message.reply_markup]


@pytest.mark.parametrize("save", [True, False])
async def test_clear_requires_fresh_card_without_rewinding_batch_or_moving_receipt(
    editing, preview, monkeypatch, save,  # noqa: F811
):
    ctrl, record = editing.controller, editing.record
    ctrl.settings.one_c_write_enabled = save
    start_queue = AsyncMock()
    monkeypatch.setattr(ctrl, "start_fill_queue", start_queue)
    store = ctrl._fill_store()
    mode = "test_save" if save else "preview"

    async def get_job():
        return await store.get(42, record.id, record.version, mode=mode)

    async def clear():
        snapshot = await store.preview_clear(42)
        await store.clear_queue(42, snapshot.token)

    original = await prepared_card(editing, record)
    old_token = review_button(original)
    assert old_token.startswith("ps:" if save else "pp:")
    await editing.callback(old_token, message=original)
    first_job = await get_job()
    assert first_job.state == "queued" and first_job.attempt == 1

    await clear()
    await editing.callback(old_token, message=original)
    assert (await get_job()).state == "cancelled" and start_queue.await_count == 1
    async with store.sessions() as session:
        assert await session.scalar(ctrl.batch_delivery._next(record.batch_id, 42, record.id)) is None

    current = await prepared_card(editing, record)
    new_token = review_button(current)
    assert new_token != old_token and len(new_token.encode()) <= 64
    await editing.callback(new_token, message=current)
    resumed = await get_job()
    assert (resumed.row_id, resumed.state, resumed.attempt) == (first_job.row_id, "queued", 2)
    assert resumed.prepared_plan == first_job.prepared_plan and not resumed.commit_started
    await editing.callback(old_token, message=original)
    assert start_queue.await_count == 2
    async with store.sessions() as session:
        receipt = await session.get(FillStatusMessage, resumed.row_id)
        assert receipt.message_id == current.message_id

    await clear()
    await editing.callback(new_token, message=current)
    assert (await get_job()).state == "cancelled" and start_queue.await_count == 2
    next_card = await prepared_card(editing, record)
    assert review_button(next_card) not in {old_token, new_token}


async def test_ordinary_retry_preserves_preexisting_prepared_card(editing, preview, monkeypatch):  # noqa: F811
    ctrl, record = editing.controller, editing.record
    queue = AsyncMock()
    monkeypatch.setattr(ctrl, "start_fill_queue", queue)
    store = ctrl._fill_store()
    card = await prepared_card(editing, record)
    token = review_button(card)
    await editing.callback(token, message=card)
    job = await store.claim("worker")
    assert await store.begin(job, "worker") and await store.finish(job, "worker", "failed", "Пробег")
    retried = await store.retry(42, record.id, record.version, "retry-preview", mode="preview")
    assert retried.attempt == 2
    await editing.callback(token, message=card)
    latest = await store.get(42, record.id, record.version, mode="preview")
    assert queue.await_count == 2
    assert latest.row_id == job.row_id and latest.attempt == 2 and latest.state == "queued"


@pytest.mark.parametrize("streaming", [False, True], ids=["legacy", "streaming"])
async def test_restore_after_clear_shows_next_order_and_allows_manual_reopen(
    editing, preview, monkeypatch, streaming,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    ctrl.settings.auto_submit = streaming
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    # Keep both PDFs in review so the first can be submitted before the second is shown.
    monkeypatch.setattr(ctrl.prepared_cards, "auto_submit", AsyncMock(return_value=False))
    batch = await service.create_batch(42)
    first_number, second_number = "ЗН-100-ТЕСТ", "ЗН-101-ТЕСТ"
    for number in (first_number, second_number):
        await service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace(first_number, number)), f"{number}.pdf")

    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*ctrl.tasks.values())
    displayed = review_offers if streaming else sent_cards
    offer, = displayed(editing)
    assert first_number in offer.text
    if streaming:
        await editing.callback(button_data(offer, "Открыть черновик"), message=offer)
        _, original = editing.bot.responses[-1]
        assert original.message_id == offer.message_id
    else:
        original = offer
    old_token = review_button(original)
    record = next(item for item in await service.list_drafts(42, batch.id)
                  if item.content.source_number == first_number)
    store = ctrl._fill_store()
    # The queue transaction committed, but delivery stopped before the next card.
    with monkeypatch.context() as patch:
        patch.setattr(ctrl.batch_delivery, "after_submission", AsyncMock())
        await editing.callback(old_token, message=original)
    first_job = await store.get(42, record.id, record.version, mode="test_save")
    assert first_job.state == "queued"

    await editing.text("Очередь 1С")
    await click(editing, "Очистить очередь")
    await click(editing, "Очистить")
    assert (await store.get(42, record.id, record.version, mode="test_save")).state == "cancelled"
    assert displayed(editing) == [offer]

    ctrl.batch_delivery = BatchDelivery(ctrl)
    await ctrl.batch_delivery.restore(editing.bot)
    _, following = displayed(editing)
    assert second_number in following.text
    await ctrl.batch_delivery.restore(editing.bot)
    assert displayed(editing) == [offer, following]
    assert await store.list_for_owner(42) == []

    await editing.text("Черновики")
    _, menu = editing.bot.responses[-1]
    await editing.callback(button_data(menu, f"№{first_number}"), message=menu)
    _, reopened = editing.bot.responses[-1]
    assert first_number in reopened.text
    fresh_token = review_button(reopened)
    assert fresh_token != old_token
    await editing.callback(old_token, message=original)
    assert await store.list_for_owner(42) == []
    await editing.callback(fresh_token, message=reopened)
    resumed, = await store.list_for_owner(42)
    assert (resumed.row_id, resumed.state, resumed.attempt) == (first_job.row_id, "queued", 2)
    assert sent_cards(editing) == ([original, reopened] if streaming else [original, following, reopened])


async def test_resume_recognition_after_clear_skips_automatically_queued_order(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service = editing.controller, editing.service
    ctrl.settings.one_c_write_enabled = True
    ctrl.settings.auto_submit = True
    start_queue = AsyncMock()
    monkeypatch.setattr(ctrl, "start_fill_queue", start_queue)
    batch = await service.create_batch(42)
    first_number, second_number = "ЗН-100-ТЕСТ", "ЗН-101-ТЕСТ"
    await service.add_page(42, batch.id, supplier_order_bytes(), "first.pdf")
    last = await service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace(first_number, second_number)),
                                  "second.pdf")
    save = service.save_draft
    paused = asyncio.Event()
    auto_submit = ctrl.prepared_cards.auto_submit

    async def pause_before_last(owner, batch_id, draft, pages):
        if pages == [last.id]:
            paused.set()
            await asyncio.Future()
        return await save(owner, batch_id, draft, pages)

    async def submit_first_only(message, owner, record):
        if record.content.source_number == first_number:
            return await auto_submit(message, owner, record)
        return False

    monkeypatch.setattr(ctrl.prepared_cards, "auto_submit", submit_first_only)
    store = ctrl._fill_store()
    with monkeypatch.context() as patch:
        patch.setattr(service, "save_draft", pause_before_last)
        await editing.callback(f"process:{batch.id}")
        await asyncio.wait_for(paused.wait(), timeout=5)
        first_job, = await store.list_for_owner(42)
        assert first_job.state == "queued" and sent_cards(editing) == []
        await editing.text("Очередь 1С")
        await click(editing, "Очистить очередь")
        await click(editing, "Очистить")
        await ctrl.close()

    assert (await service.get_batch(42, batch.id)).state == "interrupted"
    ctrl.batch_delivery = BatchDelivery(ctrl)
    await ctrl.batch_delivery.restore(editing.bot)
    await asyncio.gather(*ctrl.tasks.values())
    assert (await service.get_batch(42, batch.id)).state == "drafts_available"
    following, = review_offers(editing)
    assert second_number in following.text
    assert await store.list_for_owner(42) == [] and start_queue.await_count == 1


async def test_auto_submit_sends_no_receipt_if_queue_is_cleared_after_review(
    editing, preview, monkeypatch,  # noqa: F811
):
    ctrl, service, record = editing.controller, editing.service, editing.record
    ctrl.settings.auto_submit = True
    start_queue = AsyncMock()
    monkeypatch.setattr(ctrl, "start_fill_queue", start_queue)
    store = ctrl._fill_store()
    review_draft = service.review_draft

    async def review_and_clear(*args, **kwargs):
        reviewed = await review_draft(*args, **kwargs)
        snapshot = await store.preview_clear(42)
        assert snapshot.queued == 1
        await store.clear_queue(42, snapshot.token)
        return reviewed

    monkeypatch.setattr(service, "review_draft", review_and_clear)
    assert await ctrl.prepared_cards.auto_submit(editing.card.as_(editing.bot), 42, record)

    job = await store.get(42, record.id, record.version, mode="preview")
    assert (job.state, job.attempt) == ("cancelled", 1)
    start_queue.assert_not_awaited()
    assert editing.bot.calls == []
    async with service.sessions() as session:
        archive = await session.get(FillQueueArchive, (job.row_id, job.attempt))
        assert (archive.owner_id, archive.prior_state) == (42, "queued")
        assert await session.get(FillStatusMessage, job.row_id) is None


@pytest.mark.parametrize("quantity_missing", [False, True], ids=["ready", "quantity"])
async def test_existing_batch_review_offer_only_opens_full_draft(editing, preview, quantity_missing):  # noqa: F811
    ctrl, service, record = editing.controller, editing.service, editing.record
    ctrl.settings.auto_submit = True
    ctrl.settings.one_c_write_enabled = True
    if quantity_missing:
        material = record.content.materials[0].model_copy(update={"quantity": None})
        content = record.content.model_copy(update={"materials": [material]})
        record = await service.replace_draft(42, record.id, record.version, content)

    await service.set_batch_state(42, record.batch_id, "drafts_available", sequential=True)
    async with service.sessions.begin() as session:
        await session.merge(BatchDeliveryRow(batch_id=record.batch_id, streaming=True))
        await session.merge(BatchReviewDraft(batch_id=record.batch_id, draft_id=record.id))

    await editing.callback(f"process:{record.batch_id}")
    _, compact = editing.bot.responses[-1]
    if quantity_missing:
        assert compact.text.startswith("❓ Нужно уточнить: количество деталей")
        assert "Фильтр" in compact.text and "material.1.quantity" in compact.text
    else:
        assert compact.text.startswith("Готово к проверке")
        assert "Обязательных уточнений нет." in compact.text
    assert compact.text.count("\n") < 6
    assert not await ctrl._fill_store().list_for_owner(42)
    await editing.callback(button_data(compact, "Открыть черновик"), message=compact)
    _, opened = editing.bot.responses[-1]
    assert opened.message_id == compact.message_id
    assert "Фильтр" in opened.text and "ремонт" in opened.text.casefold()
    if not quantity_missing:
        assert review_button(opened)
    assert not await ctrl._fill_store().list_for_owner(42)
    preview.assert_not_awaited()
