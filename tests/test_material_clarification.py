"""Confirm a suggested or manually entered catalogue card via synthetic Telegram updates."""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    ForceReply,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from test_one_c_bot import RecordingBot
from test_service import stored_draft
from test_supplier_pdf import ORDER, supplier_order_bytes

from zakaz.bot import BotController
from zakaz.catalog import CatalogItem, CatalogSnapshot, save_snapshot
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.intake import IntakeProcessor
from zakaz.material_clarification import MaterialClarification, _next_question, _question_card
from zakaz.service import DraftService


class ReplyBot(RecordingBot):
    def __init__(self):
        super().__init__()
        self.outbox = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        if not isinstance(method, (SendMessage, EditMessageText)):
            return True
        sent = Message(message_id=getattr(method, "message_id", None) or (100 + len(self.outbox)),
                       date=datetime.now(UTC), chat=Chat(id=method.chat_id, type="private"),
                       from_user=User(id=self.id, is_bot=True, first_name="Bot"), text=method.text,
                       reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None)
        self.outbox.append(sent)
        return sent.as_(self)


@pytest.fixture
async def flow(tmp_path):
    settings = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'db'}",
                        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
                        admin_id=100, initial_worker_ids="200,300")
    service = DraftService(settings)
    await service.initialize()
    draft = Draft(source_number="101", works=[WorkLine(name="ТО ДВС", part_codes=["FA258"])],
                  materials=[MaterialProposal(name="Материал (FA258)", article="FA258", source_work=0, quantity=1,
                                              unit="шт")])
    _, _, record = await stored_draft(service, content=draft)
    cards = [CatalogItem(id="1", code="C1", name="Фильтр воздушный Chery/Exeed/Tenet - ASIN.FA2518"),
             CatalogItem(id="2", code="C2", name="Фильтр масляный", article="ALT123")]
    snapshot = CatalogSnapshot(source_sha256="sample", items=cards)
    save_snapshot(snapshot, settings.catalog_path)
    bot = ReplyBot()
    controller = BotController(service, settings)
    dp = Dispatcher()
    dp.include_router(controller.router)
    updates = 0

    async def feed(**kwargs):
        nonlocal updates
        updates += 1
        await dp.feed_update(bot, Update(update_id=updates, **kwargs))

    def message(text, reply=None, user=200):
        return Message(message_id=1, date=datetime.now(UTC), chat=Chat(id=user, type="private"),
                       from_user=User(id=user, is_bot=False, first_name="Сотрудник"), text=text,
                       reply_to_message=reply).as_(bot)

    async def click(card, row=0, col=0, user=200):
        data = card.reply_markup.inline_keyboard[row][col].callback_data
        await feed(callback_query=CallbackQuery(id="q", chat_instance="chat", message=card,
                                                from_user=User(id=user, is_bot=False, first_name="Сотрудник"), data=data))

    try:
        yield SimpleNamespace(bot=bot, controller=controller, dp=dp, service=service, record=record,
                              settings=settings, catalog=snapshot, feed=feed, click=click, message=message)
    finally:
        await dp.storage.close()
        await controller.close()
        await bot.session.close()
        await service.close()


async def test_material_question_names_the_pending_work_and_quantity(flow):
    draft = flow.record.content.model_copy(deep=True)
    draft.ocr_engine = "openai"
    draft.works[0].quantity = 2
    draft.materials[0].source = "default_quantity_1"
    focused = _next_question(200, SimpleNamespace(id=flow.record.id, version=1, content=draft),
                             flow.catalog, {}, preferred_work=0)
    message, _ = _question_card(focused, "demo")
    assert "Строка 1 — «ТО ДВС»" in message
    assert "Расход этой детали также требует подтверждения." in message


async def test_pdf_keeps_printed_materials_without_catalogue_or_old_material_prompt(flow, monkeypatch):
    batch = await flow.service.create_batch(200)
    text = ORDER.replace("P-12", "FA25").replace("             0\n", "             8\n")
    await flow.service.add_page(200, batch.id, supplier_order_bytes(text), "заказ.pdf")
    record, = await IntakeProcessor(flow.service, flow.settings).process(200, batch.id)
    catalog = AsyncMock()
    read_aliases = flow.service.material_aliases
    aliases = AsyncMock(wraps=read_aliases)
    monkeypatch.setattr(flow.controller.material_clarification, "_catalog", catalog)
    monkeypatch.setattr(flow.service, "material_aliases", aliases)

    await flow.feed(message=flow.message("/draft " + record.id))
    assert len(flow.bot.outbox) == 1
    assert "FA258" in flow.bot.outbox[0].text and "50" in flow.bot.outbox[0].text
    catalog.assert_not_awaited()
    aliases.assert_not_awaited()

    # Simulate a question that an older bot could issue for this PDF.
    question = _next_question(200, flow.record, flow.catalog, {})
    question.draft, question.version = record.id, record.version
    await flow.controller.material_clarification._send_card(flow.message(""), question)
    await flow.click(flow.bot.outbox[-1])
    assert await flow.service.get_draft(200, record.id) == record
    assert not await read_aliases(["FA258"])
    catalog.assert_not_awaited()


async def test_confirmation_is_global_and_undo_survives_restart(flow):
    await flow.feed(message=flow.message("/draft " + flow.record.id))
    card = flow.bot.outbox[-1]
    assert card.text == ("№101 · Уточните материал\n\nВ заказе подрядчика: FA258\n\n"
                         "В справочнике 1С: Фильтр воздушный Chery/Exeed/Tenet - ASIN.FA2518")
    assert [r[0].text for r in card.reply_markup.inline_keyboard] == [
        "Подтвердить и запомнить", "Указать другой артикул", "Отложить заказ"]
    assert not await flow.service.material_aliases(["FA258"])
    await flow.click(card)
    saved = flow.bot.outbox[-1]
    assert saved.text == "Запомнил: FA258 → ASIN.FA2518"
    undo = saved.reply_markup.inline_keyboard[0][0]
    assert undo.text == "Отменить соответствие" and len(undo.callback_data.encode()) <= 64
    assert (await flow.service.material_aliases(["FA258"]))["FA258"].code == "C1"
    second = flow.record.content.model_copy(deep=True, update={"model": "Другая модель"})
    _, _, another = await stored_draft(flow.service, owner=300, content=second)
    before = len(flow.bot.outbox)
    await flow.feed(message=flow.message("/draft " + another.id, user=300))
    assert len(flow.bot.outbox) == before + 1
    original = await flow.service.get_draft(200, flow.record.id)
    assert original.content.materials[0].article == "FA258"
    changed = original.content.model_copy(update={"mileage": 120000})
    await flow.service.replace_draft(200, original.id, original.version, changed)
    # A fresh Telegram controller can operate a receipt from a previous process.
    restarted = MaterialClarification(flow.controller)
    query = CallbackQuery(id="restarted", chat_instance="chat", data=undo.callback_data, message=saved.as_(flow.bot),
                          from_user=User(id=200, is_bot=False, first_name="Сотрудник")).as_(flow.bot)
    await restarted._click(query)
    assert not await flow.service.material_aliases(["FA258"])
    assert flow.bot.outbox[-2].text == "Соответствие отменено." and flow.bot.outbox[-1].text == card.text


async def test_manual_reply_selects_exact_card_before_saving(flow):
    flow.catalog.items.append(CatalogItem(id="3", code="C3", name="Альтернативный фильтр", article="ALT123"))
    save_snapshot(flow.catalog, flow.settings.catalog_path)
    await flow.feed(message=flow.message("/draft " + flow.record.id))
    await flow.click(flow.bot.outbox[-1], row=1)
    prompt = flow.bot.outbox[-1]
    assert isinstance(flow.bot.calls[-1].reply_markup, ForceReply)
    restarted = MaterialClarification(flow.controller)
    prompt_filter = restarted._prompt_filter
    assert not await prompt_filter(flow.message("/help", prompt))
    assert not await prompt_filter(flow.message("ALT123", prompt, user=300))
    assert not await prompt_filter(flow.message("ALT123"))
    await flow.feed(message=flow.message("нет совпадений", prompt))
    next_prompt = flow.bot.outbox[-1]
    assert "не найден" in next_prompt.text and not await prompt_filter(flow.message("ALT123", prompt))
    reply = flow.message("ALT123", next_prompt).as_(flow.bot)
    await restarted._typed(reply, **await prompt_filter(reply))
    choices = flow.bot.outbox[-1]
    assert "Фильтр масляный" in choices.text and "Альтернативный фильтр" in choices.text
    assert not await flow.service.material_aliases(["FA258"])
    await flow.click(choices, row=1)
    assert (await flow.service.material_aliases(["FA258"]))["FA258"].code == "C3"


@pytest.mark.parametrize("multiple", [False, True])
async def test_partial_filter_article_is_offered_and_saved_only_on_button_click(flow, multiple):
    target = CatalogItem(id="309", name="Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE\tDFT425CF")
    second = CatalogItem(id="alternative", name="Другой фильтр", article="DFT425CV")
    snapshot = CatalogSnapshot(source_sha256="test", items=[target, second] if multiple else [target])
    save_snapshot(snapshot, flow.settings.catalog_path)
    row = MaterialProposal(name="Материал (DFT425)", article="DFT425", quantity=2, unit="шт")
    _, _, record = await stored_draft(flow.service, content=Draft(source_number="309", materials=[row]))
    # With a complete catalogue a partial article still requires a selection.
    question = _next_question(200, record, snapshot, {}, require_confirmation=False)
    assert [choice.article for choice in question.choices] == (["DFT425CF", "DFT425CV"] if multiple else ["DFT425CF"])
    await flow.feed(message=flow.message("/draft " + record.id))
    card = flow.bot.outbox[-1]
    assert "DFT425CF" in card.text and not await flow.service.material_aliases(["DFT425"])
    assert "Указать другой артикул" in [r[0].text for r in card.reply_markup.inline_keyboard]
    await flow.click(card, row=int(multiple))
    saved = await flow.service.material_aliases(["DFT425"])
    assert saved["DFT425"].article == ("DFT425CV" if multiple else "DFT425CF")
    assert _next_question(200, record, snapshot, saved) is None
    assert (await flow.service.get_draft(200, record.id)).content.materials[0].quantity == 2


async def test_old_draft_skips_exact_codes_and_prompts_if_another_card_has_the_same_code(flow):
    cabin = CatalogItem(id="1", name="Фильтр салонный - ASINFC2853")
    timing = CatalogItem(id="2", name="Комплект ГРМ - CONTINENTAL  CT1221K1")
    snapshot = CatalogSnapshot(source_sha256="test", items=[cabin, timing])
    save_snapshot(snapshot, flow.settings.catalog_path)
    draft = Draft(materials=[
        MaterialProposal(name="Материал (FC2853)", article="FC2853", quantity=1, unit="шт"),
        MaterialProposal(name=timing.name, article="CT 1221 K1", catalog_id=timing.id, candidates=[timing.id],
                         quantity=1, unit="шт"),
    ])
    _, _, old_record = await stored_draft(flow.service, content=draft)
    await flow.feed(message=flow.message("/draft " + old_record.id))
    assert len(flow.bot.outbox) == 1 and "Уточните материал" not in flow.bot.outbox[0].text
    assert "Фильтр салонный — ASINFC2853" in flow.bot.outbox[0].text and "CT 1221 K1" in flow.bot.outbox[0].text
    assert (await flow.service.get_draft(200, old_record.id)).content.materials[0].name == "Материал (FC2853)"
    assert not await flow.service.material_aliases(["FC2853", "CT 1221 K1"])

    second = CatalogItem(id="3", name="Салонный фильтр другого производителя", article="FC2853")
    snapshot.items.append(second)
    save_snapshot(snapshot, flow.settings.catalog_path)
    await flow.feed(message=flow.message("/draft " + old_record.id))
    question = flow.bot.outbox[-1].text
    assert "Уточните материал" in question and cabin.name in question and second.name in question
    assert not await flow.service.material_aliases(["FC2853"])


async def test_conflicting_catalog_field_is_visible_before_confirmation(flow):
    card = CatalogItem(id="wrong-code", name="Кронштейн для FC2853", article="BR1234")
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[card]), flow.settings.catalog_path)
    part = MaterialProposal(name="Материал (FC2853)", article="FC2853", quantity=1, unit="шт")
    _, _, record = await stored_draft(flow.service, content=Draft(materials=[part]))
    await flow.feed(message=flow.message("/draft " + record.id))
    question = flow.bot.outbox[-1]
    assert "В заказе подрядчика: FC2853" in question.text
    assert "В справочнике 1С: Кронштейн для FC2853 (BR1234)" in question.text
    assert not await flow.service.material_aliases(["FC2853"])


async def test_stale_and_foreign_buttons_cannot_confirm(flow):
    await flow.feed(message=flow.message("/draft " + flow.record.id))
    card = flow.bot.outbox[-1]
    await flow.click(card, user=300)
    assert not await flow.service.material_aliases(["FA258"])
    await flow.service.replace_draft(200, flow.record.id, flow.record.version, flow.record.content)
    await flow.click(card)
    assert not await flow.service.material_aliases(["FA258"])
    assert "изменён" in flow.bot.outbox[-1].text


async def test_missing_local_catalog_preserves_draft_card(flow):
    flow.settings.catalog_path = flow.settings.catalog_path.with_name("missing")
    await flow.feed(message=flow.message("/draft " + flow.record.id))
    assert len(flow.bot.outbox) == 1 and "Уточните материал" not in flow.bot.outbox[0].text


async def test_continues_with_next_unresolved_article_once(flow):
    material = flow.record.content.materials[0]
    content = flow.record.content.model_copy(deep=True, update={
        "materials": [material, material, material.model_copy(update={"article": "UNKNOWN789", "source_work": None})],
    })
    await flow.service.replace_draft(200, flow.record.id, flow.record.version, content)
    await flow.feed(message=flow.message("/draft " + flow.record.id))
    await flow.click(flow.bot.outbox[-1])
    assert flow.bot.outbox[-2].text.startswith("Запомнил: FA258")
    assert "В заказе подрядчика: UNKNOWN789" in flow.bot.outbox[-1].text
    assert [r[0].text for r in flow.bot.outbox[-1].reply_markup.inline_keyboard] == ["Указать другой артикул", "Отложить заказ"]


async def test_other_workers_can_read_existing_card_without_clarifying_it(flow):
    await flow.feed(message=flow.message("/draft " + flow.record.id, user=300))
    assert len(flow.bot.outbox) == 1
    assert "FA258" in flow.bot.outbox[0].text and "Уточните материал" not in flow.bot.outbox[0].text
