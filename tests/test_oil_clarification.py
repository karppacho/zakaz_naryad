"""Photo maintenance orders, including real routing and durable replies on SQLite."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from aiogram import Dispatcher
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import delete, func, select, update
from test_material_clarification import ReplyBot
from test_service import complete_draft, image_bytes, stored_draft
from test_supplier_pdf import supplier_order_bytes

from zakaz.bot import BotController, edit_draft, format_draft
from zakaz.bot_editing import editor_keyboard, field_spec
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import MaterialProposal
from zakaz.fill_jobs import FillJobStore
from zakaz.fill_preflight import prepare_order
from zakaz.oil_answers import OilReply
from zakaz.oil_clarification import parse_oil_reply
from zakaz.oil_store import OilSpec, PhotoVehicleRequired, lookup_oil, order_oil_scope, remember_oil
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.photo_reading import PhotoHeaderReading
from zakaz.service import DraftService, ReviewError
from zakaz.service_oils import pending_oils
from zakaz.storage import (
    AuditEvent,
    BatchDeferredDraft,
    BatchDeliveryRow,
    BatchReviewDraft,
    DraftPage,
    DraftRow,
    FleetOrderRow,
    FleetVehicleRow,
    OilPromptRow,
    OilStandardRow,
    OilVehicleRow,
    VehicleOilAnswerRow,
)


def maintenance(name="ТО ДВС и КПП"):
    draft = complete_draft()
    draft.works[0].name = name
    return draft


@pytest.fixture
async def oil_chat(tmp_path):
    settings = Settings(_env_file=None, storage_dir=tmp_path / "files",
                        database_url=f"sqlite+aiosqlite:///{tmp_path / 'orders.db'}",
                        admin_id=100, initial_worker_ids="200,300")
    service = DraftService(settings)
    await service.initialize()
    bot = ReplyBot()
    controllers, dispatchers = [], []

    def restart():
        ctrl = BotController(service, settings)
        dp = Dispatcher()
        dp.include_router(ctrl.router)
        controllers.append(ctrl)
        dispatchers.append(dp)
        return ctrl

    def msg(text="", reply=None, user=200):
        return Message(message_id=18, date=datetime.now(UTC), chat=Chat(id=user, type="private"),
                       from_user=User(id=user, is_bot=False, first_name="Иван"), text=text,
                       reply_to_message=reply).as_(bot)

    async def send(text="", reply=None, *, callback=None, user=200):
        event = ({"callback_query": CallbackQuery(id="oil-click", chat_instance="private", message=reply,
                                                   from_user=msg(user=user).from_user, data=callback)}
                 if callback else {"message": msg(text, reply, user=user)})
        await dispatchers[-1].feed_update(bot, Update(update_id=len(bot.outbox) + 1, **event))

    try:
        yield restart, service, bot, msg, send
    finally:
        for ctrl in controllers:
            await ctrl.close()
        for dp in dispatchers:
            await dp.storage.close()
        await bot.session.close()
        await service.close()


def question(bot, kind):
    return next(m for m in reversed(bot.outbox) if m.text.startswith("Уточните масло для ТО " + kind))


def oil_button(message, label):
    return next(b.callback_data for row in message.reply_markup.inline_keyboard for b in row if b.text == label)


async def unknown_engine(service, grades=("5W-40", "5W-30"), *, service_name="ТО ДВС"):
    stock = [CatalogItem(id=f"current-{grade}-{index}", name=f"Масло моторное Sintec Platinum 7000 SAE {grade}")
             for index, grade in enumerate(grades)]
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="b" * 64, items=stock), expected_count=len(stock),
    )
    draft = maintenance(service_name).model_copy(update={
        "source_number": "316", "source_date": date(2026, 12, 3), "ocr_engine": "openai:test",
        "model": "Chery Tiggo 7 Pro Max",
    })
    async with service.sessions.begin() as session:
        session.add_all([
            FleetVehicleRow(code="1", plate=draft.plate, model=draft.model, registration=draft.plate),
            OilVehicleRow(code="1", plate=draft.plate, model=draft.model, gearbox="АКПП", registration_certificate=""),
        ])
    _, _, record = await stored_draft(service, content=draft)
    return record


def engine_choice(bot):
    return next(m for m in reversed(bot.outbox) if m.reply_markup and m.text.startswith("Уточните масло ДВС"))


def volume_question(bot):
    return next(m for m in reversed(bot.outbox) if m.text == "Сколько литров масла залили? Например, 5,5 л.")


@pytest.mark.parametrize(("grade", "volume"), [("5W-40", "5,5 л"), ("5W-30", "5.5")])
async def test_unknown_engine_oil_choice_and_volume_survive_restart(oil_chat, grade, volume):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    record = await unknown_engine(service)
    await ctrl._show_draft(msg(), 200, record.id)
    menu = engine_choice(bot)
    primary = ctrl.order_chat.card(200, record.id)
    assert primary is not None and primary < menu.message_id
    assert [b.text for row in menu.reply_markup.inline_keyboard for b in row] == [
        "Sintec Platinum 7000 5W-40", "Sintec Platinum 7000 5W-30", "Отмена",
    ]
    choice = oil_button(menu, "Sintec Platinum 7000 " + grade)
    await send(reply=menu, callback=choice, user=300)
    assert not any(m.text.startswith("Сколько литров") for m in bot.outbox)
    restart()
    await send(reply=menu, callback=choice)
    litres = volume_question(bot)
    await send(reply=menu, callback=choice)
    other_grade = "5W-30" if grade == "5W-40" else "5W-40"
    await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 " + other_grade))
    assert [m.message_id for m in bot.outbox if m.text == litres.text] == [litres.message_id]
    assert (await service.get_draft(200, record.id)).version == record.version
    await send("0 л", litres)
    await send("Другое масло; 5 л", litres)
    assert "Введите объём в литрах" in bot.outbox[-1].text
    assert not (await service.get_draft(200, record.id)).content.service_oil_answers
    async with service.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(OilStandardRow)) == 0

    restart()
    await send(volume, litres)
    result = await service.get_draft(200, record.id)
    answer = result.content.service_oil_answers["engine"]
    assert (answer.name, answer.litres) == (f"Масло моторное Sintec Platinum 7000 SAE {grade}", Decimal("5.5"))
    assert "Объём — 5,5 л." in bot.outbox[-1].text
    await send("7 л", litres)
    assert await service.get_draft(200, record.id) == result
    async with service.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(AuditEvent).where(
            AuditEvent.action == "stock_oil_confirmed")) == 1
        norm = await session.scalar(select(OilStandardRow))
        assert (norm.engine_oil, Decimal(norm.engine_litres)) == (answer.name, answer.litres)


@pytest.mark.parametrize("route", ["choice_button", "volume_button", "volume_text"])
async def test_cancel_unknown_engine_oil_at_either_stage(oil_chat, route):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    record = await unknown_engine(service)
    await ctrl._show_draft(msg(), 200, record.id)
    menu = engine_choice(bot)
    qty = None
    if route != "choice_button":
        await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 5W-40"))
        qty = volume_question(bot)
        menu = next(m for m in reversed(bot.outbox) if m.message_id == menu.message_id)
    restart()
    if route == "volume_text":
        await send("отмена", qty)
    else:
        await send(reply=menu, callback=oil_button(menu, "Отмена"))
    if qty:
        await send("5,5", qty)
    assert await service.get_draft(200, record.id) == record
    async with service.sessions() as session:
        assert await session.get(OilPromptRow, (200, menu.message_id)) is None


@pytest.mark.parametrize("grades", [("5W-40", "5W-40", "5W-30"), ("0W-20",)])
async def test_unknown_engine_oil_refuses_unavailable_stock_and_stale_buttons(oil_chat, grades):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    record = await unknown_engine(service, grades)
    await ctrl._show_draft(msg(), 200, record.id)
    menu = engine_choice(bot)
    await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 5W-40"))
    assert "однозначно" in bot.outbox[-1].text
    assert not any(m.text.startswith("Сколько литров") for m in bot.outbox)
    await service.replace_draft(200, record.id, record.version, edit_draft(record.content, "mileage", "103312"))
    await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 5W-30"))
    assert not any(m.text.startswith("Сколько литров") for m in bot.outbox)


async def test_selected_stock_oil_is_checked_again_before_saving_volume(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    record = await unknown_engine(service)
    await ctrl._show_draft(msg(), 200, record.id)
    menu = engine_choice(bot)
    await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 5W-40"))
    volume = volume_question(bot)
    await CatalogStore(service.sessions).replace("materials", CatalogSnapshot(source_sha256="d" * 64, items=[
        CatalogItem(id="new-30", name="Масло моторное Sintec Platinum 7000 SAE 5W-30"),
    ]), expected_count=1)
    await send("5,5 л", volume)
    assert "больше не найдена однозначно" in bot.outbox[-1].text
    assert await service.get_draft(200, record.id) == record


async def test_stream_restores_same_card_when_oil_answer_committed_before_redraw(oil_chat, monkeypatch):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    record = await unknown_engine(service, service_name="ТО ДВС и КПП")
    await service.set_batch_state(200, record.batch_id, "drafts_available")
    async with service.sessions.begin() as session:
        session.add_all([
            BatchDeliveryRow(batch_id=record.batch_id, streaming=True),
            BatchReviewDraft(batch_id=record.batch_id, draft_id=record.id),
        ])
    assert await ctrl.batch_delivery.show(msg(), 200, record.batch_id)
    main_id = ctrl.order_chat.card(200, record.id)
    menu = engine_choice(bot)
    await send(reply=menu, callback=oil_button(menu, "Sintec Platinum 7000 5W-40"))

    async def lost_before_redraw(*args, **kwargs):
        raise RuntimeError("Stopped before updating Telegram")

    monkeypatch.setattr(ctrl, "_show_draft", lost_before_redraw)
    with pytest.raises(RuntimeError, match="Stopped before updating Telegram"):
        await send("5,5 л", volume_question(bot))
    committed = await service.get_draft(200, record.id)
    assert committed.version == record.version + 1
    assert committed.content.service_oil_answers["engine"].litres == Decimal("5.5")

    fresh = restart()
    await fresh.batch_delivery.restore(bot)
    refreshed = [m for m in bot.outbox if m.message_id == main_id]
    assert len(refreshed) == 2
    assert oil_button(refreshed[-1], "✏️ Исправить") == f"edit:{record.id}:{committed.version}"
    next_prompt = question(bot, "КПП")
    assert fresh.order_chat.card(200, record.id) == main_id
    await fresh.batch_delivery.restore(bot)
    assert [m.message_id for m in bot.outbox if m.text == next_prompt.text] == [next_prompt.message_id]


async def test_two_oils_survive_restart_and_repeat_for_same_vehicle(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    _, _, record = await stored_draft(service, content=maintenance())
    with pytest.raises(ReviewError):
        await service.review_draft(200, record.id, record.version)
    await ctrl._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС")
    assert not ctrl.oil_clarification.is_reply(msg("Другое; 5", prompt, user=300))
    restart()
    await send("Sintec 5W-40", prompt)
    assert (await service.get_draft(200, record.id)).version == record.version
    await send("Sintec 5W-40; 4,5 л", prompt)
    gearbox = question(bot, "КПП")
    await send("Другое; 2 л", prompt)
    await send("Rolf DCT 7 л", gearbox)
    updated = await service.get_draft(200, record.id)
    assert updated.version == record.version + 2
    assert not pending_oils(updated.content)
    assert [(m.name, m.quantity, m.unit) for m in updated.content.materials] == [
        ("Sintec 5W-40", Decimal("4.5"), "л"), ("Rolf DCT", 7, "л")]
    _, _, another = await stored_draft(service, content=maintenance())
    assert not pending_oils(another.content)
    assert [(m.name, m.quantity) for m in another.content.materials] == [
        ("Sintec 5W-40", Decimal("4.5")), ("Rolf DCT", 7)]


async def test_undated_gearbox_reply_rejects_engine_oil_without_learning_it(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    _, _, record = await stored_draft(service, content=maintenance("ТО АКПП"))
    await ctrl._show_draft(msg(), 200, record.id)
    prompt = question(bot, "КПП")

    await send("Sintec 5W-40; 5 л", prompt)

    unchanged = await service.get_draft(200, record.id)
    assert unchanged.version == record.version
    assert pending_oils(unchanged.content) == ("gearbox",)
    async with service.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(VehicleOilAnswerRow)) == 0

    await send("Rolf Professional Dexron VI; 6,5 л", prompt)
    updated = await service.get_draft(200, record.id)
    assert not pending_oils(updated.content)
    assert updated.content.service_oil_answers["gearbox"].litres == Decimal("6.5")


async def test_cancel_and_stale_answer_do_not_change_draft_or_other_car(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    _, _, record = await stored_draft(service, content=maintenance("ТО ДВС"))
    await ctrl._show_draft(msg(), 200, record.id)
    cancelled = question(bot, "ДВС")
    await send("/cancel")
    await send("Sintec; 5 л", cancelled)
    assert (await service.get_draft(200, record.id)).version == record.version
    await ctrl._show_draft(msg(), 200, record.id)
    old = question(bot, "ДВС")
    edit = record.content.model_copy(update={"plate": "В444ВВ777"})
    await service.replace_draft(200, record.id, record.version, edit)
    await send("Sintec; 5 л", old)
    async with service.sessions() as session:
        assert not await lookup_oil(session, record.content, "engine")
        assert not await lookup_oil(session, edit, "engine")


@pytest.mark.parametrize("streaming", [False, True])
async def test_cancelling_oil_reply_defers_current_and_shows_next(oil_chat, streaming):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    batch = await service.create_batch(200)
    first_page = await service.add_page(200, batch.id, image_bytes("black"))
    second_page = await service.add_page(200, batch.id, image_bytes("white"))
    first = await service.save_draft(200, batch.id, maintenance("ТО ДВС"), [first_page.id])
    second = await service.save_draft(200, batch.id, complete_draft(), [second_page.id])
    await service.set_batch_state(200, batch.id, "drafts_available")
    async with service.sessions.begin() as session:
        session.add(BatchDeliveryRow(batch_id=batch.id, streaming=streaming))
        if streaming:
            session.add_all(BatchReviewDraft(batch_id=batch.id, draft_id=record.id) for record in (first, second))
    assert await ctrl.batch_delivery.show(msg(), 200, batch.id)
    prompt = question(bot, "ДВС")
    ctrl = restart()
    await send("отмена", prompt)
    async with service.sessions() as session:
        cursor = await session.get(BatchDeliveryRow, batch.id)
        assert cursor.shown_draft_id == second.id
        deferred, = (await session.scalars(select(BatchDeferredDraft))).all()
        assert (deferred.batch_id, deferred.draft_id, deferred.message_id) == (batch.id, first.id, prompt.message_id)
        assert await session.get(OilPromptRow, (200, prompt.message_id)) is None
        assert await lookup_oil(session, first.content, "engine") is None
    assert await service.get_draft(200, first.id) == first
    next_card = ctrl.order_chat.card(200, second.id)
    assert next_card
    await send("отмена", prompt)
    assert [m.message_id for m in bot.outbox if m.message_id == next_card] == [next_card]


async def test_oil_question_precedes_prepared_material_question(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    ctrl.settings.one_c_read_enabled = ctrl.settings.one_c_fill_preview_enabled = True
    ctrl.one_c_reader = SimpleNamespace()
    draft = maintenance("ТО ДВС")
    draft.works[0].part_codes = ["FA258"]
    draft.materials = [MaterialProposal(name="Фильтр воздушный", article="FA258", quantity=1, unit="шт", source_work=0)]
    store = CatalogStore(service.sessions)
    await store.replace("materials", CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="filter-a", code="C1", article="FA258", name="Фильтр Alpha"),
        CatalogItem(id="filter-b", code="C2", article="FA258", name="Фильтр Beta"),
    ]), expected_count=2)
    await store.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="service", name="ТО ДВС"),
    ]), expected_count=1)
    _, _, record = await stored_draft(service, content=draft)
    assert (await prepare_order(service, record, 200, test_save=False)).material_question is not None
    await ctrl._show_draft(msg(), 200, record.id)
    oil = question(bot, "ДВС")
    cards = [m for m in bot.outbox if m.message_id != oil.message_id]
    card, = cards
    assert any("Исправить" in button.text for row in card.reply_markup.inline_keyboard for button in row)
    await send("Sintec; 5 л", oil)
    materials = [m for m in bot.outbox if m.reply_markup and any(
        (b.callback_data or "").startswith("ma:") for row in m.reply_markup.inline_keyboard for b in row
    )]
    assert len(materials) == 1


async def test_confirm_document_disagreement_only_for_this_order(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС")
    draft.materials = [MaterialProposal(name="Масло моторное Chery 5W-40", quantity=4, unit="л",
                                        photo_oil_kind="engine", source_work=0)]
    default = OilSpec("Масло моторное Sintec 5W-40", Decimal(5))
    async with service.sessions.begin() as session:
        assert await remember_oil(session, draft, "engine", default)
    _, _, record = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС")
    assert default.name in prompt.text and draft.materials[0].name in prompt.text
    await send("Масло моторное Chery 5W-40; 4 л", prompt)
    current = await service.get_draft(200, record.id)
    assert not pending_oils(current.content)
    assert [(m.name, m.quantity) for m in current.content.materials] == [(draft.materials[0].name, 4)]
    async with service.sessions() as session:
        assert await lookup_oil(session, current.content, "engine") == default


@pytest.mark.parametrize("text", ["Sintec 5W-40", "5 л", "Sintec; 0 л", "Sintec; -4", "Sintec; NaN"])
def test_reject_incomplete_oil_reply(text):
    with pytest.raises(ValueError):
        parse_oil_reply(text)


async def test_ambiguous_plate_needs_vin_before_oil_is_remembered(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС")
    async with service.sessions.begin() as session:
        session.add_all([OilVehicleRow(code=str(i), plate=draft.plate, model="Geely Test", gearbox="",
                                       registration_certificate=str(i)) for i in (1, 2)])
    _, _, record = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС")
    await send("Sintec; 5 л", prompt)
    assert "VIN" in bot.outbox[-1].text
    assert (await service.get_draft(200, record.id)).version == record.version
    async with service.sessions() as session:
        assert await session.get(OilPromptRow, (200, prompt.message_id))
        assert await lookup_oil(session, draft, "engine") is None
    edited = await service.replace_draft(200, record.id, record.version,
                                         record.content.model_copy(update={"vin": "XTA00000000000001"}))
    await ctrl._show_draft(msg(), 200, edited.id)
    await send("Sintec; 5 л", question(bot, "ДВС"))
    async with service.sessions() as session:
        assert await lookup_oil(session, edited.content, "engine") == OilSpec("Sintec", Decimal(5))


async def test_conflicting_model_is_shown_before_requesting_oil(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС")
    draft.model = "Geely Atlas"
    _, _, record = await stored_draft(service, content=draft)
    async with service.sessions.begin() as session:
        session.add(OilVehicleRow(code="123", plate=draft.plate, model="BELGEE X70", gearbox="АКПП",
                                  registration_certificate=""))

    await ctrl._show_draft(msg(), 200, record.id)
    assert not any(m.text.startswith("Уточните масло") for m in bot.outbox)
    conflict = await service.get_draft(200, record.id)
    warning = "В заказе указано «Geely Atlas». В карточке указано «BELGEE X70»."
    assert any(warning in m.text for m in bot.outbox)
    assert "Уточните масло и количество литров" not in format_draft(conflict)
    assert conflict.content.uncertainties == draft.uncertainties
    with pytest.raises(ReviewError, match=warning):
        await service.review_draft(200, conflict.id, conflict.version)
    with pytest.raises(ValueError, match=warning):
        await FillJobStore(service.sessions).enqueue(200, conflict.id, conflict.version)

    edited = await service.replace_draft(200, conflict.id, conflict.version,
                                         edit_draft(conflict.content, "model", "BELGEE X70"))
    assert "Сверьте госномер и модель" not in format_draft(edited)
    await ctrl._show_draft(msg(), 200, edited.id)
    await send("Sintec; 5 л", question(bot, "ДВС"))
    confirmed = await service.get_draft(200, edited.id)
    assert not pending_oils(confirmed.content)
    assert [(m.name, m.quantity) for m in confirmed.content.materials] == [("Sintec", 5)]


@pytest.mark.parametrize("missing_plate", [True, False])
async def test_photo_order_checks_vehicle_before_model_and_oil(oil_chat, missing_plate):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС")
    plate, vin, ocr_vin = draft.plate, "XTA00000000000008", "XTA00000000000003"
    stock = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="oil", name=stock)]),
        expected_count=1,
    )
    async with service.sessions.begin() as session:
        session.add_all([
            FleetVehicleRow(code="1", plate=plate, model="Chery Tiggo 7 Pro Max", registration=plate),
            OilVehicleRow(code="1", plate=plate, model="Chery Tiggo 7 Pro Max", gearbox="АКПП",
                          registration_certificate=""),
            FleetOrderRow(plate=plate, number="before", order_date="02.12.2026", summary="{}",
                          vin=vin, vehicle_code="1"),
        ])
    draft = draft.model_copy(update={
        "plate": None if missing_plate else plate,
        "plate_raw": "А12?ВС797" if missing_plate else plate,
        "vin": ocr_vin, "model": "Chery Tiggo 7", "source_number": "316", "source_date": date(2026, 12, 3),
        "ocr_engine": "openai:test",
        "photo_header_first": PhotoHeaderReading(
            vehicle_line_as_printed=None, plate=None if missing_plate else plate, vin=ocr_vin, mileage=None,
            uncertain_positions=[],
        ),
        "photo_header_crop": PhotoHeaderReading(
            vehicle_line_as_printed=None, plate=None, vin=None, mileage=None, uncertain_positions=[],
        ),
    })
    _, _, record = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, record.id)
    if missing_plate:
        assert not any(m.text.startswith("Уточните масло") for m in bot.outbox)
        assert not any("Уточните масло и количество" in m.text for m in bot.outbox)
        keyboard = editor_keyboard(record)
        assert {button.text for row in keyboard.inline_keyboard for button in row} >= {"Госномер", "VIN"}
        with pytest.raises(ValueError, match="госномер.*VIN") as blocked_model:
            field_spec("model", record.content)
        await ctrl._error(msg(), blocked_model.value)
        assert "госномер" in bot.outbox[-1].text and "VIN" in bot.outbox[-1].text
        with pytest.raises(ValueError, match="госномер.*VIN"):
            edited_model = edit_draft(record.content, "model", "Chery Tiggo 7 Pro")
            await service.replace_draft(200, record.id, record.version, edited_model)

        # A reply to a question issued before the update must be guarded too.
        async with service.sessions.begin() as session:
            assert await order_oil_scope(session, record.content, "engine") is None
            session.add(OilPromptRow(owner_id=200, message_id=85, draft_id=record.id, version=record.version,
                                     kind="engine", expected_oil=None))
        with pytest.raises(PhotoVehicleRequired, match="госномер.*VIN"):
            await service.replace_draft(200, record.id, record.version, record.content,
                                        oil_reply=OilReply(85, OilSpec(stock, Decimal(5))))
        async with service.sessions() as session:
            assert await session.scalar(select(func.count()).select_from(AuditEvent).where(
                AuditEvent.action == "stock_oil_confirmed")) == 0

        repaired = edit_draft(edit_draft(record.content, "plate", plate), "vin", vin)
        repaired = edit_draft(repaired, "model", "Chery Tiggo 7 Pro Max")
        corrected = await service.replace_draft(200, record.id, record.version, repaired)
        assert (corrected.content.plate, corrected.content.vin, corrected.content.model) == (plate, vin, repaired.model)
        assert corrected.content.photo_identity_issue is None
        await ctrl._show_draft(msg(), 200, record.id)
    else:
        current = await service.get_draft(200, record.id)
        assert (current.content.plate, current.content.vin, current.content.model) == (
            plate, ocr_vin, "Chery Tiggo 7 Pro Max",
        )
        assert current.content.photo_identity_issue is None
    selection = engine_choice(bot)
    await send(reply=selection, callback=oil_button(selection, "Sintec Platinum 7000 5W-40"))
    await send("5 л", volume_question(bot))
    confirmed = await service.get_draft(200, record.id)
    assert confirmed.content.service_oil_answers["engine"].litres == 5


async def test_photo_oil_answer_is_bound_to_the_card_without_the_ocr_vin(oil_chat):
    _, service, _, _, _ = oil_chat
    draft = maintenance("ТО ДВС")
    ocr_vin = "XTA00000000000003"
    draft = draft.model_copy(update={
        "plate_raw": draft.plate, "vin": ocr_vin, "model": "Chery Tiggo 7 Pro Max",
        "ocr_engine": "openai:test",
        "photo_header_first": PhotoHeaderReading(
            vehicle_line_as_printed=None, plate=draft.plate, vin=ocr_vin, mileage="123456",
            uncertain_positions=[],
        ),
    })
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=draft.plate, model=draft.model,
                                    registration=f"{draft.plate} - 1234567890"))
    spec = OilSpec("Sintec 5W-40", Decimal(5))
    async with service.sessions.begin() as session:
        assert await remember_oil(session, draft, "engine", spec)
        answer = (await session.scalars(select(VehicleOilAnswerRow))).one()
        assert (answer.plate, answer.card, answer.certificate, answer.vin) == (draft.plate, "1", "1234567890", None)
        assert await lookup_oil(session, draft.model_copy(update={"vin": "XTA00000000000008"}), "engine") == spec


@pytest.mark.parametrize("ocr_engine", ["openai:test", "manual"])
async def test_existing_geely_draft_uses_saved_oil_from_its_actual_belgee_card(oil_chat, ocr_engine):
    restart, service, bot, msg, _ = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС").model_copy(update={
        "plate": "Р506УМ797", "plate_raw": "P506YM 797", "model": "Geely Atlas", "ocr_engine": ocr_engine,
    })
    async with service.sessions.begin() as session:
        session.add(OilVehicleRow(code="2528", plate=draft.plate, model="BELGEE X70", gearbox="АКПП",
                                  registration_certificate=""))
    _, _, record = await stored_draft(service, content=draft)
    assert record.content.service_oil_card_model == "BELGEE X70"
    norm = OilSpec("Sintec Platinum 7000 SAE 5W-40", Decimal(6))
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="2 528", registration=draft.plate, plate=draft.plate, model="BELGEE X70"))
        known_car = draft.model_copy(update={"model": "BELGEE X70"})
        assert await remember_oil(session, known_car, "engine", norm)

    await ctrl._show_draft(msg(), 200, record.id)
    corrected = await service.get_draft(200, record.id)
    assert corrected.version == record.version + 1
    assert corrected.content.model == "BELGEE X70"
    assert corrected.content.service_oil_card_model is None
    assert not pending_oils(corrected.content)
    assert [(row.name, row.quantity) for row in corrected.content.materials] == [(norm.name, 6)]
    assert not any(m.text.startswith("Уточните масло") for m in bot.outbox)


async def test_old_question_for_geely_is_replaced_and_new_answer_binds_to_belgee(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС").model_copy(update={
        "plate": "Р506УМ797", "plate_raw": "P506YM 797", "model": "Geely Atlas", "ocr_engine": "openai:test",
    })
    _, _, record = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, record.id)
    old_question = question(bot, "ДВС")
    assert "Geely Atlas" in old_question.text
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="2 528", registration=draft.plate, plate=draft.plate, model="BELGEE X70"))
    await send("Старое масло; 5 л", old_question)
    new_question = question(bot, "ДВС")
    assert new_question.message_id != old_question.message_id and "BELGEE X70" in new_question.text
    async with service.sessions() as session:
        assert await lookup_oil(session, draft, "engine") is None
    await send("Sintec; 6 л", new_question)
    final = await service.get_draft(200, record.id)
    assert final.content.model == "BELGEE X70" and not pending_oils(final.content)
    async with service.sessions() as session:
        saved = await session.get(VehicleOilAnswerRow, ("card:2528", "engine"))
        assert (saved.name, saved.litres, saved.model_key) == ("Sintec", "6", "BELGEE X70")


async def test_parallel_draft_cannot_replace_first_vehicle_answer(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    _, _, a = await stored_draft(service, content=maintenance("ТО ДВС"))
    _, _, b = await stored_draft(service, content=maintenance("ТО ДВС"))
    await ctrl._show_draft(msg(), 200, a.id)
    first = question(bot, "ДВС")
    await ctrl._show_draft(msg(), 200, b.id)
    second = question(bot, "ДВС")
    await send("Sintec; 5 л", first)
    await send("Другое; 7 л", second)
    async with service.sessions() as session:
        assert await lookup_oil(session, b.content, "engine") == OilSpec("Sintec", Decimal(5))
    current = await service.get_draft(200, b.id)
    assert not pending_oils(current.content)
    assert [(m.name, m.quantity) for m in current.content.materials] == [("Sintec", 5)]


async def test_legacy_without_attached_photo_and_supplier_pdf_keep_review_and_queue(oil_chat):
    restart, service, bot, msg, _ = oil_chat
    ctrl = restart()
    store = FillJobStore(service.sessions)
    _, _, old = await stored_draft(service, content=complete_draft())
    legacy = maintenance("ТО КПП")
    async with service.sessions.begin() as session:
        await session.execute(delete(DraftPage).where(DraftPage.draft_id == old.id))
        await session.execute(update(DraftRow).where(DraftRow.id == old.id)
                              .values(content=legacy.model_dump(mode="json")))
    await ctrl._show_draft(msg(), 200, old.id)
    assert not any(m.text.startswith("Уточните масло") for m in bot.outbox)
    assert (await service.review_draft(200, old.id, old.version)).reviewed_version == old.version
    assert (await store.enqueue(200, old.id, old.version)).state == "queued"
    batch = await service.create_batch(200)
    page = await service.add_page(200, batch.id, supplier_order_bytes(), "заказ.pdf")
    pdf = maintenance("ТО ДВС и КПП")
    pdf.source_contractor = 'ООО "УК ДЕМОСЕРВИС"'
    record = await service.save_draft(200, batch.id, pdf, [page.id])
    await ctrl._show_draft(msg(), 200, record.id)
    assert not any(m.text.startswith("Уточните масло") for m in bot.outbox)
    plan = PLAN.dump_python(prepare_fill(record.content, test_save=True), mode="json")
    await service.review_draft(200, record.id, record.version, enqueue_preview=True, test_save=True, prepared_plan=plan)
    assert (await store.get(200, record.id, record.version, mode="test_save")).state == "queued"


async def test_correct_priced_oil_using_existing_edit_command(oil_chat):
    restart, service, bot, msg, send = oil_chat
    ctrl = restart()
    draft = maintenance("ТО ДВС")
    draft.total += 400
    draft.materials = [MaterialProposal(name="Масло моторное Old 5W-40", quantity=4, unit="л",
                                        price=100, amount=400, photo_oil_kind="engine", source_work=0)]
    _, _, record = await stored_draft(service, content=draft)
    await ctrl._show_draft(msg(), 200, record.id)
    await send("Масло моторное New 5W-40; 5 л", question(bot, "ДВС"))
    changed = await service.get_draft(200, record.id)
    assert f"/edit {record.id} {changed.version} material.1.price" in format_draft(changed)
    assert changed.content.materials[0].price is None and changed.content.materials[0].amount is None
    after = await service.replace_draft(200, changed.id, changed.version, edit_draft(changed.content, "material.1.price", "80"))
    assert f"/edit {record.id} {after.version} material.1.amount" in format_draft(after)
    final = await service.replace_draft(200, after.id, after.version, edit_draft(after.content, "material.1.amount", "400"))
    assert final.content.materials[0].price == 80 and final.content.materials[0].amount == 400
