"""Manager-facing editing through Telegram updates, without real network calls."""
import asyncio
import io
from datetime import datetime, timezone
from decimal import Decimal
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    PhotoSize,
    Update,
    User,
)
from PIL import Image

from zakaz.bot import BotController, draft_keyboard
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.fill_jobs import FillJobStore
from zakaz.intake import IntakeProcessor
from zakaz.ocr import OCRResult
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_worker import OneCReadError
from zakaz.order_preflight_models import DraftWorkChoice
from zakaz.photo_reading import PhotoWorkReading
from zakaz.service import DraftService


class RecordingBot(Bot):
    def __init__(self):
        super().__init__("123456:" + "A" * 35)
        self.calls = []
        self.responses = []
        self.ids = count(1000)

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        if isinstance(method, (SendMessage, EditMessageText)):
            markup = method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None
            result = Message(
                message_id=next(self.ids) if isinstance(method, SendMessage) else method.message_id,
                date=datetime.now(timezone.utc),
                chat=Chat(id=int(method.chat_id), type="private"),
                from_user=User(id=self.id, is_bot=True, first_name="Test bot"),
                text=method.text,
                reply_markup=markup,
            ).as_(self)
        else:
            result = True
        self.responses.append((method, result))
        return result

    def last_button(self, label):
        for method in reversed(self.calls):
            markup = getattr(method, "reply_markup", None)
            if not isinstance(markup, InlineKeyboardMarkup):
                continue
            for row in markup.inline_keyboard:
                for button in row:
                    if label in button.text:
                        assert button.callback_data and len(button.callback_data.encode()) <= 64
                        return button.callback_data
        raise AssertionError(f"No button contains {label!r}")

    def last_prompt(self):
        for method, result in reversed(self.responses):
            if isinstance(method, SendMessage) and isinstance(method.reply_markup, ForceReply):
                return result
        raise AssertionError("No force-reply prompt was sent")


def png_bytes(color="white"):
    image = io.BytesIO()
    Image.new("RGB", (50, 50), color).save(image, format="PNG")
    return image.getvalue()


@pytest.fixture
async def editing(tmp_path):
    settings = Settings(
        _env_file=None, bot_token=None, ocr_provider="gemini", gemini_api_key="offline-test", test_mode=False,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
        admin_id=1, initial_worker_ids="42", auto_submit=False, auto_start_seconds=0,
    )
    service = DraftService(settings)
    await service.initialize()
    batch = await service.create_batch(42)
    page = await service.add_page(42, batch.id, png_bytes())
    record = await service.save_draft(42, batch.id, Draft(
        source_number="324", plate="М123ВС00", mileage=123456, total=100,
        works=[WorkLine(name="ремонт", quantity=1, price=100, amount=100)],
        materials=[MaterialProposal(name="Фильтр", article="FILTER-1", quantity=1, unit="шт",
                                    source_work=0)],
    ), [page.id])
    controller = BotController(service, settings)
    dp = Dispatcher(events_isolation=SimpleEventIsolation())
    dp.include_router(controller.router)
    bot = RecordingBot()
    updates = count(1)
    user = User(id=42, is_bot=False, first_name="Manager")
    card = Message(
        message_id=100, date=datetime.now(timezone.utc), chat=Chat(id=42, type="private"),
        from_user=User(id=bot.id, is_bot=True, first_name="Test bot"),
        text="Черновик №324", reply_markup=draft_keyboard(record),
    )

    async def callback(data, *, message=card, sender=user, callback_id=None):
        seq = next(updates)
        await dp.feed_update(bot, Update(update_id=seq, callback_query=CallbackQuery(
            id=callback_id or f"callback-{seq}", from_user=sender, chat_instance="private", message=message,
            data=data,
        )))

    async def text(value, *, reply_to=None, sender=user, message_id=None):
        seq = next(updates)
        await dp.feed_update(bot, Update(update_id=seq, message=Message(
            message_id=10000 + seq if message_id is None else message_id, date=datetime.now(timezone.utc),
            chat=Chat(id=sender.id, type="private"), from_user=sender, text=value,
            reply_to_message=reply_to,
        )))

    async def photo():
        seq = next(updates)
        await dp.feed_update(bot, Update(update_id=seq, message=Message(
            message_id=10000 + seq, date=datetime.now(timezone.utc), chat=card.chat, from_user=user,
            photo=[PhotoSize(file_id="new-photo", file_unique_id="new-unique", width=50, height=50)],
        )))

    async def open_mileage():
        data = next(button.callback_data for row in draft_keyboard(record).inline_keyboard
                    for button in row if button.text == "✏️ Исправить")
        await callback(data)
        await callback(bot.last_button("Пробег"))
        return bot.last_prompt()

    yield SimpleNamespace(
        service=service, controller=controller, dp=dp, bot=bot, record=record,
        batch=batch, page=page, card=card, callback=callback, text=text, photo=photo, open_mileage=open_mileage,
    )
    await controller.close()
    await dp.storage.close()
    await bot.session.close()
    await service.close()


def test_draft_buttons_offer_review_and_edit_without_json():
    record = SimpleNamespace(id="7f4be3b1-b08e-4cda-a6bf-8dc813729ce0", version=123456)
    buttons = [button for row in draft_keyboard(record).inline_keyboard for button in row]
    assert {button.text for button in buttons} == {"✅ Данные верны", "✏️ Исправить"}
    assert all(len(button.callback_data.encode()) <= 64 for button in buttons)


@pytest.fixture
async def preview(editing):
    await seed_order_catalogs(editing)
    editing.controller.settings.one_c_read_enabled = True
    editing.controller.settings.one_c_fill_preview_enabled = True
    method = AsyncMock(return_value=FillResult(("Пробег",), ()))
    editing.controller.one_c_reader = SimpleNamespace(preview_fill=method)
    return method


def review_button(card):
    return next(button.callback_data for row in card.reply_markup.inline_keyboard
                for button in row if button.text in {"✅ Данные верны", "✅ Передать в 1С"})


async def seed_order_catalogs(flow):
    store = CatalogStore(flow.service.sessions)
    for kind, item, sha in (("works", CatalogItem(id="work1", name="ремонт"), "1"),
                            ("materials", CatalogItem(id="filter1", name="Фильтр", article="FILTER-1"), "2")):
        await store.replace(kind, CatalogSnapshot(source_sha256=sha * 64, items=[item]), expected_count=1)


async def prepared_card(flow, record):
    await flow.controller._show_draft(flow.card.as_(flow.bot), 42, record.id)
    return flow.bot.responses[-1][1]


async def wait_fill_job(store, draft_id, version, *states):
    async with asyncio.timeout(8):
        while True:
            job = await store.get(42, draft_id, version)
            if job is not None and job.state in states:
                return job
            await asyncio.sleep(0.02)


async def wait_for_reply(bot, fragment, *, since=0):
    async with asyncio.timeout(8):
        while True:
            for call in bot.calls[since:]:
                if isinstance(call, (SendMessage, EditMessageText)) and fragment in call.text:
                    return call.text
            await asyncio.sleep(0.02)


async def test_same_worker_can_upload_process_and_queue_another_photo_while_1c_is_busy(editing, preview):
    entered, release, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    mileages = []

    async def fill(plan):
        mileages.append(plan.header.mileage)
        if len(mileages) == 1:
            entered.set()
            await release.wait()
        else:
            second_entered.set()
        return FillResult(("Пробег",), ())

    preview.side_effect = fill
    new_mileage = 234567
    processor = IntakeProcessor(editing.service, editing.controller.settings)
    processor.ocr = SimpleNamespace(recognize=Mock(return_value=OCRResult(
        text="", draft=editing.record.content.model_copy(update={"source_number": "325", "mileage": new_mileage}),
    )))
    editing.controller.processor = processor
    image_bytes = png_bytes("black")

    async def download(file_id, destination):
        assert file_id == "new-photo"
        destination.write(image_bytes)

    editing.bot.download = download
    first_click = asyncio.create_task(editing.callback(review_button(editing.card)))
    try:
        async with asyncio.timeout(8):
            await entered.wait()
            await editing.photo()
            process_button = editing.bot.last_button("Начать обработку")
            batch_id = process_button.split(":")[1]
            page, = await editing.service.list_pages(42, batch_id)
            assert page.path.read_bytes() == image_bytes
            await editing.callback(process_button)
            await asyncio.gather(*editing.controller.tasks.values())
            processor.ocr.recognize.assert_called_once_with(page.path)
            second, = await editing.service.list_drafts(42, batch_id)
            assert second.content.mileage == new_mileage
            second_card = editing.bot.responses[-1][1]
            await editing.callback(review_button(second_card), message=second_card)
            await first_click
            assert (await editing.service.get_draft(42, second.id)).reviewed_version == second.version
            store = FillJobStore(editing.service.sessions)
            assert (await store.get(42, second.id, second.version)).state == "queued"
            assert mileages == [editing.record.content.mileage]
    finally:
        release.set()
        await first_click
    async with asyncio.timeout(8):
        await second_entered.wait()
    await wait_fill_job(store, second.id, second.version, "done")
    assert mileages == [editing.record.content.mileage, new_mileage]


async def test_review_button_previews_the_reviewed_version_once_per_delivery(editing, preview):
    record = await editing.service.replace_draft(
        42, editing.record.id, editing.record.version,
        editing.record.content.model_copy(update={"mileage": 222222}),
    )
    card = editing.card.model_copy(update={"reply_markup": draft_keyboard(record)})
    data = review_button(card)

    async def inspect_reviewed_version(plan):
        saved = await editing.service.get_draft(42, record.id)
        assert saved.reviewed_version == saved.version == record.version
        assert plan.header.mileage == saved.content.mileage == 222222
        assert plan.works[0].amount == saved.content.works[0].amount == 100
        assert plan.materials[0].article == saved.content.materials[0].article == "FILTER-1"
        return FillResult(("Пробег",), ())

    preview.side_effect = inspect_reviewed_version
    await editing.callback(data, message=card, callback_id="review-delivery")
    await editing.callback(data, message=card, callback_id="review-delivery")

    await wait_fill_job(FillJobStore(editing.service.sessions), record.id, record.version, "done")
    await wait_for_reply(editing.bot, "несохранённая форма")
    preview.assert_awaited_once()
    events = await editing.service.audit_events(42, record.id)
    review, = (event for event in events if event["action"] == "draft_reviewed_locally")
    assert review["details"] == {"version": record.version, "one_c_written": False}


async def test_startup_fills_persisted_order_and_next_controller_reports_its_result(editing, preview):
    record = editing.record
    await editing.service.review_draft(42, record.id, record.version, enqueue_preview=True)
    store = FillJobStore(editing.service.sessions)
    job = await store.get(42, record.id, record.version)
    assert job.state == "queued"
    await editing.controller.fill_status_messages.receipt(editing.card.as_(editing.bot), job, record, replace=True)
    preview.assert_not_awaited()

    reopened_service = DraftService(editing.controller.settings)
    first_reader = SimpleNamespace(preview_fill=AsyncMock(return_value=FillResult(("Пробег",), ())))
    restarted = BotController(reopened_service, editing.controller.settings, one_c_reader=first_reader)
    delivery_failed = asyncio.Event()

    async def offline_send(*args, **kwargs):
        delivery_failed.set()
        raise TimeoutError("Тестовый Telegram недоступен")

    try:
        await reopened_service.initialize(recover_interrupted=True)
        await restarted.start_fill_queue(SimpleNamespace(edit_message_text=offline_send))
        completed = await wait_fill_job(store, record.id, record.version, "done")
        async with asyncio.timeout(8):
            await delivery_failed.wait()
        pending, = await store.pending_notices()
        assert pending.draft_id == record.id
        first_reader.preview_fill.assert_awaited_once()
    finally:
        await restarted.close()
        await reopened_service.close()

    await editing.controller.start_fill_queue(editing.bot)
    await wait_for_reply(editing.bot, "несохранённая форма")
    before = len(editing.bot.calls)
    await editing.text("/fill_status")
    status = next(call.text for call in editing.bot.calls[before:] if isinstance(call, SendMessage))
    assert record.id in status or record.content.source_number in status
    assert "заполн" in status.lower()
    await editing.callback(review_button(editing.card))
    assert (await store.get(42, record.id, record.version)).attempt == completed.attempt
    preview.assert_not_awaited()


async def test_later_result_is_delivered_while_ten_older_notices_keep_failing(editing):
    from zakaz.fill_dispatch import FillQueueRunner

    store = FillJobStore(editing.service.sessions)
    record = editing.record
    for index in range(11):
        if index:
            record = await editing.service.replace_draft(
                42, record.id, record.version, record.content.model_copy(update={"mileage": record.content.mileage + 1}),
            )
        await store.enqueue(42, record.id, record.version)
        job = await store.claim("seed-worker")
        assert await store.begin(job, "seed-worker")
        assert await store.finish(job, "seed-worker", "done", "Форма заполнена")

    attempted, delivered = [], asyncio.Event()

    async def send(job):
        attempted.append(job.version)
        if job.version < record.version:
            raise TimeoutError("Telegram не принял это уведомление")
        delivered.set()

    prepare, fill = AsyncMock(), AsyncMock()
    runner = FillQueueRunner(store, prepare, fill, send)
    try:
        runner.start()
        async with asyncio.timeout(8):
            await delivered.wait()
    finally:
        await runner.close()
    assert attempted == list(range(1, 12))
    pending = await store.pending_notices(limit=20)
    assert [job.version for job in pending] == list(range(1, 11))
    prepare.assert_not_awaited()
    fill.assert_not_awaited()


async def test_previous_open_form_waits_in_queue_until_employee_closes_it(editing, preview, monkeypatch):
    from zakaz.fill_dispatch import FillQueueRunner
    from zakaz.one_c_worker import OneCFillWaiting

    monkeypatch.setattr(FillQueueRunner, "POLL_SECONDS", 0.1)
    previous_closed, first_check = asyncio.Event(), asyncio.Event()
    created = []

    async def fill(plan):
        if not previous_closed.is_set():
            first_check.set()
            raise OneCFillWaiting("Закройте предыдущую пробную форму")
        created.append(plan.header.mileage)
        return FillResult(("Пробег",), ())

    preview.side_effect = fill
    record = editing.record
    store = FillJobStore(editing.service.sessions)
    await editing.callback(review_button(editing.card))
    async with asyncio.timeout(8):
        await first_check.wait()
        while True:
            job = await store.get(42, record.id, record.version)
            if job.state == "queued" and job.detail:
                break
            await asyncio.sleep(0.01)
    assert not created
    previous_closed.set()
    await wait_fill_job(store, record.id, record.version, "done")
    assert created == [record.content.mileage]


@pytest.mark.parametrize("decision", ["/fill_retry", "/fill_done"])
async def test_review_button_keeps_uncertain_attempt_until_an_explicit_decision(editing, preview, decision):
    preview.side_effect = [OneCReadError("Проверьте открытую форму"), FillResult(("Пробег",), ())]
    data = review_button(editing.card)
    await editing.callback(data)
    saved = await editing.service.get_draft(42, editing.record.id)
    assert saved.reviewed_version == saved.version
    store = FillJobStore(editing.service.sessions)
    uncertain = await wait_fill_job(store, saved.id, saved.version, "uncertain")
    await wait_for_reply(editing.bot, "Повторить предпросмотр")
    await editing.callback(data)
    assert (await store.get(42, saved.id, saved.version)).state == "uncertain"
    preview.assert_awaited_once()

    await editing.text(decision, reply_to=editing.card)
    done = await wait_fill_job(store, saved.id, saved.version, "done")
    assert done.attempt == uncertain.attempt + int(decision == "/fill_retry")
    assert preview.await_count == (2 if decision == "/fill_retry" else 1)
    await editing.callback(data)
    assert (await store.get(42, saved.id, saved.version)).state == "done"
    assert preview.await_count == (2 if decision == "/fill_retry" else 1)


async def test_other_worker_cannot_read_retry_or_resolve_an_uncertain_order(editing, preview):
    record = editing.record
    preview.side_effect = OneCReadError("Проверьте форму")
    await editing.callback(review_button(editing.card))
    store = FillJobStore(editing.service.sessions)
    original = await wait_fill_job(store, record.id, record.version, "uncertain")
    await editing.service.add_worker(1, 43)
    colleague = User(id=43, is_bot=False, first_name="Коллега")
    await editing.text("/fill_status", sender=colleague)
    await editing.text(f"/fill_retry {record.id} {record.version}", sender=colleague)
    await editing.text(f"/fill_done {record.id} {record.version}", sender=colleague)
    replies = [call.text for call in editing.bot.calls
               if isinstance(call, SendMessage) and call.chat_id == colleague.id]
    assert replies
    assert all(record.id not in reply and record.content.plate not in reply for reply in replies)
    current = await store.get(42, record.id, record.version)
    assert (current.state, current.attempt) == ("uncertain", original.attempt)
    preview.assert_awaited_once()


async def test_replayed_premature_confirmation_cannot_resolve_a_later_interruption(editing, preview):
    started, interrupt = asyncio.Event(), asyncio.Event()

    async def interrupted_fill(plan):
        started.set()
        await interrupt.wait()
        raise OneCReadError("Заполнение прервалось")

    preview.side_effect = interrupted_fill
    record = editing.record
    store = FillJobStore(editing.service.sessions)
    try:
        await editing.callback(review_button(editing.card))
        async with asyncio.timeout(8):
            await started.wait()
        await editing.text("/fill_done", reply_to=editing.card, message_id=20000)
        assert (await store.get(42, record.id, record.version)).state == "running"
    finally:
        interrupt.set()
    await wait_fill_job(store, record.id, record.version, "uncertain")
    await editing.text("/fill_done", reply_to=editing.card, message_id=20000)
    assert (await store.get(42, record.id, record.version)).state == "uncertain"
    await editing.text("/fill_done", reply_to=editing.card, message_id=20001)
    assert (await store.get(42, record.id, record.version)).state == "done"
    preview.assert_awaited_once()


async def test_owner_can_confirm_old_uncertain_form_and_open_only_the_current_version_for_fill(editing, preview):
    preview.side_effect = [OneCReadError("Заполнение прервалось"), FillResult(("Пробег",), ())]
    first = editing.record
    await editing.callback(review_button(editing.card))
    store = FillJobStore(editing.service.sessions)
    interrupted = await wait_fill_job(store, first.id, first.version, "uncertain")
    await wait_for_reply(editing.bot, "Повторить предпросмотр")
    async with asyncio.timeout(8):
        while await store.pending_notices():
            await asyncio.sleep(0.02)
    current = await editing.service.replace_draft(
        42, first.id, first.version, first.content.model_copy(update={"mileage": 345678}),
    )
    assert current.version == first.version + 1
    previous = f"{first.id} {first.version}"
    before = len(editing.bot.calls)
    await editing.text(f"/fill_status {previous}")
    status = await wait_for_reply(editing.bot, "Форма проверена и заполнена", since=before)
    assert "Повторить предпросмотр" not in status
    assert f"версию {current.version}" in status
    assert editing.bot.last_button("Открыть заказ") == f"done:{current.id}"
    for cmd in ("/fill_retry", "/fill"):
        await editing.text(f"{cmd} {previous}")
        old = await store.get(42, first.id, first.version)
        assert (old.state, old.attempt) == ("uncertain", interrupted.attempt)
    await editing.text(f"/fill_done {previous}")
    confirmed = await store.get(42, first.id, first.version)
    assert (confirmed.state, confirmed.attempt) == ("done", interrupted.attempt)
    assert await store.get(42, current.id, current.version) is None
    preview.assert_awaited_once()

    await editing.text(f"/draft {current.id}")
    card = editing.bot.responses[-1][1]
    data = review_button(card)
    assert data.startswith("pp:")
    await editing.callback(data, message=card)
    await wait_fill_job(store, current.id, current.version, "done")
    assert [call.args[0].header.mileage for call in preview.await_args_list] == [first.content.mileage, 345678]


async def test_review_button_checks_supplier_profile_before_preview(editing, preview):
    from test_supplier_pdf import supplier_order_bytes

    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, supplier_order_bytes(), "заказ.pdf")
    supplier = editing.record.content.model_copy(deep=True)
    supplier.ocr_engine = "pdf:demo_service"
    supplier.source_contractor = "Другой подрядчик"
    supplier.materials[0].price = supplier.materials[0].amount = Decimal("25")
    supplier.total += Decimal("25")
    record = await editing.service.save_draft(42, batch.id, supplier, [page.id])
    card = editing.card.model_copy(update={"reply_markup": draft_keyboard(record)})

    await editing.callback(review_button(card), message=card)

    saved = await editing.service.get_draft(42, record.id)
    assert saved.reviewed_version == record.version
    assert any(isinstance(call, SendMessage) and "контрагента" in call.text for call in editing.bot.calls)
    preview.assert_not_awaited()


@pytest.mark.parametrize("case", ["invalid", "stale", "disabled", "collaborator"])
async def test_review_button_respects_draft_and_preview_restrictions(editing, preview, case):
    record = editing.record
    card = editing.card
    sender = User(id=42, is_bot=False, first_name="Менеджер")
    if case in {"invalid", "stale"}:
        changes = {"mileage": None if case == "invalid" else 222222}
        record = await editing.service.replace_draft(
            42, record.id, record.version, record.content.model_copy(update=changes),
        )
        if case != "stale":
            card = card.model_copy(update={"reply_markup": draft_keyboard(record)})
    elif case == "disabled":
        editing.controller.settings.one_c_fill_preview_enabled = False
    elif case == "collaborator":
        await editing.service.add_worker(1, 43)
        sender = User(id=43, is_bot=False, first_name="Коллега")
        card = card.model_copy(update={"chat": Chat(id=sender.id, type="private")})

    await editing.callback(review_button(card), message=card, sender=sender)

    saved = await editing.service.get_draft(42, record.id)
    assert saved.reviewed_version == (None if case in {"invalid", "stale"} else record.version)
    if case == "disabled":
        assert any(isinstance(call, AnswerCallbackQuery) and "недоступно" in (call.text or "")
                   for call in editing.bot.calls)
    preview.assert_not_awaited()


async def test_button_edit_accepts_plain_value_and_preserves_audit_version(editing):
    await editing.service.review_draft(42, editing.record.id, editing.record.version)
    prompt = await editing.open_mileage()
    assert "/edit" not in (prompt.text or "")
    await editing.text("123450", reply_to=prompt)
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.content.mileage == 123450
    assert current.version == editing.record.version + 1
    assert current.reviewed_version is None
    assert current.content.works[0].price == 100
    events = await editing.service.audit_events(42, current.id)
    assert any(event["action"] == "draft_changed" for event in events)


async def test_order_102_requires_mileage_before_review(editing):
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, png_bytes("black"))
    transcript = (Path(__file__).resolve().parents[1] / "examples/order_102.txt").read_text(encoding="utf-8")
    processor = IntakeProcessor(editing.service, editing.controller.settings)
    processor.ocr = SimpleNamespace(recognize=Mock(return_value=OCRResult(transcript)))
    editing.controller.processor = processor
    await editing.callback(f"process:{batch.id}")
    await asyncio.gather(*editing.controller.tasks.values())

    record, = await editing.service.list_drafts(42, batch.id)
    assert record.content.source_number == "102" and record.content.mileage is None
    assert record.state == "needs_clarification"
    assert any("Укажите достоверный пробег" in (getattr(call, "text", "") or "")
               for call in editing.bot.calls)
    await editing.callback(editing.bot.last_button("Данные верны"))
    assert (await editing.service.get_draft(42, record.id)).reviewed_version is None

    await editing.callback(editing.bot.last_button("Исправить"))
    await editing.callback(editing.bot.last_button("Пробег"))
    prompt = editing.bot.last_prompt()
    assert "Введите пробег" in prompt.text
    await editing.text("0", reply_to=prompt)
    assert (await editing.service.get_draft(42, record.id)).content.mileage is None
    await editing.text("123000", reply_to=editing.bot.last_prompt())
    current = await editing.service.get_draft(42, record.id)
    assert current.content.mileage == 123000 and current.state == "ready_for_review"
    assert len(current.content.works) == 2 and current.content.total == 2400

    await editing.callback(editing.bot.last_button("Данные верны"))
    reviewed = await editing.service.get_draft(42, record.id)
    assert reviewed.state == "reviewed_locally" and reviewed.reviewed_version == current.version


async def test_unrelated_text_cannot_satisfy_an_edit_prompt(editing):
    prompt = await editing.open_mileage()
    await editing.text("123450")
    unchanged = await editing.service.get_draft(42, editing.record.id)
    assert unchanged.version == editing.record.version and unchanged.content.mileage == 123456
    await editing.text("123450", reply_to=prompt)
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version + 1 and current.content.mileage == 123450


async def test_invalid_value_is_not_saved_and_can_be_corrected(editing):
    prompt = await editing.open_mileage()
    await editing.text("not a mileage", reply_to=prompt)
    unchanged = await editing.service.get_draft(42, editing.record.id)
    assert unchanged.version == editing.record.version and unchanged.content.mileage == 123456
    await editing.text("123450", reply_to=editing.bot.last_prompt())
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version + 1 and current.content.mileage == 123450


async def test_oil_name_typed_as_part_code_is_explained_and_can_be_corrected(editing):
    await editing.callback(f"edit:{editing.record.id}:{editing.record.version}")
    await editing.callback(editing.bot.last_button("Работы"))
    await editing.callback(editing.bot.last_button("ремонт"))
    await editing.callback(editing.bot.last_button("Артикулы"))
    await editing.callback(editing.bot.last_button("Ввести артикулы"))
    await editing.text("Масло моторное Sintec 5W-40", reply_to=editing.bot.last_prompt())
    unchanged = await editing.service.get_draft(42, editing.record.id)
    assert unchanged.version == editing.record.version and unchanged.content.works[0].part_codes == []
    sent = [m for m in editing.bot.calls if isinstance(m, SendMessage) and isinstance(m.reply_markup, ForceReply)]
    assert "похоже на название масла" in sent[-1].text and "Значение не подошло" not in sent[-1].text
    await editing.text("LDK7RAIU", reply_to=editing.bot.last_prompt())
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version + 1 and current.content.works[0].part_codes == ["LDK7RAIU"]


@pytest.mark.parametrize("mode", ["resolved", "placeholder", "unresolved", "different_work", "manual_choice",
                                  "stale", "ocr_error"])
async def test_repeat_photo_uses_original_and_keeps_same_draft(editing, mode):
    def line(code, *, issue=None, operation="замена свечей"):
        name = f"{operation} ({code})"
        return WorkLine(name=name, quantity=1, price=500, amount=500, part_codes=[] if issue else [code],
                        photo_reading=PhotoWorkReading(first_name=name, first_bracket_articles=[code],
                                                      first_articles=[code], first_column_articles=[], article_issue=issue))

    service = editing.service
    batch = await service.create_batch(42)
    page = await service.add_page(42, batch.id, png_bytes("blue"))
    first = Draft(source_number="330", plate="М524ВС00", mileage=111326, total=1000, ocr_engine="gemini:test",
                  works=[line("SPP1491", issue="Сверьте артикул"), line("OTHER-42", operation="замена фильтра")])
    first.works[1].part_codes_reviewed = True
    first.materials = [MaterialProposal(name="Проверенный материал", article="OTHER-42", quantity=7,
                                        unit="шт", source_work=1, quantity_confirmed_for_work=1)]
    if mode == "placeholder":
        first.works[0].part_codes = ["SPP1491"]
        first.materials.append(MaterialProposal(name="Материал (SPP1491)", article="SPP1491", source="document",
                                                source_work=0))
    first.uncertainties = ["Не уверен в артикуле SPP1491 в строке 1."]
    record = await service.save_draft(42, batch.id, first, [page.id])
    if mode == "manual_choice":
        async with service.sessions.begin() as session:
            session.add(DraftWorkChoice(draft_id=record.id, version=record.version, line_index=0,
                                        catalog_sha="5" * 64, catalog_id="work", name="Замена свечей", code="RV"))
    await CatalogStore(service.sessions).replace("materials", CatalogSnapshot(source_sha256="4" * 64, items=[
        CatalogItem(id="plug", name="Свеча PATRON", article="SPP149I"),
        CatalogItem(id="filter", name="Проверенный материал", article="OTHER-42"),
    ]), expected_count=2)
    processor = editing.controller.processor = IntakeProcessor(service, service.settings)
    fresh = first.model_copy(update={"mileage": 999999, "works": [
        line("SPP149I", issue="Не уверен в артикуле" if mode == "unresolved" else None,
             operation="замена свечей слева" if mode == "different_work" else "замена свечей"),
        line("WRONG-42", operation="замена фильтра"),
    ]})
    recognize = Mock(return_value=OCRResult("", engine="gemini:test", draft=fresh))
    if mode == "ocr_error":
        recognize.side_effect = TimeoutError
    processor.ocr = SimpleNamespace(recognize=recognize)
    card = editing.card.model_copy(update={"reply_markup": draft_keyboard(record)})
    row = card.reply_markup.inline_keyboard
    assert row[-2][0].text == "✏️ Исправить" and row[-1][0].text == "🤖 Обработать фото ещё раз"
    callback = row[-1][0].callback_data
    if mode == "stale":
        record = await service.replace_draft(42, record.id, record.version, record.content)
    await editing.callback(callback, message=card)

    updated = await service.get_draft(42, record.id)
    assert updated.id == record.id and updated.content.pages == record.content.pages
    assert updated.content.mileage == 111326 and updated.reviewed_version is None
    assert updated.content.works[1].part_codes == ["OTHER-42"]
    assert next(m for m in updated.content.materials if m.source_work == 1).quantity == 7
    if mode in {"resolved", "placeholder"}:
        notices = [call.text for call in editing.bot.calls if isinstance(call, SendMessage)]
        assert updated.version == record.version + 1 and updated.content.works[0].part_codes == ["SPP149I"], notices
        assert not updated.content.uncertainties
        assert all(m.article != "SPP1491" for m in updated.content.materials)
        assert any(m.source_work == 0 and m.catalog_id == "plug" for m in updated.content.materials)
        redraw = [call for call in editing.bot.calls if isinstance(call, EditMessageText)]
        assert redraw[-1].message_id == card.message_id and "SPP149I" in redraw[-1].text
        await editing.callback(callback, message=card)
    else:
        assert updated.version == record.version and updated.content.works[0].part_codes == []
    if mode == "stale":
        recognize.assert_not_called()
    else:
        recognize.assert_called_once_with(page.path)
    assert not await FillJobStore(service.sessions).list_for_owner(42)


async def test_work_price_can_be_changed_through_row_buttons(editing):
    await editing.callback(f"edit:{editing.record.id}:{editing.record.version}")
    await editing.callback(editing.bot.last_button("Работы"))
    await editing.callback(editing.bot.last_button("ремонт"))
    await editing.callback(editing.bot.last_button("Цена"))
    await editing.callback(editing.bot.last_button("Ввести цену"))
    await editing.text("250,50", reply_to=editing.bot.last_prompt())
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.content.works[0].price == Decimal("250.50")
    assert current.content.works[0].amount == Decimal("250.50")
    assert current.content.total == 100  # A price edit must not change the total from the source document.
    assert current.content.materials[0].quantity == 1


@pytest.mark.parametrize("price_reply", ["отдельно", "100"])
async def test_included_work_mark_is_versioned_and_preserves_source_price_and_material(editing, price_reply):
    await editing.service.review_draft(42, editing.record.id, editing.record.version)
    await editing.callback(f"edit:{editing.record.id}:{editing.record.version}")
    await editing.callback(editing.bot.last_button("Работы"))
    await editing.callback(editing.bot.last_button("ремонт"))
    await editing.callback(editing.bot.last_button("Цена"))
    await editing.callback(editing.bot.last_button("Включено в другую работу"))
    current = await editing.service.get_draft(42, editing.record.id)
    work, = current.content.works
    assert current.version == editing.record.version + 1
    assert current.reviewed_version is None and work.included_in_other_work
    assert work.price == work.amount == current.content.total == 100
    assert work.performed and current.content.payable_total == 0
    assert current.content.materials == editing.record.content.materials
    events = await editing.service.audit_events(42, current.id)
    edit = next(event for event in events if event["action"] == "draft_changed")
    assert edit["details"]["before"]["works"][0]["included_in_other_work"] is False
    assert edit["details"]["after"]["works"][0]["included_in_other_work"] is True

    await editing.callback(f"edit:{current.id}:{current.version}")
    await editing.callback(editing.bot.last_button("Работы"))
    await editing.callback(editing.bot.last_button("ремонт"))
    await editing.callback(editing.bot.last_button("Цена"))
    if price_reply == "отдельно":
        await editing.callback(editing.bot.last_button("Вернуть исходную цену"))
    else:
        await editing.callback(editing.bot.last_button("Ввести цену"))
        await editing.text(price_reply, reply_to=editing.bot.last_prompt())
    restored = await editing.service.get_draft(42, current.id)
    assert restored.version == current.version + 1
    assert not restored.content.works[0].included_in_other_work
    assert restored.content.works[0].price == restored.content.payable_total == 100


async def test_material_consumption_can_be_changed_without_edit_commands(editing):
    await editing.callback(f"edit:{editing.record.id}:{editing.record.version}")
    await editing.callback(editing.bot.last_button("Материалы"))
    await editing.callback(editing.bot.last_button("Фильтр"))
    await editing.callback(editing.bot.last_button("Расход"))
    await editing.text("2", reply_to=editing.bot.last_prompt())
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.content.materials[0].quantity == 2
    assert current.content.works[0].quantity == 1


async def test_stale_button_does_not_offer_an_edit_for_an_old_version(editing):
    current = await editing.service.replace_draft(42, editing.record.id, editing.record.version,
                                                 editing.record.content.model_copy(update={"mileage": 222222}))
    await editing.callback(f"edit:{editing.record.id}:{editing.record.version}")
    saved = await editing.service.get_draft(42, current.id)
    assert saved.version == current.version and saved.content.mileage == 222222
    assert not any(isinstance(call, SendMessage) and isinstance(call.reply_markup, ForceReply)
                   for call in editing.bot.calls)
    assert any("измен" in (getattr(call, "text", "") or "").lower() for call in editing.bot.calls)


async def test_stale_reply_cannot_overwrite_another_edit(editing):
    prompt = await editing.open_mileage()
    newer = await editing.service.replace_draft(42, editing.record.id, editing.record.version,
                                               editing.record.content.model_copy(update={"mileage": 222222}))
    await editing.text("333333", reply_to=prompt)
    saved = await editing.service.get_draft(42, newer.id)
    assert saved.version == newer.version and saved.content.mileage == 222222


async def test_revoked_worker_cannot_finish_a_pending_edit(editing):
    prompt = await editing.open_mileage()
    await editing.service.remove_worker(1, 42)
    await editing.text("333333", reply_to=prompt)
    await editing.service.add_worker(1, 42)
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version
    assert current.content.mileage == 123456
    assert any("Доступ закрыт" in (getattr(call, "text", "") or "") for call in editing.bot.calls)


async def test_cancel_discards_pending_edit(editing):
    prompt = await editing.open_mileage()
    await editing.text("/cancel")
    await editing.text("333333", reply_to=prompt)
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version and current.content.mileage == 123456


async def test_inline_cancel_restores_card_and_old_prompt_cannot_save(editing):
    prompt = await editing.open_mileage()
    await editing.callback(editing.bot.last_button("Отмена"))
    state = editing.dp.fsm.get_context(bot=editing.bot, chat_id=42, user_id=42)
    assert await state.get_state() is None
    restored = [call for call in editing.bot.calls if isinstance(call, EditMessageText)
                and call.message_id == editing.card.message_id and "324" in call.text]
    assert restored
    labels = {button.text for row in restored[-1].reply_markup.inline_keyboard for button in row}
    assert labels == {"✅ Данные верны", "✏️ Исправить"}
    await editing.text("333333", reply_to=prompt)
    current = await editing.service.get_draft(42, editing.record.id)
    assert current.version == editing.record.version and current.content.mileage == 123456


async def test_successful_processing_shows_card_without_technical_summary(editing):
    async def process(user_id, batch_id):
        await editing.service.set_batch_state(user_id, batch_id, "drafts_available")
        return [editing.record]

    editing.controller.processor = SimpleNamespace(process=process)
    await editing.callback(f"process:{editing.batch.id}")
    tasks = list(editing.controller.tasks.values())
    if tasks:
        await asyncio.gather(*tasks)
    texts = [getattr(call, "text", "") or "" for call in editing.bot.calls
             if not isinstance(call, AnswerCallbackQuery)]
    assert any("324" in value and "ремонт" in value for value in texts)
    assert not any("распознавание началось" in value or "Черновиков:" in value for value in texts)
    assert sum("324" in value and "ремонт" in value for value in texts) == 1


async def test_processing_errors_remain_visible_without_a_draft(editing):
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes())

    async def process(user_id, batch_id):
        await editing.service.set_page_state(user_id, page.id, "error")
        await editing.service.set_batch_state(user_id, batch_id, "error")
        return []

    editing.controller.processor = SimpleNamespace(process=process)
    await editing.callback(f"process:{batch.id}")
    tasks = list(editing.controller.tasks.values())
    if tasks:
        await asyncio.gather(*tasks)
    texts = [getattr(call, "text", "") or "" for call in editing.bot.calls
             if not isinstance(call, AnswerCallbackQuery)]
    assert any("ошиб" in value.lower() or "не удалось" in value.lower() for value in texts)
