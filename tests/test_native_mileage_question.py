"""Telegram reply after a proven native rejection, with the history source offline."""

from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import EditMessageText, SendMessage
from test_bot_editing import editing, review_button  # noqa: F401
from test_saved_order_pdf_delivery import eventually, receipt_flow
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.fill_jobs import _available_save_key, utcnow
from zakaz.fill_status_messages import MILEAGE_QUESTION_TITLE
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_test_save import SaveMileageRejected
from zakaz.one_c_worker import OneCReadError
from zakaz.service import ConflictError
from zakaz.storage import FillJobRow


@pytest.mark.parametrize("outcome", ["closed", "held_saved", "held_lost", "held_preflight"])
async def test_native_minimum_survives_history_failure_and_requires_a_valid_reply(
    editing, save_reader, monkeypatch, outcome,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    monkeypatch.setattr("zakaz.fill_status_messages.mileage_question_values",
                        AsyncMock(side_effect=RuntimeError("history unavailable")))
    complete_save = save_reader.save_test_order.side_effect
    minimum = 274018
    plans = []
    token = "test-form-ownership-token" if outcome != "closed" else None
    native_date, status = "10.12.2026 13:09:29", "Ремонт завершен"

    async def save(plan, control):
        plans.append(plan)
        assert control.retain_mileage_form
        if len(plans) == 1:
            mileage = plan.header.mileage
            evidence = SaveEvidence(mileage, before_click_mileage=mileage,
                                    before_click_document_date=native_date,
                                    before_click_status=status, failure_stage="native_response")
            assert await control.permit(evidence)
            refusal = replace(evidence, issue="native_mileage_rejected", mileage_rejected=True,
                              response_mileage=mileage, one_c_mileage=minimum, held_form_token=token,
                              window_text=f"Пробег {mileage} км. на дату 10.12.2026 13:09:29 не может меньше "
                                          "предыдущего пробега 274 018 км. с датой от 07.12.2026 16:45:58")
            return SaveMileageRejected((), ("1С отклонила пробег",), save_evidence=refusal, tab_closed=not token)
        if not token:
            return await complete_save(plan, control)
        assert control.prior_evidence.held_form_token == token
        assert control.prior_evidence.before_click_document_date == native_date
        assert plan == replace(plans[0], header=replace(plans[0].header, mileage=minimum))
        if outcome == "held_lost":
            raise OneCReadError("Не найдена ранее открытая форма.")
        evidence = SaveEvidence(minimum, before_click_mileage=minimum, before_click_document_date=native_date,
                                before_click_status=status, response_mileage=minimum, readback_mileage=minimum,
                                response_status=status, readback_status=status, document_date=native_date)
        assert not await control.permit(replace(evidence, before_click_document_date="11.12.2026 13:09:29"))
        assert await control.permit(evidence)
        return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=evidence)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    stopped = await wait_job(editing, "test_save", "failed")
    store = editing.controller._fill_store()

    async def question_bound():
        job = await store.get(42, stopped.draft_id, stopped.version, mode="test_save")
        return job.awaiting_mileage and job.save_evidence.mileage_question_message_id is not None

    await eventually(question_bound)
    question = next(response for method, response in editing.bot.responses
                    if isinstance(method, (EditMessageText, SendMessage))
                    and method.text.startswith(MILEAGE_QUESTION_TITLE))
    assert "В поле 1С: 123\u202f456 км\nМинимум в 1С: 274\u202f018 км" in question.text
    assert "\n\nПоследнее ТО: нет данных\n\n" in question.text
    assert ("Форму в 1С не закрывайте — я исправлю пробег и запишу заказ." in question.text) == bool(token)

    if token:
        assert stopped.commit_started
        async with store.sessions() as session:
            assert await _available_save_key(session, stopped.draft_id) is None
        snapshot = await store.preview_clear(42)
        assert snapshot.active == 1 and snapshot.finished == 0
        await store.clear_queue(42, snapshot.token)
        assert await question_bound()
        draft = await editing.service.get_draft(42, stopped.draft_id)
        with pytest.raises(ConflictError, match="ответьте на вопрос"):
            await editing.service.replace_draft(42, draft.id, draft.version, draft.content)

    await editing.text("274 017", reply_to=question)
    assert await question_bound()
    assert len(plans) == 1
    assert (await editing.service.get_draft(42, stopped.draft_id)).version == stopped.version
    if outcome == "held_preflight":
        from zakaz.fill_preflight import require_current_job_oils

        calls = 0

        async def late_preflight(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OneCReadError("Изменился справочник масел.")
            await require_current_job_oils(*args)

        monkeypatch.setattr("zakaz.fill_preflight.require_current_job_oils", late_preflight)
    uncertain = outcome in {"held_lost", "held_preflight"}
    with monkeypatch.context() as next_day:
        next_day.setattr("zakaz.fill_jobs.utcnow", lambda: utcnow() + timedelta(days=1))
        await editing.text("274 018", reply_to=question)
        expected = "uncertain" if uncertain else "done"
        resumed = await wait_job(editing, "test_save", expected, version=stopped.version + 1)
    if token:
        async with store.sessions() as session:
            original = await session.get(FillJobRow, stopped.row_id)
            continuation = await session.get(FillJobRow, resumed.row_id)
            assert original.save_key is None and continuation.save_key
            assert await _available_save_key(session, stopped.draft_id) is None
    if uncertain:
        assert resumed.saved_number is None and not resumed.may_retry_save
        assert "Проверьте заказ в журнале 1С" in resumed.detail
        assert (await store.retry(42, resumed.draft_id, resumed.version, "stale-retry", mode="test_save")).state == "uncertain"
    else:
        assert resumed.saved_number == DOCUMENT_NUMBER
    await editing.text("274 019", reply_to=question)
    assert (await editing.service.get_draft(42, stopped.draft_id)).version == resumed.version
    if outcome == "held_preflight":
        assert len(plans) == 1
    else:
        assert len(plans) == 2 and plans[1].header.mileage == minimum


@pytest.mark.parametrize("first_click", [False, True])
async def test_second_refusal_before_click_keeps_the_same_order_reserved(
    editing, save_reader, monkeypatch, first_click,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    store = editing.controller._fill_store()
    native_date = "10.12.2026 13:09:29"
    status = "Ремонт завершен"
    calls = []

    async def save(plan, control):
        mileage = plan.header.mileage
        step = len(calls)
        calls.append(mileage)
        if step:
            assert control.prior_evidence.held_form_token == f"form-{step}"
        evidence = SaveEvidence(mileage, before_click_document_date=native_date)
        if step == 2:
            evidence = replace(evidence, before_click_mileage=mileage, before_click_status=status,
                               response_status=status, readback_status=status, response_mileage=mileage,
                               readback_mileage=mileage, document_date=native_date)
            assert await control.permit(evidence)
            assert await control.checkpoint(evidence, DOCUMENT_NUMBER)
            return FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER, save_evidence=evidence)
        if not step and first_click:
            evidence = replace(evidence, before_click_mileage=mileage, before_click_status=status)
            assert await control.permit(evidence)
            evidence = replace(evidence, issue="native_mileage_rejected", response_mileage=mileage,
                               window_text="1С отклонила пробег", failure_stage="native_response",
                               one_c_mileage=mileage + 1, mileage_rejected=True, held_form_token="form-1")
            return SaveMileageRejected((), ("1С отклонила пробег",), save_evidence=evidence)
        evidence = replace(evidence, one_c_mileage=mileage + 1, mileage_rejected=True,
                           failure_stage="заполнение пробега", held_form_token=f"form-{step + 1}")
        return FillResult((), ("1С не приняла введённый пробег.",), save_evidence=evidence)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    questions = []
    for step, answer in enumerate((123600, 123800)):
        version = editing.record.version + step

        async def bound():
            job = await store.get(42, editing.record.id, version, mode="test_save")
            return job and job.awaiting_mileage and job.save_evidence.mileage_question_message_id

        await eventually(bound)
        message_id = await bound()
        question = next(response for method, response in reversed(editing.bot.responses)
                        if isinstance(method, (EditMessageText, SendMessage))
                        and method.text.startswith(MILEAGE_QUESTION_TITLE) and response.message_id == message_id)
        if questions:
            assert question.message_id != questions[0].message_id
            await editing.text(str(answer), reply_to=questions[0])
            assert (await editing.service.get_draft(42, editing.record.id)).version == version
        async with store.sessions() as session:
            assert await _available_save_key(session, editing.record.id) is None
        questions.append(question)
        await editing.text(str(answer), reply_to=question)

    resumed = await wait_job(editing, "test_save", "done", version=editing.record.version + 2)
    assert resumed.saved_number == DOCUMENT_NUMBER and calls == [123456, 123600, 123800]
