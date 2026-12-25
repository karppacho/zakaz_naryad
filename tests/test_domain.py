from decimal import Decimal

import pytest
from pydantic import ValidationError

from zakaz.domain import (
    Draft,
    MaterialProposal,
    WorkLine,
    documented_service_units,
    normalize_engine_service_notes,
    normalize_plate,
    normalize_vehicle_ocr_warnings,
    recognized_plate,
    reconcile_performed_total,
    validate_draft,
)


def good_draft(**kwargs):
    values = dict(plate="м501от797", mileage=123450,
                  works=[WorkLine(name="ремонт гбц", quantity=1, price=35000, amount=35000),
                         WorkLine(name="замена свечей (LDK7RAIU)", quantity=1, price=0, amount=0)],
                  total=35000)
    values.update(kwargs)
    return Draft(**values)


def test_pdf_keeps_source_costs_without_inventory_checks_and_photos_keep_stock_rows():
    material = MaterialProposal(name="Масло", article="OLD", catalog_id="old-match",
                                quantity=2, unit="л", price=50, amount=100)
    work = WorkLine(name="Замена масла", part_codes=["OTHER"], quantity=1, price=200, amount=200)
    draft = Draft(ocr_engine="pdf:demo_service", works=[work], materials=[material], total=300)
    assert draft.stock_materials == []
    assert draft.calculated_total == draft.total == 300
    assert not ({"material_unmapped", "material_missing", "total_mismatch"}
                & {issue.code for issue in validate_draft(draft, for_write=True)})
    draft.materials[0].amount = Decimal(90)
    assert {"amount_mismatch", "total_mismatch"} <= {issue.code for issue in validate_draft(draft)}

    photo = draft.model_copy(update={"ocr_engine": "gemini"})
    assert photo.stock_materials == photo.materials
    assert {"material_unmapped", "material_missing"} <= {
        issue.code for issue in validate_draft(photo, for_write=True)
    }


def test_zero_price_preserved_in_reason_but_not_paid_works():
    draft = good_draft()
    assert len(draft.paid_works) == 1
    assert "СВЕЧЕЙ" in draft.reason
    assert validate_draft(draft) == []


def test_missing_price_is_not_zero():
    draft = good_draft()
    draft.works[1].price = None
    assert "price_required" in {issue.code for issue in validate_draft(draft)}


def test_stored_draft_drops_only_the_obsolete_vin_warning():
    stored = good_draft().model_dump()
    stored["uncertainties"] = ["VIN не прочитан однозначно", "Сверьте госномер и пробег"]
    loaded = Draft.model_validate(stored)
    assert [issue.message for issue in validate_draft(loaded)] == ["Сверьте госномер и пробег"]


def test_saved_openai_draft_ignores_only_equivalent_plate_spelling():
    stored = good_draft().model_dump()
    stored.update(plate="a515ом797", ocr_engine="openai:gpt-5.4-mini", uncertainties=[
        "Госномер на фото читается в смешанном написании латиницей и кириллицей: a515ом797.",
        "Госномер на фото читается в смешанном написании латиницей и кириллицей: a515ом197.",
        "Нечитаемая цифра региона: 797 или 197.",
        "Сверьте цену и сумму второй работы.",
    ])
    assert Draft.model_validate(stored).uncertainties == stored["uncertainties"][1:]


@pytest.mark.parametrize("plate_raw", ["p506ym797", "р506ум797", "р506ym 797"])
@pytest.mark.parametrize("vin_note", [
    "VIN читается неуверенно, поэтому не указан.",
    "VIN на фото читается неуверенно и выглядит неполным, поэтому указан null.",
    "VIN оставлен пустым, поскольку читается частично.",
    "На фотографии VIN не виден.",
    "VIN не указан: прочитан неуверенно.",
])
def test_vehicle_ocr_warnings_cleanup_preserves_identity_and_other_warnings(plate_raw, vin_note):
    script = "Госномер на фото может содержать кириллические буквы; переписан как видимый текст."
    remaining = [
        "Сверьте госномер: Р506УМ797 или Р506УМ197",
        "Сверьте госномер: Р506УМ797 или Р50?УМ797",
        "Регион читается как 79? или 197.",
        "Госномер прочитан неуверенно: первая буква может быть как «р», так и латинская «t».",
        "Госномер может читаться как p506ym197; это тот же госномер.",
        "VIN не совпадает с карточкой автомобиля.",
        "VIN на фото читается неуверенно: символ после Z может быть 0 или O, поэтому VIN не указан.",
        "VIN оставлен пустым, поскольку читается частично. Госномер и цена не читаются.",
        "Модель автомобиля не совпадает с карточкой парка.",
        "В парке две карточки с этим госномером.",
        f"{script} Проверьте вторую цифру.",
        "Цена запчасти не читается",
    ]
    stored = good_draft(
        plate="Р506УМ797", plate_raw=plate_raw, model="Geely Atlas", ocr_engine="openai:gpt-5.4-mini",
        version=3, uncertainties=[vin_note, script, *remaining],
    ).model_dump(mode="json")
    saved = Draft.model_validate(stored)
    corrected = normalize_vehicle_ocr_warnings(saved)
    assert corrected.model_dump(mode="json") == {**stored, "uncertainties": remaining}
    assert saved.model_dump(mode="json") == stored
    assert normalize_vehicle_ocr_warnings(corrected) is corrected


@pytest.mark.parametrize("warning", [
    "На фотографии госномер записан латиницей и кириллицей, написание сохранено.",
    "Госномер на фото содержит латинские буквы.",
    "Госномер прочитан неуверенно: первая буква может быть как «р», так и латинская «p».",
    "Госномер читается неуверенно: первая буква может быть латинская «p» или кириллическая «р».",
    "Госномер может читаться как p506ym797; в plate_alternatives не добавляю, "
    "так как альтернативное прочтение не меняет машину.",
    "Госномер на фото может читаться как «p506ym797», написание отличается только алфавитом.",
])
def test_vehicle_ocr_warnings_omit_only_equivalent_plate_spellings(warning):
    draft = good_draft(
        plate="Р506УМ797", plate_raw="р506ум797", ocr_engine="openai:test", uncertainties=[warning],
    )
    assert normalize_vehicle_ocr_warnings(draft).uncertainties == []


@pytest.mark.parametrize(("plate", "raw"), [
    (None, None), ("Р506УМ", "р506ум"), ("Р506УМ797", "p506ym197"), ("Р506УМ797", None),
])
def test_vehicle_ocr_warning_requires_a_matching_full_source_plate(plate, raw):
    warning = "Госномер на фото может содержать кириллические буквы; переписан как видимый текст."
    draft = good_draft(plate=plate, plate_raw=raw, ocr_engine="openai:test", uncertainties=[warning])
    assert normalize_vehicle_ocr_warnings(draft) is draft
    if not plate or plate == "Р506УМ":
        assert "plate_required" in {issue.code for issue in validate_draft(draft)}


def test_optional_vin_ocr_warning_stays_when_a_vin_was_reported_or_source_is_manual():
    warning = "VIN читается неуверенно, поэтому не указан."
    reported = good_draft(vin="XTA219010N1234567", ocr_engine="openai:test", uncertainties=[warning])
    manual = good_draft(uncertainties=[warning])
    assert normalize_vehicle_ocr_warnings(reported) is reported
    assert normalize_vehicle_ocr_warnings(manual) is manual


@pytest.mark.parametrize(("name", "code", "last_article"), [
    ("то двс (BR.F2.56) (FC2887)(FA2517)5050", "5050", "FA2517"),
    ("то двс (BR.F.2.13)(FA258) 7777", "7777", "FA258"),
    ("то двс (OF-102M)(FA2416) LAR", "lar", "FA2416"),
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT", "TNT", "301001157AA"),
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", "7P.M", "FA258"),
])
def test_service_note_cleanup_preserves_raw_history_and_other_materials(name, code, last_article):
    warning = (f"В строке ТО ДВС trailing «{code}» после ({last_article}) читается, "
               "но неясно, является ли это отдельным артикулом или частью записи.")
    multi_subject = warning + " Госномер и цена не читаются."
    other_scope = warning.replace(last_article, "FC1000")
    placeholder = MaterialProposal(article=code, name=f"Материал ({code})", quantity=1, unit="шт",
                                   source="document; default_quantity_1", source_work=0)
    genuine = placeholder.model_copy(update={"source_work": 1})
    separate = placeholder.model_copy(update={"source_work": None})
    genuine_filter = placeholder.model_copy(update={"article": last_article, "name": "Фильтр"})
    stored = Draft(
        ocr_engine="openai:test", version=7, total=800,
        works=[WorkLine(name=name, part_codes=[last_article, code], price=800, quantity=1, amount=800),
               WorkLine(name="Замена фильтра", part_codes=[code])],
        materials=[placeholder, genuine, separate, genuine_filter],
        uncertainties=[warning, multi_subject, other_scope, "Цена не читается"],
    )
    saved_json = stored.model_dump_json()
    loaded = Draft.model_validate_json(saved_json).with_attachment_source("image/jpeg")
    corrected = normalize_engine_service_notes(loaded)
    assert corrected is not loaded
    assert corrected.version == stored.version
    assert corrected.works == [stored.works[0].model_copy(update={"part_codes": [last_article]}), stored.works[1]]
    assert corrected.materials == [genuine, separate, genuine_filter]
    assert corrected.uncertainties == [multi_subject, other_scope, "Цена не читается"]
    assert loaded.model_dump_json() == saved_json
    assert normalize_engine_service_notes(corrected) is corrected
    assert normalize_engine_service_notes(loaded.with_attachment_source("application/pdf")).materials == loaded.materials


@pytest.mark.parametrize(("name", "reviewed", "material"), [
    ("ТО ДВС (FA258)(7777)7777", False, {}),
    ("ТО ДВС (FA258)7777", True, {}),
    ("ТО ДВС (FA258)7777", False, {"catalog_id": "known"}),
    ("ТО ДВС (FA258)7777", False, {"one_c_ref": "confirmed"}),
    ("ТО ДВС (FA258)7777", False, {"source": "manual"}),
    ("ТО ДВС (FA258)7777", False, {"quantity": Decimal(2)}),
    ("ТО ДВС (FA258)7777", False, {"price": Decimal(50), "amount": Decimal(50)}),
    ("ТО ДВС (FA258)7777", False, {"source": "document; default_quantity_1; confirmed_article"}),
    ("ТО АКПП (FA258)7777", False, {}),
    ("ТО ДВС (FA258)7777 отменено", False, {}),
    ("ТО ДВС (FA258)(отменено)7777", False, {}),
    ("ТО ДВС (FA258)\n7777", False, {}),
])
def test_service_note_cleanup_preserves_other_sources_of_a_code(name, reviewed, material):
    documented = MaterialProposal(
        source_work=0, article="7777", name="Материал (7777)",
        source="document; default_quantity_1", quantity=1, unit="шт",
    ).model_copy(update=material)
    draft = Draft(works=[WorkLine(name=name, part_codes=["FA258", "7777"], part_codes_reviewed=reviewed)],
                  materials=[documented])
    assert normalize_engine_service_notes(draft) is draft


def test_missing_mileage_blocks_and_zero_cannot_substitute():
    assert "mileage_required" in {issue.code for issue in validate_draft(good_draft(mileage=None))}
    with pytest.raises(ValidationError):
        good_draft(mileage=0)


def test_unknown_quantity_not_assumed_one():
    draft = good_draft()
    draft.works[0].quantity = None
    assert "quantity_invalid" in {issue.code for issue in validate_draft(draft)}


def test_totals_and_line_price_need_reconciliation():
    draft = good_draft(total=34999)
    draft.works[0].quantity = Decimal("2")
    assert {"amount_mismatch", "total_mismatch"} <= {issue.code for issue in validate_draft(draft)}


def test_restoring_paid_work_restores_printed_total_within_one_kopeck():
    draft = good_draft(ocr_engine="gemini", total=100, works=[
        WorkLine(name="Ремонт", quantity=1, price="90.01", amount="90.01"),
        WorkLine(name="Проверка", quantity=1, price=10, amount=10),
    ])
    excluded = draft.model_copy(deep=True)
    excluded.works[1].performed = False
    reconcile_performed_total(draft, excluded)
    assert excluded.payable_total == Decimal("90.01")

    restored = excluded.model_copy(deep=True)
    restored.works[1].performed = True
    reconcile_performed_total(excluded, restored)
    assert restored.calculated_total == Decimal("100.01")
    assert restored.adjusted_total is None and restored.payable_total == restored.total == 100
    assert not validate_draft(restored)


def test_excluding_a_free_work_leaves_printed_total_within_one_kopeck():
    draft = good_draft(ocr_engine="gemini", total=100, works=[
        WorkLine(name="Ремонт", quantity=1, price="99.99", amount="99.99"),
        WorkLine(name="Проверка", quantity=1, price=0, amount=0),
    ])
    edited = draft.model_copy(deep=True)
    edited.works[1].performed = False
    reconcile_performed_total(draft, edited)
    assert edited.calculated_total == Decimal("99.99")
    assert edited.adjusted_total is None and edited.payable_total == 100
    assert not validate_draft(edited)


def test_priced_supplier_materials_add_to_discounted_works_and_survive_draft_roundtrip():
    raw_reason = "  ТО ДВС + проверка вентелятора  "
    draft = good_draft(ocr_engine="pdf:demo_service", source_contractor="Тестовый сервис", source_reason=raw_reason,
                       works=[WorkLine(name="Ремонт", quantity=2, list_price=100, discount=40,
                                       price=80, amount=160)],
                       materials=[MaterialProposal(name="Масло", quantity="4.5", unit="л",
                                                   price="111.15", amount="500.18")],
                       total="660.18")
    loaded = Draft.model_validate_json(draft.model_dump_json())
    assert loaded == draft and loaded.is_supplier_pdf
    assert loaded.source_reason == raw_reason and loaded.reason == "ТО ДВС + ПРОВЕРКА ВЕНТИЛЯТОРА"
    assert loaded.calculated_total == loaded.payable_total == Decimal("660.18")
    assert validate_draft(loaded) == []
    loaded.works[0].included_in_other_work = True
    assert loaded.payable_total == Decimal("500.18")
    loaded.total -= Decimal("0.01")
    assert loaded.payable_total is None
    assert "total_mismatch" in {issue.code for issue in validate_draft(loaded)}


@pytest.mark.parametrize("ocr_engine", ["pdf:demo_service", "pdf:1c-order"])
def test_demo_service_reason_uses_performed_works_and_preserves_audit_data(ocr_engine):
    draft = good_draft(
        ocr_engine=ocr_engine, source_contractor='ООО "УК ДЕМОСЕРВИС"',
        source_reason="  Свист при разгоне\nПроверить ДВС.  ", total=800,
        works=[WorkLine(name="ТО Джили", quantity=1, price=800, amount=800, source_page="page"),
               WorkLine(name="Замена масла акпп", quantity=1, price=0, amount=0),
               WorkLine(name="Поддон АКПП с/у", quantity=1, price=0, amount=0),
               WorkLine(name="ТО ДВС", quantity=1, price=0, amount=0),
               WorkLine(name="ТО МКПП", quantity=1, price=0, amount=0),
               WorkLine(name="Диагностика", performed=False)],
    )
    before = draft.model_dump()

    loaded = Draft.model_validate_json(draft.model_dump_json())
    assert loaded.reason == "ТО ДВС + ТО КПП + ПОДДОН АКПП С/У"
    assert loaded.model_dump() == draft.model_dump() == before
    assert loaded.calculated_total == loaded.payable_total == 800


@pytest.mark.parametrize(("performed", "expected"), [(True, "ПОДДОН АКПП С/У"), (False, "")])
def test_demo_service_reason_never_uses_complaint_without_matching_work(performed, expected):
    draft = good_draft(
        ocr_engine="pdf:1c-order", source_contractor="ООО «УК ДЕМОСЕРВИС»",
        source_reason="ТО Джили + замена масла АКПП",
        works=[WorkLine(name="Поддон АКПП с/у", performed=performed),
               WorkLine(name="ТО Джили", performed=False)],
    )
    assert draft.reason == expected


@pytest.mark.parametrize(("ocr_engine", "contractor"), [
    ("pdf:1c-order", "Другой сервис"),
    ("gemini", 'ООО "УК ДЕМОСЕРВИС"'),
])
def test_other_pdf_and_photo_reasons_keep_their_source_precedence(ocr_engine, contractor):
    draft = good_draft(ocr_engine=ocr_engine, source_contractor=contractor,
                       source_reason="Проверка двигателя", works=[WorkLine(name="ТО Джили")])
    assert draft.reason == "ПРОВЕРКА ДВИГАТЕЛЯ"
    draft.source_reason = None
    assert draft.reason == "ТО ДЖИЛИ"


def test_supplier_price_validation_detects_mismatch_and_missing_material_amount():
    draft = good_draft(ocr_engine="pdf:demo_service", source_reason=" ",
                       works=[WorkLine(name="Монтаж", quantity=1, list_price=100, discount=10,
                                       price="90.01", amount="90.01")],
                       materials=[MaterialProposal(name="Расходник", quantity=1, unit="шт", price=5)],
                       total="90.01")
    assert draft.reason == "МОНТАЖ" and draft.calculated_total is None
    assert {i.code for i in validate_draft(draft)} == {"discount_mismatch", "price_required"}
    draft.materials[0].amount = Decimal("5.01")
    draft.materials[0].price = Decimal("5")
    assert {"discount_mismatch", "amount_mismatch", "total_mismatch"} == {i.code for i in validate_draft(draft)}


def test_normalize_plate_without_guessing_digits():
    assert normalize_plate(" m 501 ot 797 ") == "М501ОТ797"
    assert normalize_plate("м50Iот797") == "М50IОТ797"
    assert "plate_required" in {issue.code for issue in validate_draft(good_draft(plate="М50IОТ797"))}


def test_write_cannot_be_enabled_by_filling_1c_refs():
    draft = good_draft(vehicle_ref="test-ref")
    draft.works[0].one_c_ref = "test-work"
    assert "write_unavailable" in {issue.code for issue in validate_draft(draft, for_write=True)}


def test_invalid_vin_cannot_be_saved_as_known():
    with pytest.raises(ValidationError):
        good_draft(vin="ZZZAB21B0PE00O502")


def test_explicit_service_parts_need_no_second_kit_but_keep_individual_checks():
    draft = good_draft(works=[WorkLine(name="ТО ДВС (FILTER123)", quantity=1, price=0,
                                      amount=0, part_codes=["FILTER123"])], total=0)
    issues = {issue.code for issue in validate_draft(draft)}
    assert "service_kit_missing" not in issues and "material_missing" in issues
    draft.materials = [MaterialProposal(name="Фильтр", article="FILTER123", source_work=0)]
    issues = {issue.code for issue in validate_draft(draft)}
    assert "service_kit_missing" not in issues and "material_quantity" in issues
    draft.materials[0].quantity = Decimal("1")
    draft.materials[0].unit = "шт"
    assert validate_draft(draft) == []
    assert "write_unavailable" in {issue.code for issue in validate_draft(draft, for_write=True)}


def test_bare_service_still_needs_a_kit():
    draft = good_draft(works=[WorkLine(name="ТО ДВС", quantity=1, price=0, amount=0)], total=0)
    assert "service_kit_missing" in {issue.code for issue in validate_draft(draft)}


def test_engine_service_does_not_borrow_gearbox_oil_or_unrelated_parts():
    for other in ("замена масла АКПП", "замена трансмиссионного масла", "замена масла CVT",
                  "ремонт двигателя", "замена фильтра масла"):
        draft = Draft(works=[WorkLine(name="ТО ДВС"),
                             WorkLine(name=other, part_codes=["OTHER123"])])
        assert documented_service_units(draft) == set()


def test_separate_oil_composition_association_is_unambiguous():
    draft = Draft(works=[WorkLine(name="ТО ДВС"),
                         WorkLine(name="замена масла", part_codes=["OIL123"])])
    assert documented_service_units(draft) == {"ДВС"}
    draft.works.append(WorkLine(name="ТО АКПП"))
    assert documented_service_units(draft) == set()
    draft.works[1].name = "замена моторного масла"
    assert documented_service_units(draft) == {"ДВС"}
    draft.works[1].name = "замена масла АКПП"
    assert documented_service_units(draft) == {"АКПП"}


def test_unperformed_service_composition_does_not_resolve_performed_service():
    draft = Draft(works=[WorkLine(name="ТО ДВС"),
                         WorkLine(name="ТО ДВС", part_codes=["FILTER123"], performed=False)])
    assert documented_service_units(draft) == set()


def test_material_explicitly_attached_to_service_can_document_its_composition():
    draft = Draft(works=[WorkLine(name="ТО ДВС")], materials=[
        MaterialProposal(name="Фильтр", article="FILTER123", source_work=0,
                         quantity=1, unit="шт", source="manual"),
    ])
    assert documented_service_units(draft) == {"ДВС"}


def test_one_undifferentiated_list_cannot_document_both_engine_and_gearbox_service():
    draft = Draft(works=[WorkLine(name="ТО ДВС и ТО АКПП (PART123)", part_codes=["PART123"])])
    assert documented_service_units(draft) == set()
    draft.works.append(WorkLine(name="замена моторного масла", part_codes=["OIL123"]))
    assert documented_service_units(draft) == {"ДВС"}


@pytest.mark.parametrize(("raw", "expected"), [
    ("а123вс77", "А123ВС77"),
    ("a123bc 197", "А123ВС197"),
    # A digit zero on a letter place is read as the letter О when the whole number then fits.
    ("0123ВС77", "О123ВС77"),
    ("А1230С77", "А123ОС77"),
    ("А12300 77", "А123ОО77"),
    ("0123ОО197", "О123ОО197"),
    ("А123ВС07", "А123ВС07"),
    ("А123ВС00", "А123ВС00"),
    # Digits on digit places stay digits; other readings stay unreadable.
    ("А1О3ВС77", None),
    ("А123ВС7", None),
    ("А12?ВС77", None),
    ("А?23ВС0", None),
    ("0123ВС7", None),
    ("0123ВС0", None),
    ("0123ВС0777", None),
    ("D123ВС77", None),
    ("", None),
    (None, None),
])
def test_recognized_plate_reads_zero_as_a_letter_only_when_the_format_then_fits(raw, expected):
    assert recognized_plate(raw) == expected
