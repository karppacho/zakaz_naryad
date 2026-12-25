import pytest
from test_bot_editing import editing, png_bytes, prepared_card  # noqa: F401

from zakaz.bot import edit_draft
from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, WorkLine
from zakaz.photo_reading import PhotoWorkReading
from zakaz.service import DraftService

FILTER = CatalogItem(id="filter", name="Фильтр масляный BRAVE BRF213", article="BR.F.2.13")
PUMP = CatalogItem(id="pump", name="Помпа BRAVE BRWP127", article="BR.WP.1.27")
CATALOG = CatalogSnapshot(source_sha256="1" * 64, items=[FILTER, PUMP])


def photo_order():
    def work(name, article):
        return WorkLine(
            name=name, quantity=1, price=0, amount=0, part_codes=[article],
            photo_reading=PhotoWorkReading(
                first_name=name, first_bracket_articles=[article], first_articles=[article],
                first_column_articles=[],
            ),
        )

    return enrich_draft(Draft(
        source_number="329", plate="М123ВС77", mileage=123456, total=0, ocr_engine="openai:test",
        works=[work("(BR.F.2.13)", FILTER.article), work("замена помпа (BR.WP.1.27)", PUMP.article)],
    ), CATALOG)


def materials(draft):
    return {(row.source_work, row.article, row.catalog_id) for row in draft.materials}


async def open_work_field(flow, record, row_label, field):
    card = await prepared_card(flow, record)
    for label in ("Исправить", "Работы", row_label, field):
        await flow.callback(flow.bot.last_button(label), message=card)
        card = flow.bot.responses[-1][1]


@pytest.mark.asyncio
async def test_photo_329_edit_name_keeps_article_and_both_materials(editing):  # noqa: F811
    await CatalogStore(editing.service.sessions).replace("materials", CATALOG, expected_count=2)
    batch = await editing.service.create_batch(42)
    page = await editing.service.add_page(42, batch.id, png_bytes("black"))
    draft = photo_order()
    record = await editing.service.save_draft(42, batch.id, draft, [page.id])
    assert materials(record.content) == {(0, FILTER.article, FILTER.id), (1, PUMP.article, PUMP.id)}

    await open_work_field(editing, record, "1. (BR.F.2.13)", "Название")
    await editing.text("Замена фильтра", reply_to=editing.bot.last_prompt())
    renamed = await editing.service.get_draft(42, record.id)

    assert renamed.version == record.version + 1
    assert renamed.content.works[0].name == "Замена фильтра"
    assert (renamed.content.works[0].part_codes, materials(renamed.content)) == (
        [FILTER.article], {(0, FILTER.article, FILTER.id), (1, PUMP.article, PUMP.id)},
    )
    assert renamed.content.works[0].photo_reading == draft.works[0].photo_reading
    assert renamed.content.reason == "ЗАМЕНА ФИЛЬТРА + ЗАМЕНА ПОМПА"
    assert renamed.content.total == 0
    assert [work.price for work in renamed.content.works] == [0, 0]

    reopened = DraftService(editing.service.settings)
    try:
        await reopened.initialize()
        saved = await reopened.get_draft(42, record.id)
        assert saved.content.works[0].part_codes == [FILTER.article]
        assert materials(saved.content) == materials(renamed.content)
    finally:
        await reopened.close()

    await open_work_field(editing, renamed, "1. Замена фильтра", "Артикулы")
    await editing.callback(editing.bot.last_button("Убрать артикулы"), message=editing.bot.responses[-1][1])
    cleared = await editing.service.get_draft(42, record.id)
    assert cleared.version == renamed.version + 1
    assert cleared.content.works[0].part_codes_reviewed
    assert cleared.content.works[0].part_codes == []
    assert materials(cleared.content) == {(1, PUMP.article, PUMP.id)}

    await open_work_field(editing, cleared, "1. Замена фильтра", "Название")
    await editing.text("Замена масляного фильтра", reply_to=editing.bot.last_prompt())
    renamed_again = await editing.service.get_draft(42, record.id)
    assert renamed_again.version == cleared.version + 1
    assert renamed_again.content.works[0].name == "Замена масляного фильтра"
    assert renamed_again.content.works[0].part_codes == []
    assert materials(renamed_again.content) == {(1, PUMP.article, PUMP.id)}

    await open_work_field(editing, renamed_again, "1. Замена масляного фильтра", "Название")
    await editing.text("Замена фильтра (BR.F.2.13)", reply_to=editing.bot.last_prompt())
    restored = await editing.service.get_draft(42, record.id)
    assert restored.version == renamed_again.version + 1
    assert restored.content.works[0].part_codes == [FILTER.article]
    assert materials(restored.content) == {(0, FILTER.article, FILTER.id), (1, PUMP.article, PUMP.id)}

    await open_work_field(editing, restored, "1. Замена фильтра", "Артикулы")
    await editing.callback(editing.bot.last_button("Ввести артикулы"), message=editing.bot.responses[-1][1])
    await editing.text("EL117", reply_to=editing.bot.last_prompt())
    replaced = await editing.service.get_draft(42, record.id)
    assert replaced.version == restored.version + 1
    assert replaced.content.works[0].part_codes == ["EL117"]
    assert materials(replaced.content) == {(0, "EL117", None), (1, PUMP.article, PUMP.id)}


@pytest.mark.parametrize("name, expected", [
    ("Замена масляного фильтра", [FILTER.article]),
    ("Установка фильтра", [FILTER.article]),
    ("Замена воздушного фильтра", []),
    ("Замена насоса", []),
    ("Замена фильтра (EL117)", ["EL117"]),
    ("Замена фильтра без замены материала", []),
])
def test_part_is_kept_only_when_the_name_denotes_the_same_material(name, expected):
    changed = edit_draft(photo_order(), "work.1.name", name)
    assert changed.works[0].name == name
    assert changed.works[0].part_codes == expected


def test_repeated_name_edit_does_not_transfer_photo_article_to_another_work():
    named = edit_draft(photo_order(), "work.1.name", "Замена фильтра")
    renamed = edit_draft(named, "work.1.name", "Установка масляного фильтра")
    assert renamed.works[0].part_codes == [FILTER.article]
    changed = edit_draft(renamed, "work.1.name", "Замена воздушного фильтра")
    assert changed.works[0].part_codes == []


@pytest.mark.parametrize("invalid_basis", [
    "no_photo_reading", "other_article_in_photo", "conflicting_photo_column", "uncertain_reading", "no_match",
])
def test_draft_does_not_keep_article_without_matching_photo_and_material(invalid_basis):
    draft = photo_order()
    first = draft.works[0]
    if invalid_basis == "no_photo_reading":
        first.photo_reading = None
    elif invalid_basis == "other_article_in_photo":
        first.photo_reading.first_bracket_articles = ["EL117"]
    elif invalid_basis == "conflicting_photo_column":
        first.photo_reading.first_column_articles = ["EL117"]
    elif invalid_basis == "uncertain_reading":
        first.photo_reading.article_issue = "Сверьте артикул по фото."
    else:
        draft.materials[0].catalog_id = None

    assert edit_draft(draft, "work.1.name", "Замена фильтра").works[0].part_codes == []
