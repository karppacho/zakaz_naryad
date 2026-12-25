"""Exercise the bound mileage question with Telegram updates and isolated SQLite."""

from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import EditMessageText, SendMessage
from test_bot_editing import editing, review_button, wait_for_reply  # noqa: F401
from test_saved_order_pdf_delivery import eventually, receipt_flow
from test_supplier_pdf import ORDER, supplier_order_bytes
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.fill_preflight import PLAN, prepare_order
from zakaz.fill_status_messages import MILEAGE_QUESTION_TITLE
from zakaz.fleet_store import HistoryStore
from zakaz.intake import IntakeProcessor
from zakaz.mileage_question_sources import LastMaintenance
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_test_save import SaveMileageRejected, SaveUnconfirmed
from zakaz.storage import FleetVehicleRow


@pytest.mark.parametrize(
    ("last", "expected_block"),
    [
        pytest.param(
            LastMaintenance(273950, date(2026, 12, 3), "26120380099", "engine"),
            "Последнее ТО ДВС: 273\u202f950 км\n03.12.2026 · Заказ-наряд №26120380099",
            id="engine",
        ),
        pytest.param(
            LastMaintenance(273950, date(2026, 12, 3), "26120380099", "gearbox"),
            "Последнее ТО КПП: 273\u202f950 км\n03.12.2026 · Заказ-наряд №26120380099",
            id="gearbox",
        ),
        pytest.param(
            LastMaintenance(273950, date(2026, 12, 3), "26120380099"),
            "Последнее ТО ДВС и КПП: 273\u202f950 км\n03.12.2026 · Заказ-наряд №26120380099",
            id="combined",
        ),
        pytest.param(None, "Последнее ТО: нет данных", id="no-history"),
    ],
)
async def test_mileage_question_shows_the_last_maintenance_block(
    editing, save_reader, monkeypatch, last, expected_block,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    monkeypatch.setattr("zakaz.fill_status_messages.mileage_question_values",
                        AsyncMock(return_value=(last, 123456)))
    prepared = await prepare_order(editing.service, editing.record, 42, test_save=True)
    job = SimpleNamespace(
        prepared_plan=PLAN.dump_python(prepared.plan, mode="json"),
        save_evidence=SaveEvidence(123456, one_c_mileage=123555),
        held_form_token=None,
        updated_at=None,
    )
    text, _ = await editing.controller.fill_status_messages._mileage_question(
        editing.controller._fill_store(), job, editing.record,
    )

    assert text.split("\n\n") == [
        f"{MILEAGE_QUESTION_TITLE}\nЗаказ №324 · М123ВС77",
        "На фото: 123\u202f456 км\nВ поле 1С: 123\u202f555 км",
        expected_block,
        "Ответьте на это сообщение фактическим пробегом в км.",
    ]


@pytest.mark.parametrize(("restart", "rejected_again"), [(False, False), (True, False), (False, True)])
async def test_mileage_answer_requeues_the_same_order_once(
    editing, save_reader, monkeypatch, restart, rejected_again,  # noqa: F811
):
    await receipt_flow(editing, save_reader, monkeypatch)
    actual_save = save_reader.save_test_order.side_effect
    sources = AsyncMock(return_value=(
        LastMaintenance(111000, date(2026, 11, 12), "26111280015", "engine"), 123456,
    ))
    monkeypatch.setattr("zakaz.fill_status_messages.mileage_question_values", sources)
    calls = []

    async def save(plan, permit):
        calls.append(plan)
        if len(calls) == 1:
            assert plan.header.mileage == 123456
            evidence = SaveEvidence(123456, mileage_rejected=True, one_c_mileage=123555)
            return FillResult((), ("1С подставила другое число",), tab_closed=True, save_evidence=evidence)
        assert plan.header.mileage == (123800 if len(calls) == 3 else 123600)
        assert (plan.works, plan.materials, plan.payable_total) == (
            calls[0].works, calls[0].materials, calls[0].payable_total,
        )
        if rejected_again and len(calls) == 2:
            evidence = SaveEvidence(123600, mileage_rejected=True, one_c_mileage=123750)
            return FillResult((), ("1С снова подставила другое число",), tab_closed=True, save_evidence=evidence)
        return await actual_save(plan, permit)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    stopped = await wait_job(editing, "test_save", "failed")
    assert stopped.awaiting_mileage and not stopped.commit_started and not stopped.may_retry_save
    store = editing.controller._fill_store()
    repeat = await store.retry(stopped.owner_id, stopped.draft_id, stopped.version, "legacy-retry", mode="test_save")
    assert repeat.awaiting_mileage and len(calls) == 1

    async def question_sent():
        current = await store.get(42, stopped.draft_id, stopped.version, mode="test_save")
        return current.save_evidence.mileage_question_message_id is not None

    await eventually(question_sent)
    question = next(response for method, response in editing.bot.responses if isinstance(method, EditMessageText)
                    and method.text.startswith(MILEAGE_QUESTION_TITLE))
    assert question.message_id == editing.save_card.message_id
    assert stopped.updated_at is not None and stopped.updated_at.utcoffset() is not None
    assert sources.await_args.kwargs == {"form_date": None, "rejected_at": stopped.updated_at}
    assert "\n\nПоследнее ТО ДВС: 111\u202f000 км\n12.11.2026 · Заказ-наряд №26111280015\n\n" in question.text
    assert "На фото: 123\u202f456 км\nВ поле 1С: 123\u202f555 км" in question.text
    await editing.text("не знаю", reply_to=question)
    assert (await editing.service.get_draft(42, stopped.draft_id)).version == stopped.version
    if restart:
        await editing.controller.fill_runner.close()
        editing.controller.fill_runner = None

    await editing.text("123 600", reply_to=question)
    if rejected_again:
        async def next_question_sent():
            next_job = await store.get(42, stopped.draft_id, stopped.version + 1, mode="test_save")
            return next_job and next_job.save_evidence.mileage_question_message_id is not None

        await eventually(next_question_sent)
        new_question = next(response for method, response in editing.bot.responses if isinstance(method, SendMessage)
                            and method.text.startswith(MILEAGE_QUESTION_TITLE))
        assert new_question.message_id != question.message_id
        assert "123\u202f750 км" in new_question.text and "123\u202f456 км" in new_question.text
        await editing.text("123 700", reply_to=question)
        assert (await editing.service.get_draft(42, stopped.draft_id)).version == stopped.version + 1
        assert len(calls) == 2
        question = new_question
        await editing.text("123 800", reply_to=question)
    await editing.text("123 700", reply_to=question)
    resumed = await wait_job(editing, "test_save", "done", version=stopped.version + 1 + rejected_again)
    revised = await editing.service.get_draft(42, stopped.draft_id)
    assert revised.content.mileage == (123800 if rejected_again else 123600)
    assert revised.reviewed_version == revised.version
    assert resumed.saved_number == DOCUMENT_NUMBER and resumed.commit_started and len(calls) == 2 + rejected_again
    assert await editing.controller.fill_status_messages._target(store, resumed) == question.message_id
    assert not (await store.get(42, stopped.draft_id, stopped.version, mode="test_save")).commit_started
    assert any(isinstance(method, SendMessage) and "закрыт или устарел" in method.text for method in editing.bot.calls)


async def test_mileage_question_never_retries_a_possible_save(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)

    async def save(plan, permit):
        assert await permit()
        raise SaveUnconfirmed("Ответ потерян", SaveEvidence(plan.header.mileage, mileage_rejected=True,
                                                           one_c_mileage=123555, failure_stage="native_response"))

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    uncertain = await wait_job(editing, "test_save", "uncertain")
    store = editing.controller._fill_store()
    assert not uncertain.awaiting_mileage and uncertain.commit_started
    assert await store.resume_with_mileage(42, editing.save_card.message_id, 123600) is None
    assert not any(isinstance(method, (EditMessageText, SendMessage))
                   and method.text.startswith(MILEAGE_QUESTION_TITLE) for method in editing.bot.calls)
    save_reader.save_test_order.assert_awaited_once()


async def test_native_mileage_rejection_never_retries_an_unclosed_form(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)

    async def save(plan, control):
        mileage = plan.header.mileage
        permitted = SaveEvidence(mileage, before_click_mileage=mileage,
                                 before_click_document_date="10.12.2026 13:09:29",
                                 before_click_status="Ремонт завершён")
        assert await control.permit(permitted)
        evidence = replace(permitted, issue="native_mileage_rejected", failure_stage="native_response",
                           mileage_rejected=True, one_c_mileage=mileage + 1, response_mileage=mileage,
                           window_text="1С отклонила пробег")
        return SaveMileageRejected((), ("1С отклонила пробег",), save_evidence=evidence, tab_closed=False)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    result = await wait_job(editing, "test_save", "uncertain", "failed")
    store = editing.controller._fill_store()
    assert result.state == "uncertain" and result.commit_started and not result.awaiting_mileage
    assert result.save_evidence.one_c_mileage == result.save_evidence.planned_mileage + 1
    assert await store.resume_with_mileage(42, editing.save_card.message_id, 123600) is None
    assert (await store.retry(42, result.draft_id, result.version, "reopen", mode="test_save")).state == "uncertain"
    await wait_for_reply(editing.bot, "закрытие формы не подтверждено")
    assert not any(isinstance(method, (EditMessageText, SendMessage))
                   and method.text.startswith(MILEAGE_QUESTION_TITLE) for method in editing.bot.calls)
    save_reader.save_test_order.assert_awaited_once()


@pytest.mark.parametrize(("after_permit", "held"), [
    (False, False), (True, False), (True, True),
], ids=["before-permit", "closed", "held"])
async def test_pdf_mileage_reply_replaces_the_estimate_not_the_printed_value(editing, after_permit, held):  # noqa: F811
    plate, vin = "А001АА777", "X0000000000000001"
    async with editing.service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="Тестовая модель"))
    historical_mileage = 50 if after_permit else 950
    await HistoryStore(editing.service.sessions).save_history(plate, (
        OrderCandidate("previous", "31.12.2025", plate, mileage=historical_mileage, vin=vin),
    ))
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("1000 км", "1 км")), "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    prepared = await prepare_order(editing.service, record, 42, test_save=True)
    planned = historical_mileage + 10000
    assert prepared.plan.header.mileage == planned
    await editing.service.review_draft(42, record.id, record.version, enqueue_preview=True, test_save=True,
                                       prepared_plan=PLAN.dump_python(prepared.plan, mode="json"))
    store = editing.controller._fill_store()
    job = await store.claim("pdf-worker")
    assert await store.begin(job, "pdf-worker")
    old_number = "26120380053"
    closing = SaveEvidence(planned, closing_order_number=old_number)
    closed = SaveEvidence(planned, closed_order_number=old_number)
    assert await store.record_save_evidence(job, "pdf-worker", closing, None)
    assert await store.record_save_evidence(job, "pdf-worker", closed, None)
    entered = 10100 if after_permit else 10000
    held_token = "test-held-pdf" if held else None
    if after_permit:
        permit = SaveEvidence(planned, before_click_mileage=planned, before_click_status="Ремонт завершён",
                              before_click_document_date="10.12.2026 12:00:00", closed_order_number=old_number)
        assert await store.authorize_save(job, "pdf-worker", evidence=permit)
        rejection = replace(permit, mileage_rejected=True, one_c_mileage=entered,
                            held_form_token=held_token,
                            issue="native_mileage_rejected", failure_stage="native_response",
                            window_text="1С отклонила пробег 10050 при предыдущем пробеге 10100")
        assert not await store.finish(job, "other-worker", "mileage_rejected", "Посторонний ответ", evidence=rejection)
        assert (await store.get(42, record.id, record.version, mode="test_save")).commit_started
        assert await store.finish(job, "pdf-worker", "mileage_rejected", "1С отклонила меньший пробег",
                                  evidence=rejection)
        await store.release("pdf-worker")
        store = type(store)(editing.service.sessions)
        assert await store.claim("after-restart") is None
    else:
        assert await store.finish(job, "pdf-worker", "failed", "1С отклонила пробег",
                                  evidence=SaveEvidence(planned, mileage_rejected=True, one_c_mileage=entered))
    stopped = await store.get(42, record.id, record.version, mode="test_save")
    assert await store.bind_mileage_question(stopped, 1000)
    assert await store.resume_with_mileage(43, 1000, 10000) is None
    assert await store.resume_with_mileage(42, 1001, 10000) is None
    if after_permit:
        with pytest.raises(ValueError, match="не принимает пробег меньше"):
            await store.resume_with_mileage(42, 1000, entered - 1)
        unchanged = await editing.service.get_draft(42, record.id)
        assert unchanged.version == record.version and unchanged.content.mileage == planned
        assert await store.claim("no-auto-retry") is None
    resumed = await store.resume_with_mileage(42, 1000, entered)
    revised = await editing.service.get_draft(42, record.id)
    plan = PLAN.validate_python(resumed.prepared_plan)
    assert plan.header.mileage == revised.content.mileage == entered and revised.version == record.version + 1
    assert plan.payable_total == prepared.plan.payable_total and plan.works == prepared.plan.works
    assert revised.content.pdf_mileage_adjustment is None and plan.pdf_mileage_adjustment is None
    assert resumed.save_evidence.original_document_mileage == 1
    if held:
        assert plan == replace(prepared.plan, header=replace(prepared.plan.header, mileage=entered),
                               pdf_mileage_adjustment=None)
        assert resumed.held_form_token == held_token
    writing = await store.claim("pdf-worker")
    assert writing.row_id == resumed.row_id and await store.begin(writing, "pdf-worker")
    assert writing.save_evidence.closed_order_number == old_number
    assert not await store.record_save_evidence(
        writing, "pdf-worker", SaveEvidence(entered, closing_order_number=old_number), None,
    )
    if held:
        corrected_permit = replace(permit, planned_mileage=entered, before_click_mileage=entered)
        assert await store.authorize_save(writing, "pdf-worker", evidence=corrected_permit)
    else:
        assert await store.authorize_save(writing, "pdf-worker")
