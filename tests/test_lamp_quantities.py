from decimal import Decimal

import pytest
from test_service import stored_draft

from zakaz.catalog import CatalogItem, CatalogSnapshot, confirmed_material_defaults, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft
from zakaz.fill_jobs import FillJobStore
from zakaz.fill_preflight import PLAN, prepare_order, saved_plan
from zakaz.material_aliases import MaterialAlias
from zakaz.order_preflight import catalog_tag, confirm_work
from zakaz.photo_reading import PhotoWorkReading
from zakaz.service import DraftService

PAPER_ARTICLE = "N9005"
LAMP_WORK = "замена лампа HB3 (N9005) X70"
WORK_1C = "ЗАМЕНА ЛАМПОЧЕК В ФАРАХ"
LAMP = CatalogItem(id="lamp", name="Лампа HB3", article="HELLA 8GH178555081")
STOCK = CatalogSnapshot(source_sha256="b" * 64, items=[LAMP])
ALIAS = MaterialAlias("", LAMP.name, LAMP.article)
ALIASES = {PAPER_ARTICLE: ALIAS}


def lamp_order(*, quantity=2, name=LAMP_WORK, **work_fields):
    return Draft(source_number="318", plate="А123ВС001", mileage=10000, ocr_engine="openai:test",
                 total=600, works=[WorkLine(name=name, quantity=quantity, price=300, amount=600,
                                           part_codes=[PAPER_ARTICLE], **work_fields)])


def review_fields(draft):
    return [issue.field for issue in validate_draft(draft) if issue.code == "material_quantity_review"]


@pytest.mark.parametrize("count", [1, 2, 4])
def test_one_confirmed_lamp_per_operation(count):
    draft = enrich_draft(lamp_order(quantity=count, one_c_name=WORK_1C), STOCK, aliases=ALIASES)

    lamp, = draft.materials
    assert (lamp.article, lamp.catalog_id, lamp.quantity, lamp.unit) == (PAPER_ARTICLE, LAMP.id, count, "шт")
    assert not review_fields(draft)
    assert enrich_draft(draft, STOCK, aliases=ALIASES) == draft


def test_legacy_lamp_defaults_recompute_after_work_count_edit_and_require_current_catalog():
    old = lamp_order()
    old.materials = [MaterialProposal(article=PAPER_ARTICLE, name=LAMP.name, source_work=0,
                                      source="document; default_quantity_1; confirmed_article",
                                      catalog_id=LAMP.id, candidates=[LAMP.id], quantity=1, unit="шт")]
    current = confirmed_material_defaults(old, STOCK, ALIASES)
    assert old.materials[0].quantity == 1
    assert current.materials[0].quantity == 2
    assert not review_fields(current)

    current.works[0].quantity = Decimal(3)
    assert review_fields(current) == ["materials.0"]
    updated = confirmed_material_defaults(current, STOCK, ALIASES)
    assert updated.materials[0].quantity == 3
    assert not review_fields(updated)

    for stock, aliases in ((None, ALIASES), (STOCK, {})):
        invalidated = confirmed_material_defaults(updated, stock, aliases)
        assert invalidated.materials[0].quantity is None
        assert review_fields(invalidated) == ["materials.0"]


@pytest.mark.parametrize("unit", ["шт", "компл"])
def test_manual_quantity_and_unit_survive_lamp_preflight(unit):
    draft = lamp_order()
    draft.materials = [MaterialProposal(article=PAPER_ARTICLE, name=LAMP.name, source_work=0,
                                        quantity=3, unit=unit, quantity_confirmed_for_work=2,
                                        source="document; default_quantity_1; confirmed_article")]

    checked = confirmed_material_defaults(draft, STOCK, ALIASES)

    assert (checked.materials[0].quantity, checked.materials[0].unit) == (3, unit)
    assert not review_fields(checked)


@pytest.mark.parametrize("count", [None, 0, -1, Decimal("1.5")])
def test_lamp_count_must_be_a_positive_integer(count):
    draft = enrich_draft(lamp_order(quantity=count), STOCK, aliases=ALIASES)

    assert draft.materials[0].quantity is None
    assert review_fields(draft) == ["materials.0"]


@pytest.mark.parametrize("name", [
    "проверка лампы (N9005)",
    "замена лампы (N9005) + замена патрона",
    "замена лампы (N9005) и предохранителя",
    "замена пары ламп (N9005)",
    "замена лампы H7 (N9005)",
    "замена лампы HB3 (N9005) (S9999)",
])
def test_lamp_work_can_only_describe_one_identified_replacement(name):
    draft = enrich_draft(lamp_order(name=name), STOCK, aliases=ALIASES)

    assert draft.materials[0].quantity is None
    assert review_fields(draft) == ["materials.0"]


@pytest.mark.parametrize("name", [
    "Комплект ламп HB3",
    "Лампа HB3 (2 шт.)",
    "Патрон (лампа HB3)",
    "Лампа HB3 с переходником",
])
def test_lamp_stock_card_must_be_a_single_lamp(name):
    stock = STOCK.model_copy(update={"items": [LAMP.model_copy(update={"name": name})]})
    aliases = {PAPER_ARTICLE: MaterialAlias("", name, LAMP.article)}

    draft = enrich_draft(lamp_order(), stock, aliases=aliases)

    assert draft.materials[0].quantity is None
    assert review_fields(draft) == ["materials.0"]


def test_ambiguous_lamp_uses_no_quantity_until_stock_choice():
    first = LAMP.model_copy(update={"article": PAPER_ARTICLE})
    second = first.model_copy(update={"id": "another", "name": "Лампа HB3 другой марки"})
    stock = STOCK.model_copy(update={"items": [first, second]})

    draft = enrich_draft(lamp_order(), stock)

    assert draft.materials[0].quantity is None
    assert review_fields(draft) == ["materials.0"]


def test_lamp_requires_one_material_on_the_line_and_resolved_ocr_article():
    draft = lamp_order(photo_reading=PhotoWorkReading(
        first_name=LAMP_WORK, first_bracket_articles=[PAPER_ARTICLE], first_articles=[PAPER_ARTICLE],
        first_column_articles=[], article_issue="Неясная буква в артикуле",
    ))
    assert enrich_draft(draft, STOCK, aliases=ALIASES).materials[0].quantity is None

    draft.works[0].part_codes_reviewed = True
    assert enrich_draft(draft, STOCK, aliases=ALIASES).materials[0].quantity == 2

    draft.materials.append(MaterialProposal(name="Патрон", article="S9999", source_work=0))
    checked = enrich_draft(draft, STOCK, aliases=ALIASES)
    lamp = next(row for row in checked.materials if row.article == PAPER_ARTICLE)
    assert lamp.quantity is None


async def test_old_order_318_lamp_alias_reaches_the_saved_preview_plan(tmp_path):
    service = DraftService(Settings(_env_file=None, admin_id=100, initial_worker_ids="200",
                                   work_suggest_enabled=False,
                                   database_url=f"sqlite+aiosqlite:///{tmp_path / 'lamp.db'}",
                                   storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json"))
    await service.initialize()
    try:
        catalog = CatalogStore(service.sessions)
        work_card = CatalogItem(id="work", name=WORK_1C)
        await catalog.replace("works", CatalogSnapshot(source_sha256="a" * 64, items=[
            work_card,
        ]), expected_count=1)
        await catalog.replace("materials", STOCK, expected_count=1)
        raw = lamp_order()
        raw.materials = [MaterialProposal(article=PAPER_ARTICLE, name=f"Материал ({PAPER_ARTICLE})", source_work=0,
                                          source="document; default_quantity_1", unit="шт")]
        _, _, saved = await stored_draft(service, content=raw)
        await service.remember_material_alias(200, saved.id, 1, 0, ALIAS)

        record = await service.get_draft(200, saved.id)
        prepared = await prepare_order(service, record, 200, test_save=True)
        assert not prepared.problems and not prepared.material_question
        question = prepared.works.pending
        assert question is not None
        await confirm_work(service, 200, record.id, record.version, question.index,
                           question.stamp, catalog_tag(work_card), remember=False)

        prepared = await prepare_order(service, record, 200, test_save=True)
        assert not prepared.problems and not prepared.material_question and not prepared.works.pending
        line, = prepared.plan.materials
        assert (line.name, line.article, line.catalog_article, line.quantity, line.unit) == (
            LAMP.name, PAPER_ARTICLE, LAMP.article, 2, "шт",
        )

        plan = PLAN.dump_python(prepared.plan, mode="json")
        await service.review_draft(200, saved.id, 1, enqueue_preview=True, test_save=True, prepared_plan=plan)
        job = await FillJobStore(service.sessions).get(200, saved.id, 1)
        assert job.prepared_plan == plan
        reopened = await service.get_draft(200, saved.id)
        assert reopened.content.materials[0].quantity == 2
        restored, = saved_plan(reopened, job).materials
        assert restored == line
    finally:
        await service.close()
