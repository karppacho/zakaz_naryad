import pytest

from zakaz.catalog import (
    CONFIRMED_ARTICLE_SUFFIX,
    CatalogItem,
    CatalogSnapshot,
    enrich_draft,
    save_snapshot,
)
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.material_aliases import (
    MaterialAlias,
    clarification_choices,
    draft_articles,
    exact_choices,
    resolve_alias,
)
from zakaz.one_c_fill import prepare_fill


def catalog(*items):
    return CatalogSnapshot(source_sha256="test", items=list(items))


FILTER = CatalogItem(id="old:5", code="000-42", name="Фильтр воздушный - ASIN.FA2518")
ALIAS = MaterialAlias(FILTER.code, FILTER.name, "ASIN.FA2518", "revision")


def test_below_threshold_only_suggests_and_manual_search_keeps_full_spelling():
    snapshot = catalog(FILTER)
    assert clarification_choices(snapshot, "FA258") == [(FILTER, ALIAS.article)]
    assert clarification_choices(snapshot, "FA2518") == []
    assert exact_choices(snapshot, "FA258") == []
    assert exact_choices(snapshot, "FA2518") == [(FILTER, ALIAS.article)]
    kit = CatalogItem(id="kit", name="Комплект CT 1221 K1")
    assert exact_choices(catalog(kit), "CT1221K1") == [(kit, "CT 1221 K1")]
    draft = Draft(works=[WorkLine(name="ТО ДВС", part_codes=["FA258"])])
    before, = enrich_draft(draft, snapshot).materials
    assert before.catalog_id is None
    after, = enrich_draft(draft, snapshot, aliases={"FA258": ALIAS}).materials
    assert after.name == FILTER.name and after.article == "FA258" and after.catalog_id == FILTER.id


def test_ambiguous_results_display_all_cards_and_opposite_side_is_not_suggested():
    one = CatalogItem(id="one", name="Фильтр первый - ASIN.FA2518")
    two = CatalogItem(id="two", name="Фильтр второй", article="FA2518")
    assert clarification_choices(catalog(one, two), "FA2518") == [(one, "ASIN.FA2518"), (two, "FA2518")]
    shock = CatalogItem(id="left", name="Амортизатор перед L — 202000359AA")
    assert clarification_choices(catalog(shock), "X02000359AA", "передний правый амортизатор") == []


def test_partial_article_suggestions_require_a_stock_designation_and_yield_to_an_exact_match():
    filter_card = CatalogItem(id="1", name="Фильтр - DOUBLE FORCE DFT425CF")
    irrelevant = [
        CatalogItem(id="2", name="Фильтр для модели DFT425CF"),
        CatalogItem(id="3", name="Фильтр - DOUBLE FORCE DFT425CF", article="OTHER9887"),
        CatalogItem(id="4", name="Фильтр - для модели DFT425CF"),
        CatalogItem(id="5", name="Фильтр", article="XDFT425CF"),
        CatalogItem(id="6", name="Фильтр", article="DFT425LONG"),
    ]
    assert clarification_choices(catalog(filter_card, *irrelevant), "DFT425") == [(filter_card, "DFT425CF")]
    exact = CatalogItem(id="7", name="Позиция из документа", article="DFT425")
    assert clarification_choices(catalog(filter_card, exact), "DFT425") == []
    assert clarification_choices(catalog(CatalogItem(id="8", name="Масло", article="5W30CF")), "5W-30") == []


def test_reimport_resolves_fresh_row_id_and_refuses_renamed_or_reassigned_card():
    card = FILTER.model_copy(update={"id": "new:543"})
    assert resolve_alias(catalog(card), ALIAS) == (card, ALIAS.article)
    for change in ({"code": "42"}, {"name": "Новый фильтр - ASIN.FA2518"}, {"article": "FA2569"}):
        assert resolve_alias(catalog(card.model_copy(update=change)), ALIAS) is None
    assert resolve_alias(catalog(card, card.model_copy(update={"name": "Другая позиция"})), ALIAS) is None


def test_without_code_requires_unique_full_name_and_actual_catalog_article():
    card = FILTER.model_copy(update={"code": ""})
    alias = MaterialAlias("", card.name, ALIAS.article)
    assert resolve_alias(catalog(card), alias) == (card, alias.article)
    assert resolve_alias(catalog(card, card.model_copy(update={"id": "duplicate"})), alias) is None
    assert resolve_alias(catalog(card), MaterialAlias("", card.name, "FA2518")) is None


def test_saved_rule_overrides_new_exact_candidate_and_never_changes_customer_quantity(tmp_path):
    other = CatalogItem(id="source", name="Другая запчасть", article="FA258")
    snapshot = catalog(other, FILTER)
    path = tmp_path / "cat.json"
    save_snapshot(snapshot, path)
    draft = Draft(works=[WorkLine(name="ТО ДВС", part_codes=["FA.258"])], materials=[
        MaterialProposal(name="Материал (FA.258)", article="FA.258", source_work=0,
                         quantity=3, unit="шт", source="document; default_quantity_1"),
    ])
    aliases = {"FA258": ALIAS}
    enriched = enrich_draft(draft, snapshot, aliases=aliases)
    row, = enriched.materials
    assert (row.name, row.article, row.quantity, row.unit) == (FILTER.name, "FA.258", 3, "шт")
    assert row.source.endswith(CONFIRMED_ARTICLE_SUFFIX)
    assert enrich_draft(enriched, snapshot, aliases=aliases) == enriched
    assert draft.materials[0].catalog_id is None
    fill, = prepare_fill(draft, aliases=aliases, catalog_path=path).materials
    assert (fill.name, fill.article, fill.quantity, fill.catalog_article) == (FILTER.name, "FA.258", 3, ALIAS.article)
    cleared, = enrich_draft(enriched, catalog(FILTER)).materials
    assert cleared.catalog_id is None and cleared.name == "Материал (FA.258)"
    assert not cleared.source.endswith(CONFIRMED_ARTICLE_SUFFIX) and cleared.quantity == 3


@pytest.mark.parametrize("snapshot", [None, catalog(), catalog(CatalogItem(id="other", name="Фильтр FA258"))])
def test_stale_alias_never_silently_falls_back_to_another_material(snapshot, tmp_path):
    path = tmp_path / "catalog.json"
    if snapshot is not None:
        save_snapshot(snapshot, path)
    source = Draft(materials=[MaterialProposal(name=FILTER.name, article="FA258", quantity=1, unit="шт")])
    result = prepare_fill(source, catalog_path=path, aliases={"FA258": ALIAS})
    assert not result.materials and any(issue.code == "material_alias_changed" for issue in result.issues)
    assert any("сохранённое соответствие" in warning for warning in result.source_warnings)


def test_manual_one_c_ref_and_entered_quantity_survive_new_global_rule(tmp_path):
    path = tmp_path / "catalog.json"
    snapshot = catalog(FILTER)
    save_snapshot(snapshot, path)
    part = MaterialProposal(name="Вручную выбранная запчасть", article="FA258", one_c_ref="explicit",
                            source="manual", quantity=2, unit="шт")
    draft = Draft(materials=[part])
    assert enrich_draft(draft, snapshot, aliases={"FA258": ALIAS}).materials == [part]
    actual, = prepare_fill(draft, catalog_path=path, aliases={"FA258": ALIAS}).materials
    assert actual.one_c_ref == "explicit" and actual.catalog_article is None and actual.quantity == 2


def test_draft_articles_collects_original_codes_and_omitted_service_designations():
    draft = Draft(works=[
        WorkLine(name="ТО ДВС (FA.258)(BR.F.2.13)", part_codes=["FA258"]),
        WorkLine(name="Работа (UNKNOWN1)", part_codes=["EL117"]),
        WorkLine(name="ТО ДВС (NOSHOW)", performed=False, part_codes=["SKIP"]),
    ], materials=[MaterialProposal(name="Фильтр", article="fa-258"), MaterialProposal(name="Неизвестно")])
    assert draft_articles(draft) == ["FA258", "BRF213", "EL117"]
