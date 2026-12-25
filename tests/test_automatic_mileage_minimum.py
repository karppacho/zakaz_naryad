"""Verify automatic reuse of an already checked 1C editor without live services."""

import os
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiogram.methods import EditMessageMedia, EditMessageText, SendMessage
from sqlalchemy import select
from test_bot_editing import editing, review_button  # noqa: F401
from test_one_c_fill_form import editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401
from test_saved_order_pdf_delivery import document, eventually, receipt_flow
from test_service import stored_draft
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.fill_jobs import FillJobStore
from zakaz.fill_status_messages import MILEAGE_QUESTION_TITLE
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_test_save import SaveMileageRejected, SaveUnconfirmed
from zakaz.one_c_worker import OneCFillWaiting, OneCMileageWaiting, OneCReadWorker
from zakaz.storage import AuditEvent, DraftRow, FillJobRow, FillQueueArchive, FillStatusMessage

DATE = "10.12.2026 13:09:29"
STATUS = "Ремонт завершен"


def refusal(evidence, minimum, *, token, explicit=True):
    attempted = evidence.planned_mileage
    message = (
        f"Пробег {attempted} км. на дату {DATE} не может меньше предыдущего пробега "
        f"{minimum} км. с датой от 07.12.2026 16:45:58"
        if explicit else "1С отклонила пробег"
    )
    rejected = replace(evidence, issue="native_mileage_rejected", failure_stage="native_response",
                       mileage_rejected=True, one_c_mileage=minimum, response_mileage=attempted,
                       held_form_token=token, window_text=message)
    return SaveMileageRejected((), ("1С не приняла введённый пробег.",),
                               save_evidence=rejected, tab_closed=token is None)


@pytest.mark.parametrize(("difference", "outcome"), [
    (1, "saved"),
    (999, "saved"),
    (1000, "saved"),
    (1001, "question"),
    (100, "no_explicit_minimum"),
    (100, "no_held_form"),
    (100, "field_only"),
    (100, "lost_form"),
    (100, "unknown_after_click"),
    (100, "interrupted_after_click"),
    (100, "second_refusal"),
    (100, "late_receipt"),
])
async def test_mileage_minimum_through_queue(editing, save_reader, monkeypatch, difference, outcome):  # noqa: F811
    async with editing.service.sessions.begin() as session:
        row = await session.get(DraftRow, editing.record.id)
        row.content = {**row.content, "ocr_engine": "tesseract:fixture"}
    editing.record = await editing.service.get_draft(42, editing.record.id)
    await receipt_flow(editing, save_reader, monkeypatch)
    store = editing.controller._fill_store()
    initial_version = editing.record.version
    original = editing.record.content.mileage
    minimum = original + difference
    plans, clicks = [], []

    async def save(plan, control):
        plans.append(plan)
        mileage = plan.header.mileage
        evidence = SaveEvidence(mileage, before_click_mileage=mileage, before_click_document_date=DATE,
                                before_click_status=STATUS)
        if len(plans) == 1 and outcome == "field_only":
            changed = SaveEvidence(mileage, mileage_rejected=True, one_c_mileage=minimum,
                                   held_form_token="form-1", failure_stage="заполнение пробега")
            return FillResult((), ("1С не приняла введённый пробег.",), save_evidence=changed)
        if len(plans) == 2:
            assert control.prior_evidence.held_form_token == "form-1"
            assert plan == replace(plans[0], header=replace(plans[0].header, mileage=minimum))
            if outcome == "lost_form":
                raise SaveUnconfirmed("Не удалось подтвердить прежнюю форму 1С.", replace(
                    control.prior_evidence, issue="held_mileage_form_unconfirmed",
                    failure_stage="held_form_resume",
                ))
        assert await control.permit(evidence)
        assert not await control.permit(evidence)  # Each verified attempt still has only one native click.
        clicks.append(mileage)
        if len(clicks) == 1:
            return refusal(evidence, minimum, token=None if outcome == "no_held_form" else "form-1",
                           explicit=outcome != "no_explicit_minimum")
        if outcome == "second_refusal" and len(plans) == 2:
            return refusal(evidence, minimum + 1, token="form-2")
        if outcome == "interrupted_after_click":
            await store.release(editing.controller.fill_runner.worker_id)
        if outcome in {"unknown_after_click", "interrupted_after_click"}:
            raise SaveUnconfirmed("Результат не подтверждён.", replace(evidence, failure_stage="native_response"))
        confirmed = replace(evidence, document_date=DATE, response_status=STATUS, readback_status=STATUS,
                            response_mileage=mileage, readback_mileage=mileage)
        if outcome == "late_receipt":
            saved_order = OrderCandidate(DOCUMENT_NUMBER, f"{plan.header.date:%d.%m.%Y} 13:09:29",
                                         plan.header.plate, mileage=mileage)
            save_reader.history.return_value = (saved_order,)
            save_reader.history_order_with_pdf.return_value = document(saved_order)
        assert await control.checkpoint(confirmed, DOCUMENT_NUMBER)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=confirmed)

    save_reader.save_test_order.side_effect = save
    if outcome == "late_receipt":
        receipt = editing.controller.fill_status_messages.receipt

        async def late_receipt(*args, **kwargs):
            await wait_job(editing, "test_save", "done", version=initial_version + 1)
            return await receipt(*args, **kwargs)

        monkeypatch.setattr(editing.controller.fill_status_messages, "receipt", late_receipt)
    await editing.callback(review_button(editing.save_card), message=editing.save_card)

    manual = {"question", "no_explicit_minimum", "no_held_form", "field_only"}
    if outcome in manual or outcome == "second_refusal":
        version = initial_version + (outcome == "second_refusal")

        async def bound_question():
            job = await store.get(42, editing.record.id, version, mode="test_save")
            return job and job.awaiting_mileage and job.save_evidence.mileage_question_message_id

        await eventually(bound_question)
        questions = [response for method, response in editing.bot.responses
                     if isinstance(method, (EditMessageText, SendMessage))
                     and method.text.startswith(MILEAGE_QUESTION_TITLE)]
        assert len(questions) == 1
        if outcome != "second_refusal":
            assert len(plans) == 1
            assert (await editing.service.get_draft(42, editing.record.id)).version == initial_version
            return

        second = await store.get(42, editing.record.id, version, mode="test_save")
        assert second.save_evidence.one_c_mileage == minimum + 1
        assert second.save_evidence.original_document_mileage == original
        assert second.held_form_token == "form-2"
        assert clicks == [original, minimum]
        await editing.text(str(minimum + 1), reply_to=questions[0])
        initial_version += 1
        minimum += 1

    uncertain = outcome in {"lost_form", "unknown_after_click", "interrupted_after_click"}
    final = await wait_job(editing, "test_save", "uncertain" if uncertain else "done", version=initial_version + 1)
    assert final.commit_started and final.attempt == 1
    assert final.save_evidence.original_document_mileage == original
    assert final.save_evidence.planned_mileage == minimum
    assert final.save_evidence.readback_mileage == (None if uncertain else minimum)
    assert final.saved_number == (None if uncertain else DOCUMENT_NUMBER)
    draft = await editing.service.get_draft(42, editing.record.id)
    assert (draft.version, draft.content.mileage) == (final.version, minimum)
    assert draft.content.model_dump(exclude={"mileage", "version", "photo_mileage_confirmation"}) == (
        editing.record.content.model_dump(exclude={"mileage", "version", "photo_mileage_confirmation"})
    )
    if outcome != "second_refusal":
        assert not any(isinstance(method, (EditMessageText, SendMessage)) and
                       method.text.startswith(MILEAGE_QUESTION_TITLE) for method in editing.bot.calls)
    if outcome == "late_receipt":
        async with store.sessions() as session:
            assert (await session.get(FillStatusMessage, final.row_id)).message_id == editing.save_card.message_id

        async def original_receipt_has_pdf():
            return any(isinstance(method, EditMessageMedia) and method.message_id == editing.save_card.message_id
                       for method in editing.bot.calls)

        await eventually(original_receipt_has_pdf)
        saved_order = save_reader.history_order_with_pdf.await_args.args[0]
        assert (saved_order.number, saved_order.mileage) == (DOCUMENT_NUMBER, minimum)

    async with store.sessions() as session:
        rows = (await session.scalars(select(FillJobRow).where(FillJobRow.draft_id == draft.id)
                                     .order_by(FillJobRow.version))).all()
        assert len(rows) == (3 if outcome == "second_refusal" else 2)
        assert rows[0].saved_number is None and not rows[0].pending_notice
        assert rows[0].save_evidence["planned_mileage"] == original
        assert rows[0].save_evidence["one_c_mileage"] == original + difference
        assert await session.get(FillQueueArchive, (rows[0].id, rows[0].attempt))
        assert [row.id for row in rows if row.save_key is not None] == [final.row_id]
        events = (await session.scalars(select(AuditEvent).where(AuditEvent.object_id == draft.id))).all()
        automatic = [event for event in events if event.details.get("source") == "1c_mileage_auto_minimum"]
        assert len(automatic) == 1 and automatic[0].details["after"]["mileage"] == original + difference

    restarted = FillJobStore(editing.service.sessions)
    repeated = await restarted.retry(42, draft.id, final.version, "after-restart", mode="test_save")
    assert (repeated.state, repeated.attempt, repeated.saved_number) == (final.state, 1, final.saved_number)
    assert await restarted.claim("after-restart") is None
    expected_clicks = ([original] if outcome == "lost_form" else
                       [original, minimum - 1, minimum] if outcome == "second_refusal" else [original, minimum])
    assert clicks == expected_clicks


@pytest.mark.parametrize("wait", ["temporary", "expired", "owner"])
async def test_automatic_mileage_browser_wait(editing, save_reader, monkeypatch, wait):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    abandon = save_reader.abandon_mileage_form = Mock()
    store = editing.controller._fill_store()
    initial_version = editing.record.version
    initial_mileage = editing.record.content.mileage
    clock = 0.0
    attempts, clicks = 0, []
    monkeypatch.setattr("zakaz.fill_dispatch.monotonic", lambda: clock)
    _, _, later = await stored_draft(editing.service, 42, editing.record.content)

    async def save(plan, control):
        nonlocal attempts, clock
        attempts += 1
        mileage = plan.header.mileage
        evidence = SaveEvidence(mileage, before_click_mileage=mileage, before_click_document_date=DATE,
                                before_click_status=STATUS)
        if attempts == 2:
            await store.enqueue(42, later.id, later.version)
            exc = OneCMileageWaiting if wait == "owner" else OneCFillWaiting
            raise exc("Браузер занят.")
        if attempts == 3:
            clock = 301.0  # Run a second real queue iteration, past the existing 300-second deadline.
            if wait == "owner":
                raise OneCMileageWaiting("Форма ждёт ответа владельца.")
            if wait == "expired":
                raise OneCFillWaiting("Браузер ещё занят.")
        assert await control.permit(evidence)
        clicks.append(mileage)
        if attempts == 1:
            return refusal(evidence, initial_mileage + 10, token="form-1")
        observed = replace(evidence, document_date=DATE, response_status=STATUS, readback_status=STATUS,
                           response_mileage=mileage, readback_mileage=mileage)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=observed)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    draft = editing.record.id
    if wait == "expired":
        stopped = await wait_job(editing, "test_save", "uncertain", version=initial_version + 1)
        assert stopped.commit_started and not stopped.may_retry_save and not stopped.awaiting_mileage
        assert not stopped.saved_number and clicks == [initial_mileage] and attempts == 3
        assert "Истекло время ожидания свободной 1С" in stopped.detail
        abandon.assert_called_once_with("Alpha", "form-1")

        async def unblocked():
            return (await store.get(42, later.id, later.version, mode="preview")).state == "done"

        async def owner_notified():
            return any("Истекло время ожидания свободной 1С" in (getattr(method, "text", "") or "")
                       for method in editing.bot.calls)

        await eventually(unblocked)
        await eventually(owner_notified)
        restarted = FillJobStore(editing.service.sessions)
        assert (await restarted.retry(42, draft, stopped.version, "after-wait", mode="test_save")).state == "uncertain"
        assert await restarted.claim("after-wait") is None
    else:
        finished = await wait_job(editing, "test_save", "done", version=initial_version + 1)
        assert (finished.saved_number, finished.save_evidence.readback_mileage) == (DOCUMENT_NUMBER, initial_mileage + 10)
        assert clicks == [initial_mileage, initial_mileage + 10]
        assert attempts == (4 if wait == "owner" else 3)
        abandon.assert_not_called()
        assert not any("Истекло время ожидания свободной 1С" in (getattr(method, "text", "") or "")
                       for method in editing.bot.calls)
    assert not any(isinstance(method, (EditMessageText, SendMessage)) and
                   method.text.startswith(MILEAGE_QUESTION_TITLE) for method in editing.bot.calls)
    assert not any("Браузер занят." in (getattr(method, "text", "") or "") for method in editing.bot.calls)


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in real Chromium integration")
def test_abandon_mileage_token_keeps_the_open_editor_protected(editor, tmp_path):  # noqa: F811
    from zakaz.one_c_fill_form import _NewForm

    page, browser = editor
    form = _NewForm.open(browser)
    browser._held_mileage_form = SimpleNamespace(token="form-1", form=form)
    reason = form.field("ПричинаОбращения")
    reason.fill("Не менять причину старой формы")
    reader = OneCReadWorker(tmp_path, tmp_path, page.url)
    reader.abandon_mileage_form("Alpha", "another-form")
    assert reader._mileage_form_open(browser, "Alpha")
    reader.abandon_mileage_form("Alpha", "form-1")
    assert not reader._mileage_form_open(browser, "Alpha")
    with pytest.raises(OneCFillWaiting, match="несохранённая форма"):
        _NewForm.open(browser)
    assert reason.input_value() == "Не менять причину старой формы"
    assert page.locator("#page4").count() == 1
    assert page.evaluate("writes") == 0
