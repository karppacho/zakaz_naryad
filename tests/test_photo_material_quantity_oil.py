from datetime import datetime, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import pytest
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import update
from test_oil_clarification import maintenance, oil_chat, question  # noqa: F401
from test_photo_reread import OTHER_PLATE, PLATE, VIN, archive, header, whole
from test_service import stored_draft

from zakaz.bot import edit_draft
from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, WorkLine, validate_draft
from zakaz.fleet_store import HistoryStore
from zakaz.intake import IntakeProcessor
from zakaz.oil_store import (
    OilSpec,
    oil_standard_date_key,
    order_oil_options,
    photo_plate_still_current,
    remember_oil,
)
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError
from zakaz.service import ReviewError
from zakaz.service_oils import pending_oils
from zakaz.storage import FleetVehicleRow, OilStandardRow, OilVehicleRow, ServiceMeta


def test_quantity_review_is_local_to_each_work_and_survives_reprocessing():
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="front", name="Стойка передняя", article="NL228"),
        CatalogItem(id="rear", name="Стойка задняя", article="NL009"),
        CatalogItem(id="kit", name="Комплект колодок", article="K100"),
    ])
    original = Draft(ocr_engine="openai:test", plate="А123ВС002", mileage=9000, total=1300, works=[
        WorkLine(name="Замена передних стоек", quantity=2, price=300, amount=600, part_codes=["NL228"]),
        WorkLine(name="Замена задних стоек", quantity=2, price=300, amount=600, part_codes=["NL009"]),
        WorkLine(name="Замена колодок", quantity=1, price=100, amount=100, part_codes=["K100"]),
    ])
    draft = enrich_draft(original, catalog)
    assert [row.quantity for row in draft.materials] == [2, 2, None]
    legacy = draft.model_copy(deep=True)
    for row in legacy.materials:
        row.quantity = Decimal(1)
    plan = prepare_fill(legacy, catalog=catalog)
    issues = [i for i in plan.issues if i.code == "material_quantity_review"]
    assert [i.field for i in issues] == ["materials.0", "materials.1", "materials.2"]
    assert not plan.materials

    for index, value in enumerate((1, 2, 1), 1):
        draft = edit_draft(draft, f"material.{index}.quantity", str(value))
    reopened = enrich_draft(Draft.model_validate_json(draft.model_dump_json()), catalog)
    assert not [i for i in validate_draft(reopened) if i.code == "material_quantity_review"]
    assert [m.quantity for m in prepare_fill(reopened, catalog=catalog).materials] == [1, 2, 1]

    reopened.works[0].quantity = 3
    assert [i.field for i in validate_draft(reopened) if i.code == "material_quantity_review"] == ["materials.0"]


async def test_old_default_quantity_cannot_enter_review_or_queue(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    draft = Draft(ocr_engine="openai:test", plate="А123ВС002", mileage=9000, total=1000, works=[
        WorkLine(name="Замена стоек", quantity=2, price=500, amount=1000, part_codes=["NL228"]),
    ])
    draft = enrich_draft(draft, None)
    draft.materials[0].quantity = Decimal(1)
    _, _, record = await stored_draft(service, content=draft)
    with pytest.raises(ReviewError, match="Подтвердите расход"):
        await service.review_draft(200, record.id, record.version, enqueue_preview=True)
    edited = edit_draft(record.content, "material.1.quantity", "1")
    confirmed = await service.replace_draft(200, record.id, record.version, edited)
    assert (await service.get_draft(200, record.id)).content.materials[0].quantity == 1
    assert (await service.review_draft(200, confirmed.id, confirmed.version)).reviewed_version == confirmed.version


async def test_dated_photo_confirms_concrete_oil_and_uses_it_only_for_later_repairs(oil_chat):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    controller = restart()
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    oil = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="b" * 64, items=[
            CatalogItem(id="sintec-bulk", name=oil, article="SINTEC-BULK"),
            CatalogItem(id="rolf-bulk", name="Масло моторное Rolf 5W-40", article="ROLF-BULK"),
            CatalogItem(id="sintec-package", name=f"{oil} 5 л (канистра)", article="SINTEC-5"),
        ]), expected_count=3,
    )
    initial = maintenance("ТО ДВС").model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test", "source_date": today - timedelta(days=2),
    })
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=initial.plate, model=initial.model, gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key=initial.model, model=initial.model, make="EXEED", gearbox="АКПП",
                           engine_oil=oil, engine_litres="5"),
        ])
        await session.flush()
        assert await remember_oil(session, initial, "engine", OilSpec("5W-40", Decimal(5)))

    async def intake(number, offset):
        draft = initial.model_copy(update={"source_number": str(number), "source_date": today + timedelta(days=offset)})
        stream = BytesIO()
        Image.new("RGB", (30, 30), (number, 100, 100)).save(stream, "PNG")
        batch = await service.create_batch(200)
        page = await service.add_page(200, batch.id, stream.getvalue())
        return await service.save_draft(200, batch.id, draft, [page.id])

    record = await intake(101, -2)
    with pytest.raises(ReviewError, match="Уточните масло"):
        await service.review_draft(200, record.id, record.version)
    await controller._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС")
    assert oil in prompt.text and "5 л" in prompt.text
    await send("5W-40; 5", prompt)
    pending = await service.get_draft(200, record.id)
    assert pending_oils(pending.content) == ("engine",)

    controller = restart()
    await send("да", prompt)
    confirmed = await service.get_draft(200, record.id)
    assert pending_oils(confirmed.content) == ()
    answer = confirmed.content.service_oil_answers["engine"]
    assert (answer.catalog_id, answer.article, answer.unit, answer.litres) == ("sintec-bulk", "SINTEC-BULK", "л", 5)
    assert answer.source_date == initial.source_date and answer.vehicle_scope
    reopened = await service.replace_draft(200, confirmed.id, confirmed.version, confirmed.content, refresh_oils=True)
    assert reopened.version == confirmed.version
    assert (await service.review_draft(200, confirmed.id, confirmed.version)).reviewed_version == confirmed.version

    older = await intake(102, -1)
    assert pending_oils(older.content) == ("engine",)
    future = await intake(103, 1)
    assert pending_oils(future.content) == ()
    assert [row.catalog_id for row in future.content.materials] == ["sintec-bulk"]


@pytest.mark.parametrize("old_card_status", ["missing", "ambiguous"])
async def test_repeat_engine_retains_confirmed_oil_until_new_stock_choice(oil_chat, old_card_status):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    controller = restart()
    old_card = CatalogItem(id="old-oil", name="Масло моторное Sintec 5W-30", article="OLD-OIL")
    standard_card = CatalogItem(id="std-oil", name="Масло моторное Sintec 5W-40", article="STD-OIL")
    catalogs = CatalogStore(service.sessions)
    await catalogs.replace("materials", CatalogSnapshot(source_sha256="b" * 64, items=[old_card]), expected_count=1)
    draft = maintenance("ТО ДВС").model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test",
        "source_number": "310", "source_date": datetime.now(ZoneInfo("Europe/Moscow")).date() - timedelta(days=2),
    })
    work = draft.works[0]
    work.quantity = Decimal(2)
    work.amount = work.quantity * work.price
    draft.total = work.amount
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=draft.plate, model=draft.model, gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key=draft.model, model=draft.model, make="EXEED", gearbox="АКПП",
                           engine_oil=standard_card.name, engine_litres="5"),
        ])
    _, _, record = await stored_draft(service, content=draft)
    await controller._show_draft(msg(), 200, record.id)
    await send("OLD-OIL; 3,5 л", question(bot, "ДВС"))
    confirmed = await service.get_draft(200, record.id)
    answer = confirmed.content.service_oil_answers["engine"]
    assert (answer.catalog_id, answer.litres) == ("old-oil", Decimal("3.5"))

    cards = [standard_card]
    if old_card_status == "ambiguous":
        cards.extend([old_card, old_card.model_copy(update={"id": "duplicate-oil"})])
    await catalogs.replace("materials", CatalogSnapshot(source_sha256="c" * 64, items=cards), expected_count=len(cards))
    for _ in range(2):
        confirmed = await service.replace_draft(200, confirmed.id, confirmed.version, confirmed.content, refresh_oils=True)
        assert pending_oils(confirmed.content) == ("engine",)
        assert confirmed.content.service_oil_answers["engine"] == answer
        assert not [m for m in confirmed.content.materials if m.source.startswith("service_oil")]
    with pytest.raises(ReviewError, match="Уточните масло"):
        await service.review_draft(200, confirmed.id, confirmed.version)

    await controller._show_draft(msg(), 200, record.id)
    await send("STD-OIL; 4 л", question(bot, "ДВС"))
    corrected = await service.get_draft(200, record.id)
    assert pending_oils(corrected.content) == ()
    new_answer = corrected.content.service_oil_answers["engine"]
    assert (new_answer.catalog_id, new_answer.litres) == ("std-oil", Decimal(4))
    async with service.sessions() as session:
        standard = await session.get(OilStandardRow, (draft.model, "АКПП"))
        assert standard.engine_litres == "5"


async def test_future_engine_standard_does_not_replace_past_or_gearbox_volume(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    engine_name = "Масло моторное Sintec 5W-40"
    gearbox_name = "Масло АКПП Rolf DCT"
    initial = maintenance().model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test", "source_date": today - timedelta(days=2),
    })
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="sintec-1", name=engine_name),
        CatalogItem(id="rolf-2", name=gearbox_name),
    ])
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=initial.plate, model=initial.model, gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key=initial.model, model=initial.model, make="EXEED", gearbox="АКПП",
                           engine_oil=engine_name, engine_litres="6", gearbox_oil=gearbox_name, gearbox_litres="7"),
            ServiceMeta(key=oil_standard_date_key(initial.model, "АКПП", "engine"), value=today.isoformat()),
        ])
        await session.flush()
        assert await order_oil_options(session, initial, "engine", catalog) == (None, None)
        gearbox, _ = await order_oil_options(session, initial, "gearbox", catalog)
        assert (gearbox.name, gearbox.litres) == (gearbox_name, 7)
        future = initial.model_copy(update={"source_date": today + timedelta(days=1)})
        engine, _ = await order_oil_options(session, future, "engine", catalog)
        assert (engine.name, engine.litres) == (engine_name, 6)
        undated = initial.model_copy(update={"source_date": None, "source_number": "101"})
        selection, hint = await order_oil_options(session, undated, "engine", catalog)
        assert selection is None and (hint.name, hint.litres) == (engine_name, 6)


async def test_openai_header_proof_keeps_undated_oil_hint_in_telegram(oil_chat):  # noqa: F811
    restart, service, bot, msg, _ = oil_chat
    controller = restart()
    service.settings.ocr_provider = "openai"
    service.settings.openai_api_key = SecretStr("isolated")
    processor = IntakeProcessor(service, service.settings)
    oil = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="sintec", name=oil)])
    await CatalogStore(service.sessions).replace("materials", catalog, expected_count=1)
    async with service.sessions.begin() as session:
        session.add_all([
            FleetVehicleRow(code="1938", plate=PLATE, model="EXEED LX", registration=f"{PLATE} - 1234567890"),
            FleetVehicleRow(code="1939", plate=OTHER_PLATE, model="Kia Rio", registration=OTHER_PLATE),
            OilVehicleRow(code="1938", plate=PLATE, model="EXEED LX", gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key="EXEED LX", model="EXEED LX", make="EXEED", gearbox="АКПП",
                           engine_oil=oil, engine_litres="5"),
        ])
        await session.flush()
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN, model="EXEED LX"),
                                  "engine", OilSpec("5W-40", Decimal(5)))
    await HistoryStore(service.sessions).save_history(PLATE, (
        OrderCandidate("earlier", "28.09.2026 10:00:00", PLATE, mileage=300_000, vin=VIN),
    ))
    calls = archive(
        processor,
        repair_order=whole(source_number="303", source_date="2026-11-04",
                           mileage=302_536, model="Exeed LX", source_customer="demo fleet", works=[
                               {"name": "ТО ДВС", "quantity": "1", "price": "800", "amount": "800",
                                "part_codes": [], "performed": True},
                           ]),
        header=header(mileage="302536 км"),
    )
    stream = BytesIO()
    Image.new("RGB", (240, 320), "white").save(stream, "PNG")
    batch = await service.create_batch(200)
    await service.add_page(200, batch.id, stream.getvalue())
    record, = await processor.process(200, batch.id)
    assert calls == ["repair_order", "header"]
    assert record.content.ocr_engine.startswith("openai:")
    assert record.content.photo_plate_match.basis == "header"
    assert record.content.has_matching_photo_plate_proof
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, record.content)
        bare_engine = record.content.model_copy(update={"ocr_engine": "openai"})
        assert not await photo_plate_still_current(session, bare_engine)
        assert await order_oil_options(session, bare_engine, "engine", catalog) == (None, None)

    await controller._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС").text
    assert "без даты ремонта" in prompt
    assert f"{oil} — 5 л" in prompt
    assert "ответьте «да»" in prompt
    reopened = await service.get_draft(200, record.id)
    assert pending_oils(reopened.content) == ("engine",)
    assert not reopened.content.service_oil_answers


@pytest.mark.parametrize(("change_at", "count"), [
    ("prepare", 1), ("begin", 1), ("authorize", 1), ("unchanged", 1),
    ("authorize", 2), ("unchanged", 2),
])
async def test_queue_rechecks_reviewed_oil_through_last_write_permission(oil_chat, change_at, count):  # noqa: F811
    restart, service, _, _, _ = oil_chat
    controller = restart()
    controller.settings.one_c_read_enabled = True
    controller.settings.one_c_write_enabled = True
    controller.settings.one_c_fill_preview_enabled = True
    controller.one_c_reader = object()
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    draft = maintenance("ТО ДВС").model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test",
        "source_number": "101", "source_date": today - timedelta(days=2),
    })
    if count > 1:
        draft.works = [
            WorkLine(name="Промывка двигателя", quantity=2, price=800, amount=1600),
            WorkLine(name="ТО ДВС", quantity=count, price=600, amount=count * 600),
        ]
        draft.total = Decimal(1600 + count * 600)
    oil = "Масло моторное Sintec 5W-40"
    catalogs = CatalogStore(service.sessions)
    original = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="before", name=oil)])
    await catalogs.replace("materials", original, expected_count=1)
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=draft.plate, model=draft.model, gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key=draft.model, model=draft.model, make="EXEED", gearbox="АКПП",
                           engine_oil=oil, engine_litres="5"),
        ])
    _, _, record = await stored_draft(service, content=draft)
    assert pending_oils(record.content) == ()
    assert record.content.service_oil_answers == {}
    reopened = await service.replace_draft(200, record.id, record.version, record.content, refresh_oils=True)
    assert reopened.version == record.version
    plan = prepare_fill(record.content, catalog=original, test_save=True)
    assert [row.quantity for row in plan.materials] == [5]
    key = (200, record.id, record.version)
    await service.review_draft(
        *key, enqueue_preview=True, test_save=True, prepared_plan=PLAN.dump_python(plan, mode="json"),
    )
    store = controller._fill_store()
    job = await store.claim("isolated-worker")
    assert job and job.mode == "test_save"

    async def replace_card():
        await catalogs.replace("materials", CatalogSnapshot(source_sha256="c" * 64, items=[
            CatalogItem(id="replacement", name="Масло моторное Rolf 5W-40"),
        ]), expected_count=1)

    if change_at == "prepare":
        await replace_card()
        with pytest.raises(OneCReadError, match="Данные о масле изменились"):
            await controller._prepare_fill_job(job)
        assert not await store.begin(job, "isolated-worker")
        latest = await store.get(*key, mode="test_save")
        assert latest.state == "failed" and not latest.commit_started
        return

    assert await controller._prepare_fill_job(job) == plan
    if change_at == "begin":
        await replace_card()
        assert not await store.begin(job, "isolated-worker")
        assert "Данные о масле изменились" in (await store.get(*key, mode="test_save")).detail
        return

    assert await store.begin(job, "isolated-worker")
    if change_at == "authorize":
        async with service.sessions.begin() as session:
            await session.execute(update(OilStandardRow).values(engine_litres="6"))
        assert not await store.authorize_save(job, "isolated-worker")
        assert not (await store.get(*key, mode="test_save")).commit_started
        assert await store.finish(job, "isolated-worker", "not_sent", "Макет формы остался без записи")
    else:
        assert await store.authorize_save(job, "isolated-worker")
        assert (await store.get(*key, mode="test_save")).commit_started
