"""Order 702: the oil name belongs to the oil answer, not to a work's part codes."""

from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from test_oil_clarification import maintenance, oil_chat, question  # noqa: F401
from test_service import stored_draft

from zakaz.bot import edit_draft
from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.oil_store import OilSpec, remember_oil
from zakaz.service_oils import OilNameInPartCodes, pending_oils
from zakaz.storage import DraftRow, OilStandardRow, OilVehicleRow

OIL = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
CODES = ["BR.F.2.13", "FA258"]
FILTERS = ["Фильтр масляный Test BR.F.2.13", "Фильтр воздушный Test FA258"]


async def photo_with_filters(service, separator=""):
    today = datetime.now(ZoneInfo("Europe/Moscow")).date()
    catalog = CatalogSnapshot(source_sha256="c" * 64, items=[
        CatalogItem(id="oil-filter", name=FILTERS[0], article=CODES[0]),
        CatalogItem(id="air-filter", name=FILTERS[1], article=CODES[1]),
        CatalogItem(id="sintec-bulk", name=OIL, article="SINTEC-BULK"),
    ])
    await CatalogStore(service.sessions).replace("materials", catalog, expected_count=3)
    draft = maintenance(f"ТО ДВС (BR.F.2.13){separator}(FA258)7777").model_copy(update={
        "model": "EXEED LX", "ocr_engine": "openai:test", "source_date": today - timedelta(days=2)})
    draft.works[0].part_codes = list(CODES)
    async with service.sessions.begin() as session:
        session.add_all([
            OilVehicleRow(code="1", plate=draft.plate, model=draft.model, gearbox="АКПП",
                          registration_certificate="1234567890"),
            OilStandardRow(model_key=draft.model, model=draft.model, make="EXEED", gearbox="АКПП",
                           engine_oil=OIL, engine_litres="5"),
        ])
        await session.flush()
        assert await remember_oil(session, draft, "engine", OilSpec("5W-40", Decimal(5)))
    return (await stored_draft(service, content=enrich_draft(draft, catalog)))[2]


def work_state(content):
    return content.works[0].part_codes, [(m.name, m.quantity) for m in content.materials]


@pytest.mark.parametrize("separator", ["", "/"])
async def test_oil_answer_keeps_filters_and_leaves_oil_name_out_of_part_codes(oil_chat, separator):  # noqa: F811
    restart, service, bot, msg, send = oil_chat
    controller = restart()
    record = await photo_with_filters(service, separator)
    assert [m.name for m in record.content.materials if m.article] == FILTERS
    await controller._show_draft(msg(), 200, record.id)
    prompt = question(bot, "ДВС")
    await send("5W-40; 5", prompt)
    await send("да", prompt)
    answered = await service.get_draft(200, record.id)
    assert pending_oils(answered.content) == ()
    assert answered.version > record.version
    assert work_state(answered.content)[0] == CODES
    assert answered.content.works[0].name == record.content.works[0].name
    assert [(m.name, m.quantity, m.source) for m in answered.content.materials] == [
        (FILTERS[0], 1, "document; quantity_from_work"), (FILTERS[1], 1, "document; quantity_from_work"),
        (OIL, 5, "service_oil_answer:engine")]
    assert not any("масл" in code.casefold() for code in answered.content.works[0].part_codes)


async def test_oil_name_typed_as_part_code_is_rejected_and_nothing_is_lost(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    record = await photo_with_filters(service)
    before = work_state(record.content)
    for typed in ([OIL], [*CODES, "Масло моторное 5W-40"], ["Sintec Platinum 7000 5W-40"]):
        edited = edit_draft(record.content, "work.1.part_codes", "[" + ", ".join(f'"{c}"' for c in typed) + "]")
        with pytest.raises(ValueError, match="масл"):
            await service.replace_draft(200, record.id, record.version, edited)
    current = await service.get_draft(200, record.id)
    assert current.version == record.version
    assert work_state(current.content) == before
    async with service.sessions() as session:
        stored = await session.scalar(select(DraftRow.version).where(DraftRow.id == record.id))
    assert stored == record.version


async def test_real_part_code_edit_and_existing_codes_still_pass(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    record = await photo_with_filters(service)
    same = await service.replace_draft(200, record.id, record.version, record.content)
    assert same.content.works[0].part_codes == CODES
    edited = await service.replace_draft(200, same.id, same.version,
                                         edit_draft(same.content, "work.1.part_codes", '["BR.F.2.13", "5W-40"]'))
    assert edited.content.works[0].part_codes == ["BR.F.2.13", "5W-40"]


async def test_refusal_is_a_dedicated_error_with_text_for_the_employee(oil_chat):  # noqa: F811
    _, service, _, _, _ = oil_chat
    record = await photo_with_filters(service)
    edited = edit_draft(record.content, "work.1.part_codes", f'["{OIL}"]')
    with pytest.raises(OilNameInPartCodes, match="похоже на название масла") as caught:
        await service.replace_draft(200, record.id, record.version, edited)
    assert isinstance(caught.value, ValueError) and OIL in str(caught.value)
