"""Parser tests use synthetic examples."""
from datetime import date
from decimal import Decimal
from pathlib import Path

from zakaz.domain import validate_draft
from zakaz.parser import extract_part_codes, parse_order

EXAMPLES = Path(__file__).parents[1] / "examples"


def test_sample_order_101_retains_zero_work_and_operation_count():
    draft = parse_order((EXAMPLES / "order_101.txt").read_text(encoding="utf-8"), page_id="page-a")
    assert draft.source_number == "101"
    assert draft.source_date == date(2026, 6, 15)
    assert draft.plate == "А101АА00"
    assert draft.mileage == 64000
    assert draft.model == "Renault Logan"
    assert draft.vin == "ZZZTEST0000000101"
    assert len(draft.works) == 8
    assert len(draft.paid_works) == 4
    assert draft.total == Decimal("5300")
    assert draft.works[-1].quantity == Decimal("2")
    assert draft.works[-1].part_codes == ["LP.F.1.01", "1.2.03.", "LT101"]
    assert draft.works[4].part_codes == ["WP101"]
    assert draft.works[4].price == 0
    assert "ЗАМЕНА ЩЁТОК СТЕКЛООЧИСТИТЕЛЯ" in draft.reason
    assert "WP101" not in draft.reason
    assert all(row.source_page == "page-a" for row in draft.works)
    assert draft.materials == []  # Quantity inference belongs to the business-rule layer.
    # The parser does not supply material proposals or a verified service kit.
    assert {issue.code for issue in validate_draft(draft)} <= {
        "material_missing", "service_kit_missing"
    }


def test_empty_mileage_does_not_become_zero_or_previous_value():
    draft = parse_order((EXAMPLES / "order_102.txt").read_text(encoding="utf-8"))
    assert draft.mileage is None
    assert draft.plate == "А102АА00"
    assert draft.model == "Skoda Rapid"
    assert draft.vin == "ZZZTEST0000000102"
    assert draft.total == Decimal("2400")
    assert len(draft.works) == 2
    assert any(issue.code == "mileage_required" for issue in validate_draft(draft))


def test_missing_price_is_distinct_from_explicit_zero():
    draft = parse_order(
        "Наименования работ\n"
        "1 замена свечей (LDK7RAIU) 1.00\n"
        "2 проверка 1.00 0,00 0,00\n"
        "Итого работ\nИтого по заказ-наряду: 0,00"
    )
    assert draft.works[0].price is None
    assert draft.works[0].amount is None
    assert draft.works[1].price == 0
    assert any(issue.code == "price_required" for issue in validate_draft(draft))


def test_recommendations_material_section_and_unfinished_work_not_completed():
    draft = parse_order(
        "Наименования работ\n"
        "1 диагностика 1.00 1000,00 1000,00\n"
        "2 не выполнена замена ремня 1.00 2000,00 2000,00\n"
        "Расходные материалы\n"
        "1 масло 4.50 500,00 2250,00\n"
        "Рекомендации:\n"
        "1 заменить колодки 1.00 3000,00 3000,00\n"
        "Итого по заказ-наряду: 1000,00"
    )
    assert [row.name for row in draft.works] == ["диагностика"]
    assert any("исключённую" in note for note in draft.uncertainties)
    assert any(issue.field == "uncertainties" for issue in validate_draft(draft))


def test_amount_discrepancy_is_not_repaired():
    draft = parse_order(
        "Наименования работ\n1 ремонт 2.00 1000,00 1500,00\n"
        "Итого работ\nИтого по заказ-наряду: 1500,00"
    )
    assert draft.works[0].amount == Decimal("1500")
    assert any(issue.code == "amount_mismatch" for issue in validate_draft(draft))


def test_pipe_columns_preserve_missing_values_and_thousands():
    draft = parse_order(
        "Наименования работ\n"
        "1 | ремонт двигателя | 1 | 35 000,00 | 35 000,00\n"
        "2 | проверка | 1 | | \n"
        "Итого работ\nИтого по заказ-наряду: 35 000,00"
    )
    assert draft.works[0].price == Decimal("35000")
    assert draft.works[1].name == "проверка"
    assert draft.works[1].quantity == Decimal("1")
    assert draft.works[1].price is None
    assert draft.works[1].amount is None


def test_pipe_amount_can_be_unknown_without_losing_other_columns():
    draft = parse_order(
        "Наименования работ\nпроверка | 2.00 | 0,00 | \nИтого работ"
    )
    assert len(draft.works) == 1
    assert draft.works[0].name == "проверка"
    assert draft.works[0].quantity == Decimal("2")
    assert draft.works[0].price == 0
    assert draft.works[0].amount is None


def test_unknown_operation_count_remains_unknown():
    draft = parse_order("Наименования работ\n1 замена колодок\nИтого работ")
    assert draft.works[0].quantity is None
    assert any(issue.code == "quantity_invalid" for issue in validate_draft(draft))


def test_uncertain_plate_vin_mileage_not_guessed():
    draft = parse_order(
        "Марка и модель ТС: Renault Logan, гос. номер: а10?аа00, VIN: ZZZTE?T0000000101, "
        "год: , пробег: 64?00 км\n"
        "Наименования работ\n1 проверка 1.00 0,00 0,00\nИтого работ\n"
        "Итого по заказ-наряду: 0,00"
    )
    assert draft.plate is None
    assert draft.vin is None
    assert draft.mileage is None
    assert draft.plate_raw == "а10?аа00"


def test_zero_on_a_letter_place_of_the_plate_is_read_as_the_letter_o():
    draft = parse_order("Марка и модель ТС: Renault Logan, гос. номер: А1230С00, VIN: ZZZTEST0000000101")
    assert draft.plate_raw == "А1230С00"
    assert draft.plate == "А123ОС00"


def test_no_work_section_does_not_parse_recommendations_as_work():
    draft = parse_order("Рекомендации:\n1 замена масла 1.00 1000,00 1000,00")
    assert draft.works == []
    assert any("Таблица" in note for note in draft.review_notes)


def test_article_characters_are_preserved_not_corrected():
    assert extract_part_codes("замена (CT 1221 K1)(6PK1810)(1 шт)(не выполнено)(??FA258)") == [
        "CT 1221 K1", "6PK1810"
    ]


def test_uncertain_article_is_flagged_instead_of_silently_dropped():
    draft = parse_order(
        "Наименования работ\n1 замена фильтра (??FA258) 1.00 0,00 0,00\nИтого работ"
    )
    assert draft.works[0].part_codes == []
    assert any("??FA258" in note for note in draft.uncertainties)


def test_ambiguous_vin_leaves_same_review_as_readable_vin():
    text = (EXAMPLES / "order_101.txt").read_text(encoding="utf-8").replace(
        "ZZZTEST0000000101", "ZZZTE?T0000000101"
    )
    draft = parse_order(text)
    assert draft.plate == "А101АА00"
    assert draft.mileage == 64000
    assert draft.vin is None
    original = parse_order((EXAMPLES / "order_101.txt").read_text(encoding="utf-8"))
    assert draft.uncertainties == original.uncertainties
    assert validate_draft(draft) == validate_draft(original)


def test_invalid_source_date_requires_explicit_resolution():
    text = (EXAMPLES / "order_101.txt").read_text(encoding="utf-8").replace("от 15.06.2026", "от 31.11.2026")
    draft = parse_order(text)
    assert draft.source_date is None
    assert any("дату исходного" in note for note in draft.uncertainties)
    assert any(issue.field == "uncertainties" for issue in validate_draft(draft))


def test_article_ending_digits_are_not_taken_as_operation_count():
    draft = parse_order("Наименования работ\n1 замена трубки 1810\nИтого работ")
    assert draft.works[0].quantity is None
    assert draft.works[0].name == "замена трубки 1810"


def test_incomplete_quantity_requires_explicit_column_gap():
    draft = parse_order(
        "Наименования работ\n1 замена трубки  2.00\nИтого работ"
    )
    assert draft.works[0].quantity == Decimal("2")
    assert draft.works[0].price is None
    assert draft.works[0].amount is None
