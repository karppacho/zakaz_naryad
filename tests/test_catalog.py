from decimal import Decimal

from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft, find_materials
from zakaz.domain import Draft, MaterialProposal, WorkLine


def snapshot():
    return CatalogSnapshot(source_sha256="a" * 64, items=[
        CatalogItem(id="1", name="Свеча EXEED — TORCH LDK7RAIU"),
        CatalogItem(id="2", name="Ремень Gates 6pk1810"),
        CatalogItem(id="3", name="Ремень 6pk18100"),
        CatalogItem(id="4", name="Фильтр A", article="SAME123"),
        CatalogItem(id="5", name="Фильтр B", article="SAME123"),
    ])


def test_article_in_name_but_not_similar_longer_article():
    assert [item.id for item in find_materials(snapshot(), "6PK1810")] == ["2"]


def test_existing_document_placeholder_adopts_unique_card_and_preserves_paper_values():
    card = CatalogItem(id="cabin", name="Фильтр салонный - ASINFC2853")
    catalog = CatalogSnapshot(source_sha256="test", items=[card])
    part = MaterialProposal(name="Материал (FC2853)", article="FC2853", source_work=0, quantity=3, unit="шт")
    draft = Draft(works=[WorkLine(name="ТО ДВС", part_codes=["FC2853"])], materials=[part])
    fresh = enrich_draft(draft, catalog)
    row, = fresh.materials
    assert (row.catalog_id, row.name, row.candidates) == (card.id, card.name, [card.id])
    assert (row.article, row.quantity, row.unit, row.source) == ("FC2853", 3, "шт", "document")
    assert enrich_draft(fresh, catalog) == fresh and draft.materials == [part]
    catalog.items.append(CatalogItem(id="other", name="Фильтр другой", article="FC2853"))
    assert enrich_draft(draft, catalog).materials == [part]


def test_supplier_table_keeps_printed_quantities_prices_and_names():
    draft = Draft(
        ocr_engine="pdf:demo_service", source_reason="ТО ДВС", works=[
            WorkLine(name="ТО ДВС", part_codes=["SAME123", "6PK1810"]),
        ], materials=[
            MaterialProposal(name="Свеча из наряда", article="LDK7RAIU", quantity=3,
                             unit="шт", price=100, amount=300),
            MaterialProposal(name="Масло", quantity=Decimal("4.5"), unit="л",
                             price=200, amount=900),
            MaterialProposal(name="Фильтр", article="SAME123", quantity=1,
                             unit="шт", price=150, amount=150),
        ],
    )
    result = enrich_draft(draft, snapshot())
    assert [row.name for row in result.materials] == ["Свеча из наряда", "Масло", "Фильтр"]
    assert [row.quantity for row in result.materials] == [3, Decimal("4.5"), 1]
    assert [(row.price, row.amount) for row in result.materials] == [(100, 300), (200, 900), (150, 150)]
    assert result.materials == draft.materials
    assert not result.stock_materials
    assert enrich_draft(result, snapshot()) == result


def test_nonunique_article_never_picks_first():
    draft = Draft(works=[WorkLine(name="замена фильтра", part_codes=["SAME123"])])
    result = enrich_draft(draft, snapshot())
    assert result.materials[0].catalog_id is None
    assert result.materials[0].candidates == ["4", "5"]
    assert result.materials[0].quantity == 1
    assert result.materials[0].unit == "шт"


def test_enrichment_uses_unique_close_article_without_changing_paper_code():
    cap = CatalogItem(id="c", name="Крышка бачка T211311120")
    exact = CatalogItem(id="e", name="Крышка N211311120")
    other = CatalogItem(id="b", name="Бачок B211311120")
    catalog = CatalogSnapshot(source_sha256="test", items=[cap])
    draft = Draft(works=[WorkLine(name="Замена крышки", part_codes=["N21-1311120"])])
    picked, = enrich_draft(draft, catalog).materials
    assert (picked.catalog_id, picked.name, picked.article) == ("c", cap.name, "N21-1311120")
    catalog.items.append(other)
    ambiguous, = enrich_draft(draft, catalog).materials
    assert ambiguous.catalog_id is None and ambiguous.candidates == ["c", "b"]
    catalog.items.append(exact)
    precise, = enrich_draft(draft, catalog).materials
    assert precise.catalog_id == "e"


def test_close_article_cannot_reverse_explicit_side_of_the_part():
    catalog = CatalogSnapshot(source_sha256="test", items=[
        CatalogItem(id="right", name="Окантовка правая", article="8450090861"),
    ])
    draft = Draft(works=[WorkLine(name="Замена левой окантовки", part_codes=["8450090860"])])
    part, = enrich_draft(draft, catalog).materials
    assert not part.catalog_id and not part.candidates

    catalog.items = [CatalogItem(id="front-left", name="Амортизатор перед L - 202000359AA")]
    for requested in ("Амортизатор передний правый", "Амортизатор задний левый"):
        row = WorkLine(name=requested, part_codes=["X02000359AA"])
        part, = enrich_draft(Draft(works=[row]), catalog).materials
        assert not part.catalog_id and not part.candidates


def test_material_from_zero_work_and_spark_quantity_is_four():
    draft = Draft(works=[WorkLine(name="замена свечей", quantity=1, price=0,
                                 amount=0, part_codes=["LDK7RAIU"])])
    result = enrich_draft(draft, snapshot())
    assert result.materials[0].quantity == 4
    assert result.materials[0].unit == "шт"
    assert result.materials[0].one_c_ref is None
    assert draft.materials == []


def test_operation_quantity_never_becomes_oil_volume():
    draft = Draft(works=[WorkLine(name="замена моторного масла", quantity=2, price=0,
                                 amount=0, part_codes=["UNKNOWN"] )])
    result = enrich_draft(draft, snapshot())
    assert all(item.quantity is None for item in result.materials)


def test_repeat_enrichment_does_not_duplicate():
    draft = Draft(works=[WorkLine(name="Свечи", part_codes=["LDK7RAIU"])])
    once = enrich_draft(draft, snapshot())
    assert enrich_draft(once, snapshot()) == once


def test_plug_and_coil_combined_work_does_not_give_coil_four():
    catalog = snapshot()
    catalog.items.append(CatalogItem(id="6", name="Катушка зажигания COIL123"))
    draft = Draft(works=[WorkLine(name="замена свечей и катушки",
                                 part_codes=["LDK7RAIU", "COIL123"])])
    result = enrich_draft(draft, catalog)
    assert result.materials[0].quantity == 4
    assert result.materials[1].quantity == 1
    assert result.materials[1].unit == "шт"


def test_ordinary_part_defaults_to_one_without_multiplying_operation_count():
    draft = Draft(works=[WorkLine(name="замена клапана", quantity=7, part_codes=["EL117"])])
    result = enrich_draft(draft, None)
    assert result.materials[0].quantity == 1
    assert result.materials[0].unit == "шт"
    assert result.materials[0].source == "document; default_quantity_1"


def test_known_oil_stays_litres_unknown_while_filter_is_one_piece():
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[
        CatalogItem(id="oil", name="Масло моторное 5W-30", article="OIL123"),
        CatalogItem(id="filter", name="Фильтр моторного масла", article="FILTER123"),
    ])
    draft = Draft(works=[WorkLine(name="ТО ДВС", quantity=2, part_codes=["OIL123", "FILTER123"])])
    result = enrich_draft(draft, catalog)
    oil, oil_filter = result.materials[:2]
    assert oil.quantity is None and oil.unit == "л"
    assert oil_filter.quantity == 1 and oil_filter.unit == "шт"
    assert len(result.materials) == 2
    assert not any(material.source.startswith("history_required:") for material in result.materials)


def test_oil_filter_without_catalog_is_not_misclassified_as_oil():
    for name in ("замена фильтра масла", "замена масляного фильтра", "oil filter replacement"):
        result = enrich_draft(Draft(works=[WorkLine(name=name, part_codes=["FILTER123"])]), None)
        assert result.materials[0].quantity == 1
        assert result.materials[0].unit == "шт"


def test_unidentified_codes_in_mixed_oil_or_spark_work_need_quantities():
    for name in ("замена масла и фильтра", "замена фильтра и масла", "замена свечей и катушки"):
        result = enrich_draft(Draft(works=[WorkLine(name=name, quantity=9,
                                                  part_codes=["UNKNOWN1", "UNKNOWN2"])]), None)
        assert all(item.quantity is None for item in result.materials)


def test_ambiguous_oil_or_spark_catalog_matches_do_not_default_to_one():
    for special in ("Масло моторное", "Свеча зажигания"):
        catalog = CatalogSnapshot(source_sha256="c" * 64, items=[
            CatalogItem(id="special", name=special, article="SAME123"),
            CatalogItem(id="part", name="Обычная деталь", article="SAME123"),
        ])
        result = enrich_draft(Draft(works=[WorkLine(name="замена", part_codes=["SAME123"])]), catalog)
        assert result.materials[0].quantity is None
        assert result.materials[0].catalog_id is None


def test_existing_confirmed_quantities_and_units_survive_enrichment():
    draft = Draft(
        works=[WorkLine(name="замена клапана", part_codes=["EL117"])],
        materials=[MaterialProposal(name="Клапан", article="EL117", source_work=0,
                                    quantity=3, unit="компл", source="manual")],
    )
    result = enrich_draft(draft, None)
    assert len(result.materials) == 1
    assert result.materials[0].quantity == 3 and result.materials[0].unit == "компл"
    assert result.materials[0].source == "manual"
    assert result == draft


def test_old_unknown_auto_proposals_adopt_defaults_without_overwriting_custom_values():
    draft = Draft(
        works=[WorkLine(name="замена клапана", part_codes=["EL117"]),
               WorkLine(name="замена свечей", part_codes=["LDK7RAIU"]),
               WorkLine(name="замена детали", part_codes=["CUSTOM", "LITRES", "MANUAL"])],
        materials=[
            MaterialProposal(name="Материал (EL117)", article="EL117", source_work=0,
                             source="document; quantity_requires_review"),
            MaterialProposal(name="Материал (LDK7RAIU)", article="LDK7RAIU", source_work=1,
                             source="document; quantity_requires_review"),
            MaterialProposal(name="Деталь", article="CUSTOM", source_work=2, quantity=3,
                             unit="компл", source="document; quantity_requires_review"),
            MaterialProposal(name="Жидкость", article="LITRES", source_work=2,
                             unit="л", source="document; quantity_requires_review"),
            MaterialProposal(name="Неизвестный расход", article="MANUAL", source_work=2,
                             source="manual"),
        ],
    )
    result = enrich_draft(draft, None)
    assert len(result.materials) == 5
    assert [(row.quantity, row.unit) for row in result.materials[:2]] == [(1, "шт"), (4, "шт")]
    assert result.model_dump(mode="json")["materials"][0]["quantity"] == "1"
    assert result.materials[2:] == draft.materials[2:]
    assert draft.materials[0].quantity is None
    assert enrich_draft(result, None) == result


def test_existing_generic_service_proposal_adopts_piece_default():
    draft = Draft(
        works=[WorkLine(name="ТО ДВС", quantity=8, part_codes=["UNKNOWN"])],
        materials=[MaterialProposal(name="Материал (UNKNOWN)", article="UNKNOWN", source_work=0,
                                    source="document; quantity_requires_review")],
    )
    result = enrich_draft(draft, None)
    assert len(result.materials) == 1
    assert result.materials[0].quantity == 1 and result.materials[0].unit == "шт"


def test_explicit_to_composition_defaults_each_part_without_a_duplicate_kit():
    for name in ("ТО ДВС", "ТО ДВС + замена масла"):
        draft = Draft(works=[WorkLine(name=name, quantity=8,
                                     part_codes=["BR.F.2.13", "9.7.38.", "FA258"])])
        result = enrich_draft(draft, None)
        assert [item.article for item in result.materials] == ["BR.F.2.13", "9.7.38.", "FA258"]
        assert all(item.quantity == 1 and item.unit == "шт" for item in result.materials)
        assert enrich_draft(result, None) == result


def test_service_without_documented_parts_still_requires_composition():
    result = enrich_draft(Draft(works=[WorkLine(name="ТО ДВС", quantity=2)]), None)
    assert len(result.materials) == 1
    assert result.materials[0].source == "history_required:ДВС"
    assert result.materials[0].quantity is None


def test_legacy_empty_kit_removed_but_filled_or_custom_placeholder_preserved():
    draft = Draft(
        works=[WorkLine(name="ТО ДВС", part_codes=["FILTER123"])],
        materials=[
            MaterialProposal(name="Материал (FILTER123)", article="FILTER123", source_work=0,
                             source="document; quantity_requires_review"),
            MaterialProposal(name="Комплект ТО ДВС: требуется история 1С", source="history_required:ДВС"),
            MaterialProposal(name="Комплект ТО ДВС: требуется история 1С", source="history_required:ДВС",
                             quantity=3, unit="компл"),
            MaterialProposal(name="Проверенный состав пользователя", source="history_required:ДВС"),
        ],
    )
    result = enrich_draft(draft, None)
    assert len(result.materials) == 3
    assert result.materials[0].quantity == 1 and result.materials[0].unit == "шт"
    assert result.materials[1].quantity == 3 and result.materials[1].unit == "компл"
    assert result.materials[2].name == "Проверенный состав пользователя"
    assert enrich_draft(result, None) == result
    assert len(draft.materials) == 4


def test_explicit_quantity_with_missing_unit_gets_piece_unit_without_quantity_change():
    draft = Draft(
        works=[WorkLine(name="ТО ДВС", part_codes=["FA2966", "FC2853", "BR.F.2.56"])],
        materials=[
            MaterialProposal(name="Материал (FA2966)", article="FA2966", source_work=0,
                             quantity=3, source="document; quantity_requires_review"),
            MaterialProposal(name="Ручной расход", article="FC2853", source_work=0,
                             quantity=2, source="manual"),
            MaterialProposal(name="Жидкость", article="BR.F.2.56", source_work=0,
                             quantity=4.5, unit="л", source="document; quantity_requires_review"),
        ],
    )
    result = enrich_draft(draft, None)
    assert result.materials[0].quantity == 3 and result.materials[0].unit == "шт"
    assert result.materials[1:] == draft.materials[1:]


def test_separate_oil_change_documents_single_service_without_duplicate_placeholder():
    draft = Draft(works=[WorkLine(name="ТО ДВС"),
                         WorkLine(name="замена масла", quantity=9, part_codes=["OIL123"])])
    result = enrich_draft(draft, None)
    assert len(result.materials) == 1 and result.materials[0].article == "OIL123"
    assert result.materials[0].quantity is None


def test_to_literal_codes_survive_vision_omission_without_clearing_uncertainties():
    uncertainty = "Колонка Код пуста, обозначения оставлены в названии работы."
    draft = Draft(
        works=[WorkLine(name="то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", quantity=2)],
        uncertainties=[uncertainty],
    )
    result = enrich_draft(draft, None)
    assert result.works[0].part_codes == ["BR.F.2.13", "9.7.38.", "FA258"]
    assert [material.article for material in result.materials] == result.works[0].part_codes
    assert all(material.quantity == 1 and material.unit == "шт" for material in result.materials)
    assert result.uncertainties == [uncertainty]
    assert draft.works[0].part_codes == []
    assert enrich_draft(result, None) == result


def test_to_literal_fallback_merges_missing_codes_with_normalized_deduplication():
    draft = Draft(works=[WorkLine(name="ТО ДВС (BR.F.2.13)(FA258)(??BAD123)",
                                 part_codes=["BRF213"])])
    result = enrich_draft(draft, None)
    assert result.works[0].part_codes == ["BRF213", "FA258"]
    assert [material.article for material in result.materials] == ["BRF213", "FA258"]


def test_literal_fallback_is_limited_to_performed_service_work():
    draft = Draft(works=[WorkLine(name="замена детали (PART123)"),
                         WorkLine(name="ТО ДВС (FILTER123)", performed=False)])
    result = enrich_draft(draft, None)
    assert all(work.part_codes == [] for work in result.works)
    assert result.materials == []


def test_to_literal_known_oil_never_gets_operation_count_as_litres():
    catalog = CatalogSnapshot(source_sha256="e" * 64, items=[
        CatalogItem(id="oil", name="Масло моторное 5W-30", article="OIL123"),
        CatalogItem(id="filter", name="Масляный фильтр", article="FILTER123"),
    ])
    draft = Draft(works=[WorkLine(name="ТО ДВС + замена масла (OIL123)(FILTER123)", quantity=9)])
    result = enrich_draft(draft, catalog)
    assert len(result.materials) == 2
    assert result.materials[0].quantity is None and result.materials[0].unit == "л"
    assert result.materials[1].quantity == 1 and result.materials[1].unit == "шт"


def test_literal_oil_viscosity_keeps_litres_unknown_without_catalog_identity():
    draft = Draft(works=[WorkLine(name="ТО ДВС + замена масла (5W-30)(FILTER123)", quantity=9)])
    result = enrich_draft(draft, None)
    assert [(item.article, item.quantity, item.unit) for item in result.materials] == [
        ("5W-30", None, "л"), ("FILTER123", 1, "шт"),
    ]
    assert enrich_draft(result, None) == result
    result.materials[0].quantity = Decimal("4.5")
    confirmed = enrich_draft(result, None)
    assert confirmed.materials[0].quantity == Decimal("4.5")
    assert confirmed.materials[0].unit == "л"


def test_undifferentiated_combined_service_composition_keeps_unit_clarifications():
    result = enrich_draft(Draft(works=[WorkLine(name="ТО ДВС и ТО АКПП (FILTER123)")]), None)
    assert result.materials[0].article == "FILTER123"
    assert {item.source for item in result.materials[1:]} == {
        "history_required:ДВС", "history_required:АКПП",
    }
