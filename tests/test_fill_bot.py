"""Route /fill through Telegram with an isolated reader and synthetic draft cards."""

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    Update,
    User,
)
from test_bot_editing import RecordingBot, png_bytes, wait_fill_job, wait_for_reply
from test_one_c_bot import record
from test_supplier_pdf import supplier_order_bytes

from zakaz.bot import DENIED, PRIVATE_ONLY, BotController, draft_keyboard
from zakaz.catalog import CatalogItem, CatalogSnapshot, save_snapshot
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import WorkLine
from zakaz.fill_jobs import FillJobStore
from zakaz.intake import IntakeProcessor
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.one_c_worker import OneCReadError
from zakaz.service import DraftService


@pytest.fixture
async def flow(tmp_path, request):
    row = record()
    settings = Settings(
        _env_file=None, one_c_read_enabled=True, one_c_fill_preview_enabled=True,
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'jobs.db'}",
        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
        admin_id=1, initial_worker_ids="42",
    )
    persistence = DraftService(settings)
    await persistence.initialize()
    batch = await persistence.create_batch(42)
    scenario = getattr(request, "param", None)
    if scenario == "brake":
        row.content.total = row.content.works[0].amount
        row.content.works[0].name = "замена колодки (SP2279)"
        row.content.works[0].part_codes = ["SP2279"]
        row.content.materials[0].article = "SP2279"
        row.content.materials[0].name = "Колодки тормозные передние"
    if scenario == "supplier_pdf":
        await persistence.add_page(42, batch.id, supplier_order_bytes(), "заказ.pdf")
        saved, = await IntakeProcessor(persistence, settings).process(42, batch.id)
        row.content = saved.content
    else:
        page = await persistence.add_page(42, batch.id, png_bytes())
        saved = await persistence.save_draft(42, batch.id, row.content, [page.id])
    row.batch_id, row.id, row.version = saved.batch_id, saved.id, saved.version
    row.state = saved.state
    store = FillJobStore(persistence.sessions)
    access = SimpleNamespace(role="worker", owner_id=42)
    service = SimpleNamespace(
        sessions=persistence.sessions, settings=settings, work_suggester=None,
        material_aliases=AsyncMock(return_value={}),
        get_role=AsyncMock(side_effect=lambda _: access.role),
        get_draft=AsyncMock(return_value=row), get_batch=AsyncMock(return_value=access),
        review_draft=AsyncMock(wraps=persistence.review_draft),
    )
    result = SimpleNamespace(filled=("private-source-value",), pending=("private-source-value",))
    reader = SimpleNamespace(preview_fill=AsyncMock(return_value=result))
    controller = BotController(service, settings, one_c_reader=reader, fill_jobs=store)
    bot, dp = RecordingBot(), Dispatcher()
    dp.include_router(controller.router)
    now = datetime.now(UTC)
    chat = Chat(id=42, type="private")
    card = Message(message_id=1, date=now, chat=chat, from_user=User(id=bot.id, is_bot=True, first_name="Bot"),
                   text="Черновик", reply_markup=draft_keyboard(row))
    update_id = 0

    async def send(text="/fill", *, reply=card, sender=42, room=chat, message_id=20):
        nonlocal update_id
        update_id += 1
        message = Message(message_id=message_id, chat=room, date=now, text=text, reply_to_message=reply,
                          from_user=User(id=sender, is_bot=False, first_name="Тест"))
        await dp.feed_update(bot, Update(update_id=update_id, message=message))
        return [method.text for method in bot.calls if isinstance(method, SendMessage)]

    async def wait(*states):
        return await wait_fill_job(store, saved.id, saved.version, *states)

    async def click(data):
        nonlocal update_id
        update_id += 1
        button = InlineKeyboardButton(text="Проверка", callback_data=data)
        message = card.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[button]])})
        callback = CallbackQuery(id=str(update_id), from_user=User(id=42, is_bot=False, first_name="Тест"),
                                 chat_instance="test", data=data, message=message)
        await dp.feed_update(bot, Update(update_id=update_id, callback_query=callback))

    try:
        yield SimpleNamespace(row=row, access=access, service=service, settings=settings, result=result,
                              reader=reader, controller=controller, bot=bot, chat=chat, card=card, send=send,
                              store=store, wait=wait, click=click)
    finally:
        await controller.close()
        await dp.storage.close()
        await bot.session.close()
        await persistence.close()


@pytest.mark.parametrize("flow", ["supplier_pdf"], indirect=True)
async def test_supplier_pdf_requires_own_fill_profile_before_opening_browser(flow):
    flow.row.content.source_contractor = "Неизвестный подрядчик"
    messages = await flow.send()
    assert len(messages) == 1 and "контрагента" in messages[0]
    assert "Открываю" not in messages[0]
    flow.service.material_aliases.assert_not_awaited()
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("flow", ["supplier_pdf"], indirect=True)
async def test_fill_command_previews_supplier_pdf_header_without_looking_up_stock(flow):
    await flow.send()
    await flow.wait("done")
    plan, = flow.reader.preview_fill.await_args.args
    assert plan.supplier_pdf and plan.payable_total == 0
    assert plan.works == plan.materials == plan.supplier_materials == ()
    assert plan.header.operation == "Ремонт на своем СТО" and plan.header.station == "ДЕМОСЕРВИС"
    flow.service.material_aliases.assert_not_awaited()


async def test_fill_command_sends_confirmed_work_names_and_payable_amounts(flow):
    source = flow.row.content
    source.works = [
        WorkLine(name="Работа подрядчика", one_c_name="Оплачиваемая позиция",
                 price=700, amount=700, quantity=1),
        WorkLine(name="Сопутствующая операция", one_c_name="Включённая позиция",
                 included_in_other_work=True, price=300, amount=300, quantity=1),
    ]
    source.total = 1000
    await flow.send()
    await flow.wait("done")
    plan, = flow.reader.preview_fill.await_args.args
    assert [(row.name, row.price, row.amount) for row in plan.works] == [
        ("Оплачиваемая позиция", 700, 700), ("Включённая позиция", 0, 0),
    ]
    assert not any(row.exact_name for row in plan.works)
    assert plan.payable_total == 700
    assert source.total == 1000


@pytest.mark.parametrize("as_reply", [True, False])
async def test_owner_can_rehearse_current_version_and_open_result_card(flow, as_reply):
    if as_reply:
        messages = await flow.send()
    else:
        messages = await flow.send(f"/fill {flow.row.id} {flow.row.version}", reply=None)
    assert any("очеред" in text.lower() for text in messages)
    await flow.wait("done")
    assert "private-source-value" not in await wait_for_reply(flow.bot, "несохранённая форма")
    assert any(b.text == "Открыть заказ" and b.callback_data == f"done:{flow.row.id}"
               for call in flow.bot.calls if isinstance(getattr(call, "reply_markup", None), InlineKeyboardMarkup)
               for row in call.reply_markup.inline_keyboard for b in row)
    flow.reader.preview_fill.assert_awaited_once()
    plan = flow.reader.preview_fill.await_args.args[0]
    assert plan.header.plate == flow.row.content.plate


async def test_replayed_telegram_message_does_not_open_second_form(flow):
    await flow.send()
    first = await flow.wait("done")
    await flow.send()
    await flow.send(message_id=21)
    assert (await flow.wait("done")).attempt == first.attempt
    assert len(await flow.store.list_for_owner(42)) == 1
    flow.reader.preview_fill.assert_awaited_once()


async def test_fill_rechecks_old_draft_against_current_catalog_and_keeps_source_article(flow, tmp_path):
    code = "N21-1311120"
    draft = flow.row.content
    draft.works[0].part_codes = [code]
    material = draft.materials[0]
    material.name, material.article = f"Материал ({code})", code
    cap = CatalogItem(id="cap", name="Крышка расширительного бачка - T211311120")
    flow.settings.catalog_path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[cap]), flow.settings.catalog_path)
    before = draft.model_dump()
    await flow.send()
    await flow.wait("done")
    row, = flow.reader.preview_fill.await_args.args[0].materials
    assert (row.name, row.article, row.catalog_article) == (cap.name, code, "T211311120")
    assert draft.model_dump() == before


FRONT_WORK = "Замена передних тормозных колодок"
REAR_WORK = "Замена задних тормозных колодок"


async def install_brake_catalogs(flow, *work_names):
    catalogs = CatalogStore(flow.service.sessions)
    stock = CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="front", name="Колодки тормозные передние", article="SP2279"),
    ])
    works = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id=str(index), name=name) for index, name in enumerate(work_names)
    ])
    await catalogs.replace("materials", stock, expected_count=1)
    await catalogs.replace("works", works, expected_count=len(work_names))


@pytest.mark.parametrize("flow", ["brake"], indirect=True)
async def test_legacy_preview_uses_material_match_without_changing_the_source(flow):
    await install_brake_catalogs(flow, REAR_WORK, FRONT_WORK)
    source = flow.row.content.model_dump_json()

    await flow.send()
    await flow.wait("done")

    plan, = flow.reader.preview_fill.await_args.args
    assert [(row.name, row.price, row.exact_name) for row in plan.works] == [(FRONT_WORK, 100, True)]
    assert flow.row.content.model_dump_json() == source

    flow.row.content.works[0].name = REAR_WORK
    messages = await flow.send(message_id=21)
    assert not any("Какая работа указана на фото?" in text for text in messages)
    flow.reader.preview_fill.assert_awaited_once()


@pytest.mark.parametrize("flow", ["brake"], indirect=True)
@pytest.mark.parametrize("entry", ["command", "menu", "old_review"])
async def test_legacy_preview_asks_about_conflicting_work_before_queueing(flow, entry):
    await install_brake_catalogs(flow, REAR_WORK, FRONT_WORK)
    flow.row.content.works[0].name = REAR_WORK
    target = f"{flow.row.id}:{flow.row.version}"

    if entry == "command":
        await flow.send()
    else:
        await flow.click(f"{('dv:p' if entry == 'menu' else 'review')}:{target}")

    assert any("Какая работа указана на фото?" in call.text for call in flow.bot.calls
               if isinstance(call, (SendMessage, EditMessageText)))
    assert await flow.store.get(42, flow.row.id, flow.row.version) is None
    flow.service.review_draft.assert_not_awaited()
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("flow", ["brake"], indirect=True)
@pytest.mark.parametrize("retry_entry", ["command", "menu"])
async def test_worker_blocks_previously_queued_conflict_and_retry_prompts(flow, retry_entry):
    await install_brake_catalogs(flow, REAR_WORK, FRONT_WORK)
    await flow.store.enqueue(42, flow.row.id, flow.row.version)
    flow.row.content.works[0].name = REAR_WORK

    await flow.controller.start_fill_queue(flow.bot)

    job = await flow.wait("failed", "done")
    assert job.state == "failed" and "Уточните работу" in job.detail

    prior_calls = len(flow.bot.calls)
    if retry_entry == "command":
        await flow.send("/fill_retry")
    else:
        await flow.click(f"jrp:{job.draft_id}:{job.version}:{job.attempt}")

    assert any("Какая работа указана на фото?" in call.text for call in flow.bot.calls[prior_calls:]
               if isinstance(call, (SendMessage, EditMessageText)))
    unchanged_job = await flow.store.get(42, job.draft_id, job.version, mode="preview")
    assert (unchanged_job.attempt, unchanged_job.state) == (job.attempt, "failed")
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("flow", ["brake"], indirect=True)
async def test_frozen_plan_survives_new_conflicting_material_evidence(flow):
    flow.row.content.works[0].name = REAR_WORK
    flow.row.content.materials[0].name = "Колодки тормозные задние"
    approved = prepare_fill(flow.row.content)
    await flow.service.review_draft(42, flow.row.id, flow.row.version, enqueue_preview=True,
                                    prepared_plan=PLAN.dump_python(approved, mode="json"))
    await install_brake_catalogs(flow, REAR_WORK, FRONT_WORK)

    await flow.send()
    await flow.wait("done")

    flow.reader.preview_fill.assert_awaited_once_with(approved)


async def test_fill_shows_checks_from_the_verified_form(flow):
    from zakaz.one_c_fill_form import FillResult

    checks = tuple(f"Материал {i} — требуется проверить количество" for i in range(1, 11))
    flow.reader.preview_fill.return_value = FillResult(("Пробег",), checks)
    await flow.send()
    await flow.wait("done")
    message = await wait_for_reply(flow.bot, checks[0])
    assert checks[7] in message
    assert checks[8] not in message and "Ещё замечаний: 2" in message


@pytest.mark.parametrize("invalid", ["other_bot", "other_room", "user", "forwarded", "missing", "ambiguous"])
async def test_reply_must_identify_one_draft_on_this_bots_original_card(flow, invalid):
    card = flow.card
    if invalid == "other_room":
        card = card.model_copy(update={"chat": Chat(id=43, type="private")})
    elif invalid in {"other_bot", "user"}:
        card = card.model_copy(update={"from_user": User(id=43, is_bot=invalid == "other_bot", first_name="Тест")})
    elif invalid == "forwarded":
        from aiogram.types import MessageOriginHiddenUser

        origin = MessageOriginHiddenUser(date=card.date, sender_user_name="Тест")
        card = card.model_copy(update={"forward_origin": origin})
    else:
        markup = None
        if invalid == "ambiguous":
            b = InlineKeyboardButton(text="A", callback_data=f"review:{flow.row.id}:{flow.row.version}")
            markup = InlineKeyboardMarkup(inline_keyboard=[[b, b]])
        card = card.model_copy(update={"reply_markup": markup})
    assert "Откройте нужную карточку" in (await flow.send(reply=card))[0]
    flow.reader.preview_fill.assert_not_awaited()
    flow.service.get_draft.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["admin", "other_owner", "stale", "group", "other_chat"])
async def test_fill_validates_recipient_role_ownership_and_version(flow, invalid):
    if invalid == "admin":
        flow.access.role = "admin"
    elif invalid == "other_owner":
        flow.access.owner_id = 43
    elif invalid == "stale":
        flow.row.version = 4
    room = {"group": Chat(id=-1, type="group"), "other_chat": Chat(id=43, type="private")}.get(invalid, flow.chat)
    messages = await flow.send(room=room)
    if invalid == "other_chat":
        assert not messages
    elif invalid == "group":
        assert messages == [PRIVATE_ONLY]
    elif invalid == "stale":
        assert "Черновик уже изменён" in messages[0]
    else:
        assert messages == [DENIED]
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("disabled", ["flag", "reader", "connection"])
async def test_off_by_default_and_unavailable_mode_does_not_consult_draft(flow, monkeypatch, disabled):
    monkeypatch.delenv("ZAKAZ_ONE_C_FILL_PREVIEW_ENABLED", raising=False)
    assert not Settings(_env_file=None).one_c_fill_preview_enabled
    if disabled == "flag":
        flow.settings.one_c_fill_preview_enabled = False
    elif disabled == "reader":
        flow.controller.one_c_reader = None
    else:
        flow.settings.one_c_read_enabled = False
    assert "выключено" in (await flow.send())[0]
    flow.service.get_draft.assert_not_awaited()
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("change", ["revoked", "transferred", "updated"])
async def test_fill_rechecks_access_and_version_after_preparing_the_plan(flow, change):
    async def load_aliases(_articles):
        if change == "revoked":
            flow.access.role = None
        elif change == "transferred":
            flow.access.owner_id = 43
        else:
            flow.row.version += 1
        return {}

    flow.service.material_aliases.side_effect = load_aliases
    await flow.send()
    await flow.wait("failed")
    flow.reader.preview_fill.assert_not_awaited()


@pytest.mark.parametrize("change", ["revoked", "transferred", "updated", "revoked_after_browser_error"])
async def test_fill_rechecks_access_and_version_before_result(flow, change):
    calls_before_role_change = []

    async def during(plan):
        calls_before_role_change.extend(flow.bot.calls)
        if change.startswith("revoked"):
            flow.access.role = None
        elif change == "transferred":
            flow.access.owner_id = 43
        else:
            flow.row.version = 4
        if change.endswith("browser_error"):
            raise OneCReadError("Временная ошибка теста")
        return flow.result

    flow.reader.preview_fill.side_effect = during
    await flow.send()
    await flow.wait("done", "failed", "uncertain")
    async with asyncio.timeout(8):
        while await flow.store.pending_notices():
            await asyncio.sleep(0.02)
    flow.reader.preview_fill.assert_awaited_once()
    messages = [call.text for call in flow.bot.calls[len(calls_before_role_change):]
                if isinstance(call, (EditMessageText, SendMessage))]
    assert not any("Заполнено полей" in text or "ошибка теста" in text for text in messages)
    if change.startswith("revoked"):
        assert not messages
