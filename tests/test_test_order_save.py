"""Exercise the opt-in 1C write through Telegram, with temporary SQLite and a simulated document."""

import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.methods import SendMessage
from aiogram.types import Chat, User
from test_bot_editing import (  # noqa: F401
    editing,
    png_bytes,
    prepared_card,
    review_button,
    seed_order_catalogs,
    wait_for_reply,
)

from zakaz.bot import _fill_status_text, edit_draft
from zakaz.fill_jobs import FillJobStore
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_test_save import SaveClickNotSent
from zakaz.one_c_worker import OneCReadError
from zakaz.photo_reading import PLATE_CONFIDENCE_NOTICE, PhotoHeaderReading
from zakaz.storage import DraftRow

PREFIX = "ТЕСТ!!!ТЕСТ!!!ТЕСТ"
DOCUMENT_NUMBER = "26112080123"


@pytest.fixture
async def save_reader(editing):  # noqa: F811
    settings = type(editing.controller.settings).model_validate({
        **editing.controller.settings.model_dump(),
        "one_c_read_enabled": True, "one_c_fill_preview_enabled": True, "one_c_write_enabled": True,
    })
    editing.controller.settings = editing.service.settings = settings
    reader = SimpleNamespace(preview_fill=AsyncMock(return_value=FillResult(("Пробег",), ())),
                             save_test_order=AsyncMock())
    editing.controller.one_c_reader = reader
    await seed_order_catalogs(editing)
    editing.save_card = await prepared_card(editing, editing.record)
    return reader


async def wait_job(flow, mode, *states, version=None):
    store = FillJobStore(flow.service.sessions)
    async with asyncio.timeout(7):
        while True:
            job = await store.get(42, flow.record.id, version or flow.record.version, mode=mode)
            if job is not None and job.state in states:
                return job
            await asyncio.sleep(0.02)


async def test_review_saves_unprefixed_reason_once_while_fill_command_stays_a_preview(editing, save_reader):  # noqa: F811
    original = editing.record.content.model_dump()
    await editing.text("/fill", reply_to=editing.card)
    await wait_job(editing, "preview", "done")
    preview_reason = save_reader.preview_fill.await_args.args[0].header.reason
    assert preview_reason and PREFIX not in preview_reason
    save_reader.save_test_order.assert_not_awaited()

    async def save(plan, authorize_save):
        assert plan.write_requested
        assert plan.header.reason == preview_reason
        assert await authorize_save()
        return FillResult(("Причина обращения",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = save
    data = review_button(editing.save_card)
    await editing.callback(data, message=editing.save_card, callback_id="review-one")
    await editing.callback(data, message=editing.save_card, callback_id="review-one")
    saved = await wait_job(editing, "test_save", "done")
    assert saved.saved_number == DOCUMENT_NUMBER
    await wait_for_reply(editing.bot, DOCUMENT_NUMBER)

    previous_calls = len(editing.bot.calls)
    await editing.text("/fill_status", reply_to=editing.card)
    await wait_for_reply(editing.bot, DOCUMENT_NUMBER, since=previous_calls)
    await editing.callback(data, message=editing.save_card, callback_id="another-press")
    await editing.text("/fill_retry", reply_to=editing.card)
    current = await wait_job(editing, "test_save", "done")
    assert (current.attempt, current.saved_number) == (saved.attempt, DOCUMENT_NUMBER)
    assert (await editing.service.get_draft(42, editing.record.id)).content.model_dump() == original
    save_reader.save_test_order.assert_awaited_once()


async def test_preexisting_queued_preview_remains_unsaved_after_enabling_writes(editing, save_reader):  # noqa: F811
    record = editing.record
    await editing.service.review_draft(42, record.id, record.version, enqueue_preview=True)
    await editing.controller.start_fill_queue(editing.bot)
    await wait_job(editing, "preview", "done")
    save_reader.preview_fill.assert_awaited_once()
    assert PREFIX not in save_reader.preview_fill.await_args.args[0].header.reason
    save_reader.save_test_order.assert_not_awaited()


async def test_callback_delivery_from_a_legacy_card_can_only_preview(editing, save_reader):  # noqa: F811
    legacy_data = review_button(editing.card)
    assert legacy_data.startswith("review:")
    assert review_button(editing.save_card).startswith("ps:")
    await editing.callback(legacy_data, callback_id="pre-rollout")
    await wait_job(editing, "preview", "done")
    await editing.callback(legacy_data, callback_id="pre-rollout")
    await editing.callback(legacy_data, callback_id="fresh-press-on-old-card")
    r = editing.record
    assert await FillJobStore(editing.service.sessions).get(42, r.id, r.version, mode="test_save") is None
    save_reader.preview_fill.assert_awaited_once()
    save_reader.save_test_order.assert_not_awaited()


async def test_reopened_historical_draft_and_forged_save_action_only_preview(editing, save_reader):  # noqa: F811
    async with editing.service.sessions.begin() as session:
        row = await session.get(DraftRow, editing.record.id)
        row.test_save_eligible = False
    record = await editing.service.get_draft(42, editing.record.id)
    card = editing.card.model_copy(update={
        "text": await editing.controller._draft_text(record),
        "reply_markup": editing.controller._draft_keyboard(record),
    })
    assert review_button(card) == f"review:{record.id}:{record.version}"
    assert "Черновик · в 1С не отправлен" in card.text
    assert "бот запишет заказ" not in card.text and PREFIX not in card.text
    await editing.callback(f"review_save:{record.id}:{record.version}", message=card)
    await wait_job(editing, "preview", "done")
    store = FillJobStore(editing.service.sessions)
    assert await store.get(42, record.id, record.version, mode="test_save") is None
    save_reader.preview_fill.assert_awaited_once()
    save_reader.save_test_order.assert_not_awaited()


async def test_disabling_write_revokes_existing_save_buttons_and_new_cards_preview(editing, save_reader):  # noqa: F811
    editing.controller.settings.one_c_write_enabled = False
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    record = editing.record
    assert await FillJobStore(editing.service.sessions).get(42, record.id, record.version) is None
    card = editing.card.model_copy(update={"reply_markup": editing.controller._draft_keyboard(record)})
    assert review_button(card).startswith("review:")
    await editing.callback(review_button(card), message=card)
    await wait_job(editing, "preview", "done")
    save_reader.preview_fill.assert_awaited_once()
    save_reader.save_test_order.assert_not_awaited()


@pytest.mark.parametrize("new_upload", [False, True], ids=["edited-version", "same-photo-another-batch"])
async def test_already_saved_source_cannot_be_saved_again(editing, save_reader, new_upload):  # noqa: F811
    async def save(plan, authorize_save):
        assert await authorize_save()
        return FillResult(("Причина обращения",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = save
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    await wait_job(editing, "test_save", "done")
    old = editing.record
    changed = old.content.model_copy(update={"mileage": 333333})
    if new_upload:
        batch = await editing.service.create_batch(42)
        page = await editing.service.add_page(42, batch.id, png_bytes())
        record = await editing.service.save_draft(42, batch.id, changed, [page.id])
    else:
        record = await editing.service.replace_draft(42, old.id, old.version, changed)
    new_card = await prepared_card(editing, record)
    await editing.callback(review_button(new_card), message=new_card)
    store = FillJobStore(editing.service.sessions)
    blocked = await store.get(42, record.id, record.version, mode="test_save")
    assert blocked.state == "failed" and blocked.saved_number is None
    assert (await store.get(42, old.id, old.version, mode="test_save")).saved_number == DOCUMENT_NUMBER
    save_reader.save_test_order.assert_awaited_once()


async def test_unverified_fields_leave_test_order_unsaved_and_identify_the_issue(editing, save_reader):  # noqa: F811
    issue = "Итого в 1С 9 434,16 ₽, к внесению 7 800,00 ₽"
    save_reader.save_test_order.return_value = FillResult(("Пробег",), (issue,))
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    failed = await wait_job(editing, "test_save", "failed")
    assert failed.saved_number is None and issue in failed.detail
    start = len(editing.bot.calls)
    await editing.text("/fill_status", reply_to=editing.card)
    status = await wait_for_reply(editing.bot, issue, since=start)
    assert "не записан" in status.lower() or "не сохран" in status.lower()


async def test_number_without_write_authorization_cannot_confirm_a_save(editing, save_reader):  # noqa: F811
    save_reader.save_test_order.return_value = FillResult(("Пробег",), (), saved_number=DOCUMENT_NUMBER)
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    failed = await wait_job(editing, "test_save", "failed")
    assert failed.saved_number is None
    assert "1с подтвердила запись" not in failed.detail.lower()


async def test_confirmed_no_click_releases_reserved_source_and_reports_reason(editing, save_reader):  # noqa: F811
    async def changed_during_authorization(_plan, authorize_save):
        assert await authorize_save()
        return SaveClickNotSent(("Пробег",), ("Активная форма изменилась до отправки команды.",))

    save_reader.save_test_order.side_effect = changed_during_authorization
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    failed = await wait_job(editing, "test_save", "failed")
    assert not failed.commit_started and failed.saved_number is None
    assert "до отправки команды" in failed.detail


@pytest.mark.parametrize("change", ["revoked", "edited"])
async def test_commit_permission_rechecks_the_current_worker_and_version(editing, save_reader, change):  # noqa: F811
    form_ready, allowed_to_check, checked = asyncio.Event(), asyncio.Event(), asyncio.Event()
    permits = []

    async def save(plan, authorize_save):
        form_ready.set()
        await allowed_to_check.wait()
        try:
            permits.append(await authorize_save())
        finally:
            checked.set()
        if not permits[-1]:
            return FillResult((), ("Версия или доступ изменились",))
        return FillResult(("Причина обращения",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = save
    record = editing.record
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    try:
        async with asyncio.timeout(5):
            await form_ready.wait()
        if change == "revoked":
            await editing.service.remove_worker(1, 42)
        else:
            await editing.service.replace_draft(
                42, record.id, record.version, record.content.model_copy(update={"mileage": 222222}),
            )
    finally:
        allowed_to_check.set()
    async with asyncio.timeout(5):
        await checked.wait()
    assert permits == [False]
    if change == "revoked":
        await editing.service.add_worker(1, 42)
    job = await wait_job(editing, "test_save", "failed")
    assert job.saved_number is None


@pytest.mark.parametrize("conflicting_history", [False, True], ids=["matching-vin", "conflicting-vin"])
async def test_commit_permission_rechecks_editor_plate_history(editing, save_reader, conflicting_history):  # noqa: F811
    plate, vin, certificate = "М123ВС77", "ZZZAB21B9PE000505", "1234567890"
    history = HistoryStore(editing.service.sessions)
    await history.replace_current_fleet((FleetVehicle("110", plate, "EXEED LX", certificate, vin),),
                                        started_at=datetime.now(UTC))
    reading = PhotoHeaderReading(vehicle_line_as_printed=None, plate=plate, vin=vin,
                                 mileage="123456", uncertain_positions=[])
    source = editing.record.content.model_copy(update={
        "source_number": "325", "source_date": date(2026, 12, 3), "plate_raw": plate,
        "vin": vin, "ocr_engine": "openai:offline-test", "uncertainties": [PLATE_CONFIDENCE_NOTICE],
        "photo_header_first": reading.model_copy(update={"uncertain_positions": [PLATE_CONFIDENCE_NOTICE]}),
        "photo_header_crop": reading,
    })
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes("blue"))
    pending = await editing.service.save_draft(42, batch.id, source, [page.id])
    assert pending.content.photo_identity_issue and not pending.content.photo_plate_match
    confirmed = await editing.service.replace_draft(
        42, pending.id, pending.version, edit_draft(pending.content, "plate", plate.lower()), confirm_plate=True,
    )
    assert confirmed.content.photo_plate_match.confirmed_by_editor
    assert not confirmed.content.photo_identity_issue

    permits = []

    async def save(plan, authorize_save):
        assert plan.header.recovered_plate_certificate == certificate
        history_vin = "ZZZAB21B9PE000506" if conflicting_history else vin
        # The job already started filling the simulated form; only history changes before the click.
        await history.save_history(plate, (OrderCandidate("old", "13.11.2026", plate, vin=history_vin),))
        permits.append(await authorize_save())
        if not permits[-1]:
            return SaveClickNotSent((), ("Очередь не подтвердила запись этой версии черновика",))
        return FillResult(("Причина обращения",), (), saved_number=DOCUMENT_NUMBER)

    save_reader.save_test_order.side_effect = save
    editing.record = confirmed
    card = await prepared_card(editing, confirmed)
    await editing.callback(review_button(card), message=card)
    job = await wait_job(editing, "test_save", "done", "failed")
    save_reader.save_test_order.assert_awaited_once()
    assert permits == [not conflicting_history]
    if conflicting_history:
        assert job.state == "failed" and not job.commit_started and job.saved_number is None
    else:
        assert job.state == "done" and job.saved_number == DOCUMENT_NUMBER


@pytest.mark.parametrize("reply_to_card,response", [(True, "timeout"), (False, "timeout"), (True, "no_number")])
async def test_unknown_save_cannot_repeat_or_confirm_by_number_alone(  # noqa: F811
    editing, save_reader, reply_to_card, response,  # noqa: F811
):
    clicks = []

    async def unconfirmed_save(plan, authorize_save):
        assert await authorize_save()
        clicks.append(plan.header.plate)
        if response == "no_number":
            return FillResult(("Причина обращения",), ())
        raise OneCReadError("Ответ после команды записи не получен")

    save_reader.save_test_order.side_effect = unconfirmed_save
    data = review_button(editing.save_card)
    r = editing.record
    target = f"{r.id} {r.version}"
    await editing.callback(data, message=editing.save_card)
    interrupted = await wait_job(editing, "test_save", "uncertain")
    reason = interrupted.prepared_plan["header"]["reason"]
    assert reason in _fill_status_text(interrupted, r)
    old_reason = reason.replace(PREFIX, "!!!ТЕСТ!!!ТЕСТ!!!")
    frozen = replace(interrupted, prepared_plan={"header": {"reason": old_reason}})
    assert old_reason in _fill_status_text(frozen, r)
    await editing.callback(data, message=editing.save_card)
    await editing.text("/fill_retry", reply_to=editing.card)
    await editing.text("/fill_done", reply_to=editing.card)
    still_unknown = await FillJobStore(editing.service.sessions).get(42, r.id, r.version, mode="test_save")
    assert still_unknown.state == "uncertain" and still_unknown.attempt == interrupted.attempt

    if reply_to_card:
        await editing.text(f"/fill_done {DOCUMENT_NUMBER}", reply_to=editing.card)
    else:
        await editing.text(f"/fill_done {target} {DOCUMENT_NUMBER}")
    candidate = await wait_job(editing, "test_save", "uncertain")
    assert candidate.saved_number is None and candidate.attempt == interrupted.attempt
    assert candidate.save_evidence.candidate_number == DOCUMENT_NUMBER
    await editing.text("/fill_retry", reply_to=editing.card)
    await editing.callback(data, message=editing.save_card)
    assert not (await wait_job(editing, "test_save", "uncertain")).pdf_receipt
    assert clicks == [r.content.plate]
    save_reader.save_test_order.assert_awaited_once()


async def test_another_worker_can_review_but_cannot_save_the_owners_order(editing, save_reader):  # noqa: F811
    await editing.service.add_worker(1, 43)
    colleague = User(id=43, is_bot=False, first_name="Сотрудник")
    card = editing.save_card.model_copy(update={"chat": Chat(id=43, type="private")})
    await editing.callback(review_button(card), message=card, sender=colleague)
    assert (await editing.service.get_draft(42, editing.record.id)).reviewed_version is None
    # Colleagues can still mark a local review through an accessible draft card.
    legacy = editing.card.model_copy(update={"chat": card.chat})
    await editing.callback(review_button(legacy), message=legacy, sender=colleague)
    r = await editing.service.get_draft(42, editing.record.id)
    assert r.reviewed_version == r.version
    assert await FillJobStore(editing.service.sessions).get(42, r.id, r.version, mode="test_save") is None
    messages = [call.text for call in editing.bot.calls if isinstance(call, SendMessage)]
    assert any("владелец пачки" in message.lower() for message in messages)
    save_reader.preview_fill.assert_not_awaited()
    save_reader.save_test_order.assert_not_awaited()
