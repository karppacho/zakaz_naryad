from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message
from test_bot_editing import editing, png_bytes, prepared_card, preview, review_button  # noqa: F401
from test_supplier_pdf import ORDER, supplier_order_bytes

from zakaz.bot import draft_keyboard
from zakaz.bot_editing import DraftEdit
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft
from zakaz.draft_card import summary_pages
from zakaz.engine_due_drivematics import _history as drivematics_history
from zakaz.fill_preflight import PLAN, encode_card, prepare_order
from zakaz.fleet_store import HistoryStore
from zakaz.intake import IntakeProcessor
from zakaz.maintenance_review import _index_orders
from zakaz.maintenance_source import load_mileage_readings
from zakaz.oil_store import OilSpec
from zakaz.one_c_fill import FillWork, prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError
from zakaz.order_chat import PDF_MILEAGE_NOTICE
from zakaz.order_preflight import WorkQuestion
from zakaz.order_vehicle_photo import photo_mileage_before
from zakaz.service import ReviewError
from zakaz.service_oils import apply_oil_answer
from zakaz.storage import FillJobRow, FleetVehicleRow
from zakaz.work_clarification import _button


@pytest.mark.parametrize("printed", ["", "0", "1", "900", "1000"])
async def test_supplier_pdf_estimates_invalid_mileage_once(editing, preview, monkeypatch, printed):  # noqa: F811
    plate, vin = "А001АА777", "X0000000000000001"
    async with editing.service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="Тестовая модель"))
    await HistoryStore(editing.service.sessions).save_history(plate, (
        OrderCandidate("previous", "31.12.2025 09:00:00", plate, mileage=950, vin=vin),
        OrderCandidate("placeholder", "31.12.2025 12:00:00", plate, mileage=1, vin=vin),
        OrderCandidate("same-day", "01.01.2026 15:00:00", plate, mileage=2000, vin=vin),
        OrderCandidate("other-vehicle", "31.12.2025 21:00:00", plate, mileage=3000, vin="X0000000000000002"),
    ))
    monkeypatch.setattr(editing.controller, "start_fill_queue", AsyncMock())
    monkeypatch.setattr(editing.controller.fill_status_messages, "receipt", AsyncMock(return_value=editing.card))
    editing.controller.settings.auto_submit = True
    editing.controller.settings.one_c_write_enabled = True
    batch = await editing.service.create_batch(42)
    pdf = supplier_order_bytes(ORDER.replace("1000 км", f"{printed} км"))
    await editing.service.add_page(42, batch.id, pdf, "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    actual = int(printed or 0) or None
    expected = 1000 if actual == 1000 else 10950
    assert record.content.mileage == expected
    assert record.content.photo_mileage_basis.order_number == "previous"
    assert not [issue for issue in validate_draft(record.content) if issue.field == "mileage"]
    assert await editing.controller.prepared_cards.auto_submit(editing.card, 42, record)
    store = editing.controller._fill_store()
    job = await store.get(42, record.id, record.version, mode="test_save")
    assert job.state == "queued" and job.prepared_plan["header"]["mileage"] == expected
    if expected == 1000:
        assert job.prepared_plan["pdf_mileage_adjustment"] is None
    else:
        assert job.prepared_plan["pdf_mileage_adjustment"]["source_mileage"] == actual
        refreshed = await editing.service.get_draft(42, record.id)
        assert refreshed.content.mileage == expected


async def test_supplier_pdf_keeps_missing_basis_for_review(editing, preview):  # noqa: F811
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("1000 км", "1 км")), "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    assert record.content.mileage == 1 and record.content.pdf_mileage_adjustment is None
    assert "mileage_unverified" in {issue.code for issue in validate_draft(record.content)}


async def test_adjusted_receipt_marks_entire_notice_bold(editing):  # noqa: F811
    ctrl = editing.controller
    record = editing.record
    store = ctrl._fill_store()
    job = await store.enqueue(42, record.id, record.version)
    # The receipt resolves the latest attempt from the queue, not the callback's copy.
    async with store.sessions.begin() as session:
        row = await session.get(FillJobRow, job.row_id)
        row.state = "done"
        row.prepared_plan = {"pdf_mileage_adjustment": {"source_mileage": 1}}
    await ctrl.fill_status_messages.receipt(editing.card.as_(editing.bot), job, record)
    method, _ = editing.bot.responses[-1]
    encoded = method.text.encode("utf-16-le")
    bold_fragments = [encoded[item.offset * 2:(item.offset + item.length) * 2].decode("utf-16-le")
                      for item in method.entities if item.type == "bold"]
    assert PDF_MILEAGE_NOTICE in bold_fragments



@pytest.mark.parametrize("confirmed", [True, False])
async def test_adjusted_order_is_not_a_new_mileage_reference(editing, confirmed):  # noqa: F811
    plate, vin = "А001АА777", "X0000000000000001"
    async with editing.service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="Тестовая модель"))
    history = HistoryStore(editing.service.sessions)
    previous = OrderCandidate("previous", "31.12.2025", plate, mileage=950, vin=vin)
    await history.save_history(plate, (previous,))
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(ORDER.replace("1000 км", "1 км")), "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    prepared = await prepare_order(editing.service, record, 42, test_save=True)
    args = (42, record.id, record.version)
    await editing.service.review_draft(*args, enqueue_preview=True, test_save=True,
                                       prepared_plan=PLAN.dump_python(prepared.plan, mode="json"))
    store = editing.controller._fill_store()
    job = await store.claim("pdf-worker")
    assert await store.begin(job, "pdf-worker") and await store.authorize_save(job, "pdf-worker")
    number = "26120880099"
    assert await store.finish(job, "pdf-worker", "done" if confirmed else "uncertain", "",
                              saved_number=number if confirmed else None)
    day = prepared.plan.header.date
    registered = OrderCandidate(number, day.strftime("%d.%m.%Y"), plate, mileage=10950, vin=vin)
    await history.save_history(plate, (previous, registered))
    async with editing.service.sessions() as session:
        basis = await photo_mileage_before(session, plate, vin, "1", day + timedelta(days=1))
    assert basis.order_number == previous.number
    now = datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc)
    measured = await load_mileage_readings(editing.service.sessions, plates={plate}, now=now)
    assert [reading.mileage for reading in measured[plate].readings] == [950]
    review, _ = await _index_orders(editing.service.sessions, plates={plate})
    assert [entry.order.number for entry in review[plate]] == [previous.number]
    _, drivematics, _ = await drivematics_history(editing.service.sessions, [SimpleNamespace(vin=vin, number=plate)], now)
    assert [entry.observation.number for entry in drivematics[plate]] == [previous.number]


@pytest.mark.parametrize("stage", ["review", "begin", "save"])
async def test_pdf_rechecks_new_history_before_recording(editing, stage):  # noqa: F811
    plate, vin = "А001АА777", "X0000000000000001"
    async with editing.service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="Тестовая модель"))
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(), "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    prepared = await prepare_order(editing.service, record, 42, test_save=True)
    args = (42, record.id, record.version)
    plan = PLAN.dump_python(prepared.plan, mode="json")
    store = editing.controller._fill_store()
    job = None
    if stage != "review":
        await editing.service.review_draft(*args, enqueue_preview=True, test_save=True, prepared_plan=plan)
        job = await store.claim("pdf-worker")
        assert job is not None
        if stage == "save":
            assert await store.begin(job, "pdf-worker")
    await HistoryStore(editing.service.sessions).save_history(plate, (
        OrderCandidate("new-history", "31.12.2025", plate, mileage=1500, vin=vin),
    ))
    if stage == "review":
        with pytest.raises(ReviewError, match="1 500"):
            await editing.service.review_draft(*args, enqueue_preview=True, test_save=True, prepared_plan=plan)
        assert await store.get(*args) is None
    elif stage == "begin":
        assert not await store.begin(job, "pdf-worker")
        current = await store.get(*args)
        assert current.state == "failed" and "1 500" in current.detail and not current.commit_started
    else:
        assert not await store.authorize_save(job, "pdf-worker")
        assert not (await store.get(*args)).commit_started


async def test_supplier_pdf_submits_header_only_and_preserves_printed_amounts(editing, preview, monkeypatch):  # noqa: F811
    monkeypatch.setattr(editing.controller, "start_fill_queue", AsyncMock())
    editing.controller.settings.one_c_write_enabled = True
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(), "заказ.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    draft = record.content
    card = await prepared_card(editing, record)
    assert "Проверьте данные по PDF." in card.text
    assert "Итого по PDF: 235 ₽ · В 1С: 0 ₽" in " ".join(card.text.split())
    assert "СТО «ДЕМОСЕРВИС»" in card.text and "Материалы подрядчика" in card.text
    assert "Работа один" in card.text and "Жидкость специальная" in card.text
    previous_work = _button("Найти другую работу", "s", record, WorkQuestion(0, "Работа один", None, False, [], set()))
    old_prompt = card.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[previous_work]])})
    old_lookup = AsyncMock(side_effect=AssertionError("PDF does not require catalog matching"))
    monkeypatch.setattr(editing.controller.work_clarification, "_resolve", old_lookup)
    await editing.callback(previous_work.callback_data, message=old_prompt)
    old_lookup.assert_not_awaited()
    assert "Откройте актуальную версию" in editing.bot.responses[-1][1].text
    legacy = editing.card.model_copy(update={"reply_markup": draft_keyboard(record)})
    await editing.callback(review_button(legacy), message=legacy)
    assert await editing.controller._fill_store().get(42, record.id, record.version, mode="preview") is None
    token = review_button(card)
    await editing.callback(token, message=card)
    job = await editing.controller._fill_store().get(42, record.id, record.version, mode="test_save")
    assert job and job.state == "queued"
    plan = await editing.controller._prepare_fill_job(job)
    assert plan.supplier_pdf and plan.works == plan.materials == plan.supplier_materials == ()
    assert plan.payable_total == 0 and plan.header.station == "ДЕМОСЕРВИС"
    assert plan.header.operation == "Ремонт на своем СТО" and not plan.header.contractor
    saved = (await editing.service.get_draft(42, record.id)).content
    assert saved.works == draft.works and saved.materials == draft.materials and saved.total == 235

    with pytest.raises(OneCReadError, match="подтвердить"):
        await editing.controller._prepare_fill_job(replace(job, prepared_plan=None))
    old_work = FillWork(0, draft.works[0].name, None, draft.works[0].quantity, draft.works[0].price, draft.works[0].amount)
    for stale in (replace(plan, payable_total=draft.total), replace(plan, works=(old_work,)),
                  replace(plan, header=replace(plan.header, operation="Ремонт на стороннем СТО"))):
        old_job = replace(job, prepared_plan=PLAN.dump_python(stale, mode="json"))
        with pytest.raises(OneCReadError):
            await editing.controller._prepare_fill_job(old_job)


@pytest.mark.parametrize("state", ["queued", "failed", "done", "uncertain"])
async def test_existing_pdf_job_requires_fresh_confirmation_before_replacing_old_plan(editing, preview, monkeypatch, state):  # noqa: F811
    monkeypatch.setattr(editing.controller, "start_fill_queue", AsyncMock())
    editing.controller.settings.one_c_write_enabled = True
    batch = await editing.service.create_batch(42)
    await editing.service.add_page(42, batch.id, supplier_order_bytes(), "старый.pdf")
    record, = await IntakeProcessor(editing.service, editing.controller.settings).process(42, batch.id)
    plan = prepare_fill(record.content, test_save=True)
    old_plan = replace(plan, payable_total=record.content.total, header=replace(plan.header, station=None))
    store = editing.controller._fill_store()
    await editing.service.review_draft(42, record.id, record.version, enqueue_preview=True, test_save=True,
                                       prepared_plan=PLAN.dump_python(plan, mode="json"))
    job = await store.get(42, record.id, record.version, mode="test_save")
    async with editing.service.sessions.begin() as session:
        row = await session.get(FillJobRow, job.row_id)
        row.prepared_plan = PLAN.dump_python(old_plan, mode="json")
        row.state = state
        if state in {"done", "uncertain"}:
            row.save_key = "source-already-sent"
    old_token = encode_card(record.id, record.version, old_plan, True)
    old_button = InlineKeyboardButton(text="✅ Передать в 1С", callback_data=old_token)
    old_card = editing.card.model_copy(update={"reply_markup": InlineKeyboardMarkup(inline_keyboard=[[old_button]])})
    await editing.callback(old_token, message=old_card)
    stored = await store.get(42, record.id, record.version, mode="test_save")
    assert stored.state == state and stored.prepared_plan == PLAN.dump_python(old_plan, mode="json")
    current = await prepared_card(editing, record)
    if state in {"done", "uncertain"}:
        assert all(b.text != "✅ Передать в 1С" for row in current.reply_markup.inline_keyboard for b in row)
        return
    assert "В 1С: 0 ₽" in " ".join(current.text.split())
    await editing.callback(review_button(current), message=current)
    fresh = await store.get(42, record.id, record.version, mode="test_save")
    assert fresh.state == "queued" and fresh.row_id == stored.row_id and fresh.attempt >= stored.attempt
    assert (await editing.controller._prepare_fill_job(fresh)).payable_total == 0


@pytest.mark.parametrize("printed_total", [62000, 56000, 57000])
async def test_editing_performed_work_submits_only_the_remaining_rows(editing, preview, monkeypatch, printed_total):  # noqa: F811
    monkeypatch.setattr(editing.controller, "start_fill_queue", AsyncMock())
    editing.controller.settings.one_c_write_enabled = True
    catalogs = CatalogStore(editing.service.sessions)
    works = [CatalogItem(id="repair", name="Ремонт"), CatalogItem(id="thermostat", name="Замена термостата")]
    materials = [CatalogItem(id="filter", name="Фильтр", article="FILTER-1"),
                 CatalogItem(id="cover", name="Крышка", article="COVER-2")]
    for kind, items, sha in [("works", works, "a"), ("materials", materials, "b")]:
        await catalogs.replace(kind, CatalogSnapshot(source_sha256=sha * 64, items=items), expected_count=2)
    draft = Draft(source_number="101", plate="М123ВС77", mileage=123456, total=printed_total, ocr_engine="gemini",
                  works=[WorkLine(name=work.name, quantity=1, price=cost, amount=cost, part_codes=[part.article])
                         for work, cost, part in zip(works, (56000, 6000), materials, strict=True)],
                  materials=[MaterialProposal(name=part.name, article=part.article, unit="шт", quantity=3 if index == 0 else 1,
                                              source_work=index) for index, part in enumerate(materials)])
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes())
    original = await editing.service.save_draft(42, batch.id, draft, [page.id])
    card = await prepared_card(editing, original)
    original_card = card

    async def press(message, label):
        buttons = {button.text: button.callback_data for row in message.reply_markup.inline_keyboard for button in row}
        assert label in buttons, message.text
        await editing.callback(buttons[label], message=message)
        return next(response for _, response in reversed(editing.bot.responses) if isinstance(response, Message))

    async def mark_performed(card, answer):
        for label in ("✏️ Исправить", "Работы", "2. Замена термостата", "Выполнена?", answer):
            card = await press(card, label)
        return card

    card = await mark_performed(card, "Нет")
    updated = await editing.service.get_draft(42, original.id)
    assert updated.version == original.version + 1 and updated.reviewed_version is None
    assert not updated.content.works[1].performed and updated.content.total == printed_total
    store = editing.controller._fill_store()
    if printed_total == 62000:
        await editing.callback(review_button(original_card), message=original_card)
    assert await store.get(42, original.id, original.version, mode="test_save") is None
    assert await store.get(42, original.id, updated.version, mode="test_save") is None
    if printed_total == 57000:
        assert "Итог не совпадает" in card.text
        assert "✅ Передать в 1С" not in [b.text for row in card.reply_markup.inline_keyboard for b in row]
        return
    if printed_total == 62000:
        text = " ".join(card.text.split())
        assert "Итого: 62 000 ₽" in text and "К внесению 56 000 ₽" in text
        restored_card = await mark_performed(card, "Да")
        restored = await editing.service.get_draft(42, original.id)
        assert restored.content.works[1].performed and restored.content.payable_total == printed_total
        # Restoring the work recreates its material, not proof of the quantity consumed.
        assert [(i.field, i.code) for i in validate_draft(restored.content)] == [
            ("materials.1", "material_quantity_review"),
        ]
        assert not any(b.text == "✅ Передать в 1С" for row in restored_card.reply_markup.inline_keyboard for b in row)
        for label in ("✏️ Исправить", "Материалы", "2. Крышка", "Расход"):
            restored_card = await press(restored_card, label)
        await editing.text("1", reply_to=editing.bot.last_prompt())
        restored = await editing.service.get_draft(42, original.id)
        assert restored.content.materials[1].quantity == 1
        restored_card = next(response for _, response in reversed(editing.bot.responses) if isinstance(response, Message))
        assert review_button(restored_card)
        card = await mark_performed(restored_card, "Нет")
        updated = await editing.service.get_draft(42, original.id)
    await press(card, "✅ Передать в 1С")
    job = await store.get(42, original.id, updated.version, mode="test_save")
    assert job is not None and job.state == "queued"
    frozen = await editing.controller._prepare_fill_job(job)
    assert [(line.name, line.amount) for line in frozen.works] == [("Ремонт", 56000)]
    assert [(line.catalog_article, line.quantity) for line in frozen.materials] == [("FILTER-1", 3)]
    assert frozen.payable_total == 56000
    event = next(e for e in await editing.service.audit_events(42, original.id) if e["action"] == "draft_changed")
    assert int(event["details"]["before"]["total"]) == printed_total


@pytest.mark.parametrize("other_material_first", [False, True])
async def test_material_choice_resolves_the_work_without_a_second_question(editing, preview, other_material_first):  # noqa: F811
    store = CatalogStore(editing.service.sessions)
    rear = "ЗАМЕНА КОЛОДОК ЗАДНИЕ К-Т"
    front = "ЗАМЕНА ПЕРЕДНИХ КОЛОДОК К-Т"
    for kind, sha, items in [
        ("works", "a", [CatalogItem(id="wr", name=rear), CatalogItem(id="wf", name=front)]),
        ("materials", "b", [CatalogItem(id="mr", name="Колодки задние", article="BP100", code="11"),
                            CatalogItem(id="mf", name="Колодки передние", article="BP100", code="12")]),
    ]:
        await store.replace(kind, CatalogSnapshot(source_sha256=sha * 64, items=items), expected_count=len(items))
    draft = Draft(plate="А123ВС797", mileage=12000, total=800,
                  works=[WorkLine(name="замена колодки (BP100)", part_codes=["BP100"], quantity=1, price=800, amount=800)],
                  materials=[MaterialProposal(name="Материал (BP100)", article="BP100", source_work=0,
                                              quantity=1, unit="шт")])
    if other_material_first:
        draft.materials.insert(0, MaterialProposal(name="Материал (X999)", article="X999", quantity=1, unit="шт"))
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes())
    record = await editing.service.save_draft(42, batch.id, draft, [page.id])
    prompt = await prepared_card(editing, record)
    button, = [b for row in prompt.reply_markup.inline_keyboard for b in row if "Колодки задние" in b.text]
    assert button.callback_data.startswith("ma:")
    await editing.callback(button.callback_data, message=prompt)
    result = editing.bot.responses[-1][1]
    if other_material_first:
        assert "X999" in result.text
        prepared = await prepare_order(editing.service, record, 42, test_save=False)
        assert prepared.works.pending is None and prepared.plan.works[0].name == rear
        return
    assert rear.casefold() in result.text.casefold()
    assert "замена колодки (BP100)" in result.text
    assert review_button(result)


def test_price_included_in_another_work_shows_source_and_payable_amounts():
    draft = Draft(total=7000, works=[
        WorkLine(name="Ремонт", quantity=1, price=6000, amount=6000),
        WorkLine(name="Замена ремня", one_c_name="ЗАМЕНА РЕМНЯ", quantity=1, price=1000, amount=1000,
                 included_in_other_work=True),
    ])
    plan = prepare_fill(draft, test_save=True)
    text, = summary_pages(plan, draft, test_save=True)
    text = text.replace("\u202f", " ").replace("\u00a0", " ")
    assert "Итого: 7 000 ₽ · К внесению 6 000 ₽" in text
    assert "Замена ремня — 1 000 ₽ · включена в другую работу · к внесению 0 ₽" in text


async def test_compact_card_shows_source_and_actual_choice_before_save(editing, preview):  # noqa: F811
    source_works = [
        "замена термостат крышка", "замена натяжитель ролик (CM5807)", "замена римен (6PK1810)",
        "крышка бочока (N21-1311120)", "ремонт гбц", "то двс (FA258)",
    ]
    parts = [
        ("Натяжитель", "CM5807"), ("Ремень", "6PK1810"), ("Крышка", "N21-1311120"),
        ("Фильтр масляный", "BR.F.2.13"), ("Фильтр салонный", "9.7.38."), ("Фильтр воздушный", "FA258"),
    ]
    draft = Draft(
        source_number="302", source_date=date(2026, 6, 12), plate="О512ОВ797", model="Exeed LX",
        mileage=128400, total=35000, review_notes=["Распознано Gemini; сверьте данные по фото"],
        works=[WorkLine(name=name, quantity=1, price=price, amount=price)
               for name, price in zip(source_works, (0, 0, 0, 0, 35000, 0), strict=True)],
        materials=[MaterialProposal(name=name, article=code, quantity=1, unit="шт", source_work=work_index)
                   for (name, code), work_index in zip(parts, (1, 2, 3, 5, 5, 5), strict=True)],
    )
    catalog = CatalogStore(editing.service.sessions)
    engine_repair = CatalogItem(id="engine", name="РЕМОНТ ДВС")
    oil = OilSpec("Масло моторное 5W-30", Decimal("4"))
    apply_oil_answer(draft, "engine", oil)
    await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[engine_repair]), expected_count=1)
    materials = [CatalogItem(id=code, name=name, article=code) for name, code in parts]
    materials.append(CatalogItem(id="motor-oil", name=oil.name))
    await catalog.replace("materials", CatalogSnapshot(source_sha256="b" * 64, items=materials), expected_count=7)
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes())
    record = await editing.service.save_draft(42, batch.id, draft, [page.id])
    # "ремонт гбц" is a rule of the works table: РЕМОНТ ДВС is chosen without a question.
    editing.controller.settings.one_c_write_enabled = True

    card = await prepared_card(editing, record)
    method = editing.bot.calls[-1]
    text = card.text.replace("\u202f", " ").replace("\xa0", " ")
    assert text.startswith("Заказ-наряд №302 · 12.06.2026")
    assert "О512ОВ797 · Exeed LX" in text and "Пробег: 128 400 км" in text and "Итого: 35 000 ₽" in text
    assert all(name.casefold() in text.casefold() for name in source_works)
    assert "ремонт двс" in text.casefold() and "РЕМОНТ ДВС" not in text and "РЕМОНТ ГБЦ" not in text
    assert text.count("— 0 ₽") == 5 and "×" not in text and "Распознано Gemini" not in text
    assert all(name in text and code in text for name, code in parts)
    assert text.count("1 шт") == 6
    assert oil.name in text and "4 л" in text
    assert "в 1С не отправлен" in text and "тестовая запись без проведения" in text.lower()
    titles = {entity.extract_from(card.text).rstrip(":") for entity in method.entities if entity.type == "bold"}
    assert "Работы" in titles and "Материалы" in titles and card.text.splitlines()[0] in titles
    assert any(title.startswith("Итого") for title in titles)
    assert [b.text for row in card.reply_markup.inline_keyboard for b in row] == [
        "✅ Передать в 1С", "✏️ Исправить",
    ]
    assert review_button(card).startswith("ps:")


async def test_reimport_requires_fresh_card_and_queued_version_keeps_exact_selection(editing, preview, monkeypatch):  # noqa: F811
    runner = AsyncMock()
    monkeypatch.setattr(editing.controller, "start_fill_queue", runner)
    record = editing.record
    store = editing.controller._fill_store()
    catalogs = CatalogStore(editing.service.sessions)
    card = await prepared_card(editing, record)
    assert "Фильтр" in card.text and "100 ₽" in card.text.replace("\xa0", " ")
    initial = review_button(card)

    async def replace_filter(label, revision):
        item = CatalogItem(id="filter2", name=label, article="FILTER-1")
        await catalogs.replace("materials", CatalogSnapshot(source_sha256=revision * 64, items=[item]),
                               expected_count=1)

    await replace_filter("Фильтр воздушный", "3")
    await editing.callback(initial, message=card)
    assert await store.get(42, record.id, record.version) is None
    runner.assert_not_awaited()
    updated = editing.bot.responses[-1][1]
    assert "Фильтр воздушный" in updated.text
    await editing.callback(review_button(updated), message=updated)
    job = await store.get(42, record.id, record.version)
    assert job.state == "queued" and job.prepared_plan
    await replace_filter("Фильтр другого производителя", "4")
    frozen = await editing.controller._prepare_fill_job(job)
    assert frozen.materials[0].name == "Фильтр воздушный" and frozen.works[0].exact_name
    before = len(editing.bot.calls)
    await prepared_card(editing, record)
    reopened = [call.text for call in editing.bot.calls[before:]]
    assert "Фильтр воздушный" in reopened[0] and "Фильтр другого производителя" not in reopened[0]
    assert "Состав подтверждён." in reopened[0]
    assert all("в 1С не отправлен" not in page for page in reopened)
    assert "в очереди" in reopened[-1]


async def test_old_test_save_button_with_missing_catalog_cannot_start_a_write(editing, preview):  # noqa: F811
    from sqlalchemy import delete

    from zakaz.storage import OneCCatalogItemRow, OneCCatalogRow

    async with editing.service.sessions.begin() as session:
        await session.execute(delete(OneCCatalogItemRow))
        await session.execute(delete(OneCCatalogRow))
    record = editing.record
    editing.controller.settings.one_c_write_enabled = True
    card = editing.card.model_copy(update={"reply_markup": editing.controller._draft_keyboard(record)})
    await editing.callback(review_button(card), message=card)
    assert await editing.controller._fill_store().get(42, record.id, record.version) is None
    assert any("Справочник авторабот" in getattr(msg, "text", "") for _, msg in editing.bot.responses)
    preview.assert_not_awaited()


async def test_long_compact_card_keeps_complete_rows_and_final_confirmation(editing, preview):  # noqa: F811
    original = editing.record
    draft = original.content.model_copy(deep=True)
    names = [f"Операция {i} " + "🔧 деталь " * 22 + f"позиция {i}" for i in range(25)]
    draft.works.extend(WorkLine(name=name, quantity=1, price=0, amount=0) for name in names)
    record = await editing.service.replace_draft(42, original.id, original.version, draft)
    before = len(editing.bot.calls)
    await prepared_card(editing, record)
    pages = editing.bot.calls[before:]
    assert len(pages) > 1 and all(len(page.text.encode("utf-16-le")) // 2 <= 4096 for page in pages)
    assert all(any(name in page.text for page in pages) for name in names)
    assert all(page.reply_markup is None for page in pages[:-1])
    assert pages[-1].reply_markup.inline_keyboard[0][0].text == "✅ Передать в 1С"
    bold = [entity.extract_from(page.text) for page in pages for entity in page.entities if entity.type == "bold"]
    assert "Материалы" in bold


async def test_punctuation_instead_of_article_needs_an_exact_material_name(editing, preview):  # noqa: F811
    original = editing.record
    draft = original.content.model_copy(deep=True)
    draft.materials[0].article = "—"
    draft.materials[0].name = "Неизвестная деталь"
    record = await editing.service.replace_draft(42, original.id, original.version, draft)
    prepared = await prepare_order(editing.service, record, 42, test_save=False)
    assert any("укажите артикул" in issue for issue in prepared.problems)


async def test_sending_an_order_keeps_another_orders_pending_edit(editing, preview, monkeypatch):  # noqa: F811
    monkeypatch.setattr(editing.controller, "start_fill_queue", AsyncMock())
    record = editing.record
    card = await prepared_card(editing, record)
    other_batch = await editing.service.create_batch(42)
    other_page = await editing.service.add_page(42, other_batch.id, png_bytes())
    other = await editing.service.save_draft(42, other_batch.id, record.content, [other_page.id])
    state = editing.dp.fsm.get_context(bot=editing.bot, chat_id=42, user_id=42)
    await state.set_state(DraftEdit.value)
    await state.set_data({"draft_id": other.id, "field": "mileage", "version": other.version})
    await editing.callback(review_button(card), message=card)
    assert (await editing.controller._fill_store().get(42, record.id, record.version)).state == "queued"
    assert (await state.get_data())["draft_id"] == other.id and await state.get_state() == DraftEdit.value.state


async def test_manual_part_choice_opens_standard_review_without_another_prompt(editing, preview, monkeypatch):  # noqa: F811
    ctrl = editing.controller
    ctrl.settings.auto_submit = True
    monkeypatch.setattr(ctrl, "start_fill_queue", AsyncMock())
    item = CatalogItem(id="arm", code="A1", name="ЗАМЕНА ПЕРЕДНЕГО РЫЧАГА")
    await CatalogStore(editing.service.sessions).replace(
        "works", CatalogSnapshot(source_sha256="b" * 64, items=[item]), expected_count=1,
    )
    old = editing.record
    draft = old.content.model_copy(deep=True)
    draft.works[0].name = "замена кулак перед п"
    record = await editing.service.replace_draft(42, old.id, old.version, draft)

    # A different part must not be inferred even if it is the only name in the catalogue.
    assert not await ctrl.prepared_cards.auto_submit(editing.card.as_(editing.bot), 42, record)
    clarification = ctrl.work_clarification
    question = (await clarification._resolve(record, ask_model=False)).pending
    assert question is not None
    await clarification._render(editing.card.as_(editing.bot), 42, record, question, results=[item], replace=True)
    prompt = editing.bot.responses[-1][1]
    selected = next(button for row in prompt.reply_markup.inline_keyboard for button in row
                    if button.text == item.name)
    await editing.callback(selected.callback_data, message=prompt)

    review = editing.bot.responses[-1][1]
    assert "замена кулак перед п" in review.text
    assert "(в 1С: замена переднего рычага)" in review.text
    assert {button.text for row in review.reply_markup.inline_keyboard for button in row} == {
        "✅ Передать в 1С", "✏️ Исправить",
    }
    store = ctrl._fill_store()
    assert not await ctrl.prepared_cards.auto_submit(editing.card.as_(editing.bot), 42, record)
    assert await store.get(42, record.id, record.version, mode="preview") is None
    await editing.callback(review_button(review), message=review)
    job = await store.get(42, record.id, record.version, mode="preview")
    assert job and job.state == "queued" and job.prepared_plan["works"][0]["name"] == item.name
