import pytest

from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.work_material_match import match_material_work


@pytest.mark.parametrize(("source", "article", "material", "work"), [
    ("замена колодки (SP2279) X70", "SP2279", "Колодки тормозные передние Geely Atlas Pro",
     "Замена передних тормозных колодок X50"),
    ("замена лампы H7", "LAMP100", "Лампа H7", "Замена лампы H11"),
    ("замена лампы", "LAMP100", "Лампа", "Замена лампы (H11)"),
    ("замена лампы (HB11)", "HB11", "Лампа (HB11)", "Замена лампы HB11"),
    ("замена лампы H7", "LAMP100", "Лампа H11", "Замена лампы"),
    ("замена лампы (H7)", "LAMP100", "Лампа H11", "Замена лампы H11"),
    ("замена", "LAMP100", "Лампа", "Замена лампы H11"),
    ("замена лампы Н7", "LAMP100", "Лампа H11", "Замена лампы H11"),
    ("замена лампы H-7", "LAMP100", "Лампа H-7", "Замена лампы H-11"),
], ids=["vehicle-model", "bulb-type", "catalogue-parentheses", "article-only", "text-material-conflict",
        "source-parentheses-conflict", "action-without-part-name", "cyrillic-lookalike", "hyphenated-qualifier"])
def test_unconfirmed_numeric_work_qualifier_requires_manual_choice(source, article, material, work):
    draft = Draft(works=[WorkLine(name=source, part_codes=[article])],
                  materials=[MaterialProposal(name=material, article=article, source_work=0)])
    stock = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="part", name=material, article=article)])
    target = CatalogItem(id="work", name=work)

    result = match_material_work(draft, 0, [target], stock)

    assert result.auto is None
    assert result.candidates == [target]
    assert result.reason


@pytest.mark.parametrize(("source", "material", "work"), [
    ("замена колодки (SP2279) X70", "Колодки тормозные передние Geely Atlas Pro",
     "Замена передних тормозных колодок"),
    ("замена колодки (SP2279) X70", "Колодки тормозные передние Geely Atlas Pro",
     "Замена передних тормозных колодок X70"),
    ("замена лампы", "Лампа (H11)", "Замена лампы H11"),
], ids=["generic-work", "source-qualifier", "warehouse-qualifier"])
def test_numeric_qualifier_can_be_absent_or_confirmed(source, material, work):
    article = "SP2279"
    draft = Draft(works=[WorkLine(name=source, part_codes=[article])],
                  materials=[MaterialProposal(name=material, article=article, source_work=0)])
    stock = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="part", name=material, article=article)])
    target = CatalogItem(id="work", name=work)

    result = match_material_work(draft, 0, [target], stock)

    assert result.auto == target
    assert result.candidates == [target]
    assert not result.reason


@pytest.mark.parametrize(("declared", "linked"), [
    (["TH100", "UNKNOWN"], ["TH100"]),
    (["TH100", "UNKNOWN"], ["TH100", "UNKNOWN"]),
    ([], ["TH100", "UNKNOWN"]),
], ids=["missing-proposal", "unresolved-proposal", "legacy-line-link"])
def test_additional_unresolved_article_requires_manual_choice(declared, linked):
    draft = Draft(works=[WorkLine(name="замена", part_codes=declared)],
                  materials=[MaterialProposal(name="Материал", article=code, source_work=0) for code in linked])
    stock = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="part", name="Термостат", article="TH100")])
    target = CatalogItem(id="work", name="Замена термостата")

    result = match_material_work(draft, 0, [target], stock)

    assert result.auto is None
    assert result.candidates == [target]
    assert result.reason


@pytest.mark.parametrize(("declared", "can_infer"), [([], True), (["DIFFERENT"], False)],
                         ids=["legacy-line-link", "wrong-article"])
def test_linked_material_uses_the_declared_article_when_present(declared, can_infer):
    draft = Draft(works=[WorkLine(name="замена", part_codes=declared)],
                  materials=[MaterialProposal(name="Термостат", article="TH100", source_work=0)])
    stock = CatalogSnapshot(source_sha256="test", items=[CatalogItem(id="part", name="Термостат", article="TH100")])
    target = CatalogItem(id="work", name="Замена термостата")

    result = match_material_work(draft, 0, [target], stock)

    assert result.auto == (target if can_infer else None)


GEARBOX_OIL = "Работы по замене масла АКПП"


@pytest.mark.parametrize(("work_names", "ask"), [
    ([GEARBOX_OIL], False),
    ([GEARBOX_OIL, "ТО АКПП"], True),
    ([GEARBOX_OIL, GEARBOX_OIL], True),
    (["Замена масла АКПП"], True),
], ids=["one-exact-work", "competing-service", "duplicate-oil-work", "similar-oil-work"])
def test_gearbox_filter_allows_only_a_unique_exact_oil_change(work_names, ask):
    part = CatalogItem(id="filter", name="Фильтр масляный АКПП", article="DFT425")
    stock = CatalogSnapshot(source_sha256="test", items=[part])
    draft = Draft(works=[WorkLine(name=GEARBOX_OIL, part_codes=[part.article])],
                  materials=[MaterialProposal(name=part.name, article=part.article, source_work=0)])
    items = [CatalogItem(id=str(index), name=name) for index, name in enumerate(work_names)]

    result = match_material_work(draft, 0, items, stock)

    assert result.auto is None
    assert bool(result.reason) is ask
    if ask:
        assert result.candidates == items


def test_conflicting_brake_material_does_not_override_an_exact_disc_replacement():
    discs = CatalogItem(id="discs", name="Замена передних тормозных дисков")
    pads = CatalogItem(id="pads", name="Замена передних тормозных колодок")
    part = CatalogItem(id="part", name="Колодки тормозные передние", article="BP100")
    stock = CatalogSnapshot(source_sha256="test", items=[part])
    draft = Draft(works=[WorkLine(name=discs.name, part_codes=[part.article])],
                  materials=[MaterialProposal(name=part.name, article=part.article, source_work=0)])

    result = match_material_work(draft, 0, [discs, pads], stock)

    assert result.auto is None
    assert result.reason
    assert result.candidates == [discs, pads]
