import pytest

from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft, save_snapshot
from zakaz.one_c_fill import prepare_fill
from zakaz.parser import parse_order
from zakaz.work_match import work_lookup_queries, work_names_match


@pytest.mark.parametrize(("source", "presentation"), [
    ("замена термостат крышка", "Замена крышки термостата"),
    ("замена ванс", "ЗАМЕНА ВАНУСА"),
    ("замена печка раиатор", "ЗАМЕНА РАДИАТОРА ОТОПИТЕЛЯ ПЕЧКИ"),
    ("ремонт  рулевой рейки", "РЕМОНТ РУЛЕВОЙ РЕЙКИ"),
])
def test_equivalent_work_names(source, presentation):
    assert work_names_match(source, presentation)
    assert any(query.casefold() in presentation.casefold() for query in work_lookup_queries(source))


@pytest.mark.parametrize(("source", "articles"), [
    ("то двс (BR.F2.56) (FC2887)(FA2517)5050", ("BR.F2.56", "FC2887", "FA2517")),
    ("то двс (BR.F.2.13)(FA258)7777", ("BR.F.2.13", "FA258")),
    ("то двс (BR.F.2.13) / (FA258)7777", ("BR.F.2.13", "FA258")),
])
def test_engine_service_lookup_with_attached_numeric_note(source, articles):
    assert work_lookup_queries(source, articles)[0].upper() == "ТО ДВС"
    assert all(note not in query for query in work_lookup_queries(source, articles) for note in ("5050", "7777"))
    assert work_names_match(source, "ТО ДВС", articles)
    assert not work_names_match(source, "ТО ДВС+", articles)
    # A code the warehouse does not confirm does not change what the line is.
    assert work_names_match(source, "ТО ДВС", articles[:-1])


def test_engine_service_lookup_ignores_only_the_trailing_lar_annotation():
    source = "то двс (OF-102M)(FA2416) LaR"
    articles = ("OF-102M", "FA2416")
    assert work_lookup_queries(source, articles)[0].upper() == "ТО ДВС"
    assert all("lar" not in query.casefold() for query in work_lookup_queries(source, articles))
    assert work_names_match(source, "ТО ДВС", articles)
    assert not work_names_match(source, "ТО ДВС+", articles)
    # A code the warehouse does not confirm does not change what the line is.
    assert work_names_match(source, "ТО ДВС", articles[:-1])


def test_gearbox_shorthand_matches_maintenance_only_with_the_confirmed_article():
    source = "акпп (DFT425CF)"
    assert work_names_match(source, "ТО АКПП", ("DFT425CF",))
    assert work_lookup_queries(source, ("DFT425CF",))[0] == "то акпп"
    assert not work_names_match(source, "ТО АКПП")
    assert not work_names_match(source, "ТО АКПП", ("DFT425",))
    assert not work_names_match(source, "Замена масла АКПП", ("DFT425CF",))
    assert not work_names_match("ремонт " + source, "ТО АКПП", ("DFT425CF",))
    assert not work_names_match(source + " 2 шт", "ТО АКПП", ("DFT425CF",))


@pytest.mark.parametrize("tail", [" 2 шт", " М8", " без замены"])
def test_gac_shop_note_does_not_remove_meaningful_tails(tail):
    source = "то ДВС (GB-98066)(GB-95195)(GB-142)GAC"
    articles = ("GB-98066", "GB-95195", "GB-142")
    assert work_names_match(source, "ТО ДВС", articles)
    assert not work_names_match(source + tail, "ТО ДВС", articles)


@pytest.mark.parametrize("source", [
    "ТО ДВС+ (FA258)7777", "ТО ДВС (без замены) (FA258)7777",
    "Рекомендовано ТО ДВС (FA258)7777", "ТО ДВС (FA258)7777 отменено",
    "ТО КПП (FA258)7777", "ТО ДВС (FA258)7777 км", "ТО ДВС (FA258)9021", "ТО ДВС (FA258)\n5050",
])
def test_numeric_note_does_not_remove_service_qualifiers(source):
    assert not work_names_match(source, "ТО ДВС", ("FA258",))
    assert work_lookup_queries(source, ("FA258",))[0].upper() != "ТО ДВС"


@pytest.mark.parametrize("source", [
    "ТО ДВС (FA258)(LAR)", "ТО ДВС LAR (FA258)", "ТО ДВС+ (FA258) LAR", "ТО КПП (FA258) LAR",
    "ТО ДВС (FA258) LAR-2", "ТО ДВС (FA258) LAR отменено", "ТО ДВС (FA258)\nLAR",
])
def test_lar_is_preserved_outside_the_trailing_engine_service_annotation(source):
    assert any("LAR" in query for query in work_lookup_queries(source, ("FA258",)))
    assert not work_names_match(source, "ТО ДВС", ("FA258",))


@pytest.mark.parametrize(("source", "presentation"), [
    ("замена термостат крышка", "Замена термостата"),
    ("ремонт гбц", "Ремонт ДВС"),
    ("замена рычага переднего левого", "Замена рычага переднего правого"),
    ("замена прокладки ГБЦ", "Ремонт прокладки ГБЦ"),
    ("замена масла 5W-30", "Замена масла 5W-40"),
    ("ТО ДВС+", "ТО ДВС"),
    ("ТО ДВС++", "ТО ДВС+"),
    ("замена крышки", "Замена крышки (без снятия двигателя)"),
])
def test_different_part_operation_or_modifier_is_unmatched(source, presentation):
    assert not work_names_match(source, presentation)


@pytest.mark.parametrize(("source", "part_codes", "first_query", "different_work"), [
    ("ТО ДВС+ (FA123)", ("FA123",), "ТО ДВС+", "ТО ДВС"),
    ("Замена масла (5W-30) (AF12)", ("5W-30", "AF12"), "Замена масла (5W-30)", "Замена масла"),
    ("Замена ремня (2.0) (AR12)", ("2.0", "AR12"), "Замена ремня (2.0)", "Замена ремня"),
    ("Замена фильтра (без снятия) (AB12)", ("AB12",), "Замена фильтра (без снятия)", "Замена фильтра"),
    ("ТО ДВС (AB123-2)", ("AB123",), "ТО ДВС (AB123-2)", "ТО ДВС"),
    ("ТО ДВС AB123", ("AB123",), "ТО ДВС AB123", "ТО ДВС"),
    ("Замена фильтра (AB123) воздушного", ("AB123",), "Замена фильтра (AB123) воздушного", "Замена фильтра воздушного"),
    ("Замена (AB123)", ("AB123",), "Замена (AB123)", "Замена"),
])
def test_lookup_preserves_qualifiers_and_literal_catalogue_names(source, part_codes, first_query, different_work):
    queries = work_lookup_queries(source, part_codes)
    assert queries[0] == first_query and source in queries
    assert work_names_match(source, first_query, part_codes)
    assert work_names_match(source, source, part_codes)
    assert not work_names_match(source, different_work, part_codes)


@pytest.mark.parametrize(("service", "qualifier"), [
    ("Диагностика трансмиссии", "4WD"), ("Ремонт двигателя", "V6"),
    ("Ремонт коробки передач", "DSG7"), ("Замена ремня ГРМ", "1.6 TDI"),
    ("Диагностика двигателя", "M274"),
])
@pytest.mark.parametrize("only_in_description", [True, False])
def test_unverified_parser_codes_are_kept_in_the_work_lookup(service, qualifier, only_in_description, tmp_path):
    name = f"{service} ({qualifier})"
    draft = parse_order(f"Наименования работ\n1 {name} 1.00 500,00 500,00\nИтого работ\nИтого по заказ-наряду: 500,00")
    card = (CatalogItem(id="filter", name=f"Оригинальный фильтр для {qualifier}", article="G052182A2")
            if only_in_description else CatalogItem(id="other", name=f"Расходник - MODEL {qualifier}"))
    catalog = CatalogSnapshot(source_sha256="test", items=[card])
    path = tmp_path / "catalog.json"
    save_snapshot(catalog, path)
    draft = enrich_draft(draft, catalog)
    assert qualifier in draft.works[0].part_codes
    assert draft.materials[0].source_work == 0
    if qualifier in {"M274", "DSG7"}:
        assert draft.materials[0].catalog_id == card.id
    line, = prepare_fill(draft, catalog_path=path).works
    assert work_lookup_queries(line.name, line.part_codes)[0] == name
    assert not work_names_match(line.name, service, line.part_codes)
