from dataclasses import replace
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from zakaz import service_oils
from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft
from zakaz.oil_stock import resolve_oil_product
from zakaz.oil_store import OilSpec
from zakaz.one_c_fill import prepare_fill
from zakaz.service_oils import (
    apply_oil_answer,
    apply_service_oils,
    documented_oils,
    pending_oils,
    service_oil_kinds,
    single_repeated_engine_service,
)
from zakaz.vision_document import VisionDocument, as_draft

MOTOR = OilSpec("Масло моторное Sintec Platinum 7000 SAE 5W-40", Decimal(5))
GEAR = OilSpec("Масло АКПП Rolf professional CVTF Multi", Decimal(7))


def photo(*names, materials=None, **other):
    return Draft(ocr_engine="openai:test", works=[WorkLine(name=name, quantity=1, price=100, amount=100)
                                                for name in names], materials=materials or [], **other)


@pytest.mark.parametrize(("text", "expected"), [
    ("ТО ДВС и КПП", ("engine", "gearbox")), ("ТО ДВС и ТО АКПП", ("engine", "gearbox")),
    ("Т.О. МКПП", ("gearbox",)), ("ТО ДВС без фильтра", ("engine",)),
    ("ТО ДВС без ТО КПП", ("engine",)), ("ТО ДВС не выполнено, ТО КПП выполнено", ("gearbox",)),
    ("Фильтр для ТО ДВС", ()), ("Рекомендовано ТО КПП", ()), ("Ремонт АКПП", ()),
    ("Диагностика после ТО ДВС", ()), ("ТО ДВС отменено", ()),
    ("замена масла АКПП", ("gearbox",)), ("Замена масла в МКПП", ("gearbox",)),
    ("Работы по замене масла РКПП", ("gearbox",)), ("Замена масла робота", ("gearbox",)),
    ("Замена масла вариатора", ("gearbox",)), ("Т.О. вариатора", ("gearbox",)),
    ("ТО робота", ("gearbox",)), ("ТО КПП", ("gearbox",)),
    ("ТО ДВС и замена масла АКПП", ("engine", "gearbox")),
    ("Замена масла ДВС", ()), ("Замена масляного фильтра АКПП", ()),
    ("Замена фильтра КПП", ()), ("Рекомендована замена масла АКПП", ()),
    ("Замена масла АКПП (не выполнена)", ()), ("Замена масла АКПП, если требуется", ()),
    ("ТО вариатора (если требуется)", ()), ("Проверка замены масла АКПП", ()),
])
def test_maintenance_trigger(text, expected):
    assert service_oil_kinds(photo(text)) == expected


def test_skipped_work_cannot_be_reenabled_by_reason():
    draft = photo("ТО ДВС", source_reason="ТО ДВС / КПП")
    draft.works[0].performed = False
    assert service_oil_kinds(draft) == ("gearbox",)


def test_skipped_gearbox_oil_change_cannot_be_reenabled_by_reason():
    draft = photo("замена масла АКПП", source_reason="ТО АКПП")
    draft.works[0].performed = False
    assert service_oil_kinds(draft) == ()


@pytest.mark.parametrize("name", [
    "Rolf Professional DSG/DCT", "Rolf Professional Dexron VI", "Rolf professional CVTF Multi",
    "Масло РКПП Sample", "Масло МКПП Example 75W-80",
])
def test_resolve_gearbox_bulk_oil_by_exact_designation(name):
    card = CatalogItem(id="gear-oil", name=name, article="OILGEAR1")
    catalog = CatalogSnapshot(source_sha256="test", items=[card])
    spec = OilSpec(name, Decimal("6.5"))
    assert resolve_oil_product(catalog, "gearbox", spec) == replace(spec, catalog_id=card.id, article=card.article)
    assert resolve_oil_product(catalog, "engine", spec) is None


@pytest.mark.parametrize("separator", ["", "/", " / "])
def test_repeat_engine_accepts_source_articles_and_known_service_note(separator):
    draft = photo("промывка матор", f"то двс (BR.F.2.13){separator}(FA258)7777")
    draft.works[1].quantity = Decimal("2.00")
    draft.works[1].part_codes = ["BR.F.2.13", "FA258"]
    assert single_repeated_engine_service(draft)
    draft.works[1].one_c_name = "РЕМОНТ ДВС"
    assert not single_repeated_engine_service(draft)


@pytest.mark.asyncio
async def test_both_known_oils_replace_empty_kits_and_preserve_totals(monkeypatch):
    async def lookup(_session, _draft, kind):
        return MOTOR if kind == "engine" else GEAR
    monkeypatch.setattr(service_oils, "lookup_oil", lookup)
    draft = enrich_draft(photo("ТО ДВС", "ТО АКПП", total=200), None)
    assert len(draft.materials) == 2
    for _ in range(2):
        assert await apply_service_oils(None, draft) == ()
        assert [(r.name, r.quantity, r.unit, r.amount, r.price) for r in draft.materials] == [
            (MOTOR.name, 5, "л", None, None), (GEAR.name, 7, "л", None, None),
        ]
        assert draft.calculated_total == draft.total == 200
        assert not any(i.code in ("service_oil_missing", "service_kit_missing") for i in validate_draft(draft))
        plan = prepare_fill(draft)
        assert [(m.name, m.quantity, m.unit) for m in plan.materials] == [(MOTOR.name, 5, "л"), (GEAR.name, 7, "л")]
    draft.works[0].performed = False
    assert await apply_service_oils(None, draft) == ()
    assert [r.name for r in draft.materials] == [GEAR.name]


@pytest.mark.asyncio
async def test_no_standard_requires_confirmation_even_with_printed_oil(monkeypatch):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=None))
    row = MaterialProposal(name=MOTOR.name, photo_oil_kind="engine", quantity=5, unit="л", source="photo_oil")
    draft = photo("ТО ДВС", materials=[row], plate="А123АА000")
    assert await apply_service_oils(None, draft) == ("engine",)
    assert "service_oil_missing" in {i.code for i in validate_draft(draft)}
    apply_oil_answer(draft, "engine", MOTOR)
    assert not pending_oils(draft)
    assert await apply_service_oils(None, draft) == ()
    assert len(draft.materials) == 1
    draft.plate = "А222АА000"
    assert await apply_service_oils(None, draft) == ("engine",)
    assert not draft.service_oil_answers


@pytest.mark.asyncio
async def test_legacy_gearbox_does_not_apply_an_old_engine_oil_answer(monkeypatch):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=MOTOR))
    draft = photo("ТО АКПП")

    assert await apply_service_oils(None, draft) == ("gearbox",)
    assert draft.materials == []


@pytest.mark.asyncio
async def test_existing_draft_with_a_wrong_gearbox_oil_requires_review(monkeypatch):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=GEAR))
    draft = photo("ТО АКПП")
    assert await apply_service_oils(None, draft) == ()

    draft.materials[0].name = MOTOR.name

    assert pending_oils(draft) == ("gearbox",)
    assert "service_oil_missing" in {issue.code for issue in validate_draft(draft)}


@pytest.mark.parametrize("quantity", [1, 2])
@pytest.mark.asyncio
async def test_gearbox_oil_change_preserves_quantity_work_link_and_total_for_1c(monkeypatch, quantity):
    option = replace(GEAR, catalog_id="gear-oil", article="GEAR700")
    catalog = CatalogSnapshot(source_sha256="test", items=[CatalogItem(
        id=option.catalog_id, name=option.name, article=option.article,
    )])
    monkeypatch.setattr(service_oils, "order_oil_options", AsyncMock(return_value=(option, option)))
    draft = photo("Работы по замене масла АКПП", source_date=date(2026, 12, 1), total=100)
    draft.works[0].one_c_name = "Работы по замене масла АКПП"
    draft.works[0].quantity = Decimal(quantity)
    draft.works[0].price = Decimal(100) / quantity

    assert await apply_service_oils(None, draft, catalog=catalog) == ()
    row, = draft.materials
    assert (row.name, row.quantity, row.unit, row.source_work) == (GEAR.name, 7, "л", 0)
    assert draft.calculated_total == draft.total == 100
    plan = prepare_fill(draft, catalog=catalog)
    assert [(row.name, row.quantity, row.unit) for row in plan.materials] == [(GEAR.name, 7, "л")]


@pytest.mark.asyncio
@pytest.mark.parametrize(("works", "quantity", "pending"), [
    (("ТО ДВС", "ТО ДВС"), Decimal(2), ("engine",)),
    (("ТО ДВС",), Decimal("1.5"), ("engine",)),
    (("ТО АКПП", "ТО АКПП"), Decimal(2), ("gearbox",)),
    (("ТО ДВС и КПП",), Decimal(2), ("engine", "gearbox")),
    (("ТО ДВС без замены масла",), Decimal(2), ("engine",)),
    (("ТО ДВС, если требуется",), Decimal(2), ("engine",)),
    (("ТО ДВС (при необходимости)",), Decimal(2), ("engine",)),
])
async def test_multiple_service_without_one_exact_engine_line_still_requires_total(monkeypatch, works, quantity, pending):
    option = replace(MOTOR, catalog_id="oil-bulk")
    options = AsyncMock(return_value=(option, option))
    monkeypatch.setattr(service_oils, "order_oil_options", options)
    draft = photo(*works, source_date=date(2026, 12, 1))
    draft.works[0].quantity = quantity
    assert await apply_service_oils(None, draft, catalog=object()) == pending
    assert draft.materials == []
    options.assert_not_awaited()


@pytest.mark.asyncio
async def test_repeat_engine_without_current_stock_standard_still_requires_total(monkeypatch):
    option = replace(MOTOR, catalog_id="oil-bulk")
    options = AsyncMock(return_value=(None, option))
    monkeypatch.setattr(service_oils, "order_oil_options", options)
    draft = photo("ТО ДВС", source_date=date(2026, 12, 1))
    draft.works[0].quantity = Decimal(2)
    catalog = object()
    assert await apply_service_oils(None, draft, catalog=catalog) == ("engine",)
    assert draft.materials == []
    options.assert_awaited_once_with(None, draft, "engine", catalog, include_document_hint=False)


async def test_slash_between_engine_service_articles_applies_one_current_oil_volume(monkeypatch):
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="oil-bulk", name=MOTOR.name)])
    option = replace(MOTOR, catalog_id="oil-bulk")
    options = AsyncMock(return_value=(option, option))
    monkeypatch.setattr(service_oils, "order_oil_options", options)
    name = "то двс (BR.F.2.13)/(FA258)7777"
    draft = photo(name, source_date=date(2026, 12, 1))
    draft.works[0].part_codes = ["BR.F.2.13", "FA258"]
    draft.works[0].quantity = Decimal(2)

    for _ in range(2):
        assert await apply_service_oils(None, draft, catalog=catalog) == ()
        row, = draft.materials
        assert (row.name, row.quantity, row.unit, row.catalog_id) == (MOTOR.name, 5, "л", "oil-bulk")
        assert draft.works[0].name == name


@pytest.mark.asyncio
async def test_repeat_engine_preserves_printed_and_confirmed_order_volume(monkeypatch):
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="oil-bulk", name=MOTOR.name)])
    option = replace(MOTOR, catalog_id="oil-bulk", vehicle_scope="oil-scope")
    options = AsyncMock(return_value=(option, option))
    monkeypatch.setattr(service_oils, "order_oil_options", options)
    monkeypatch.setattr(service_oils, "order_oil_scope", AsyncMock(return_value="oil-scope"))
    printed = MaterialProposal(name=MOTOR.name, quantity=4, unit="л", source="photo_oil",
                               photo_oil_kind="engine")
    draft = photo("ТО ДВС", materials=[printed], plate="А123АА000", source_date=date(2026, 12, 1))
    draft.works[0].quantity = Decimal(2)
    assert await apply_service_oils(None, draft, catalog=catalog) == ("engine",)
    assert documented_oils(draft, "engine") == [draft.materials[0]]
    assert draft.materials[0].quantity == 4
    apply_oil_answer(draft, "engine", replace(option, litres=Decimal("3.5")))
    reopened = Draft.model_validate_json(draft.model_dump_json())
    assert await apply_service_oils(None, reopened, catalog=catalog) == ()
    assert [(row.quantity, row.source) for row in reopened.materials] == [
        (Decimal("3.5"), "service_oil_answer:engine"),
    ]
    assert documented_oils(reopened, "engine")[0].quantity == 4
    options.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("binding_changed", ["scope", "date", "number", "service-quantity"])
async def test_repeat_engine_rechecks_answer_after_order_binding_changes(monkeypatch, binding_changed):
    catalog = CatalogSnapshot(source_sha256="b" * 64, items=[CatalogItem(id="oil-bulk", name=MOTOR.name)])
    option = replace(MOTOR, catalog_id="oil-bulk", vehicle_scope="oil-scope")
    options = AsyncMock(return_value=(option, option))
    monkeypatch.setattr(service_oils, "order_oil_options", options)
    scope = "new-scope" if binding_changed == "scope" else "oil-scope"
    monkeypatch.setattr(service_oils, "order_oil_scope", AsyncMock(return_value=scope))
    draft = photo("ТО ДВС", plate="А123АА000", source_date=date(2026, 12, 1))
    draft.works[0].quantity = Decimal(2)
    apply_oil_answer(draft, "engine", replace(option, litres=Decimal("3.5")))
    if binding_changed == "date":
        draft.source_date = date(2026, 12, 2)
    elif binding_changed == "number":
        draft.source_number = "new-source-number"
    elif binding_changed == "service-quantity":
        draft.works[0].quantity = Decimal(3)

    assert await apply_service_oils(None, draft, catalog=catalog) == ()
    assert not draft.service_oil_answers
    assert [(row.quantity, row.source) for row in draft.materials] == [(5, "service_oil:engine")]


@pytest.mark.asyncio
async def test_confirm_conflicting_document_only_for_this_order_and_preserve_original(monkeypatch):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=MOTOR))
    original = MaterialProposal(name="Масло моторное другое", quantity=4, unit="л", source="photo_oil",
                                photo_oil_kind="engine")
    draft = photo("ТО ДВС", materials=[original], plate="А123АА000", model="VAZ Granta")
    assert await apply_service_oils(None, draft) == ("engine",)
    assert draft.materials == [original]
    apply_oil_answer(draft, "engine", MOTOR)
    reloaded = Draft.model_validate_json(draft.model_dump_json())
    reloaded.model = "LADA (ВАЗ) Granta"
    assert not pending_oils(reloaded)
    assert await apply_service_oils(None, reloaded) == ()
    assert [(r.name, r.quantity) for r in reloaded.materials] == [(MOTOR.name, MOTOR.litres)]
    assert documented_oils(reloaded, "engine") == [original]
    reloaded.model = "Другая модель"
    assert await apply_service_oils(None, reloaded) == ("engine",)
    assert reloaded.materials == [original]


@pytest.mark.asyncio
async def test_same_printed_and_coded_oil_is_issued_once_and_keeps_article(monkeypatch):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=MOTOR))
    rows = [MaterialProposal(name=MOTOR.name, quantity=5, unit="л", source="photo_oil", photo_oil_kind="engine"),
            MaterialProposal(name=MOTOR.name, article="O-23", source_work=0, source="document")]
    draft = photo("ТО ДВС", materials=rows)
    draft.works[0].part_codes = ["O-23"]
    for _ in range(2):
        assert await apply_service_oils(None, draft) == ()
        assert [(r.article, r.quantity, r.source_work) for r in draft.materials] == [("O-23", 5, 0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("original_name", ["Масло моторное другое", MOTOR.name])
async def test_priced_replacement_needs_its_own_costs_and_retains_employee_values_after_reopen(monkeypatch, original_name):
    monkeypatch.setattr(service_oils, "lookup_oil", AsyncMock(return_value=MOTOR))
    original = MaterialProposal(name=original_name, quantity=4, unit="л", price=Decimal(10), amount=Decimal(40),
                                article="OLD" if original_name != MOTOR.name else None, source="photo_oil",
                                photo_oil_kind="engine")
    draft = photo("ТО ДВС", total=140, materials=[original])
    assert await apply_service_oils(None, draft) == ("engine",)
    apply_oil_answer(draft, "engine", MOTOR)
    assert draft.materials[0].price is draft.materials[0].amount is draft.materials[0].article is None
    assert draft.total == 140 and draft.calculated_total is None
    assert documented_oils(draft, "engine")[0].amount == 40
    assert any(i.code == "oil_cost_changed" for i in validate_draft(draft))
    # Existing text editor performs the two price/amount corrections in separate revisions.
    draft.materials[0].price = Decimal(8)
    assert await apply_service_oils(None, draft) == ()
    assert draft.materials[0].price == 8 and draft.materials[0].amount is None
    draft.materials[0].amount = Decimal(40)
    saved = Draft.model_validate_json(draft.model_dump_json())
    assert await apply_service_oils(None, saved) == ()
    assert (saved.materials[0].price, saved.materials[0].amount, saved.calculated_total) == (8, 40, 140)
    assert not any(i.code in ("oil_cost_changed", "amount_mismatch", "total_mismatch") for i in validate_draft(saved))


@pytest.mark.asyncio
async def test_gear_oil_and_filter_do_not_satisfy_engine_and_pdf_remains_untouched(monkeypatch):
    lookup = AsyncMock(return_value=MOTOR)
    monkeypatch.setattr(service_oils, "lookup_oil", lookup)
    draft = photo("ТО ДВС", materials=[MaterialProposal(name="Фильтр масла двигателя", article="F1"),
                                      MaterialProposal(name=GEAR.name, quantity=2, unit="л")])
    pdf = draft.with_attachment_source("application/pdf")
    before = pdf.model_dump_json()
    assert (await apply_service_oils(None, pdf), pending_oils(pdf), pdf.model_dump_json()) == ((), (), before)
    lookup.assert_not_called()
    assert await apply_service_oils(None, draft) == ()
    assert [row.name for row in draft.materials] == ["Фильтр масла двигателя", GEAR.name, MOTOR.name]


def test_ocr_reads_reason_only_and_printed_litres_with_scope():
    doc = VisionDocument.model_validate({
        "source_number": None, "source_date": None, "plate_raw": None, "vin": None, "model": None,
        "mileage": None, "works": [], "total": None, "uncertainties": [], "photo_service_reason": "ТО ДВС",
        "service_oils": [{"kind": "engine", "name": MOTOR.name, "litres": "4.5"},
                         {"kind": "gearbox", "name": GEAR.name, "litres": "7"}],
    })
    draft = as_draft(doc)
    assert service_oil_kinds(draft) == ("engine",)
    assert draft.source_reason is None
    assert [(r.name, r.quantity, r.unit) for r in draft.materials] == [(MOTOR.name, Decimal("4.5"), "л")]
