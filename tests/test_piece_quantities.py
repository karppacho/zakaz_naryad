from datetime import UTC, datetime
from decimal import Decimal

import pytest
from test_service import stored_draft

from zakaz.catalog import CatalogItem, CatalogSnapshot, confirmed_material_defaults, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft
from zakaz.material_aliases import MaterialAlias
from zakaz.material_quantities import (
    confirm_quantity_without_work_count,
    review_material_quantities,
)
from zakaz.one_c_fill import prepare_fill
from zakaz.photo_reading import PhotoHeaderReading, PhotoWorkReading
from zakaz.service import DraftService
from zakaz.storage import DraftRow, FillJobRow

BRAKES = CatalogItem(id="pads", name="Колодки тормозные задние Chery/Exeed/Tenet - SANGSIN SP2545")
FINE = CatalogItem(id="fine", name="Фильтр масляный тонкой очистки АКПП Chery/Exeed - DOUBLE FORCE\tDFT425CF")
COARSE = CatalogItem(id="coarse", name="Фильтр масляный АКПП (грубой очистки) - QUATTRO FRENI QF11B00093")
STOCK = CatalogSnapshot(source_sha256="test", items=[BRAKES, FINE, COARSE])
ALIASES = {"DFT425": MaterialAlias("", FINE.name, "DFT425CF")}
BRAKE_WORK = "замена колодки (SP2545) зад"
GEARBOX_WORK = "замена масла акпп (DFT425)+(QF11B00093)"
FRONT_PADS = CatalogItem(id="front-new", name="Колодки тормозные передние Geely Atlas Pro - NIPPON NBX8147")
FRONT_BRAKE_WORK = "замена передних тормозных колодок (NBX8147)"
FRONT_STOCK = CatalogSnapshot(source_sha256="test", items=[FRONT_PADS])


def photo(name, *articles, quantity=1, **draft_fields):
    return Draft(ocr_engine="openai:test",
                 works=[WorkLine(name=name, quantity=quantity, part_codes=list(articles))],
                 **draft_fields)


def quantities(draft):
    return [(row.quantity, row.unit) for row in draft.materials]


def doubts(draft):
    return [issue.field for issue in validate_draft(draft) if issue.code == "material_quantity_review"]


@pytest.mark.parametrize("order", ["331", "332"])
def test_bracketed_akpp_shorthand_recognizes_one_confirmed_filter(order):
    raw = photo("АКПП (DFT425CF)", source_number=order, quantity=2)
    result = enrich_draft(raw, STOCK)
    assert result.works[0].part_codes == ["DFT425CF"]
    assert quantities(result) == [(Decimal(1), "шт")]
    assert not doubts(result)

    ambiguous = STOCK.model_copy(update={"items": [FINE, FINE.model_copy(update={"id": "rival"})]})
    assert quantities(enrich_draft(raw, ambiguous)) == [(None, "шт")]


AKPP_FILTERS = CatalogSnapshot(source_sha256="b" * 64, items=[
    CatalogItem(id="sollo", name="Фильтр масляный тонкой очистки АКПП Chery/Exeed - SOLLO 37S40060"),
    CatalogItem(id="carville", name="Фильтр АКПП грубой очистки Chery/Exeed - CARVILLE RACING CRT1023KIT"),
])


@pytest.mark.parametrize(("order", "name", "count"), [
    ("794", "АКПП (37S40060) (CRT1023KIT) 0707", 1),
    ("797", "акпп (37S40060)(CRT1023KIT) 0707", 1),
    ("other", "АКПП (37S40060) (CRT1023KIT)", 2),
    ("full", "ТО АКПП (37S40060)/(CRT1023KIT) 0707", 2),
])
def test_akpp_parts_list_gives_one_of_each_filter_in_the_fill_plan(order, name, count):
    codes = ("37S40060", "CRT1023KIT") if order in {"794", "797"} else ()
    raw = photo(name, *codes, quantity=count, source_number=order, plate="А123ВС797", mileage=123456, total=2500)
    raw.works[0].price = Decimal(2500) / count
    raw.works[0].amount = 2500
    raw.materials = [MaterialProposal(name="Масло АКПП", source_work=0, quantity=7, unit="л",
                                      one_c_ref="oil", source="service_oil_answer:gearbox")]

    result = enrich_draft(raw, AKPP_FILTERS)

    assert result.works[0].name == name
    assert result.works[0].part_codes == ["37S40060", "CRT1023KIT"]
    assert quantities(result) == [(7, "л"), (1, "шт"), (1, "шт")]
    assert not doubts(result)
    assert enrich_draft(result, AKPP_FILTERS) == result
    plan = prepare_fill(result, catalog=AKPP_FILTERS)
    assert [(row.article, row.quantity) for row in plan.materials] == [
        (None, 7), ("37S40060", 1), ("CRT1023KIT", 1),
    ]


def test_akpp_shorthand_preserves_confirmed_quantity_and_only_fills_the_other_part():
    raw = photo("АКПП (37S40060) (CRT1023KIT) 0707", "37S40060", "CRT1023KIT")
    raw.materials = [MaterialProposal(name=AKPP_FILTERS.items[0].name, article="37S40060", source_work=0,
                                      quantity=3, unit="шт", quantity_confirmed_for_work=1)]
    result = enrich_draft(raw, AKPP_FILTERS)
    assert quantities(result) == [(3, "шт"), (1, "шт")]
    assert result.materials[0] == raw.materials[0]


@pytest.mark.parametrize("name", [
    "ремонт АКПП (DFT425CF)", "АКПП (DFT425CF) 2 шт", "АКПП (DFT425CF) 0707 2 шт",
    "АКПП (DFT425CF) 0708", "АКПП (DFT425CF) (DFT425CF) 0707", "АКПП (DFT425CF) (4WD) 0707",
])
def test_qualified_akpp_is_not_treated_as_maintenance(name):
    raw = photo(name, "DFT425CF")
    assert quantities(enrich_draft(raw, STOCK)) == [(None, "шт")]


def test_does_not_guess_cabin_filter_but_norms_the_confirmed_card():
    engine = CatalogItem(id="engine", name="Фильтр масляный Gac M8 - BIG FILTER GB142")
    air = CatalogItem(id="air", name="Фильтр воздушный Gac M8 -  GB95195")
    cabin = CatalogItem(id="cabin", name="Фильтр салона Gac M8 - GB98066")
    alternative = CatalogItem(id="alt", name="Фильтр салонный GB98066 Camry70")
    stock = CatalogSnapshot(source_sha256="test", items=[engine, air, cabin, alternative])
    raw = photo("то ДВС (GB-98066)(GB-95195)(GB-142)GAC", source_number="335")
    result = enrich_draft(raw, stock)
    assert quantities(result) == [(None, "шт"), (1, "шт"), (1, "шт")]
    assert result.materials[0].catalog_id is None
    assert set(result.materials[0].candidates) == {cabin.id, alternative.id}

    alias = {"GB98066": MaterialAlias("", cabin.name, "GB98066")}
    confirmed = confirmed_material_defaults(result, stock, alias)
    assert quantities(confirmed) == [(1, "шт")] * 3
    assert confirmed.materials[0].catalog_id == cabin.id

    raw.works[0].name += " 2 шт"
    assert all(row.quantity is None for row in enrich_draft(raw, stock, aliases=alias).materials)


def test_approved_stock_cards_supply_one_piece_each_for_a_single_work():
    brakes = enrich_draft(photo(BRAKE_WORK, "SP2545"), STOCK)
    filters = enrich_draft(photo(GEARBOX_WORK, "DFT425", "QF11B00093"), STOCK, aliases=ALIASES)
    assert quantities(brakes) == [(Decimal(1), "шт")]
    assert quantities(filters) == [(Decimal(1), "шт"), (Decimal(1), "шт")]
    assert [row.article for row in filters.materials] == ["DFT425", "QF11B00093"]
    assert [row.catalog_id for row in filters.materials] == ["fine", "coarse"]
    assert not doubts(brakes) and not doubts(filters)
    assert enrich_draft(brakes, STOCK) == brakes
    assert confirmed_material_defaults(filters, STOCK, ALIASES) == filters


def test_order_318_assigns_a_separate_pad_set_per_axle_and_two_lamps():
    rear = CatalogItem(id="rear-318", name="Колодки тормозные задние Geely Atlas PRO - SP1239")
    front = CatalogItem(id="front-318", name="Колодки тормозные передние Geely Atlas Pro -  SANGSIN SP2279")
    lamp = CatalogItem(id="lamp", name="Лампа HB3 N9005", article="N9005")
    catalog = CatalogSnapshot(source_sha256="test", items=[rear, front, lamp])
    raw = photo("замена колодки (SP1239)", "SP1239", source_number="318", photo_header_first=PhotoHeaderReading(
        vehicle_line_as_printed=None, plate=None, vin=None, mileage=None, uncertain_positions=[],
    ))
    raw.works.extend([
        WorkLine(name="замена колодки (SP2279) X70", quantity=1, part_codes=["SP2279"]),
        WorkLine(name="замена лампа HB3 (N9005) X70", quantity=2, part_codes=["N9005"]),
    ])

    result = enrich_draft(raw, catalog)

    assert [(row.source_work, row.article, row.catalog_id) for row in result.materials] == [
        (0, "SP1239", rear.id), (1, "SP2279", front.id), (2, "N9005", lamp.id),
    ]
    assert quantities(result) == [(Decimal(1), "шт"), (Decimal(1), "шт"), (Decimal(2), "шт")]
    assert not doubts(result)
    assert enrich_draft(result, catalog) == result


def test_exact_stock_match_supplies_one_set_for_an_unknown_brake_pad_article_and_brand():
    result = enrich_draft(photo(FRONT_BRAKE_WORK, "NBX8147"), FRONT_STOCK)

    row, = result.materials
    assert (row.name, row.catalog_id, row.quantity, row.unit) == (FRONT_PADS.name, FRONT_PADS.id, Decimal(1), "шт")
    assert not doubts(result)


@pytest.mark.parametrize("count", [None, 2, Decimal("1.5")])
def test_generic_brake_pad_norm_requires_exactly_one_operation(count):
    result = enrich_draft(photo(FRONT_BRAKE_WORK, "NBX8147", quantity=count), FRONT_STOCK)

    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]


def test_generic_brake_pad_norm_waits_for_an_unresolved_photo_article():
    raw = photo(FRONT_BRAKE_WORK, "NBX8147")
    raw.works[0].photo_reading = PhotoWorkReading(
        first_name=FRONT_BRAKE_WORK, first_bracket_articles=["NBX8147"], first_articles=["NBX8147"],
        first_column_articles=[], article_issue="Неясная цифра артикула",
    )

    result = enrich_draft(raw, FRONT_STOCK)

    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]


def test_same_axle_repeated_with_another_article_requires_manual_quantities():
    second = CatalogItem(id="another-front", name="Колодки тормозные передние Geely Atlas Pro - ACME BP7412")
    catalog = FRONT_STOCK.model_copy(update={"items": [FRONT_PADS, second]})
    raw = photo(FRONT_BRAKE_WORK, "NBX8147")
    raw.works.append(WorkLine(name="замена колодок передних (BP7412)", quantity=1, part_codes=["BP7412"]))

    assert doubts(enrich_draft(raw, catalog)) == ["materials.0", "materials.1"]

    raw.works[1].performed = False
    assert quantities(enrich_draft(raw, catalog)) == [(Decimal(1), "шт")]


@pytest.mark.parametrize("name", [
    "замена задних тормозных колодок (NBX8147)",
    "замена передних колодок (NBX8147) + замена суппорта",
    "проверка передних колодок (NBX8147)",
])
def test_generic_brake_pad_norm_leaves_ambiguous_or_unrelated_work_pending(name):
    result = enrich_draft(photo(name, "NBX8147"), FRONT_STOCK)

    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]


def test_generic_brake_pad_norm_requires_an_exact_unambiguous_stock_card():
    rival = FRONT_PADS.model_copy(update={"id": "rival", "name": FRONT_PADS.name.replace("NIPPON", "ACME")})
    conflicting_article = FRONT_PADS.model_copy(update={"article": "NBX8127"})
    terminals = FRONT_PADS.model_copy(update={"name": "Колодки клеммные передние - NIPPON NBX8147"})
    parking = FRONT_PADS.model_copy(update={"name": "Колодки стояночного тормоза - NIPPON NBX8147"})
    for items in ([], [FRONT_PADS, rival], [conflicting_article], [terminals], [parking]):
        catalog = FRONT_STOCK.model_copy(update={"items": items})
        result = enrich_draft(photo(FRONT_BRAKE_WORK, "NBX8147"), catalog)
        assert result.materials[0].quantity is None, items
        assert doubts(result) == ["materials.0"]


def test_generic_brake_pad_norm_uses_the_work_axle_when_the_stock_card_omits_it():
    unspecified_axle = FRONT_PADS.model_copy(update={"name": FRONT_PADS.name.replace("передние ", "")})
    catalog = FRONT_STOCK.model_copy(update={"items": [unspecified_axle]})

    assigned = enrich_draft(photo(FRONT_BRAKE_WORK, "NBX8147"), catalog)
    pending = enrich_draft(photo("замена тормозных колодок (NBX8147)", "NBX8147"), catalog)

    assert quantities(assigned) == [(Decimal(1), "шт")]
    assert not doubts(assigned)
    assert pending.materials[0].quantity is None
    assert doubts(pending) == ["materials.0"]


def test_automatic_generic_brake_pad_quantity_is_rechecked_against_current_stock():
    result = enrich_draft(photo(FRONT_BRAKE_WORK, "NBX8147"), FRONT_STOCK)
    assert result.materials[0].quantity == 1
    rival = FRONT_PADS.model_copy(update={"id": "rival", "name": FRONT_PADS.name.replace("NIPPON", "ACME")})
    changed = FRONT_STOCK.model_copy(update={"items": [FRONT_PADS, rival]})

    reopened = confirmed_material_defaults(result, changed, {})

    assert reopened.materials[0].quantity is None
    assert doubts(reopened) == ["materials.0"]


def test_generic_brake_pad_norm_preserves_a_confirmed_manual_quantity():
    raw = photo(FRONT_BRAKE_WORK, "NBX8147", quantity=2)
    raw.materials = [MaterialProposal(name=FRONT_PADS.name, article="NBX8147", source_work=0,
                                      quantity=3, unit="компл", quantity_confirmed_for_work=2)]

    result = enrich_draft(raw, FRONT_STOCK)

    assert quantities(result) == [(Decimal(3), "компл")]
    assert not doubts(result)


@pytest.mark.parametrize("name,article", [
    ("замена колодок передних (SP2545)", "SP2545"),
    ("замена колодок (SP2545) зад + замена суппорта", "SP2545"),
    ("замена масла мкпп (QF11B00093)", "QF11B00093"),
    ("ТО АКПП (QF11B00093), если требуется", "QF11B00093"),
])
def test_norm_does_not_apply_to_a_different_or_ambiguous_work(name, article):
    result = enrich_draft(photo(name, article), STOCK)
    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]


@pytest.mark.parametrize("amount", [None, 0, Decimal("1.5")])
def test_gearbox_norm_requires_a_positive_whole_count(amount):
    result = enrich_draft(photo(GEARBOX_WORK, "DFT425", "QF11B00093", quantity=amount), STOCK, aliases=ALIASES)
    assert [row.quantity for row in result.materials] == [None, None]
    assert doubts(result) == ["materials.0", "materials.1"]


def test_one_piece_per_gearbox_service_line_even_with_several_work_units():
    raw = photo(GEARBOX_WORK, "DFT425", "QF11B00093", quantity=2)
    raw.works.append(WorkLine(name="ТО АКПП (QF11B00093)", quantity=1, part_codes=["QF11B00093"]))
    result = enrich_draft(raw, STOCK, aliases=ALIASES)
    assert quantities(result) == [(Decimal(1), "шт"), (Decimal(1), "шт"), (Decimal(1), "шт")]
    assert [row.source_work for row in result.materials] == [0, 0, 1]
    assert not doubts(result)
    raw.works[1].performed = False
    assert quantities(enrich_draft(raw, STOCK, aliases=ALIASES)) == [(Decimal(1), "шт"), (Decimal(1), "шт")]


@pytest.mark.parametrize(("work", "label"), [
    ("ТО КПП", "КПП"), ("ТО вариатора", "вариатора"), ("ТО РКПП", "РКПП"), ("ТО МКПП", "МКПП"),
    ("замена масла робота", "робота"),
])
def test_gearbox_service_fills_one_per_distinct_exact_stock_consumable(work, label):
    stock = CatalogSnapshot(source_sha256="test", items=[
        CatalogItem(id="gear-filter", name=f"Фильтр {label} FilterM FG9010", article="FG9010"),
        CatalogItem(id="gear-gasket", name=f"Прокладка поддона {label} ACME PG1250", article="PG1250"),
    ])
    raw = photo(f"{work} (FG9010)(PG1250)", quantity=2)

    result = enrich_draft(raw, stock)

    assert [row.catalog_id for row in result.materials] == ["gear-filter", "gear-gasket"]
    assert quantities(result) == [(Decimal(1), "шт"), (Decimal(1), "шт")]
    assert not doubts(result)
    assert enrich_draft(result, stock) == result


def test_gearbox_service_keeps_ambiguous_parts_pending_and_preserves_a_manual_quantity():
    extra = CatalogItem(id="another-fine", name="Фильтр тонкой очистки АКПП ACME FG9010", article="FG9010")
    stock = STOCK.model_copy(update={"items": [*STOCK.items, extra]})
    raw = photo("ТО АКПП (DFT425CF)(QF11B00093)(FG9010)", "DFT425CF", "QF11B00093", "FG9010")
    raw.materials = [MaterialProposal(name=COARSE.name, article="QF11B00093", source_work=0,
                                      quantity=3, unit="шт", source="document", quantity_confirmed_for_work=1)]

    result = enrich_draft(raw, stock)

    assert result.materials[0] == raw.materials[0]
    assert quantities(result) == [(3, "шт"), (None, "шт"), (None, "шт")]
    assert doubts(result) == ["materials.1", "materials.2"]


def test_article_completion_needs_a_material_confirmation_and_uses_current_stock():
    pending = enrich_draft(photo(GEARBOX_WORK, "DFT425", "QF11B00093"), STOCK)
    assert quantities(pending) == [(None, None), (Decimal(1), "шт")]
    chosen = confirmed_material_defaults(pending, STOCK, ALIASES)
    assert quantities(chosen) == [(Decimal(1), "шт"), (Decimal(1), "шт")]
    changed = STOCK.model_copy(update={"items": [COARSE]})
    assert doubts(confirmed_material_defaults(chosen, changed, ALIASES)) == ["materials.0"]


def test_full_fine_filter_code_matches_a_named_stock_card_without_an_alias():
    result = enrich_draft(photo("Работы по замене масла АКПП (DFT425CF).", "DFT425CF"), STOCK)
    assert quantities(result) == [(Decimal(1), "шт")]
    assert result.materials[0].catalog_id == FINE.id


def test_duplicate_or_other_manufacturers_stock_cards_do_not_apply_the_norm():
    raw = photo(BRAKE_WORK, "SP2545")
    other = BRAKES.model_copy(update={"id": "other", "name": BRAKES.name.replace("SANGSIN", "OTHER")})
    front = BRAKES.model_copy(update={"name": BRAKES.name.replace("задние", "передние")})
    different_article = BRAKES.model_copy(update={"article": "SP2546"})
    for items in ([], [other], [BRAKES, other], [front], [different_article]):
        assert doubts(enrich_draft(raw, STOCK.model_copy(update={"items": items}))) == ["materials.0"]


def test_an_unrelated_legacy_operation_keeps_its_existing_quantity_default():
    raw = photo("Слесарные работы", "QF11B00093")
    raw.materials = [MaterialProposal(name=COARSE.name, article="QF11B00093", source_work=0,
                                      quantity=1, unit="шт", source="document; default_quantity_1")]
    assert enrich_draft(raw, STOCK) == raw


def test_approved_norm_is_rechecked_after_work_edits_and_preserves_manual_quantity_and_units():
    raw = photo(BRAKE_WORK, "SP2545")
    result = enrich_draft(raw, STOCK)
    result.works[0].quantity = 2
    review_material_quantities(result)
    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]
    result.materials[0].quantity = 3
    result.materials[0].quantity_confirmed_for_work = 2
    assert quantities(enrich_draft(result, STOCK)) == [(Decimal(3), "шт")]
    raw.materials = [MaterialProposal(name=BRAKES.name, article="SP2545", source_work=0, unit="компл")]
    assert quantities(enrich_draft(raw, STOCK)) == [(None, "компл")]
    raw.materials[0].quantity = 1
    assert quantities(enrich_draft(raw, STOCK)) == [(Decimal(1), "компл")]


@pytest.mark.parametrize("quantity", [1, 3])
def test_manual_quantity_can_be_entered_before_operation_count(quantity):
    draft = enrich_draft(photo(BRAKE_WORK, "SP2545", quantity=None), STOCK)
    row, = draft.materials
    row.quantity = quantity
    row.source = confirm_quantity_without_work_count(row)
    assert not doubts(draft)
    assert enrich_draft(draft, STOCK) == draft
    draft.works[0].quantity = 2
    review_material_quantities(draft)
    assert row.quantity is None and doubts(draft) == ["materials.0"]


def test_old_manually_entered_nondefault_quantity_survives_unknown_operation_count():
    draft = enrich_draft(photo(BRAKE_WORK, "SP2545", quantity=None), STOCK)
    draft.materials[0].quantity = 3
    review_material_quantities(draft)
    assert draft.materials[0].quantity == 3 and not doubts(draft)


BEARING = CatalogItem(id="bearing", name="Подшипник ступицы задней - ACME BH31491")
ARM = CatalogItem(id="arm", name="Рычаг задний - ACME AX65131")
GENERAL_STOCK = CatalogSnapshot(source_sha256="b" * 64, items=[BEARING, ARM])


ENGINE_FILTER = CatalogItem(id="oil-filter", name="Фильтр масляный Chery/Exeed - BRAVE BRF213")
AIR_FILTER = CatalogItem(id="air-filter", name="Фильтр воздушный Chery/Exeed/Tenet - ASIN.FA2518")
CABIN_FILTER = CatalogItem(id="cabin-filter", name="Фильтр салонный Chery - TSN 9738")
FILTER_STOCK = CatalogSnapshot(source_sha256="b" * 64, items=[ENGINE_FILTER, AIR_FILTER, CABIN_FILTER])
FILTER_ALIASES = {"FA258": MaterialAlias("", AIR_FILTER.name, "ASIN.FA2518")}
ENGINE_WORK = "то двс (BR.F.2.13)(FA258)7777"
SLASH_ENGINE_WORK = "то двс (BR.F.2.13)/(FA258)7777"


@pytest.mark.parametrize(("name", "order"), [(ENGINE_WORK, "310"), (SLASH_ENGINE_WORK, "311")])
def test_engine_service_fills_one_of_each_documented_filter(name, order):
    raw = photo(name, quantity=2, source_number=order, plate="А123ВС797", mileage=123456, total=1000)
    raw.works[0].price = 500
    raw.works[0].amount = 1000
    raw.materials = [MaterialProposal(name="Масло моторное SAE 5W-40", source_work=0,
                                      quantity=5, unit="л", one_c_ref="oil", source="service_oil_answer:engine")]

    result = enrich_draft(raw, FILTER_STOCK, aliases=FILTER_ALIASES)

    assert quantities(result) == [(5, "л"), (1, "шт"), (1, "шт")]
    assert result.materials[0] == raw.materials[0]
    assert result.works[0].name == name
    assert [row.article for row in result.materials[1:]] == ["BR.F.2.13", "FA258"]
    assert not doubts(result)
    plan = prepare_fill(result, catalog=FILTER_STOCK, aliases=FILTER_ALIASES)
    assert [(row.name, row.quantity) for row in plan.materials] == [
        (raw.materials[0].name, 5), (ENGINE_FILTER.name, 1), (AIR_FILTER.name, 1),
    ]
    assert enrich_draft(result, FILTER_STOCK, aliases=FILTER_ALIASES) == result


def retained_engine_filters(**draft_fields):
    raw = photo(ENGINE_WORK, "BR.F.2.13", "FA258", quantity=2, **draft_fields)
    raw.works[0].one_c_name = "ТО ДВС"
    raw.materials = [
        MaterialProposal(name=ENGINE_FILTER.name, article="BR.F.2.13", catalog_id=ENGINE_FILTER.id, source_work=0,
                         unit="шт", source="document; default_quantity_1"),
        MaterialProposal(name=AIR_FILTER.name, article="FA258", catalog_id=AIR_FILTER.id, source_work=0,
                         unit="шт", source="document; default_quantity_1; confirmed_article"),
    ]
    return raw


def test_retained_engine_filter_amounts_are_restored_and_survive_work_count_edits():
    raw = retained_engine_filters()

    result = confirmed_material_defaults(raw, FILTER_STOCK, FILTER_ALIASES)
    assert quantities(result) == [(1, "шт"), (1, "шт")]
    result.works[0].quantity = Decimal(3)
    assert not doubts(result)
    recalculated = confirmed_material_defaults(result, FILTER_STOCK, FILTER_ALIASES)
    assert recalculated == result


def test_unlisted_skus_follow_the_norm_but_two_filters_of_one_kind_require_confirmation():
    oil = CatalogItem(id="different-oil", name="Фильтр масляный ACME TF32198", article="TF32198")
    cabin = CatalogItem(id="different-cabin", name="Фильтр салонный ACME BN81992", article="BN81992")
    alternative = CatalogItem(id="other-oil", name="Фильтр масляный ACME TF32199", article="TF32199")
    stock = FILTER_STOCK.model_copy(update={"items": [oil, cabin, alternative]})
    raw = photo("ТО ДВС (TF32198, BN81992)", "TF32198", "BN81992", quantity=3)
    assert quantities(enrich_draft(raw, stock)) == [(1, "шт"), (1, "шт")]

    raw.works[0].name = "ТО ДВС (TF32198, BN81992, TF32199)"
    raw.works[0].part_codes.append("TF32199")
    result = enrich_draft(raw, stock)
    assert quantities(result) == [(None, "шт"), (1, "шт"), (None, "шт")]
    assert doubts(result) == ["materials.0", "materials.2"]


def test_duplicate_stock_card_reopens_only_the_affected_engine_filter():
    raw = retained_engine_filters()
    result = confirmed_material_defaults(raw, FILTER_STOCK, FILTER_ALIASES)
    rival = CatalogItem(id="competing", name="Фильтр масляный другого бренда", article="BRF213")
    changed_stock = FILTER_STOCK.model_copy(update={"items": [*FILTER_STOCK.items, rival]})

    unresolved = confirmed_material_defaults(result, changed_stock, FILTER_ALIASES)

    assert quantities(unresolved) == [(None, "шт"), (1, "шт")]
    assert doubts(unresolved) == ["materials.0"]


def test_order_312_accepts_the_exact_stock_brand_prefix_in_the_filter_name():
    cabin = CatalogItem(id="cabin-312", name="Фильтр салонный Geely Atlas Pro - ASINFC2853")
    stock = FILTER_STOCK.model_copy(update={"items": [cabin]})
    raw = photo("ТО ДВС (FC2853)", "FC2853", source_number="312")

    result = enrich_draft(raw, stock)

    assert quantities(result) == [(1, "шт")]
    assert result.materials[0].catalog_id == cabin.id
    assert not doubts(result)
    assert confirmed_material_defaults(result, stock, {}) == result


def test_engine_service_filter_quantity_does_not_accept_a_close_article_or_duplicate():
    cabin = CatalogItem(id="cabin-312", name="Фильтр салонный Geely Atlas Pro - ASINFC2853")
    alternate = CatalogItem(id="alternate", name="Фильтр салонный Geely Atlas Pro - AMD.FC2853")
    for source, cards, candidates in (
        ("ASINFC2854", [cabin], [cabin.id]),
        ("FC2853", [cabin, alternate], [cabin.id, alternate.id]),
    ):
        raw = photo(f"ТО ДВС ({source})", source)
        stock = FILTER_STOCK.model_copy(update={"items": cards})

        result = enrich_draft(raw, stock)

        assert result.materials[0].candidates == candidates
        assert quantities(result) == [(None, "шт")]
        assert doubts(result) == ["materials.0"]


@pytest.mark.parametrize("count", [1, 2])
def test_order_311_repairs_legacy_defaults_and_preserves_explicit_filter_quantity(count):
    raw = retained_engine_filters(source_number="311")
    raw.works[0].name = SLASH_ENGINE_WORK
    raw.works[0].quantity = Decimal(count)
    explicit, automatic = raw.materials
    explicit.quantity = Decimal(3)
    explicit.source = "document"
    automatic.quantity = Decimal(1)

    for result in (enrich_draft(raw, FILTER_STOCK, aliases=FILTER_ALIASES),
                   confirmed_material_defaults(raw, FILTER_STOCK, FILTER_ALIASES)):
        assert quantities(result) == [(3, "шт"), (1, "шт")]
        assert result.materials[0] == explicit
        assert not doubts(result)
        result.works[0].quantity = Decimal(count + 1)
        assert not doubts(result)
        recalculated = confirmed_material_defaults(result, FILTER_STOCK, FILTER_ALIASES)
        assert recalculated == result


def test_repeated_printed_filter_article_does_not_infer_one_item_per_operation():
    raw = photo("ТО ДВС (BR.F.2.13)(BR.F.2.13)", "BR.F.2.13", quantity=2)
    result = enrich_draft(raw, FILTER_STOCK)
    assert quantities(result) == [(None, "шт")]
    assert doubts(result) == ["materials.0"]


@pytest.mark.parametrize("name", ["ТО ДВС (BR.F.2.13), если требуется", "ТО ДВС (BR.F.2.13) без замены фильтра"])
def test_conditional_engine_service_requires_filter_quantity_confirmation(name):
    raw = photo(name, "BR.F.2.13")
    result = enrich_draft(raw, FILTER_STOCK)
    assert quantities(result) == [(None, "шт")]
    assert doubts(result) == ["materials.0"]


@pytest.mark.parametrize("count", [None, 0, Decimal("1.5")])
def test_engine_service_filter_norm_requires_a_positive_whole_count(count):
    raw = photo(ENGINE_WORK, quantity=count)
    result = enrich_draft(raw, FILTER_STOCK, aliases=FILTER_ALIASES)
    assert quantities(result) == [(None, "шт"), (None, "шт")]
    assert doubts(result) == ["materials.0", "materials.1"]


def test_engine_filter_rule_preserves_a_manual_quantity_and_a_printed_nonpiece_unit():
    raw = photo(ENGINE_WORK, "BR.F.2.13", "FA258", quantity=2)
    raw.materials = [
        MaterialProposal(name=ENGINE_FILTER.name, article="BR.F.2.13", source_work=0,
                         quantity=7, unit="шт", source="manual"),
        MaterialProposal(name=AIR_FILTER.name, article="FA258", source_work=0,
                         quantity=1, unit="компл", price=300, amount=300),
    ]
    for row in enrich_draft(raw, FILTER_STOCK, aliases=FILTER_ALIASES).materials:
        source_row = next(original for original in raw.materials if original.article == row.article)
        assert (row.quantity, row.unit, row.price, row.amount) == (
            source_row.quantity, source_row.unit, source_row.price, source_row.amount,
        )


def test_work_count_applies_to_an_unlisted_article_even_with_local_work_wording():
    raw = photo("Замена расходника зад (BH31491)", "BH31491", quantity=3)
    raw.works.extend([
        WorkLine(name="Замена заднего подшипника (BH31491)", quantity=2, part_codes=["BH31491"]),
        WorkLine(name="Замена рычага заднего (AX65131)", quantity=5, part_codes=["AX65131"]),
    ])
    result = enrich_draft(raw, GENERAL_STOCK)

    assert [(row.source_work, row.catalog_id, row.quantity, row.unit) for row in result.materials] == [
        (0, BEARING.id, 3, "шт"), (1, BEARING.id, 2, "шт"), (2, ARM.id, 5, "шт"),
    ]
    assert not doubts(result)
    assert enrich_draft(result, GENERAL_STOCK) == result

    result.works[1].quantity = Decimal(4)
    assert doubts(result) == ["materials.1"]
    assert quantities(confirmed_material_defaults(result, GENERAL_STOCK, {})) == [(3, "шт"), (4, "шт"), (5, "шт")]


def test_each_explicitly_named_piece_of_a_combined_replacement_uses_its_count():
    raw = photo("Замена подшипника и рычага заднего (BH31491, AX65131)", "BH31491", "AX65131", quantity=4)
    result = enrich_draft(raw, GENERAL_STOCK)
    assert quantities(result) == [(Decimal(4), "шт"), (Decimal(4), "шт")]
    assert not doubts(result)

    raw.works[0].name = "Замена подшипника (BH31491) (AX65131)"
    assert quantities(enrich_draft(raw, GENERAL_STOCK)) == [(None, "шт"), (None, "шт")]
    raw.works[0].name = "Замена подшипника или рычага (BH31491, AX65131)"
    assert quantities(enrich_draft(raw, GENERAL_STOCK)) == [(None, "шт"), (None, "шт")]


@pytest.mark.parametrize("count", [None, 0, Decimal("1.5")])
def test_work_count_must_be_a_positive_whole_number(count):
    result = enrich_draft(photo("Замена подшипника (BH31491)", "BH31491", quantity=count), GENERAL_STOCK)
    assert result.materials[0].quantity is None
    assert doubts(result) == ["materials.0"]


def test_work_piece_rule_preserves_explicit_amounts_and_excludes_kits_and_litres():
    kit = CatalogItem(id="kit", name="Набор прокладок", article="PC12311")
    oil = CatalogItem(id="oil", name="Масло моторное SAE 5W-40", article="PC95141")
    catalog = GENERAL_STOCK.model_copy(update={"items": [BEARING, kit, oil]})
    raw = photo("Замена подшипника (BH31491)", "BH31491", quantity=2)
    raw.works.extend([
        WorkLine(name="Замена прокладки (PC12311)", quantity=3, part_codes=["PC12311"]),
        WorkLine(name="Замена масла (PC95141)", quantity=2, part_codes=["PC95141"]),
    ])
    raw.materials = [MaterialProposal(name=BEARING.name, article="BH31491", source_work=0,
                                      quantity=1, unit="шт", price=100, amount=100)]

    result = enrich_draft(raw, catalog)

    assert quantities(result) == [(1, "шт"), (None, "шт"), (None, "л")]
    assert result.materials[0] == raw.materials[0]


TIMING_KIT = CatalogItem(id="timing-kit", name="Комплект ГРМ Geely Atlas PRO - CONTINENTAL\tCT1221K1")
TIMING_STOCK = CatalogSnapshot(source_sha256="a" * 64, items=[TIMING_KIT])
TIMING_WORK = "замена грм (CT 1221 K1)"


def test_uses_the_linked_timing_kit_for_the_visual_article():
    raw = photo("замена грм (СТ 1221 K1)", "СТ 1221 K1", source_number="334",
                photo_header_first=PhotoHeaderReading(
                    vehicle_line_as_printed=None, plate=None, vin=None, mileage=None, uncertain_positions=[],
                ))
    prepared = enrich_draft(raw, TIMING_STOCK)
    row, = prepared.materials
    assert (row.article, row.catalog_id) == ("СТ 1221 K1", TIMING_KIT.id)
    assert quantities(prepared) == [(Decimal(1), "шт")]
    assert not doubts(prepared)
    assert confirmed_material_defaults(prepared, TIMING_STOCK, {}) == prepared

    rival = TIMING_KIT.model_copy(update={"id": "rival"})
    ambiguous = TIMING_STOCK.model_copy(update={"items": [TIMING_KIT, rival]})
    assert quantities(enrich_draft(raw, ambiguous)) == [(None, "шт")]


@pytest.mark.parametrize("count", [1, 3])
def test_timing_kit_counts_whole_kits_for_each_replacement_on_intake_and_reopen(count):
    raw = photo(TIMING_WORK, "CT 1221 K1", quantity=count, source_number="312")
    prepared = enrich_draft(raw, TIMING_STOCK)
    row, = prepared.materials
    assert (row.article, row.name, row.quantity, row.unit) == ("CT 1221 K1", TIMING_KIT.name, count, "шт")
    assert not doubts(prepared)

    row.quantity = None
    assert doubts(prepared) == ["materials.0"]
    reopened = confirmed_material_defaults(prepared, TIMING_STOCK, {})
    assert quantities(reopened) == [(Decimal(count), "шт")]
    assert not doubts(reopened)
    fill_row, = prepare_fill(reopened, catalog=TIMING_STOCK).materials
    assert fill_row.quantity == count


@pytest.mark.parametrize("count", [None, 0, Decimal("1.5")])
def test_timing_kit_leaves_an_unknown_operation_count_for_review(count):
    draft = enrich_draft(photo(TIMING_WORK, "CT 1221 K1", quantity=count), TIMING_STOCK)
    assert quantities(draft) == [(None, "шт")]
    assert doubts(draft) == ["materials.0"]


def test_timing_kit_accepts_other_complete_kit_articles_without_counting_components():
    variant = CatalogItem(id="other-kit", name="Комплект цепи ГРМ ACME XP234", article="XP234")
    stock = TIMING_STOCK.model_copy(update={"items": [variant]})
    draft = photo("Замена комплекта цепи ГРМ (XP234)", "XP234", quantity=2)
    assert quantities(enrich_draft(draft, stock)) == [(Decimal(2), "шт")]

    draft = photo(TIMING_WORK, "CT 1221 K1", quantity=2)
    ready = enrich_draft(draft, TIMING_STOCK)
    rivals = [
        [TIMING_KIT.model_copy(update={"name": "Ремень ГРМ CT1221K1"})],
        [TIMING_KIT.model_copy(update={"name": "Набор прокладок CT1221K1"})],
        [TIMING_KIT, TIMING_KIT.model_copy(update={"id": "rival"})],
    ]
    for items in rivals:
        stock = TIMING_STOCK.model_copy(update={"items": items})
        reopened = confirmed_material_defaults(ready, stock, {})
        assert reopened.materials[0].quantity is None
        assert doubts(reopened) == ["materials.0"]

    draft.works[0].name = TIMING_WORK + " или замена ролика"
    assert quantities(enrich_draft(draft, TIMING_STOCK)) == [(None, "шт")]
    draft.works[0].name = "Замена ГРМ и ролика (CT 1221 K1, XP234)"
    draft.works[0].part_codes.append("XP234")
    roller = CatalogItem(id="roller", name="Ролик ГРМ XP234", article="XP234")
    stock = TIMING_STOCK.model_copy(update={"items": [TIMING_KIT, roller]})
    assert quantities(enrich_draft(draft, stock)) == [(None, "шт"), (None, "шт")]


@pytest.mark.parametrize("documented", [True, False])
def test_timing_kit_preserves_an_explicit_material_quantity(documented):
    raw = photo(TIMING_WORK, "CT 1221 K1", quantity=2)
    material = MaterialProposal(name=TIMING_KIT.name, article="CT 1221 K1", source_work=0,
                                quantity=3, unit="шт", source="document" if documented else "manual",
                                price=100 if documented else None, amount=300 if documented else None)
    raw.materials = [material]
    assert enrich_draft(raw, TIMING_STOCK).materials == [material]


def test_work_piece_does_not_count_an_unresolved_catalog_variant():
    original = photo("Замена подшипника (BH31491)", "BH31491", quantity=2)
    candidate = enrich_draft(original, GENERAL_STOCK)
    competing = BEARING.model_copy(update={"id": "second", "name": "Подшипник ступицы передней ACME BH31491"})
    changed = GENERAL_STOCK.model_copy(update={"items": [BEARING, competing]})
    for stock in (None, changed):
        assert confirmed_material_defaults(candidate, stock, {}).materials[0].quantity is None


@pytest.mark.parametrize(("name", "expected"), [
    ("Кронштейн MW5678 кузова", 3),
    ("Кронштейн MW56780 кузова", None),
    ("Кронштейн кузова MF12345 (кросс MW5678)", None),
    ("Кронштейн кузова MF12345 MW5678", None),
])
def test_paper_article_can_be_inside_a_stock_name_without_selecting_cross_references(name, expected):
    stock = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="bracket", name=name)])
    result = enrich_draft(photo("Замена расходника (MW5678)", "MW5678", quantity=3), stock)
    assert result.materials[0].quantity == expected


@pytest.mark.parametrize(("work_name", "expected"), [
    ("Замена амортизатора MW5678", None),
    ("Замена кроншт. MW5678", 3),
    ("Замена расходника MW5678", 3),
])
def test_piece_count_requires_review_when_the_work_and_stock_name_different_parts(work_name, expected):
    stock = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="bracket", name="Кронштейн кузова", article="MW5678"),
    ])
    result = enrich_draft(photo(work_name, "MW5678", quantity=3), stock)
    assert result.materials[0].quantity == expected


@pytest.mark.parametrize("stock_name", ["Фреон R134a", "Омывайка зимняя", "Расходный материал"])
def test_stock_name_with_unknown_measure_does_not_supply_a_piece_count(stock_name):
    stock = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="supplies", name=stock_name, article="MW5678"),
    ])
    result = enrich_draft(photo("Замена расходника (MW5678)", "MW5678", quantity=3), stock)
    assert quantities(result) == [(None, None)]
    assert doubts(result) == ["materials.0"]


@pytest.mark.parametrize(("kind", "legacy_amount"), [
    ("bearing", None), ("engine", None), ("engine", Decimal(1)), ("gearbox", None), ("timing", None),
])
async def test_restart_repairs_an_open_legacy_piece_without_changing_reviewed_and_queued_drafts(
    tmp_path, kind, legacy_amount,
):
    service = DraftService(Settings(
        _env_file=None, admin_id=100, initial_worker_ids="200",
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'work-materials.db'}",
        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
    ))
    await service.initialize()
    try:
        catalog = {"engine": FILTER_STOCK, "gearbox": AKPP_FILTERS,
                   "bearing": GENERAL_STOCK, "timing": TIMING_STOCK}[kind]
        await CatalogStore(service.sessions).replace("materials", catalog, expected_count=len(catalog.items))
        fields = dict(plate="А123ВС797", mileage=123456, total=1000)
        if kind == "engine":
            raw = retained_engine_filters(**fields)
            for material in raw.materials:
                material.quantity = legacy_amount
        elif kind == "gearbox":
            codes = ("37S40060", "CRT1023KIT")
            raw = photo("АКПП (37S40060) (CRT1023KIT) 0707", *codes, quantity=2, **fields)
            raw.materials = [
                MaterialProposal(name=item.name, article=code, catalog_id=item.id, source_work=0,
                                 unit="шт", source="document; default_quantity_1")
                for item, code in zip(catalog.items, codes, strict=True)
            ]
        elif kind == "timing":
            raw = photo(TIMING_WORK, "CT 1221 K1", quantity=2, **fields)
            raw.materials = [MaterialProposal(name=TIMING_KIT.name, article="CT 1221 K1", source_work=0,
                                              unit="шт", catalog_id=TIMING_KIT.id,
                                              source="document; quantity_from_work")]
        else:
            raw = photo("Замена подшипника зад (BH31491)", "BH31491", quantity=2, **fields)
            raw.materials = [MaterialProposal(name=BEARING.name, article="BH31491", source_work=0,
                                              unit="шт", catalog_id=BEARING.id, source="document; default_quantity_1")]
        raw.works[0].price = Decimal(500)
        raw.works[0].amount = Decimal(1000)
        _, _, opened = await stored_draft(service, content=raw)
        if kind == "engine":
            await service.remember_material_alias(200, opened.id, opened.version, 1, FILTER_ALIASES["FA258"])
        _, _, queued = await stored_draft(service, content=raw)
        _, _, reviewed = await stored_draft(service, content=raw)
        now = datetime.now(UTC)
        async with service.sessions.begin() as session:
            row = await session.get(DraftRow, reviewed.id)
            row.reviewed_version = reviewed.version
            session.add(FillJobRow(
                owner_id=200, draft_id=queued.id, version=queued.version, state="queued",
                attempt=1, detail="", pending_notice=False, queued_at=now, updated_at=now,
                prepared_plan={"original": True},
            ))

        await service.initialize(recover_interrupted=True)
        await service.initialize(recover_interrupted=True)

        repaired = await service.get_draft(200, opened.id)
        assert repaired.version == 2
        assert repaired.state == ("needs_clarification" if kind == "engine" else "ready_for_review")
        expected = [(1, "шт"), (1, "шт")] if kind in {"engine", "gearbox"} else [(2, "шт")]
        assert quantities(repaired.content) == expected
        assert not doubts(repaired.content)
        assert (await service.get_draft(200, queued.id)).content == queued.content
        assert (await service.get_draft(200, reviewed.id)).content == reviewed.content
        events = await service.audit_events(200, opened.id)
        assert [event["details"]["reason"] for event in events if event["action"] == "draft_changed"] == [
            "work_piece_quantities",
        ]
    finally:
        await service.close()
