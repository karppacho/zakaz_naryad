from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Dispatcher, Router
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select
from test_material_clarification import ReplyBot
from test_service import service, stored_draft  # noqa: F401
from test_supplier_pdf import supplier_order_bytes

from zakaz.bot import BotController
from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, WorkLine
from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.order_preflight import (
    catalog_tag,
    confirm_work,
    require_confirmed_substitutions,
    resolve_works,
)
from zakaz.service import ConflictError, PermissionDenied
from zakaz.storage import AuditEvent
from zakaz.work_choices import is_part_substitution
from zakaz.work_clarification import WorkClarification


def source(name="Замена фильтра", price=1200):
    return Draft(source_number="107", mileage=12300, plate="М511ОО777", total=price, model="А",
                 works=[WorkLine(name=name, quantity=1, price=price, amount=price)])


async def install(svc, names, *, complete=True, version="a"):
    snapshot = CatalogSnapshot(source_sha256=version * 64, items=[
        CatalogItem(id=f"catalog-{version}-{i}", name=name, code=str(i)) for i, name in enumerate(names)])
    await CatalogStore(svc.sessions).replace("works", snapshot, expected_count=len(names) if complete else None)
    return snapshot


async def resolve(svc, record):
    async with svc.sessions() as session:
        return await resolve_works(session, record.content, record.id, record.version)


async def choose(svc, record, question, card, *, owner=200, remember=True):
    await confirm_work(svc, owner, record.id, record.version, question.index,
                       question.stamp, catalog_tag(card), remember=remember)


@pytest.mark.parametrize(("printed", "selected"), [
    ("замена кулак перед п", "ЗАМЕНА ПЕРЕДНЕГО РЫЧАГА"),
    ("замена тормозного скоба", "ЗАМЕНА ТОРМОЗНЫХ ДИСКОВ"),
])
async def test_explicit_work_choice_allows_substitution_only_in_this_draft(service, printed, selected):  # noqa: F811
    from zakaz.order_preflight_models import WorkNameSuggestion

    snapshot = await install(service, [selected])
    _, _, record = await stored_draft(service, content=source(printed))
    question = (await resolve(service, record)).pending
    assert question is not None
    with pytest.raises(ConflictError, match="из справочника"):
        await service.confirm_work_decisions(200, record.id, record.version, {0: (selected, False)})

    legacy_draft = record.content.model_copy(deep=True)
    legacy_draft.works[0].one_c_name = selected
    legacy_plan = prepare_fill(legacy_draft)
    async with service.sessions() as session:
        with pytest.raises(ConflictError):
            await require_confirmed_substitutions(session, record.content, record.id, record.version, legacy_plan)
    await choose(service, record, question, snapshot.items[0], remember=True)
    confirmed = await resolve(service, record)
    assert confirmed.pending is None
    assert confirmed.draft.works[0].one_c_name == selected
    async with service.sessions() as session:
        await require_confirmed_substitutions(session, record.content, record.id, record.version, legacy_plan)
        assert not (await session.scalars(select(WorkNameSuggestion))).all()

    _, _, duplicate = await stored_draft(service, content=source(printed))
    assert (await resolve(service, duplicate)).pending is not None
    content = record.content.model_copy(deep=True, update={"mileage": 19000})
    changed = await service.replace_draft(200, record.id, record.version, content)
    assert (await resolve(service, changed)).pending is None
    content.works[0].name += "."
    edited = await service.replace_draft(200, record.id, changed.version, content)
    assert (await resolve(service, edited)).pending is not None


async def test_an_automatic_rule_cannot_replace_the_named_part(service, tmp_path):  # noqa: F811
    printed, selected = "замена тормозного скоба", "ЗАМЕНА ТОРМОЗНЫХ ДИСКОВ"
    await install(service, [selected])
    _, _, record = await stored_draft(service, content=source(printed))
    rules = tmp_path / "works.csv"
    rules.write_text("формулировка;работа 1С;условие;режим;текст вопроса\n"
                     f"{printed};{selected};нет;авто;\n", encoding="utf-8")
    async with service.sessions() as session:
        result = await resolve_works(session, record.content, record.id, record.version, work_rules_path=rules)
    assert result.pending is not None
    assert [card.name for card in result.pending.choices] == [selected]
    assert result.draft.works[0].one_c_name is None


@pytest.mark.parametrize("stage", ["queued_legacy_plan", "changed_before_write", "manual_choice"])
async def test_prepare_begin_and_write_require_real_local_work_choice(service, stage):  # noqa: F811
    _, _, record = await stored_draft(service, content=source("замена тормозного скоба"))
    catalog = await install(service, ["ЗАМЕНА ТОРМОЗНЫХ ДИСКОВ"])
    if stage == "manual_choice":
        await choose(service, record, (await resolve(service, record)).pending, catalog.items[0])

    frozen = record.content.model_copy(deep=True)
    if stage != "changed_before_write":
        frozen.works[0].one_c_name = catalog.items[0].name
    payload = PLAN.dump_python(prepare_fill(frozen, test_save=True), mode="json")
    key = (200, record.id, record.version)
    await service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=payload)

    store = FillJobStore(service.sessions)
    job = await store.claim("worker")
    assert job is not None
    settings = service.settings.model_copy(update={
        "one_c_read_enabled": True, "one_c_fill_preview_enabled": True, "one_c_write_enabled": True,
    })
    controller = BotController(service, settings, one_c_reader=SimpleNamespace(preview_fill=AsyncMock()))
    try:
        if stage == "queued_legacy_plan":
            with pytest.raises(ConflictError):
                await controller._prepare_fill_job(job)
            assert not await store.begin(job, "worker")
        else:
            await controller._prepare_fill_job(job)
            assert await store.begin(job, "worker")
            frozen.works[0].one_c_name = catalog.items[0].name
            payload = PLAN.dump_python(prepare_fill(frozen, test_save=True), mode="json")
            assert await store.authorize_save(job, "worker", prepared_plan=payload) is (stage == "manual_choice")
        assert (await store.get(*key)).commit_started is (stage == "manual_choice")
    finally:
        await controller.close()


@pytest.mark.parametrize(("source_name", "chosen", "detected"), [
    ("замена скоба", "замена тормозных дисков", True),
    ("замена скобы суппорта", "замена тормозного диска", True),
    ("замена скобы суппорта", "замена тормозной скобы", False),
    ("замена скобы суппорта", "замена колёсных дисков", False),
    ("замена детали", "замена переднего рычага", False),
])
def test_substitution_only_distinguishes_explicit_known_components(source_name, chosen, detected):
    assert is_part_substitution(source_name, chosen) is detected


async def test_pdf_keeps_source_works_without_any_catalog_queries():
    draft = source()
    draft.ocr_engine = "pdf:demo_service"
    draft.source_contractor = 'ООО "УК ДЕМОСЕРВИС"'
    resolved = await resolve_works(None, draft, "example", 1)
    assert resolved.pending is None and resolved.draft == draft
    assert resolved.draft.works[0].one_c_name is None


async def test_stale_work_choice_button_cannot_write_to_a_pdf_order(service):  # noqa: F811
    batch = await service.create_batch(200)
    page = await service.add_page(200, batch.id, supplier_order_bytes(), "заказ.pdf")
    draft = source()
    draft.source_contractor = 'ООО "УК ДЕМОСЕРВИС"'
    record = await service.save_draft(200, batch.id, draft, [page.id])
    with pytest.raises(ConflictError, match="выбор авторабот не требуется"):
        await confirm_work(service, 200, record.id, record.version, 0, b"old", b"old", remember=True)
    assert (await service.get_draft(200, record.id)).content.works[0].one_c_name is None


async def test_stock_search_does_not_invent_card_or_infer_work(service):  # noqa: F811
    names = ["Замена заднего кулака", "Замена сайлентблока заднего кулака"]
    await install(service, names)
    content = source("(FG0401) САЙЛЕНТБЛОК заднего кулака")
    content.works[0].part_codes = ["FG0401"]
    content = enrich_draft(content, None)
    material, = content.materials
    assert not material.catalog_id and not material.candidates
    _, _, record = await stored_draft(service, content=content)
    result = await resolve(service, record)
    assert result.pending is not None
    assert result.draft.works[0].one_c_name is None


async def test_unique_full_catalog_and_missing_partial_catalog(service):  # noqa: F811
    _, _, record = await stored_draft(service, content=source("Замена салонного фильтра"))
    assert (await resolve(service, record)).catalog_missing
    await install(service, ["Замена салонного фильтра"], complete=False)
    question = (await resolve(service, record)).pending
    assert not question.complete and len(question.choices) == 1
    await install(service, ["Замена салонного фильтра"])
    resolved = await resolve(service, record)
    assert resolved.pending is None
    assert resolved.draft.works[0].one_c_name == "Замена салонного фильтра"
    assert record.content.works[0].one_c_name is None


@pytest.mark.parametrize("remember", [False, True])
async def test_exact_binding_survives_header_edit_and_respects_reuse_scope(service, remember):  # noqa: F811
    names = ["Замена воздушного фильтра", "Замена салонного фильтра"]
    snapshot = await install(service, names)
    _, _, record = await stored_draft(service, content=source())
    question = (await resolve(service, record)).pending
    assert [card.name for card in question.choices] == names
    with pytest.raises(PermissionDenied):
        await choose(service, record, question, snapshot.items[1], owner=300)
    await choose(service, record, question, snapshot.items[1], remember=remember)
    assert (await resolve(service, record)).draft.works[0].one_c_name == names[1]
    with pytest.raises(ConflictError):
        await choose(service, record, question, snapshot.items[0])
    _, _, second = await stored_draft(service, content=source(price=5000))
    other = await resolve(service, second)
    assert (other.pending is None) == remember
    assert other.draft.works[0].one_c_name == (names[1] if remember else None)
    assert other.draft.works[0].price == 5000 and not other.draft.works[0].included_in_other_work
    content = record.content.model_copy(deep=True, update={"mileage": 19000})
    changed = await service.replace_draft(200, record.id, record.version, content)
    with pytest.raises(ConflictError):
        await choose(service, record, question, snapshot.items[0])
    reused = await resolve(service, changed)
    assert reused.pending is None and reused.draft.works[0].one_c_name == names[1]
    edited = changed.content.model_copy(deep=True)
    edited.works[0].name = "Ремонт фильтра"
    newer = await service.replace_draft(200, record.id, changed.version, edited)
    assert (await resolve(service, newer)).pending is not None
    different = source()
    different.works[0].part_codes = ["ABC107"]
    _, _, third = await stored_draft(service, content=different)
    # One answer for another part list is not enough to answer for this part: ask, the answer first.
    assert (await resolve(service, third)).pending.suggested_ids == ({snapshot.items[1].id} if remember else set())


async def test_conflicting_remembered_targets_and_changed_catalog_require_choice(service):  # noqa: F811
    # Earlier versions allowed a worker to save multiple targets for the same source.
    from zakaz.order_preflight import context_key
    from zakaz.order_preflight_models import WorkNameSuggestion

    stock = await install(service, ["Замена воздушного фильтра", "Замена салонного фильтра"])
    _, _, record = await stored_draft(service, content=source())
    key = context_key(record.content, record.content.works[0])
    async with service.sessions.begin() as session:
        session.add_all([WorkNameSuggestion(context_key=key, target_key=str(i), name=item.name, code=item.code)
                         for i, item in enumerate(stock.items)])
    assert len((await resolve(service, record)).pending.suggested_ids) == 2
    await install(service, [stock.items[0].name], version="b")
    assert (await resolve(service, record)).pending is not None


async def test_legacy_suggestion_needs_own_confirmation_and_local_selection_wins(service):  # noqa: F811
    snapshot = await install(service, ["Замена воздушного фильтра", "Замена салонного фильтра"])
    _, _, local = await stored_draft(service, content=source())
    await choose(service, local, (await resolve(service, local)).pending, snapshot.items[1], remember=False)
    _, _, first = await stored_draft(service, content=source())
    await choose(service, first, (await resolve(service, first)).pending, snapshot.items[0])
    async with service.sessions.begin() as session:
        event = (await session.scalars(select(AuditEvent).where(
            AuditEvent.action == "work_catalog_selected", AuditEvent.object_id == first.id))).one()
        # The oldest releases recorded only the version and the line.
        event.details = {k: v for k, v in event.details.items() if k not in ("context_key", "meaning", "detail")}
    _, _, ours = await stored_draft(service, content=source())
    assert (await resolve(service, ours)).draft.works[0].one_c_name == snapshot.items[0].name
    assert (await resolve(service, local)).draft.works[0].one_c_name == snapshot.items[1].name
    _, _, theirs = await stored_draft(service, owner=300, content=source())
    assert (await resolve(service, theirs)).pending.suggested_ids == {snapshot.items[0].id}
    changed = first.content.model_copy(deep=True)
    changed.works[0].name = "Другая работа"
    changed_record = await service.replace_draft(200, first.id, first.version, changed)
    assert (await resolve(service, changed_record)).pending is not None
    assert (await resolve(service, ours)).draft.works[0].one_c_name == snapshot.items[0].name


@pytest.mark.parametrize(("suffix", "stock_article", "expected"), [
    ("", "", "ТО ДВС"), ("5050", "", "ТО ДВС"), (" 5050", "", "ТО ДВС"), ("9021", "", None),
    (" (4WD)", "", None), ("", "FA3000", "ТО ДВС"), ("5050", "FA3000", "ТО ДВС"),
])
async def test_service_filter_stock_labels_on_selected_cards(service, suffix, stock_article, expected):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+"])
    filters = CatalogSnapshot(source_sha256="c" * 64, items=[
        CatalogItem(id="oil-filter", name="Фильтр масляный Lada Granta - OF102M"),
        CatalogItem(id="air-filter", name="Фильтр воздушный Lada Granta - FA9598", article=stock_article),
    ])
    await CatalogStore(service.sessions).replace("materials", filters, expected_count=2)
    raw = source("ТО ДВС (OF-102M)(FA-9598)" + suffix)
    raw.works[0].part_codes = ["OF-102M", "FA-9598"]
    draft = enrich_draft(raw, filters)
    _, _, record = await stored_draft(service, content=draft)
    result = await resolve(service, record)
    assert result.draft.works[0].one_c_name == expected
    assert (result.pending is None) == bool(expected)
    assert result.draft.materials == record.content.materials
    assert result.draft.works[0].price == raw.works[0].price


async def test_photo_with_trailing_lar_resolves_engine_service_and_brake_work(service):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+", "Замена тормозных колодок"])
    filters = CatalogSnapshot(source_sha256="c" * 64, items=[
        CatalogItem(id="oil-filter", name="Фильтр масляный Lada Granta - OF102M"),
        CatalogItem(id="air-filter", name="Фильтр воздушный Lada Granta - FA2416"),
    ])
    await CatalogStore(service.sessions).replace("materials", filters, expected_count=2)
    raw = source("то двс (OF-102M)(FA2416) LAR", 800)
    raw.works[0].part_codes = ["OF-102M", "FA2416"]
    raw.works.append(WorkLine(name="Замена тормозных колодок", quantity=1, price=400, amount=400))
    raw.total += 400
    _, _, record = await stored_draft(service, content=enrich_draft(raw, filters))

    result = await resolve(service, record)

    assert result.pending is None
    assert [(work.one_c_name, work.price) for work in result.draft.works] == [
        ("ТО ДВС", 800), ("Замена тормозных колодок", 400),
    ]
    assert [row.article for row in result.draft.materials] == ["OF-102M", "FA2416"]


@pytest.mark.parametrize(("name", "automatic"), [
    ("то двс (BR.F.2.13)/(FA258)7777", True),
    ("ТО ДВС (BR.F.2.13)/(FA258)7777 / замена масла", False),
    ("ТО ДВС (BR.F.2.13)/(FA258) 7777 км", False),
    ("ТО ДВС (BR.F.2.13)/(4WD)(FA258)", False),
])
async def test_slash_between_only_engine_service_articles_is_a_separator(service, name, automatic):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+", "Замена масла"])
    filters = CatalogSnapshot(source_sha256="c" * 64, items=[
        CatalogItem(id="oil-filter", name="Фильтр масляный", article="BR.F.2.13"),
        CatalogItem(id="air-filter", name="Фильтр воздушный", article="FA258"),
    ])
    await CatalogStore(service.sessions).replace("materials", filters, expected_count=2)
    raw = source(name)
    raw.source_number = "311"
    raw.works[0].part_codes = ["BR.F.2.13", "FA258"]
    _, _, record = await stored_draft(service, content=enrich_draft(raw, filters))

    result = await resolve(service, record)

    work, = result.draft.works
    assert work.name == name
    if automatic:
        assert result.pending is None
        assert work.one_c_name == "ТО ДВС"
        assert work.part_codes == raw.works[0].part_codes
        assert [row.article for row in result.draft.materials] == work.part_codes
    else:
        assert work.one_c_name is None
        assert result.pending.reason == "Уточните действие по исходной строке."


async def test_old_engine_note_suggestion_keeps_its_owner_after_material_correction(service):  # noqa: F811
    snapshot = await install(service, ["Регламентное обслуживание двигателя"])
    raw = source("ТО ДВС (FA258)7777")
    raw.works[0].part_codes = ["FA258", "7777"]
    _, _, old = await stored_draft(service, content=raw)
    question = (await resolve(service, old)).pending
    await choose(service, old, question, snapshot.items[0], remember=True)

    fresh = raw.model_copy(deep=True)
    fresh.works[0].part_codes = ["FA258"]
    _, _, ours = await stored_draft(service, content=fresh)
    _, _, theirs = await stored_draft(service, owner=300, content=fresh)
    assert (await resolve(service, ours)).draft.works[0].one_c_name == snapshot.items[0].name
    assert (await resolve(service, theirs)).pending is not None


async def test_stale_catalog_and_undistinguishable_cards(service):  # noqa: F811
    _, _, record = await stored_draft(service, content=source())
    first = await install(service, ["Замена фильтра АКПП"])
    old = (await resolve(service, record)).pending
    second = await install(service, ["Замена фильтра", "Замена фильтра"], version="b")
    with pytest.raises(ConflictError):
        await choose(service, record, old, first.items[0])
    question = (await resolve(service, record)).pending
    with pytest.raises(ValueError, match="неразличимых"):
        await choose(service, record, question, second.items[0])
    assert (await resolve(service, record)).pending


async def test_search_and_selection_survive_reopening_telegram_handlers(service):  # noqa: F811
    from datetime import UTC, datetime

    _, _, record = await stored_draft(service, content=source())
    await install(service, ["Переустановка элемента салона"])
    settings = service.settings.model_copy(update={"one_c_read_enabled": True, "one_c_fill_preview_enabled": True})
    controller = BotController(service, settings, one_c_reader=SimpleNamespace(preview_fill=AsyncMock()))
    controller._show_draft = AsyncMock()
    bot = ReplyBot()
    agent = WorkClarification(controller)

    def dispatcher(handler):
        dp = Dispatcher()
        router = Router()
        handler.register(router)
        dp.include_router(router)
        return dp

    def message(text, reply=None):
        return Message(message_id=12, date=datetime.now(UTC), chat=Chat(id=200, type="private"),
                       from_user=User(id=200, is_bot=False, first_name="Сотрудник"),
                       text=text, reply_to_message=reply).as_(bot)

    async def click(dp, card, label):
        button = next(b for row in card.reply_markup.inline_keyboard for b in row if label in b.text)
        assert len(button.callback_data.encode()) <= 64
        await dp.feed_update(bot, Update(update_id=111, callback_query=CallbackQuery(
            id="q", chat_instance="test", message=card, from_user=message("").from_user, data=button.callback_data)))

    dp = dispatcher(agent)
    reopened = dispatcher(WorkClarification(controller))
    try:
        assert await agent.show(message(""), 200, record)
        await click(dp, bot.outbox[-1], "Найти другую")
        prompt = bot.outbox[-1]
        await reopened.feed_update(bot, Update(update_id=110, message=message("элемент", prompt)))
        await click(reopened, bot.outbox[-1], "Переустановка")
        await click(reopened, bot.outbox[-1], "Только для этого заказа")
        assert (await resolve(service, record)).draft.works[0].one_c_name == "Переустановка элемента салона"
        controller._show_draft.assert_awaited_once()
    finally:
        await dp.storage.close()
        await reopened.storage.close()
        await controller.close()
        await bot.session.close()
