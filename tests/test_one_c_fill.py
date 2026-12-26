from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from unittest.mock import Mock

import pytest

from zakaz.catalog import CatalogItem, CatalogSnapshot, save_snapshot
from zakaz.domain import Draft, Issue, MaterialProposal, WorkLine
from zakaz.one_c_fill import (
    PLAN,
    TEST_REASON_PREFIX,
    FillMaterial,
    FillWork,
    OrderRoute,
    SupplierMaterialCost,
    destination_plan,
    prepare_fill,
    validate_frozen_pdf_plan,
    validate_pdf_payload,
)
from zakaz.one_c_fill_form import _header_checks, _NewForm, _VehicleSelection, fill_new_form
from zakaz.one_c_worker import OneCReadError


@pytest.mark.parametrize(("selected_model", "reread_model", "matches"), [
    ("LADA GRANTA", "LADA (ВАЗ) Granta", True),
    ("LADA GRANTA", "LADA (ВАЗ) Granta Cross", False),
    ("BELGEE X70", "Geely Atlas", False),
])
def test_vehicle_model_in_header_before_save(selected_model, reread_model, matches):
    plan = prepare_fill(Draft(plate="А123ВС000", model="Фото"))
    vehicle = _VehicleSelection((plan.header.plate, ""), selected_model)
    check = next(check for _, suffix, check in _header_checks(plan.header, vehicle) if suffix == "Модель")
    assert check(reread_model) is matches


def test_legacy_approved_oil_plan_guards_the_model_used_to_select_stock():
    draft = Draft(plate="А123ВС000", model="Geely Atlas",
                  service_oil_vehicle=("А123ВС000", "", "BELGEE X70"),
                  materials=[MaterialProposal(name="Масло ДВС", source="service_oil:engine", quantity=4, unit="л")])
    plan = prepare_fill(draft)
    assert plan.header.model == "Geely Atlas"
    assert plan.header.material_vehicle_model == "BELGEE X70"
    payload = PLAN.dump_python(plan, mode="json")
    assert validate_pdf_payload(draft, payload, "preview") == plan
    payload["header"].pop("material_vehicle_model")
    assert validate_pdf_payload(draft, payload, "preview") == plan
    assert "material_vehicle_model" not in payload["header"]
    payload["header"]["plate"] = "А123ВС08"
    with pytest.raises(OneCReadError, match="Госномер изменился после подбора масла"):
        validate_pdf_payload(draft, payload, "preview")


@pytest.mark.parametrize("draft", [
    Draft(ocr_engine="pdf:demo_service"), Draft(source_contractor="Другой сервис"),
    Draft(materials=[MaterialProposal(name="Деталь СТО", quantity=1, price=50, amount=50)]),
])
def test_supplier_draft_cannot_get_previous_contractors_requisites(draft):
    with pytest.raises(OneCReadError, match="нужно настроить контрагента"):
        prepare_fill(draft)


def test_demo_service_pdf_prepares_zero_order_and_preserves_source_costs():
    draft = Draft(ocr_engine="pdf:demo_service", source_contractor='ООО "УК ДЕМОСЕРВИС"', plate="А123ВС002",
                  mileage=1000, total=185, works=[
                      WorkLine(name="Тестовая работа", quantity=2, price=80, amount=160, list_price=100, discount=40)
                  ], materials=[MaterialProposal(name="Масло", article="A12", quantity=Decimal("2.5"),
                                                 unit="л", price=10, amount=25, one_c_ref="old-stock-match")])
    before = draft.model_dump()
    plan = prepare_fill(draft, test_save=True)
    assert draft.model_dump() == before
    assert draft.payable_total == 185
    assert plan.supplier_pdf and (plan.works, plan.materials, plan.supplier_materials) == ((), (), ())
    assert (plan.header.operation, plan.header.station, plan.header.warehouse) == (
        "Ремонт на своем СТО", "ДЕМОСЕРВИС", "ЦЕНТРАЛЬНЫЙ СКЛАД")
    assert (plan.header.contractor, plan.header.contract, plan.header.price_type) == (None,) * 3
    assert plan.payable_total == 0 and not any(i.code == "work_unmapped" for i in plan.issues)
    validate_frozen_pdf_plan(draft, plan, test_save=True)
    for changed in (replace(plan, supplier_pdf=False),
                    replace(plan, header=replace(plan.header, contractor="ИП Пример")),
                    replace(plan, header=replace(plan.header, station=None)),
                    replace(plan, header=replace(plan.header, warehouse=None)),
                    replace(plan, payable_total=185),
                    replace(plan, works=(FillWork(0, "ТО", None, 1, 0, 0),)),
                    replace(plan, materials=(FillMaterial(0, "Масло", "A12", None, "л", 1),)),
                    replace(plan, supplier_materials=(SupplierMaterialCost(0, "Масло", "A12", 1, "л", 25, 25),))):
        with pytest.raises(OneCReadError):
            validate_frozen_pdf_plan(draft, changed)
    with pytest.raises(OneCReadError):
        validate_frozen_pdf_plan(draft, prepare_fill(draft), test_save=True)
    photo = Draft()
    with pytest.raises(OneCReadError):
        validate_frozen_pdf_plan(photo, plan)
    validate_frozen_pdf_plan(photo, prepare_fill(photo))


@pytest.mark.parametrize(("work", "performed", "expected"), [
    ("ТО Джили", True, True),
    ("т.о.   Geely", True, True),
    ("ТО ДВС", True, True),
    ("ТО АКПП", True, True),
    ("Замена масла акпп", True, True),
    ("Замена масла МКПП", True, True),
    ("Замена масла в КПП", True, True),
    ("Работы по замене трансмиссионного масла в АКПП", True, True),
    ("Замена масла АКПП", False, False),
    ("Замена масла АКПП отменена", True, False),
    ("Долив масла АКПП", True, False),
    ("Поддон АКПП с/у", True, False),
    ("Техническое обслуживание", True, False),
    ("Работы по ТО", True, False),
    ("ТО ДВС отменено", True, False),
    ("ТО Джили", False, False),
    ("ТО Джили не выполнено", True, False),
    ("Долив моторного масла", True, False),
    ("Снятие защиты ДВС", True, False),
])
def test_record_supplier_uses_performed_works_even_with_an_unrelated_complaint(work, performed, expected):
    draft = Draft(ocr_engine="pdf:1c-order", source_contractor='ООО "УК ДЕМОСЕРВИС"', plate="А123ВС002",
                  source_reason="При разгоне свист", mileage=1000, total=800 if performed else 0,
                  works=[WorkLine(name="Диагностика", quantity=1, price=0, amount=0),
                         WorkLine(name=work, performed=performed, quantity=1, price=800, amount=800)])
    plan = prepare_fill(draft, test_save=True)
    assert plan.header.maintenance is expected
    assert plan.header.reason == draft.reason
    assert "ПРИ РАЗГОНЕ СВИСТ" not in plan.header.reason
    assert not plan.works and not plan.materials and plan.payable_total == 0
    assert not prepare_fill(Draft(source_reason=draft.source_reason, works=draft.works)).header.maintenance


@pytest.mark.parametrize("work", ["Поддон АКПП с/у", "Долив моторного масла", "Замена ремня ГРМ Джили"])
def test_demo_service_complaint_cannot_request_maintenance(work):
    draft = Draft(ocr_engine="pdf:1c-order", source_contractor='ООО "УК ДЕМОСЕРВИС"', plate="А123ВС002",
                  source_reason="ТО ДВС + ТО АКПП", mileage=1000, total=800,
                  works=[WorkLine(name=work, quantity=1, price=800, amount=800)])
    plan = prepare_fill(draft, test_save=True)
    assert (plan.header.reason, plan.header.maintenance) == (work.upper(), False)
    stale = replace(plan, header=replace(plan.header, reason=draft.source_reason, maintenance=True))
    with pytest.raises(OneCReadError, match="Состав заказа"):
        validate_frozen_pdf_plan(draft, stale)


@pytest.mark.parametrize(("work", "label"), [
    ("ТО Джили", "ТО ДВС"), ("Замена масла акпп", "ТО КПП"),
    ("Замена масла МКПП", "ТО КПП"), ("Замена масла КПП", "ТО КПП"),
])
@pytest.mark.parametrize("reason", [None, "ТО ДВС"])
def test_demo_service_maintenance_survives_plan_reload_and_respects_the_destination(reason, work, label):
    draft = Draft(ocr_engine="pdf:demo_service", source_contractor='ООО "УК ДЕМОСЕРВИС"', plate="А123ВС002",
                  mileage=1000, source_reason=reason, total=800,
                  works=[WorkLine(name=work, quantity=1, price=800, amount=800)])
    plan = prepare_fill(draft, test_save=True)
    record = destination_plan(plan, OrderRoute("Центр", draft.plate, "1234567890", "1234567890"))
    assert record.header.maintenance and record.header.reason == label
    assert validate_pdf_payload(draft, PLAN.dump_python(record, mode="json"), "test_save") == record
    with pytest.raises(OneCReadError, match="Состав заказа"):
        validate_frozen_pdf_plan(draft, replace(record, header=replace(record.header, maintenance=False)))
    beta = destination_plan(plan, OrderRoute("Филиал Б", draft.plate, "1234567890", "2345678901", "XTA219010N1234567"))
    assert beta.header.maintenance and beta.header.reason == label
    assert beta.header.warehouse == beta.header.station == ""
    validate_frozen_pdf_plan(draft, beta)


@pytest.mark.parametrize("prefixes", [
    "", "ТЕСТ!!!ТЕСТ!!!ТЕСТ ", "!!!ТЕСТ!!!ТЕСТ!!! ",
    "ТЕСТ!!!ТЕСТ!!!ТЕСТ ТЕСТ!!!ТЕСТ!!!ТЕСТ ", "!!!ТЕСТ!!!ТЕСТ!!! ТЕСТ!!!ТЕСТ!!!ТЕСТ ",
    "ТЕСТ!!!ТЕСТ!!!ТЕСТ!!!ТЕСТ!!!ТЕСТ!!! ",
])
def test_test_save_removes_old_markers_from_the_reason_and_keeps_the_source(prefixes):
    reason = prefixes + "Вибрация при разгоне"
    draft = Draft(source_reason=reason, review_notes=["Сверить формулировку"], uncertainties=["Нужна цена"])
    plan = prepare_fill(draft, test_save=True)
    assert plan.header.reason == "ВИБРАЦИЯ ПРИ РАЗГОНЕ"
    assert draft.source_reason == reason
    assert prepare_fill(draft).header.reason == draft.reason
    issues = {i.code for i in plan.issues}
    assert "review_required" not in issues and "unresolved" in issues


def test_test_save_requires_a_reason_beyond_the_marker():
    plan = prepare_fill(Draft(source_reason=TEST_REASON_PREFIX), test_save=True)
    assert "reason_required" in {issue.code for issue in plan.issues}


@pytest.mark.parametrize(("available_plate", "matched"), [("А111ВС00", True), ("А111ВС000", False)])
def test_vehicle_is_selected_by_full_plate_without_vin_review(monkeypatch, available_plate, matched):
    draft = Draft(plate="A111BC00", vin="ZZZAB21B0PE000501")
    plan = prepare_fill(draft)
    form = Mock()
    form.select_reference.side_effect = lambda suffix, query, matches, *, retry_vehicle=False: (
        available_plate if suffix == "ТС1" and query == "А111ВС00" and matches(available_plate) else False
    )
    form.field.return_value.count.return_value = 1
    form.field.return_value.input_value.return_value = available_plate
    form.reason.return_value = False
    monkeypatch.setattr(_NewForm, "open", lambda *args, **kwargs: form)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *args: None)
    result = fill_new_form(None, plan)
    assert ("Транспортное средство" in result.filled) == matched
    assert ("Транспортное средство" in result.pending) != matched
    assert all("VIN" not in label for label in result.pending + result.filled)


def test_rehearsal_uses_moscow_entry_date_and_keeps_zero_price_materials():
    part = MaterialProposal(name="Фильтр", article="AB.01", source_work=1, quantity=1, unit="шт",
                            catalog_id="export-id", candidates=["export-id"])
    draft = Draft(
        source_number="TEST-001", source_date=date(2024, 2, 3), plate="A111BC00", mileage=45000,
        pages=["test-photo"], total=500,
        works=[WorkLine(name="Регулировка", price=250, quantity=2, amount=500),
               WorkLine(name="ТО ДВС", price=0, quantity=1, amount=0, part_codes=["AB.01"]),
               WorkLine(name="Рекомендация", performed=False)],
        materials=[part, MaterialProposal(name="Запасная деталь", source_work=2, quantity=4, unit="шт")],
    )
    before = draft.model_dump()
    plan = prepare_fill(draft, now=datetime(2026, 1, 15, 21, tzinfo=UTC))
    assert plan.header.date == date(2026, 1, 16)
    assert (plan.header.plate, plan.header.mileage) == ("А111ВС00", 45000)
    assert plan.header.reason == "РЕГУЛИРОВКА + ТО ДВС" and plan.header.maintenance
    assert (plan.header.operation, plan.header.warehouse, plan.header.status, plan.header.price_type) == (
        "Ремонт на стороннем СТО", "Склад Демо", "Ремонт завершен", "Наши материалы",
    )
    assert [(row.index, row.name, row.quantity, row.price, row.amount) for row in plan.works] == [
        (0, "Регулировка", 2, 250, 500),
    ]
    assert [(row.index, row.name, row.article, row.quantity, row.unit, row.one_c_ref) for row in plan.materials] == [
        (0, "Фильтр", "AB.01", 1, "шт", None),
    ]
    assert {"vehicle_unmapped", "work_unmapped", "material_unmapped"} <= {i.code for i in plan.issues}
    assert draft.model_dump() == before


def test_unresolved_fields_leave_independent_work_available():
    draft = Draft(
        plate="123", vehicle_ref="outdated", uncertainties=["Уточнить фото"], total=100,
        works=[WorkLine(name="Цена неизвестна", quantity=1, amount=90),
               WorkLine(name="Расхождение", price=90, quantity=1, amount=10),
               WorkLine(name="Проверенная", price=100, quantity=1, amount=100, one_c_ref="work-id")],
        materials=[MaterialProposal(name="Масло", unit="л"),
                   MaterialProposal(name="Масло", unit="л", quantity=Decimal("3.75"), article="TEST",
                                    one_c_ref="oil-id"),
                   MaterialProposal(name="Колодки", unit="шт", quantity=4, candidates=["first", "second"]),
                   MaterialProposal(name="Набор", unit="шт", quantity=1, source="history_required:АКПП"),
                   MaterialProposal(name="Клипса", unit="шт", quantity=1, source_work=-1)],
    )
    plan = prepare_fill(draft)
    assert plan.header.plate is None and plan.header.vehicle_ref is None and plan.header.mileage is None
    assert not plan.header.maintenance
    assert [w.one_c_ref for w in plan.works] == ["work-id"]
    assert [(m.one_c_ref, m.unit, m.quantity) for m in plan.materials] == [("oil-id", "л", Decimal("3.75"))]
    assert {"unresolved", "plate_required", "mileage_required", "price_required", "amount_mismatch",
            "material_quantity", "material_ambiguous", "kit_unresolved", "source_work_unknown"} <= {
        issue.code for issue in plan.issues
    }
    assert "write_unavailable" not in {issue.code for issue in plan.issues}


def test_current_catalog_collision_requires_review_unless_card_was_chosen(tmp_path):
    source = "GIJ09003"
    path = tmp_path / "catalog.json"
    cards = [CatalogItem(id=key, name=f"Диск {key}", article=source) for key in ("A", "B")]
    save_snapshot(CatalogSnapshot(source_sha256="test", items=cards), path)
    part = MaterialProposal(name=cards[0].name, article=source, catalog_id="A", candidates=["A"],
                            quantity=1, unit="шт")
    draft = Draft(materials=[part])
    plan = prepare_fill(draft, catalog_path=path)
    assert not plan.materials and any(issue.code == "material_ambiguous" for issue in plan.issues)
    part.candidates = ["A", "B"]
    row, = prepare_fill(draft, catalog_path=path).materials
    assert (row.name, row.catalog_article) == (cards[0].name, source)


@pytest.mark.parametrize(("new_name", "new_article", "can_reuse"), [
    ("Прежний фильтр", "AB12345678", True),
    ("Другая деталь", "AB12345678", False),
    ("Прежний фильтр", "AB12345679", False),
])
def test_previous_choice_after_reimport_requires_the_same_full_name_and_exact_article(
    tmp_path, new_name, new_article, can_reuse,
):
    card = CatalogItem(id="new", name=new_name, article=new_article)
    path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="new export", items=[card]), path)
    part = MaterialProposal(name="Прежний фильтр", article="AB12345678", catalog_id="chosen",
                            candidates=["old", "chosen"], quantity=1, unit="шт")
    plan = prepare_fill(Draft(materials=[part]), catalog_path=path)
    assert bool(plan.materials) is can_reuse
    assert ("material_alias_changed" in {i.code for i in plan.issues}) is not can_reuse


def test_article_only_mentioned_in_description_cannot_overrule_different_catalog_field(tmp_path):
    card = CatalogItem(id="1", name="Кронштейн для FC2853", article="BR1234")
    path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[card]), path)
    part = MaterialProposal(name="Материал (FC2853)", article="FC2853", quantity=1, unit="шт")
    plan = prepare_fill(Draft(materials=[part]), catalog_path=path)
    assert not plan.materials and any(i.code == "material_article_conflict" for i in plan.issues)


@pytest.mark.parametrize(("article_field", "chosen", "allows_paper"), [
    ("", False, True), ("ASINFC2853", False, False), ("", True, False),
])
def test_live_paper_spelling_is_allowed_only_for_a_unique_exact_code_printed_in_the_name(
    tmp_path, article_field, chosen, allows_paper,
):
    card = CatalogItem(id="1", name="Фильтр салонный - ASINFC2853", article=article_field)
    path = tmp_path / "catalog.json"
    save_snapshot(CatalogSnapshot(source_sha256="test", items=[card]), path)
    part = MaterialProposal(name=card.name, article="FC2853", quantity=1, unit="шт",
                            catalog_id=card.id if chosen else None, candidates=["1", "2"] if chosen else [])
    row, = prepare_fill(Draft(materials=[part]), catalog_path=path).materials
    assert row.allow_source_article is allows_paper and row.catalog_article == "ASINFC2853"


@pytest.mark.parametrize("name", ["ТО АКПП", "то мкпп"])
def test_zero_cost_transmission_service_requests_both_maintenance_marks(name):
    draft = Draft(works=[WorkLine(name=name, price=0, quantity=1, amount=0)], total=0)
    plan = prepare_fill(draft)
    assert plan.header.maintenance and plan.header.reason == name.upper() and not plan.works
    assert plan.header.service_without_separate_charge and plan.payable_total == 0
    assert "service_kit_missing" in {i.code for i in plan.issues}


@pytest.mark.parametrize("price", [None, Decimal("600")])
def test_unknown_or_paid_maintenance_prevents_template_removal(price):
    draft = Draft(works=[
        WorkLine(name="ТО ДВС", price=0, quantity=1, amount=0),
        WorkLine(name="Работы по ТО", price=price, quantity=1, amount=price),
    ], total=price)
    plan = prepare_fill(draft)
    assert plan.header.maintenance
    assert not plan.header.service_without_separate_charge


def test_entry_clock_requires_timezone():
    with pytest.raises(ValueError, match="часовой пояс"):
        prepare_fill(Draft(), now=datetime(2026, 1, 1))


def test_missing_source_rows_and_totals_get_distinct_safe_warnings():
    draft = Draft(
        plate="А111ВС00", mileage=300, works=[
            WorkLine(name="OCR_PRIVATE_WORK", quantity=1),
            WorkLine(name="Платная работа", price=10, quantity=1, amount=10),
        ], materials=[
            MaterialProposal(name="OCR_PRIVATE_NAME", article="OCR_PRIVATE_ARTICLE"),
            MaterialProposal(name="Деталь", quantity=1, unit="шт", candidates=["a", "b"]),
        ], review_notes=["OCR_PRIVATE_NOTE"], uncertainties=["OCR_PRIVATE_FRAGMENT_1", "OCR_PRIVATE_FRAGMENT_2"],
    )
    plan = prepare_fill(draft)
    assert any(w.index == 1 for w in plan.works)
    assert plan.materials == ()
    assert set(plan.source_warnings) == {
        "Работа №1 — уточните цену и сумму строки", "Уточните итоговую стоимость заказа",
        "Материал №1 — уточните количество и единицу измерения", "Материал №2 — выберите одну позицию из нескольких",
        "Проверьте замечания в черновике", "Сверьте сомнительные данные с исходным документом (2)",
    }


def test_future_unknown_source_issue_is_reported_without_free_text():
    plan = replace(prepare_fill(Draft()), issues=(
        Issue(field="OCR_PRIVATE_FIELD", code="new_rule", message="OCR_PRIVATE_TEXT"),
        Issue(field="works.1", code="work_unmapped", message="OCR_PRIVATE_REF"),
    ))
    assert plan.source_warnings == ("Сверьте данные черновика с исходным документом",)


def test_included_work_affects_payable_amount_without_erasing_source_or_material():
    repairs = [
        WorkLine(name="Ремонт ГБЦ", quantity=1, price=35000, amount=35000),
        WorkLine(name="Замена ВАНОСА", quantity=1, price=14000, amount=14000),
        WorkLine(name="Замена радиатора отопителя", quantity=1, price=7000, amount=7000),
    ]
    included = WorkLine(name="Замена крышки термостата", quantity=1, price=6000, amount=6000,
                        part_codes=["AB.01"], included_in_other_work=True)
    draft = Draft(total=62000, works=[included, *repairs], materials=[
        MaterialProposal(name="Крышка", article="AB.01", source_work=0, quantity=1, unit="шт"),
    ])
    plan = prepare_fill(draft)

    assert draft.total == 62000 and included.price == included.amount == 6000
    assert draft.payable_total == 56000
    assert draft.paid_works == repairs
    assert [(line.index, line.amount) for line in plan.works] == [(1, 35000), (2, 14000), (3, 7000)]
    assert [(line.article, line.quantity) for line in plan.materials] == [("AB.01", 1)]
    assert included.name.casefold() in plan.header.reason.casefold()
    assert [issue.field for issue in plan.issues if issue.code == "work_unmapped"] == ["works.1", "works.2", "works.3"]
    assert not any(issue.code == "total_mismatch" for issue in plan.issues)


@pytest.mark.parametrize(("source_total", "source_amount"), [(None, 6000), (62000, None), (56000, 6000)])
def test_included_work_without_verified_source_arithmetic_has_no_payable_total(source_total, source_amount):
    draft = Draft(total=source_total, works=[
        WorkLine(name="ТО ДВС", quantity=1, price=56000, amount=56000),
        WorkLine(name="Замена крышки", quantity=1, price=6000, amount=source_amount,
                 included_in_other_work=True),
    ])
    assert draft.payable_total is None
