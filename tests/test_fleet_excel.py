import logging
from io import BytesIO

import pytest
from openpyxl import Workbook

from zakaz.contract_check_source import ContractSourceError
from zakaz.fleet_excel import verify_fleet_excel
from zakaz.one_c_search import FleetVehicle

HEADERS = ("Код", "Госномер", "Модель", "СТС", "VIN", "Подразделение", "Статус ТС", "Не загружать штрафы")
CAR = ("0001", "А123ВС77", "Тестовая модель", "0012345678", "00012345678901234", "Тестовое", "На линии")
OTHER = ("0002", "", "Резервная модель", "", "", "", "")


def _bytes(book):
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _book(headers=HEADERS, *rows):
    book = Workbook()
    book.active.append(headers)
    for row in rows:
        book.active.append(row)
    return book


def _verify(book, *, sample=(CAR,), current=True, include_division=True, **witness_changes):
    data = _bytes(book) if isinstance(book, Workbook) else book
    witness = dict(
        rows=sample, headers=HEADERS[:7], atStart=True, atEnd=True, filterConfirmed=True,
    )
    return verify_fleet_excel(
        data, witness={**witness, **witness_changes}, current=current, include_division=include_division,
    )


def test_flat_fleet_columns_follow_names_and_keep_raw_identifiers():
    order = (4, 2, 0, 7, 5, 6, 3, 1)
    car = (*CAR, "Нет")
    book = _book(tuple(HEADERS[i] for i in order), tuple(car[i] for i in order))
    assert _verify(book) == (FleetVehicle(*CAR),)


def test_two_level_merges_split_certificate_and_preserve_number_formats():
    book = _book(("Автомобили",), ("Код", "Автомобили", None, None, None, None, "СТС", None),
                 (None, "Гос. номер", "Модель", "VIN", "Подразделение ТС", "Статус ТС", "Серия", "Номер"),
                 (1, CAR[1], CAR[2], CAR[4], CAR[5], CAR[6], 12, 345678))
    sheet = book.active
    for region in ("A1:H1", "A2:A3", "B2:F2", "G2:H2"):
        sheet.merge_cells(region)
    sheet["A4"].number_format = "0000"
    sheet["G4"].number_format = "0000"
    sheet["H4"].number_format = "000000"
    assert _verify(book, sample=((*CAR[:3], "0012 345678", *CAR[4:]),)) == (FleetVehicle(*CAR),)


@pytest.mark.parametrize("flag", ["Да", True, "", "неизвестно"])
def test_present_fines_flag_requires_an_explicit_negative(flag):
    book = _book(HEADERS, (*CAR, flag))
    with pytest.raises(ContractSourceError, match="штраф"):
        _verify(book)
    assert _verify(_book(HEADERS, (*CAR, False))) == (FleetVehicle(*CAR),)


def test_absent_flag_requires_form_filter_and_complete_witness_or_independent_total(caplog):
    book = _book(HEADERS[:7], CAR, OTHER)
    with caplog.at_level(logging.INFO):
        with pytest.raises(ContractSourceError, match="штраф"):
            _verify(book, atEnd=False)
    assert "filter-coverage" in caplog.text
    assert "expected_columns=" in caplog.text
    assert CAR[1] not in caplog.text
    assert _verify(book, atEnd=False, expectedCount=2) == (FleetVehicle(*CAR), FleetVehicle(*OTHER))
    assert _verify(book, sample=(CAR, OTHER)) == (FleetVehicle(*CAR), FleetVehicle(*OTHER))
    with pytest.raises(ContractSourceError, match="отбор"):
        _verify(book, sample=(CAR, OTHER), filterConfirmed=False)


def test_visible_count_and_workbook_total_are_checked_independently():
    book = _book(HEADERS, (*CAR, "Нет"), ("Всего строк:", 1))
    assert _verify(book, expectedCount=1) == (FleetVehicle(*CAR),)
    with pytest.raises(ContractSourceError, match="количество"):
        _verify(book, expectedCount=2)
    book.active["B3"] = 2
    with pytest.raises(ContractSourceError, match="количество"):
        _verify(book)


@pytest.mark.parametrize(("column", "value"), [
    (0, "0041"), (1, "Х123ХХ77"), (2, "Другая модель"), (3, "9912345678"),
    (4, "00012345678901235"), (5, "Резерв"), (6, "В ремонте"),
])
def test_each_confirmed_visible_field_is_cross_checked(column, value):
    row = list((*CAR, "Нет"))
    row[column] = value
    with pytest.raises(ContractSourceError, match="видимым строкам"):
        _verify(_book(HEADERS, row))


def test_missing_or_ambiguous_named_fields_do_not_borrow_data_by_position(caplog):
    with caplog.at_level(logging.INFO):
        with pytest.raises(ContractSourceError, match="столбцы"):
            _verify(_book((*HEADERS[:4], "Личный заголовок", *HEADERS[5:]), (*CAR, "Нет")))
        with pytest.raises(ContractSourceError, match="столбцы"):
            _verify(_book((*HEADERS, "Идентификационный номер (VIN)"), (*CAR, "Нет", "личное значение")))
    assert "Личный заголовок" not in caplog.text
    assert "личное значение" not in caplog.text
    assert "expected_columns=" in caplog.text
    assert "'vin': (5, 9)" in caplog.text


def test_grouped_visible_code_matches_its_ungrouped_excel_value():
    car = ("0012", *CAR[1:])
    book = _book(HEADERS, (12, *CAR[1:], "Нет"))
    book.active["A2"].number_format = "0000"
    assert _verify(book, sample=(("00 12", *car[1:]),)) == (FleetVehicle(*car),)


def test_partial_or_duplicate_certificate_headers_are_rejected():
    with pytest.raises(ContractSourceError, match="столбцы"):
        _verify(_book((*HEADERS, "Номер СТС"), (*CAR, "Нет", "345678")))
    with pytest.raises(ContractSourceError, match="столбцы"):
        _verify(_book((*HEADERS[:3], "Серия СТС", *HEADERS[4:]), (*CAR[:3], "0012", *CAR[4:], "Нет")))


def test_all_vertical_headers_can_have_entirely_empty_second_row():
    book = _book(HEADERS, (), (*CAR, "Нет"))
    for column in "ABCDEFGH":
        book.active.merge_cells(f"{column}1:{column}2")
    assert _verify(book) == (FleetVehicle(*CAR),)


def test_unknown_section_number_does_not_replace_certificate():
    book = _book((*HEADERS[:3], "Страховка", *HEADERS[4:], None),
                 (None, None, None, "Номер", None, None, None, None, "Серия"),
                 (*CAR[:3], CAR[3], *CAR[4:], "Нет"))
    for column in "ABCEFGH":
        book.active.merge_cells(f"{column}1:{column}2")
    with pytest.raises(ContractSourceError, match="столбцы"):
        _verify(book)


def test_nonempty_table_requires_unique_codes_even_when_only_first_row_is_on_screen():
    book = _book(HEADERS, (*CAR, "Нет"), ("00 01", *OTHER[1:], "Нет"))
    with pytest.raises(ContractSourceError, match="повторяющийся код"):
        _verify(book, atEnd=False)


def test_empty_sheet_requires_both_grid_boundaries():
    book = _book(HEADERS)
    with pytest.raises(ContractSourceError, match="актуальный справочник XLSX пуст"):
        _verify(book, sample=())
    assert _verify(book, sample=(), current=False) == ()
    with pytest.raises(ContractSourceError, match="видимым строкам"):
        _verify(book, sample=(), atEnd=False, current=False)


def test_validates_optional_visible_data_but_returns_only_requested_fields():
    book = _book(HEADERS, (*CAR, "Нет"))
    assert _verify(book, include_division=False) == (FleetVehicle(*CAR[:5]),)
    unnamed_status = (*HEADERS[:6], *HEADERS[7:])
    assert _verify(_book(unnamed_status, (*CAR[:6], "Нет")), headers=HEADERS[:6], sample=((*CAR[:6], None),)) == (
        FleetVehicle(*CAR[:6]),
    )


@pytest.mark.parametrize("bad_book", ["formula", "second-sheet", "hidden-data", "non-workbook"])
def test_shared_streaming_safeguards_have_diagnostics_without_file_content(bad_book, caplog):
    book = _book(HEADERS, (*CAR, "Нет"))
    if bad_book == "formula":
        book.active["I2"] = '="private-content"'
    elif bad_book == "second-sheet":
        book.create_sheet("private-content").append(("секрет",))
    elif bad_book == "hidden-data":
        book.create_sheet("private-content")
        book.active.sheet_state = "hidden"
    else:
        book = b"<html>private-content</html>"
    with caplog.at_level(logging.INFO):
        with pytest.raises(ContractSourceError) as error:
            _verify(book)
    assert "private-content" not in str(error.value)
    assert "private-content" not in caplog.text
    assert "expected_columns=" in caplog.text

def test_scrollable_viewport_is_not_a_complete_form_without_fines_column():
    book = _book(HEADERS[:-1], CAR)
    with pytest.raises(ContractSourceError, match="нет столбца штрафов"):
        _verify(book, scrollViewport=True)
