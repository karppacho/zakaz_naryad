"""Exercise the Telegram recheck buttons and receipts with a local queue and a fake bot."""

from dataclasses import asdict, replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageMedia, SendDocument
from aiogram.types import BufferedInputFile, Chat, User
from test_bot_editing import editing  # noqa: F401
from test_bot_menu import card_button
from test_one_c_pdf import printed_form

from zakaz.bot_menu import (
    ORIGINAL_ORDER_LABEL,
    RECHECK_BACK_LABEL,
    RECHECK_LABEL,
    button,
    job_keyboard,
    keyboard,
)
from zakaz.fill_jobs import FillJob
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.service import utcnow
from zakaz.storage import DraftRow, FillJobRow, FillStatusMessage, Page

NUMBER = "91000000008"
DATE = "15.10.2026 12:33:00"


async def existing_job(flow, monkeypatch, record=None, *, number=NUMBER):
    record = record or flow.record
    ctrl = flow.controller
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    ctrl.one_c_reader = SimpleNamespace()
    ctrl.settings.one_c_read_enabled = ctrl.settings.one_c_fill_preview_enabled = ctrl.settings.one_c_write_enabled = True
    evidence = SaveEvidence(
        record.content.mileage, before_click_mileage=record.content.mileage, before_click_document_date=DATE,
        document_date=DATE if number else None, failure_stage="readback", register_before_complete=True,
    )
    now = utcnow()
    async with flow.service.sessions.begin() as session:
        draft = await session.get(DraftRow, record.id)
        draft.state, draft.reviewed_version = "reviewed_locally", record.version
        row = FillJobRow(
            owner_id=42, draft_id=record.id, version=record.version, mode="test_save",
            state="uncertain", attempt=2, saved_number=number, save_key=f"test:{record.id}",
            detail="Не удалось повторно прочитать сохранённую форму.", save_evidence=asdict(evidence),
            prepared_plan={"header": {"plate": record.content.plate, "mileage": record.content.mileage}},
            pending_notice=True, queued_at=now, updated_at=now,
        )
        session.add(row)
    store = ctrl._fill_store()
    return store, await store.get(42, record.id, record.version, mode="test_save")


async def queue_receipt(flow, record):
    await flow.text("Очередь 1С")
    data, queue = card_button(flow.bot, f"№ {record.content.source_number} · в. {record.version} · тестовая запись")
    await flow.callback(data, message=queue)
    return flow.bot.responses[-1][1]


def button_data(message, label):
    return next(b.callback_data for row in message.reply_markup.inline_keyboard for b in row if b.text == label)


@pytest.mark.parametrize("detached", [False, True])
async def test_manual_recheck_keeps_attempt_and_delivers_verified_pdf(editing, monkeypatch, detached):  # noqa: F811
    store, original = await existing_job(editing, monkeypatch)
    ctrl = editing.controller
    status = await queue_receipt(editing, editing.record)
    assert status.text.startswith("⚠️ Требуется повторная сверка\nИсходный заказ № 324 · М123ВС77")
    assert f"Заказ в 1С № {NUMBER}." in status.text
    assert "Не удалось повторно прочитать документ." in status.text
    data = button_data(status, RECHECK_LABEL)
    assert data.endswith(":1:2:0") and len(data.encode()) <= 64

    await editing.callback(data, message=status)
    queued = await store.get(42, original.draft_id, original.version, mode="test_save")
    assert queued.rechecking and queued.save_evidence.recheck_count == 1
    assert (queued.row_id, queued.attempt, queued.saved_number) == (original.row_id, original.attempt, NUMBER)
    assert "Заказ в очереди на повторную сверку." in editing.bot.responses[-1][1].text
    ctrl.start_fill_queue.assert_awaited_once()

    claimed = await store.claim("worker", allow_recheck=True)
    assert await store.begin(claimed, "worker")
    assert await store.finish(claimed, "worker", "uncertain", "В журнале не удалось открыть заказ по номеру.")
    failed = await store.get(42, original.draft_id, original.version, mode="test_save")
    before = len(editing.bot.calls)
    assert await ctrl.fill_status_messages.deliver(editing.bot, original)
    assert len(editing.bot.calls) == before
    assert await ctrl.fill_status_messages.deliver(editing.bot, failed)
    updated = editing.bot.responses[-1][1]
    assert updated.message_id == status.message_id and "В журнале не удалось открыть заказ по номеру." in updated.text

    await editing.callback(data, message=status)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    ctrl.start_fill_queue.assert_awaited_once()
    await editing.callback(button_data(updated, RECHECK_LABEL), message=updated)
    claimed = await store.claim("worker", allow_recheck=True)
    assert claimed.save_evidence.recheck_count == 2 and await store.begin(claimed, "worker")
    evidence = replace(claimed.save_evidence, readback_mileage=editing.record.content.mileage,
                       readback_status="Ремонт завершён", failure_stage=None)
    assert await store.finish(claimed, "worker", "done", "", saved_number=NUMBER, evidence=evidence)
    verified = await store.get(42, original.draft_id, original.version, mode="test_save")
    if detached:
        async with editing.service.sessions.begin() as session:
            await session.delete(await session.get(FillStatusMessage, verified.row_id))
        assert not await store.pending_notices(saved=True)
        status = await queue_receipt(editing, editing.record)
        assert "Готовлю PDF" in status.text and await store.pending_notices(saved=True) == [verified]
    pdf = BufferedInputFile(b"fixture", filename="verified.pdf")
    read_pdf = AsyncMock(return_value=pdf)
    monkeypatch.setattr(ctrl.fill_status_messages, "_file", read_pdf)
    assert await ctrl.fill_status_messages.deliver(editing.bot, verified)
    delivery = editing.bot.calls[-1]
    assert isinstance(delivery, EditMessageMedia) and delivery.message_id == status.message_id
    assert delivery.media.media is pdf and "PDF проверен" in delivery.media.caption
    assert not ctrl.menu.status_keyboard(verified, editing.record)


@pytest.mark.parametrize("kind", ["photo", "demo_service_pdf", "deleted"])
async def test_view_original_attachment_and_return_without_enqueuing(editing, monkeypatch, kind):  # noqa: F811
    record, page = editing.record, editing.page
    if kind == "demo_service_pdf":
        source = printed_form("ЗАКАЗ-НАРЯД № 325 от 15.12.2026", "Гос. №: М123ВС77")
        batch = await editing.service.create_batch(42)
        page = await editing.service.add_page(42, batch.id, source, "original.pdf", expect_pdf=True)
        record = await editing.service.save_draft(
            42, batch.id, record.content.model_copy(update={"source_number": "325", "ocr_engine": "pdf:demo_service"}),
            [page.id],
        )
    else:
        source = page.path.read_bytes()
    store, original = await existing_job(editing, monkeypatch, record)
    if kind == "deleted":
        async with editing.service.sessions.begin() as session:
            row = await session.get(Page, page.id)
            row.deleted_at = utcnow()
    status = await queue_receipt(editing, record)
    await editing.callback(button_data(status, ORIGINAL_ORDER_LABEL), message=status)
    sent, response = editing.bot.responses[-1]
    if kind == "deleted":
        assert "Исходный файл недоступен." in sent.text
    else:
        assert isinstance(sent, SendDocument) and sent.document.data == source
        assert sent.document.filename.endswith(".pdf" if kind == "demo_service_pdf" else ".png")
        # The recording bot has no media response implementation.
        response = status.model_copy(update={"message_id": 1212, "text": None, "reply_markup": sent.reply_markup})
    await editing.callback(button_data(response, RECHECK_BACK_LABEL), message=response)
    returned = editing.bot.responses[-1][1]
    assert "Требуется повторная сверка" in returned.text and button_data(returned, RECHECK_LABEL)
    assert await store.get(42, record.id, record.version, mode="test_save") == original
    editing.controller.start_fill_queue.assert_not_awaited()


@pytest.mark.parametrize("guard", ["unknown_button", "foreign_chat", "wrong_worker", "version", "attempt", "disabled"])
async def test_recheck_button_revalidates_current_job_and_authority(editing, monkeypatch, guard):  # noqa: F811
    store, job = await existing_job(editing, monkeypatch)
    status = await queue_receipt(editing, editing.record)
    data = button_data(status, RECHECK_LABEL)
    sender = User(id=42, is_bot=False, first_name="Worker")
    if guard == "unknown_button":
        status = status.model_copy(update={"reply_markup": None})
    elif guard == "foreign_chat":
        status = status.model_copy(update={"chat": Chat(id=43, type="private")})
    elif guard == "wrong_worker":
        await editing.service.add_worker(1, 43)
        sender = User(id=43, is_bot=False, first_name="Another worker")
        status = status.model_copy(update={"chat": Chat(id=43, type="private")})
    elif guard in {"version", "attempt"}:
        async with editing.service.sessions.begin() as session:
            row = await session.get(DraftRow, job.draft_id) if guard == "version" else await session.get(
                FillJobRow, job.row_id,
            )
            setattr(row, guard, getattr(row, guard) + 1)
    elif guard == "disabled":
        editing.controller.settings.one_c_write_enabled = False

    await editing.callback(data, message=status, sender=sender)
    assert isinstance(editing.bot.calls[-1], AnswerCallbackQuery) and editing.bot.calls[-1].show_alert
    latest = await store.get(42, job.draft_id, job.version, mode="test_save")
    assert latest.state == "uncertain" and latest.save_evidence.recheck_count == 0
    editing.controller.start_fill_queue.assert_not_awaited()


@pytest.mark.parametrize("solved", [False, True])
async def test_old_open_order_button_shows_current_outcome(editing, monkeypatch, solved):  # noqa: F811
    _, job = await existing_job(editing, monkeypatch, number=NUMBER if solved else None)
    if solved:
        async with editing.service.sessions.begin() as session:
            row = await session.get(FillJobRow, job.row_id)
            row.state, row.pending_notice = "done", False
    old_data = f"done:{job.draft_id}"
    old_markup = keyboard([button("Открыть заказ", old_data)])
    old_receipt = editing.card.model_copy(update={"reply_markup": old_markup})
    await editing.callback(old_data, message=old_receipt)
    status = editing.bot.responses[-1][1]
    assert status.message_id == old_receipt.message_id
    if solved:
        assert f"Записан в 1С без проведения, № {NUMBER}." in status.text and status.reply_markup is None
    else:
        assert "Номер заказа 1С пока не подтверждён." in status.text
        assert button_data(status, RECHECK_LABEL) and button_data(status, "Указать номер из 1С")
    editing.controller.start_fill_queue.assert_not_awaited()


def test_proven_unsent_save_has_check_and_complete_label():
    record = SimpleNamespace(id="draft", version=1)
    job = FillJob(42, record.id, record.version, "failed", 1, mode="test_save",
                  save_evidence=SaveEvidence(planned_mileage=1000, issue="save_not_sent"))
    assert job_keyboard(job, record).inline_keyboard[0][0].text == RECHECK_LABEL
