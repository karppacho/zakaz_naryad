"""Exercise the saved-order receipt through the fill queue and history PDF path."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import (
    AnswerCallbackQuery,
    EditMessageMedia,
    EditMessageText,
    SendDocument,
    SendMessage,
)
from aiogram.types import InputMediaDocument, User
from test_bot_editing import editing, review_button  # noqa: F401
from test_bot_menu import click
from test_one_c_pdf import printed_form
from test_service import stored_draft
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.fill_dispatch import FillQueueRunner
from zakaz.fill_status_messages import FillStatusMessages
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_test_save import SaveUnconfirmed
from zakaz.one_c_worker import HistoryOrderDocument, OneCReadError, OneCSavedPdfWaiting
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument


def document(order, *, printed_order=None, saved_order=False, certificate="9900123456"):
    printed = printed_order or order
    pdf = printed_form(f"ЗАКАЗ-НАРЯД № {printed.number} от {printed.date.split()[0]}", f"Гос. №: {printed.plate}")
    snapshot = OneCSnapshot(document=SnapshotDocument(number=order.number, date=order.date),
                            vehicle_display=f"{order.plate} - {certificate}", plate=order.plate, mileage=order.mileage,
                            source_identity_verified=True)
    return HistoryOrderDocument(snapshot, pdf)


async def receipt_flow(flow, raw, monkeypatch, *, legacy=False, closed_order_number=None, multi_base=False):
    ctrl = flow.controller
    monkeypatch.setattr(FillQueueRunner, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(FillQueueRunner, "PDF_RETRY_SECONDS", 0.05)
    store = HistoryStore(flow.service.sessions)
    await store.replace_current_fleet(
        (FleetVehicle("101", flow.record.content.plate, registration_certificate="9900123456"),),
        started_at=datetime.now(UTC),
    )
    ctrl.one_c_reader = CachedHistoryReader(store, raw, multi_base=multi_base)
    raw.order_vehicle = AsyncMock(side_effect=lambda plate, *, base: FleetVehicle(
        "101", plate, flow.record.content.model or "Москвич 3", "9900123456", division="Север", vehicle_status="На линии",
    ))
    raw.history = AsyncMock()
    raw.history_order_with_pdf = AsyncMock()

    async def save(plan, permit):
        status = None if legacy else "Ремонт завершён"
        if closed_order_number:
            assert await permit.checkpoint(SaveEvidence(plan.header.mileage,
                                                        closing_order_number=closed_order_number), None)
            assert await permit.checkpoint(SaveEvidence(plan.header.mileage,
                                                        closed_order_number=closed_order_number), None)
        evidence = SaveEvidence(
            plan.header.mileage, before_click_mileage=plan.header.mileage,
            response_mileage=plan.header.mileage, readback_mileage=plan.header.mileage,
            document_date=plan.header.date.isoformat(), before_click_status=status,
            response_status=status, readback_status=status,
            closed_order_number=closed_order_number,
        )
        assert await permit.permit(evidence)
        assert await permit.checkpoint(evidence, DOCUMENT_NUMBER)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=evidence)

    raw.save_test_order.side_effect = save
    return store


async def current_notice(flow):
    return await flow.controller._fill_store().pending_notices()


async def eventually(check):
    async with asyncio.timeout(5):
        while not await check():
            await asyncio.sleep(0.01)


def retry_button(flow):
    for method, response in reversed(flow.bot.responses):
        if not isinstance(method, EditMessageText) or not method.reply_markup:
            continue
        for row in method.reply_markup.inline_keyboard:
            for button in row:
                if button.text == "Повторить доставку PDF":
                    return button.callback_data, response
    raise AssertionError("Нет кнопки доставки в квитанции")


def media_edits(flow):
    return [method for method in flow.bot.calls if isinstance(method, EditMessageMedia)]


async def saved_order(flow):
    from zakaz.fill_preflight import PLAN

    job = await wait_job(flow, "test_save", "done")
    plan = PLAN.validate_python(job.prepared_plan)
    day = plan.header.date.strftime("%d.%m.%Y")
    return OrderCandidate(DOCUMENT_NUMBER, f"{day} 13:15:30", plan.header.plate, mileage=plan.header.mileage)


@pytest.mark.parametrize("old_number", [None, "26120380053"])
async def test_missing_pdf_keeps_receipt_pending_then_restart_attaches_exact_file(
        editing, save_reader, monkeypatch, old_number,  # noqa: F811
):
    note = f"Поменял статус заказ-наряда {old_number} чтобы продолжить внесение"
    history = await receipt_flow(editing, save_reader, monkeypatch, legacy=old_number is None,
                                 closed_order_number=old_number)
    plate = editing.record.content.plate
    old = OrderCandidate("26110580026", "05.11.2026 14:52:20", plate, mileage=123456)
    await history.save_history(plate, (old,))
    save_reader.history.return_value = (old,)

    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)

    async def waiting_text():
        return save_reader.history.await_count and any(
            isinstance(method, EditMessageText) and DOCUMENT_NUMBER in method.text and "PDF" in method.text
            and (old_number is None or note in method.text)
            for method in editing.bot.calls
        )

    await eventually(waiting_text)
    assert await current_notice(editing)
    assert not media_edits(editing)
    save_reader.history.assert_awaited()
    first_runner = editing.controller.fill_runner
    await first_runner.close()
    editing.controller.fill_runner = None

    save_reader.history.return_value = (old, order, replace(order, number=order.number + "1"))
    expected = document(order)
    save_reader.history_order_with_pdf.return_value = expected
    await editing.controller.start_fill_queue(editing.bot)

    async def attached():
        return media_edits(editing) and not await current_notice(editing)

    await eventually(attached)
    (method,) = media_edits(editing)
    assert method.chat_id == 42 and method.message_id == editing.save_card.message_id
    assert isinstance(method.media, InputMediaDocument)
    assert method.media.media.data == expected.pdf
    assert method.media.media.filename == f"Заказ-наряд_{order.number}_{order.plate}.pdf"
    assert f"Записан в 1С без проведения, № {DOCUMENT_NUMBER}." in method.media.caption
    assert method.media.caption.count(note) == int(old_number is not None)
    assert not any(isinstance(method, SendDocument) for method in editing.bot.calls)
    save_reader.history_order_with_pdf.assert_awaited_once_with(order, saved_order=True)
    save_reader.save_test_order.assert_awaited_once()


async def test_released_browser_delivers_to_original_receipt_while_fill_queue_is_blocked(
    editing, save_reader, monkeypatch,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    ctrl = editing.controller
    store = ctrl._fill_store()
    released = asyncio.Event()

    async def history(plate, *, refresh, saved_order):
        assert refresh and saved_order
        if not released.is_set():
            raise OneCSavedPdfWaiting("Общая форма ещё не освобождена.")
        return (order,)

    save_reader.history.side_effect = history
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)
    save_reader.history_order_with_pdf.return_value = document(order)

    async def waiting():
        return save_reader.history.await_count > 0

    await eventually(waiting)
    save_reader.history_order_with_pdf.assert_not_awaited()
    assert not media_edits(editing)
    assert await current_notice(editing)
    monkeypatch.setattr(type(store), "claim", AsyncMock(return_value=None))
    _, _, blocked = await stored_draft(editing.service, owner=42)
    await editing.service.review_draft(42, blocked.id, blocked.version, enqueue_preview=True)
    released.set()

    async def delivered():
        return bool(media_edits(editing)) and not await current_notice(editing)

    await eventually(delivered)
    (method,) = media_edits(editing)
    assert method.message_id == editing.save_card.message_id
    queued = await store.get(42, blocked.id, blocked.version)
    assert queued.state == "queued" and not queued.commit_started
    save_reader.history_order_with_pdf.assert_awaited_once_with(order, saved_order=True)
    save_reader.save_test_order.assert_awaited_once()


@pytest.mark.parametrize("observed_status", [None, "Открыта"])
async def test_proven_number_with_unconfirmed_status_never_reads_or_delivers_pdf(
    editing, save_reader, monkeypatch, observed_status,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)

    async def save(plan, permit):
        mileage = plan.header.mileage
        evidence = SaveEvidence(
            mileage, before_click_mileage=mileage, response_mileage=mileage, readback_mileage=mileage,
            document_date=plan.header.date.isoformat(), before_click_status="Ремонт завершён",
            response_status="Ремонт завершён", readback_status=observed_status,
        )
        assert await permit.permit(evidence)
        assert await permit.checkpoint(evidence, DOCUMENT_NUMBER)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=evidence)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "uncertain")

    async def settled():
        return not await current_notice(editing)

    await eventually(settled)
    assert job.saved_number == DOCUMENT_NUMBER and not job.pdf_receipt
    save_reader.history.assert_not_awaited()
    save_reader.history_order_with_pdf.assert_not_awaited()
    save_reader.save_test_order.assert_awaited_once()
    assert not media_edits(editing)


async def test_wrong_form_and_lost_telegram_response_only_retry_same_receipt(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    save_reader.history.side_effect = OneCReadError("Печатная форма ещё недоступна.")
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)
    wrong_day = (order.sort_key()[0] - timedelta(days=1)).strftime("%d.%m.%Y %H:%M:%S")
    save_reader.history.side_effect = None
    save_reader.history.return_value = (replace(order, date=wrong_day), order)
    expected = document(order)
    wrong = document(order, printed_order=replace(order, plate="М123ВС97"))
    save_reader.history_order_with_pdf.side_effect = (wrong, expected, expected)
    applied = {}
    original = type(editing.bot).__call__

    async def edit(bot, method, request_timeout=None):
        if not isinstance(method, EditMessageMedia):
            return await original(bot, method, request_timeout=request_timeout)
        bot.calls.append(method)
        key = (method.chat_id, method.message_id)
        assert method.media.media.data == expected.pdf
        if key in applied:
            raise TelegramBadRequest(method=method, message="Bad Request: message is not modified")
        applied[key] = method.media.media.data
        raise TelegramNetworkError(method=method, message="Response lost after application")

    monkeypatch.setattr(type(editing.bot), "__call__", edit)

    async def attached():
        return applied and not await current_notice(editing)

    await eventually(attached)
    assert applied == {(42, editing.save_card.message_id): expected.pdf}
    assert len(media_edits(editing)) == 2
    assert all(call.args == (order,) and call.kwargs == {"saved_order": True}
               for call in save_reader.history_order_with_pdf.await_args_list)
    assert save_reader.history_order_with_pdf.await_count == 3
    delayed_edits = [method for method in editing.bot.calls if isinstance(method, EditMessageText)
                     and "PDF ещё не доставлен." in method.text]
    assert delayed_edits
    assert len({method.text for method in delayed_edits}) == len(delayed_edits)
    assert all(method.message_id == editing.save_card.message_id for method in delayed_edits)
    save_reader.save_test_order.assert_awaited_once()


async def test_preview_failed_and_uncertain_never_read_print_form(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    await editing.text("/fill", reply_to=editing.card)
    await wait_job(editing, "preview", "done")
    save_reader.save_test_order.return_value = FillResult((), ("Пробег",))
    save_reader.save_test_order.side_effect = None
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    failed = await wait_job(editing, "test_save", "failed")

    async def unknown(plan, permit):
        assert await permit()
        raise OneCReadError("Результат неизвестен.")

    save_reader.save_test_order.side_effect = unknown
    store = editing.controller._fill_store()
    await store.retry(42, failed.draft_id, failed.version, "retry-confirmed-failure", mode="test_save")
    editing.controller.fill_runner.wake.set()
    await wait_job(editing, "test_save", "uncertain")

    async def settled():
        return not await current_notice(editing)

    await eventually(settled)
    save_reader.history.assert_not_awaited()
    save_reader.history_order_with_pdf.assert_not_awaited()
    assert not media_edits(editing)


async def test_deleted_receipt_can_attach_to_newly_opened_queue_status(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    lost = editing.save_card.message_id
    original = type(editing.bot).__call__

    async def edit(bot, method, request_timeout=None):
        if (isinstance(method, EditMessageText) and method.message_id == lost
                and ("Готовлю PDF" in method.text or "PDF ещё не доставлен" in method.text)):
            raise TelegramBadRequest(method=method, message="Bad Request: message to edit not found")
        return await original(bot, method, request_timeout=request_timeout)

    monkeypatch.setattr(type(editing.bot), "__call__", edit)
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)
    store = editing.controller._fill_store()
    receipts = editing.controller.fill_status_messages

    async def detached():
        notices = await current_notice(editing)
        return len(notices) == 1 and await receipts._target(store, notices[0]) is None

    await eventually(detached)
    save_reader.history_order_with_pdf.assert_not_awaited()
    assert not media_edits(editing)
    save_reader.history.return_value = (order,)
    save_reader.history_order_with_pdf.return_value = document(order)

    await editing.text("/fill_status")
    menu = next(response for method, response in reversed(editing.bot.responses) if isinstance(method, SendMessage))
    await editing.callback(editing.bot.last_button("тестовая запись"), message=menu)

    async def attached():
        return media_edits(editing) and not await current_notice(editing)

    await eventually(attached)
    (method,) = media_edits(editing)
    assert method.message_id == menu.message_id != lost
    save_reader.save_test_order.assert_awaited_once()
    save_reader.history_order_with_pdf.assert_awaited_once_with(order, saved_order=True)


async def test_success_freezes_the_plan_used_by_an_older_queue_entry(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    ctrl = editing.controller
    record = editing.record
    key = 42, record.id, record.version
    await editing.service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await ctrl._fill_store().get(*key, mode="test_save")
    assert job is not None and job.prepared_plan is None
    await ctrl.fill_status_messages.receipt(editing.save_card, job, record, replace=True)

    def history(plate, *, refresh, saved_order):
        persisted_plan = save_reader.save_test_order.await_args.args[0]
        assert plate == persisted_plan.header.plate and refresh and saved_order
        return (OrderCandidate(DOCUMENT_NUMBER, persisted_plan.header.date.strftime("%d.%m.%Y"), plate,
                               mileage=persisted_plan.header.mileage),)

    save_reader.history.side_effect = history
    save_reader.history_order_with_pdf.side_effect = document
    await ctrl.start_fill_queue(editing.bot)

    async def attached():
        return media_edits(editing) and not await current_notice(editing)

    await eventually(attached)
    saved = await wait_job(editing, "test_save", "done")
    assert saved.prepared_plan["header"]["date"] == save_reader.save_test_order.await_args.args[0].header.date.isoformat()
    save_reader.save_test_order.assert_awaited_once()


@pytest.mark.parametrize("confirm_kind", ["menu", "command"])
async def test_manual_number_is_a_candidate_and_does_not_authorize_pdf(editing, save_reader, monkeypatch, confirm_kind):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)

    async def response_lost(plan, permit):
        assert await permit()
        raise OneCReadError("Ответ 1С после записи потерян.")

    save_reader.save_test_order.side_effect = response_lost
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    uncertain = await wait_job(editing, "test_save", "uncertain")
    # Even an available matching PDF must not be sought based on a manually supplied number alone.
    plan = save_reader.save_test_order.await_args.args[0]
    order = OrderCandidate(DOCUMENT_NUMBER, plan.header.date.strftime("%d.%m.%Y"), plan.header.plate,
                           mileage=plan.header.mileage)
    save_reader.history.return_value = (order,)
    save_reader.history_order_with_pdf.side_effect = document

    if confirm_kind == "menu":
        await editing.text("Очередь 1С")
        await click(editing, "№ 324 · в. 1 · тестовая запись")
        await click(editing, "Указать номер из 1С")
        await editing.text(DOCUMENT_NUMBER)
        await click(editing, "Подтвердить")
    else:
        await editing.text(f"/fill_done {DOCUMENT_NUMBER}", reply_to=editing.card)

    result = await wait_job(editing, "test_save", "uncertain")
    assert result.save_evidence.candidate_number == DOCUMENT_NUMBER
    assert result.attempt == uncertain.attempt and result.prepared_plan == uncertain.prepared_plan
    assert result.saved_number is None and not result.pdf_receipt
    assert not await editing.controller._fill_store().pending_notices(saved=True)
    save_reader.history.assert_not_awaited()
    save_reader.history_order_with_pdf.assert_not_awaited()
    assert not media_edits(editing)
    save_reader.save_test_order.assert_awaited_once()


async def test_manual_number_keeps_legacy_receipt_uncertain_without_an_exact_date(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    ctrl = editing.controller
    store = ctrl._fill_store()
    record = editing.record
    key = 42, record.id, record.version
    await editing.service.review_draft(*key, enqueue_preview=True, test_save=True)
    claimed = await store.claim("legacy")
    assert claimed and await store.begin(claimed, "legacy")
    assert await store.authorize_save(claimed, "legacy")
    assert await store.finish(claimed, "legacy", "uncertain", "Сверьте заказ-наряд.")
    uncertain = await store.get(*key, mode="test_save")
    assert uncertain is not None and uncertain.prepared_plan is None
    await ctrl.fill_status_messages.receipt(editing.save_card, uncertain, record, replace=True)

    await editing.text(f"/fill_done {DOCUMENT_NUMBER}", reply_to=editing.card)

    result = await wait_job(editing, "test_save", "uncertain")
    assert result.save_evidence.candidate_number == DOCUMENT_NUMBER
    assert result.saved_number is None and result.prepared_plan is None and not result.pdf_receipt
    assert await ctrl.fill_status_messages._target(store, result) == editing.save_card.message_id
    assert not await store.pending_notices(saved=True)
    assert not media_edits(editing)
    save_reader.history.assert_not_awaited()
    save_reader.save_test_order.assert_not_awaited()


async def test_manual_pdf_retry_after_restart_needs_current_owner_and_bound_receipt(
    editing, save_reader, monkeypatch,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    monkeypatch.setattr(FillQueueRunner, "PDF_RETRY_SECONDS", 60)
    save_reader.history.return_value = ()
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    order = await saved_order(editing)
    ctrl = editing.controller
    job = await wait_job(editing, "test_save", "done")

    async def has_backoff():
        return job.row_id in ctrl.fill_runner.pdf_retries

    await eventually(has_backoff)
    await ctrl.fill_runner.close()
    ctrl.fill_runner = None
    ctrl.fill_status_messages = type(ctrl.fill_status_messages)(ctrl)
    await ctrl.start_fill_queue(editing.bot)
    await eventually(has_backoff)
    save_reader.history.return_value = (order,)
    save_reader.history_order_with_pdf.return_value = document(order)
    message_id = editing.save_card.message_id
    data, message = retry_button(editing)
    assert message.message_id == message_id
    assert "PDF ещё не доставлен." in message.text
    colleague = User(id=43, is_bot=False, first_name="Другой сотрудник")
    await editing.service.add_worker(1, colleague.id)
    alien = message.model_copy(update={"chat": message.chat.model_copy(update={"id": colleague.id})})
    await editing.callback(data, message=alien, sender=colleague)
    await editing.callback(data, message=message.model_copy(update={"message_id": message_id + 1}))
    await editing.callback(data, message=message.model_copy(update={"reply_markup": None}))
    for wrong_data in (
        f"pdf:{job.row_id + 1}:{job.version}:{job.attempt}",
        f"pdf:{job.row_id}:{job.version + 1}:{job.attempt}",
        f"pdf:{job.row_id}:{job.version}:{job.attempt + 1}",
    ):
        markup = ctrl.fill_status_messages._retry_keyboard(job)
        markup.inline_keyboard[0][0].callback_data = wrong_data
        await editing.callback(wrong_data, message=message.model_copy(update={"reply_markup": markup}))
    assert not media_edits(editing)
    assert await has_backoff()
    await editing.callback(data, message=message)
    assert any(isinstance(method, AnswerCallbackQuery) and method.text == "Повторяю доставку PDF."
               for method in editing.bot.calls)

    async def attached():
        return media_edits(editing) and not await current_notice(editing)

    await eventually(attached)
    (method,) = media_edits(editing)
    assert (method.chat_id, method.message_id) == (job.owner_id, message_id)
    await editing.callback(data, message=message)
    assert editing.bot.calls[-1].text == "Повтор доставки недоступен."
    assert len(media_edits(editing)) == 1
    save_reader.save_test_order.assert_awaited_once()


async def test_proven_mileage_discrepancy_is_delivered_as_text_never_pdf(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    ctrl = editing.controller

    async def save(plan, permit):
        observed = plan.header.mileage - 1
        evidence = SaveEvidence(
            plan.header.mileage, before_click_mileage=plan.header.mileage,
            response_mileage=observed, readback_mileage=observed,
            document_date=plan.header.date.isoformat(),
        )
        assert await permit.permit(evidence)
        assert await permit.checkpoint(evidence, DOCUMENT_NUMBER)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=evidence)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "discrepancy")

    async def delivered():
        return any(isinstance(method, EditMessageText) and method.message_id == editing.save_card.message_id
                   and "Требуется повторная сверка" in method.text
                   for method in editing.bot.calls) and not await current_notice(editing)

    await eventually(delivered)
    assert job.saved_number == DOCUMENT_NUMBER and job.save_evidence.mileage_discrepancy
    method = next(method for method in reversed(editing.bot.calls)
                  if isinstance(method, EditMessageText) and "Требуется повторная сверка" in method.text)
    assert f"Заказ в 1С № {DOCUMENT_NUMBER}." in method.text
    planned, actual = job.save_evidence.planned_mileage, job.save_evidence.actual_mileage
    expected_km = f"{planned:,}".replace(",", " ")
    actual_km = f"{actual:,}".replace(",", " ")
    assert f"ожидалось {expected_km} км, в 1С — {actual_km} км" in method.text
    assert "✅" not in method.text
    assert [button.text for row in method.reply_markup.inline_keyboard for button in row] == [
        "🔄 Проверить и завершить в 1С", "📋 Посмотреть исходный заказ",
    ]
    await editing.text("Очередь 1С")
    assert "требуется повторная сверка" in editing.bot.calls[-1].text
    assert "Очистить очередь" in [button.text for row in editing.bot.calls[-1].reply_markup.inline_keyboard for button in row]
    _, queue = editing.bot.responses[-1]
    await editing.callback(editing.bot.last_button("тестовая запись"), message=queue)
    assert "Пробег: ожидалось" in editing.bot.calls[-1].text
    assert not job.pdf_receipt and not media_edits(editing)
    assert not await ctrl.fill_status_messages.retry_pdf(
        job.owner_id, editing.save_card.message_id, job.draft_id, job.version, job.attempt,
    )
    save_reader.save_test_order.assert_awaited_once()
    save_reader.history.assert_not_awaited()
    save_reader.history_order_with_pdf.assert_not_awaited()


async def test_unknown_window_shows_observed_step_and_text_without_success(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)

    async def unknown(plan, permit):
        observed = SaveEvidence(
            plan.header.mileage, before_click_mileage=plan.header.mileage, issue="additional_window",
            window_step="ответ на команду записи", window_text="Проверка формы: https://example.invalid пароль: demo-secret",
        )
        assert await permit.permit(observed)
        raise SaveUnconfirmed("Нужно проверить диалог 1С.", evidence=observed)

    save_reader.save_test_order.side_effect = unknown
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "uncertain")

    async def delivered():
        return any(isinstance(method, EditMessageText) and "Текст в окне" in method.text
                   for method in editing.bot.calls) and not await current_notice(editing)

    await eventually(delivered)
    receipt = next(method for method in reversed(editing.bot.calls)
                   if isinstance(method, EditMessageText) and "Текст в окне" in method.text)
    assert "Запись заказа в 1С не подтверждена" in receipt.text
    assert "Этап: ответ на команду записи." in receipt.text
    assert "Текст в окне: «Проверка формы: [скрыто] пароль: [скрыто]»." in receipt.text
    assert "PDF не выдан. Бот не будет повторять запись." in receipt.text
    assert not job.saved_number and not job.pdf_receipt and not media_edits(editing)
    save_reader.history.assert_not_awaited()


async def test_open_order_number_is_shown_in_existing_receipt_before_any_write(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    number = "91000000002"
    warning = f"Существует незакрытый заказ-наряд Заказ-наряд {number} от 09.10.2026 17:39:41 открыть его?"

    async def open_order(plan, _permit):
        observed = SaveEvidence(
            plan.header.mileage, issue="additional_window", open_order_number=number,
            window_step="выбор транспортного средства", window_text=warning,
        )
        return FillResult((), ("Проверьте окно в 1С.",), save_evidence=observed)

    save_reader.save_test_order.side_effect = open_order
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "failed")

    async def delivered():
        return any(isinstance(method, EditMessageText) and warning in method.text for method in editing.bot.calls)

    await eventually(delivered)
    receipt = next(method for method in reversed(editing.bot.calls)
                   if isinstance(method, EditMessageText) and warning in method.text)
    assert "Заказ не записан." in receipt.text and "Проверьте окно в 1С." in receipt.text
    assert not job.commit_started and not job.saved_number and not job.pdf_receipt
    assert not media_edits(editing)
    save_reader.history.assert_not_awaited()


async def test_slow_phase_telegram_edit_does_not_block_browser_or_attachment(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    monkeypatch.setattr(FillStatusMessages, "PHASE_DELAY", 0.01)
    fill_released, release_search = asyncio.Event(), asyncio.Event()
    entered_telegram = asyncio.Event()
    original = type(editing.bot).__call__
    trace = []

    async def edit(bot, method, request_timeout=None):
        if isinstance(method, EditMessageText) and "Сейчас: ищу сохранённый заказ в 1С." in method.text:
            trace.append("search edit")
            entered_telegram.set()
            # If the browser waited for this edit, neither history nor printing could finish.
            await fill_released.wait()
            raise TelegramRetryAfter(method=method, message="Synthetic flood", retry_after=10)
        return await original(bot, method, request_timeout=request_timeout)

    monkeypatch.setattr(type(editing.bot), "__call__", edit)

    async def history(plate, *, refresh, **flags):
        assert refresh and flags == {"saved_order": True}
        await release_search.wait()
        order = await saved_order(editing)
        return (order,)

    async def print_pdf(order, *, saved_order):
        trace.append("print")
        fill_released.set()
        return document(order)

    save_reader.history.side_effect = history
    save_reader.history_order_with_pdf.side_effect = print_pdf
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    async with asyncio.timeout(4):
        await entered_telegram.wait()
        release_search.set()

    async def attached():
        return bool(media_edits(editing)) and not await current_notice(editing)

    await eventually(attached)
    assert trace == ["search edit", "print"]
    (result,) = media_edits(editing)
    assert "PDF проверен." in result.media.caption
    assert (result.chat_id, result.message_id) == (42, editing.save_card.message_id)
    save_reader.save_test_order.assert_awaited_once()
