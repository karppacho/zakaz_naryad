import pytest
from test_order_preflight import choose, install, resolve
from test_service import service, stored_draft  # noqa: F401

from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.material_aliases import MaterialAlias

FRONT = "Замена передних тормозных колодок"
REAR = "Замена задних тормозных колодок"
BALL_JOINT = "Замена шаровой опоры"
THERMOSTAT = "Замена термостата"
GEARBOX_SERVICE = "ТО АКПП"
GEARBOX_OIL = "Работы по замене масла АКПП"


def photo(number, *rows):
    works = [
        WorkLine(name=name, part_codes=[article] if article else [], quantity=1, price=price, amount=price)
        for name, article, price in rows
    ]
    return Draft(source_number=number, plate="А123ВС002", mileage=12300, model="A",
                 total=sum(price for _, _, price in rows), works=works, ocr_engine="openai")


async def install_materials(svc, *rows, version="c"):
    items = [CatalogItem(id=f"material-{index}", name=name, article=article)
             for index, (article, name) in enumerate(rows)]
    snapshot = CatalogSnapshot(source_sha256=version * 64, items=items)
    await CatalogStore(svc.sessions).replace("materials", snapshot, expected_count=len(items))
    return snapshot


async def test_order_318_assigns_axle_for_each_line_and_keeps_source_json(service):  # noqa: F811
    await install(service, [FRONT, REAR, "Замена лампы"])
    stock = await install_materials(service, ("SP1239", "Колодки тормозные задние Geely Atlas PRO"),
                                    ("SP2279", "Колодки тормозные передние Geely Atlas Pro"))
    raw = photo("318", ("замена колодки (SP1239)", "SP1239", 800),
                ("замена колодки (SP2279) X70", "SP2279", 900),
                ("замена лампа HB3 (N9005) X70", "N9005", 500))
    raw.model = "BELGEE X70"
    _, _, record = await stored_draft(service, content=enrich_draft(raw, stock))
    before = record.content.model_dump_json()

    result = await resolve(service, record)

    assert result.pending is not None and result.pending.index == 2
    assert [work.one_c_name for work in result.draft.works] == [REAR, FRONT, None]
    assert [work.name for work in result.draft.works] == [work.name for work in raw.works]
    assert [(work.price, work.amount) for work in result.draft.works] == [(800, 800), (900, 900), (500, 500)]
    assert result.draft.materials == record.content.materials
    assert result.draft.total == raw.total
    assert record.content.model_dump_json() == before
    assert (await service.get_draft(200, record.id)).content.model_dump_json() == before


@pytest.mark.parametrize("number, written, article, material, target", [
    ("316", "замена шаровая (GIL06933)", "GIL06933", "Опора шаровая Exeed LX - Ganz GIL06933", BALL_JOINT),
    ("319", "замена", "TH100", "Термостат", THERMOSTAT),
], ids=["order-698-ball-joint", "thermostat"])
async def test_confirmed_material_completes_the_replacement_name(
    service, number, written, article, material, target,  # noqa: F811
):
    await install(service, ["Диагностика ходовой", target, "Замена крышки термостата"])
    stock = await install_materials(service, (article, material))
    _, _, record = await stored_draft(service, content=enrich_draft(photo(number, (written, article, 1200)), stock))

    result = await resolve(service, record)

    assert result.pending is None
    assert result.draft.works[0].one_c_name == target


@pytest.mark.parametrize("name, article", [
    ("замена колодок", "UNKNOWN"),
    ("замена колодок", None),
    ("тормозные колодки", "BP100"),
    ("диагностика тормозных колодок", "BP100"),
    ("снятие колодок", "BP100"),
    ("колодки не заменяли", "BP100"),
])
async def test_work_is_not_inferred_without_supported_action_and_material(service, name, article):  # noqa: F811
    await install(service, [FRONT])
    stock = await install_materials(service, ("BP100", "Колодки тормозные передние"))
    _, _, record = await stored_draft(service, content=enrich_draft(photo("318", (name, article, 800)), stock))

    result = await resolve(service, record)

    assert result.pending is not None
    assert result.pending.index == 0
    assert result.draft.works[0].one_c_name is None


async def test_another_lines_material_does_not_confirm_work(service):  # noqa: F811
    await install(service, [FRONT, REAR])
    stock = await install_materials(service, ("BP100", "Колодки тормозные передние"))
    raw = photo("318", ("замена колодок", "BP100", 800), (FRONT, "BP100", 900))
    draft = enrich_draft(raw, stock)
    draft.materials = [row for row in draft.materials if row.source_work == 1]
    _, _, record = await stored_draft(service, content=draft)

    result = await resolve(service, record)

    assert result.pending is not None
    assert result.pending.index == 0
    assert result.draft.works[0].one_c_name is None


@pytest.mark.parametrize("name, material", [
    (FRONT, "Колодки тормозные задние"),
    (REAR, "Колодки тормозные передние"),
])
async def test_opposite_axle_requires_confirmation_even_for_a_unique_exact_work(service, name, material):  # noqa: F811
    await install(service, [name])
    stock = await install_materials(service, ("BP100", material))
    _, _, record = await stored_draft(service, content=enrich_draft(photo("318", (name, "BP100", 800)), stock))

    result = await resolve(service, record)

    assert result.pending is not None
    assert result.draft.works[0].one_c_name is None


@pytest.mark.parametrize("work_names", [[GEARBOX_SERVICE], [GEARBOX_OIL, GEARBOX_SERVICE]],
                         ids=["only-service", "both-works"])
async def test_order_317_gearbox_filters_choose_gearbox_service_by_the_rule(service, work_names):  # noqa: F811
    await install(service, work_names)
    stock = await install_materials(service,
                                    ("DFT425CF", "Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE DFT425CF"),
                                    ("QF11B00093", "Фильтр масляный АКПП (грубой очистки) Chery/Exeed - QUATTRO FRENI QF11B00093"))
    raw = photo("317", ("замена масла акпп (DFT425)(QF11B00093)", "DFT425", 2500))
    raw.works[0].part_codes.append("QF11B00093")
    _, _, previous = await stored_draft(service, content=enrich_draft(raw, stock))
    card = stock.items[0]
    alias = await service.remember_material_alias(200, previous.id, previous.version, 0,
                                                 MaterialAlias(card.code, card.name, card.article))
    _, _, record = await stored_draft(service, content=enrich_draft(raw, stock, aliases={"DFT425": alias}))

    result = await resolve(service, record)

    # User's rule of 2026-12-04: "замена масла акпп" with AKPP filters is the gearbox service.
    assert result.pending is None
    assert result.draft.works[0].one_c_name == GEARBOX_SERVICE


@pytest.mark.parametrize("work_names, complete", [([FRONT], False), ([FRONT, FRONT], True)])
async def test_material_inference_requires_unique_work_in_complete_catalog(service, work_names, complete):  # noqa: F811
    await install(service, work_names, complete=complete)
    stock = await install_materials(service, ("BP100", "Колодки тормозные передние"))
    _, _, record = await stored_draft(
        service, content=enrich_draft(photo("318", ("замена колодок", "BP100", 800)), stock),
    )

    result = await resolve(service, record)

    assert result.pending is not None
    assert result.pending.complete is complete
    assert result.draft.works[0].one_c_name is None


async def test_remembered_binding_cannot_override_new_material_evidence(service):  # noqa: F811
    works = await install(service, [REAR, FRONT])
    raw = photo("318", ("замена колодок", "BP100", 800))
    _, _, previous = await stored_draft(service, content=raw)
    question = (await resolve(service, previous)).pending
    assert question is not None
    await choose(service, previous, question, works.items[0], remember=True)
    stock = await install_materials(service, ("BP100", "Колодки тормозные передние"))
    enriched = enrich_draft(raw, stock)
    updated = await service.replace_draft(200, previous.id, previous.version, enriched)
    _, _, fresh = await stored_draft(service, content=enriched)

    original = await resolve(service, updated)
    result = await resolve(service, fresh)

    assert original.pending is None
    assert original.draft.works[0].one_c_name == REAR
    assert result.pending is not None
    assert result.draft.works[0].one_c_name is None


async def test_stale_material_card_is_not_evidence(service):  # noqa: F811
    await install(service, [FRONT, REAR])
    raw = photo("318", ("замена колодок", "BP100", 800))
    raw.materials.append(MaterialProposal(name="Колодки тормозные передние", article="BP100",
                                         catalog_id="material-0", source_work=0))
    await install_materials(service, ("BP200", "Колодки тормозные задние"), version="d")
    _, _, record = await stored_draft(service, content=raw)

    result = await resolve(service, record)

    assert result.pending is not None
    assert result.draft.works[0].one_c_name is None
