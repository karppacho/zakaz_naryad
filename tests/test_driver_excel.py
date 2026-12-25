from datetime import datetime
from hashlib import sha256
from io import BytesIO
from uuid import uuid4
from xml.etree import ElementTree
from zipfile import ZipFile

import pytest
from openpyxl import Workbook
from openpyxl.xml.constants import SHEET_MAIN_NS

from zakaz import driver_excel
from zakaz.contract_check_source import MOSCOW, ContractSourceError
from zakaz.driver_excel import verify_driver_excel

NOW = datetime(2026, 12, 18, 12, tzinfo=MOSCOW)
NAME = "Тестовый Водитель Первый"
OTHER = "Тестовый Водитель Второй"
DEBT = "Работа с задолженностью → Комментарий"
HEADERS = ("Код", "ФИО", "Условия работы", "Комментарий", DEBT)


def _bytes(book):
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _verify(book, **changes):
    data = _bytes(book) if isinstance(book, Workbook) else book
    args = dict(
        base="Beta", attempt_id=uuid4().hex, captured_at=NOW,
        visible=((NAME, "1 234"),), columns=("Наименование", "Код"),
    )
    return verify_driver_excel(data, **{**args, **changes})


def _flat():
    book = Workbook()
    sheet = book.active
    sheet.append(HEADERS)
    sheet.append((1234, NAME, "Выкуп", "посторонний", "первая\nвторая"))
    return book


def test_grouped_xlsx_with_title_and_window_inside_of_export():
    book = Workbook()
    sheet = book.active
    sheet.append(("Список водителей",))
    sheet.merge_cells("A1:F1")
    sheet.append(("ФИО", "Код", "Условия работы", None, "Работа с задолженностью"))
    sheet.append((None, None, None, "Комментарий", "Дата", "Комментарий"))
    for location in ("A2:A3", "B2:B3", "C2:C3", "E2:F2"):
        sheet.merge_cells(location)
    sheet.append((OTHER, 5, None, "не брать", None, None))
    sheet.append((NAME, 1234, "Выкуп", "не брать", None, "строка 1\nстрока 2"))
    book.create_sheet("Пустой лист")
    data = _bytes(book)
    result = _verify(data, visible=((NAME, "1\u202f234"),), expected_count=2)
    assert result.rows == ((OTHER, "", ""), (NAME, "Выкуп", "строка 1\nстрока 2"))
    assert result.source_sha256 == sha256(data).hexdigest()
    assert result.captured_at == NOW
    assert "не брать" not in result.projection().decode()


def _grouped_header_xlsx(cell_overrides=None, extra_merge=None):
    book = Workbook()
    sheet = book.active
    sheet.append(("Код", "ФИО", "Условия работы", None, "Работа с задолженностью"))
    sheet.append((None, None, None, "Комментарий", "Дата", "Комментарий"))
    sheet.append((1234, NAME, "Выкуп", "обычный комментарий", "18.12.2026", "долг"))
    for location in ("A1:A2", "B1:B2", "C1:C2", "E1:F1"):
        sheet.merge_cells(location)

    # 1С writes placeholder cells that openpyxl's MergedCell cannot write.
    cells = {"A2": ("e", "#N/A"), "B2": ("e", ""), "C2": ("e", "#N/A"), "F1": ("e", "")}
    cells.update(cell_overrides or {})
    namespace = {"m": SHEET_MAIN_NS}
    ns = f"{{{SHEET_MAIN_NS}}}"
    result = BytesIO()
    with ZipFile(BytesIO(_bytes(book))) as source, ZipFile(result, "w") as target:
        for name in source.namelist():
            contents = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                root = ElementTree.fromstring(contents)
                for coordinate, (cell_type, value) in cells.items():
                    row = root.find(f"m:sheetData/m:row[@r='{coordinate[1:]}']", namespace)
                    cell = row.find(f"m:c[@r='{coordinate}']", namespace)
                    if cell is not None:
                        row.remove(cell)
                    cell = ElementTree.SubElement(row, f"{ns}c", r=coordinate, t=cell_type)
                    if value:
                        ElementTree.SubElement(cell, f"{ns}v").text = value
                    row[:] = sorted(row, key=lambda node: node.attrib["r"])
                if extra_merge is not None:
                    merges = root.find("m:mergeCells", namespace)
                    ElementTree.SubElement(merges, f"{ns}mergeCell", ref=extra_merge)
                    merges.set("count", str(len(merges)))
                contents = ElementTree.tostring(root, encoding="utf-8")
            target.writestr(name, contents)
    return result.getvalue()


@pytest.mark.parametrize("horizontal_error", ["", "#N/A"], ids=["empty", "excel-error"])
def test_grouped_headers_ignore_error_placeholders_only_in_merged_nonanchors(horizontal_error):
    result = _verify(
        _grouped_header_xlsx({"F1": ("e", horizontal_error)}),
        columns=("ФИО", "Код", "Условия работы", DEBT),
        visible=((NAME, "1 234", "Выкуп", "долг"),), expected_count=1,
    )
    assert result.rows == ((NAME, "Выкуп", "долг"),)
    assert "обычный комментарий" not in result.projection().decode()


@pytest.mark.parametrize("column", ["C", "F"])
def test_grouped_1c_blank_placeholder_in_optional_fields_is_empty_not_none(column):
    data = _grouped_header_xlsx({column + "3": ("e", "")})
    terms, debt = ("", "долг") if column == "C" else ("Выкуп", "")
    result = _verify(data, visible=((NAME, "1234", terms, debt),),
                     columns=("ФИО", "Код", "Условия работы", DEBT))
    assert result.rows == ((NAME, terms, debt),)
    assert b"None" not in result.projection()


@pytest.mark.parametrize("column", ["C", "F"])
@pytest.mark.parametrize("value", ["#N/A", "#VALUE!", "0", "содержимое ячейки"])
def test_grouped_nonempty_error_is_not_a_blank_placeholder(column, value):
    data = _grouped_header_xlsx({column + "3": ("e", value)})
    with pytest.raises(ContractSourceError, match="ошибка ячейки") as exc:
        _verify(data)
    assert "содержимое ячейки" not in str(exc.value)


@pytest.mark.parametrize("column", ["A", "B"])
def test_grouped_placeholder_cannot_replace_name_or_witness_code(column):
    data = _grouped_header_xlsx({column + "3": ("e", "")})
    with pytest.raises(ContractSourceError, match="ошибка ячейки"):
        _verify(data)


def test_grouped_header_rejects_real_text_in_vertical_nonanchor():
    data = _grouped_header_xlsx({"B2": ("str", "конфликтующий текст")})
    with pytest.raises(ContractSourceError, match=r"неякор|объедин[её]н") as error:
        _verify(data)
    assert "конфликтующий текст" not in str(error.value)


def test_grouped_header_rejects_intersecting_merges():
    data = _grouped_header_xlsx(extra_merge="D1:E1")
    with pytest.raises(ContractSourceError, match="пересека|неоднозначн.*объедин"):
        _verify(data)


@pytest.mark.parametrize("anchor_error", ["#N/A", ""], ids=["excel-error", "empty"])
def test_grouped_debt_anchor_error_cannot_be_replaced_by_form_witness(anchor_error):
    data = _grouped_header_xlsx({"E1": ("e", anchor_error)})
    with pytest.raises(ContractSourceError, match=r"задолженност|ошибк\w* яче"):
        _verify(
            data, columns=("ФИО", "Код", DEBT), visible=((NAME, "1 234", "долг"),),
            form_headers=("Код", "ФИО", "Условия работы", "Комментарий", "Дата", DEBT),
        )


def _work_group(leaf="Наименование", other="Дата"):
    book = Workbook()
    sheet = book.active
    sheet.append(("Код", "ФИО", "Условие работы", "Условия работы", None, "Работа с задолженностью"))
    sheet.append((None, None, None, other, leaf, "Комментарий", "Дата"))
    for ref in ("A1:A2", "B1:B2", "C1:C2", "D1:E1", "F1:G1"):
        sheet.merge_cells(ref)
    sheet.append((1234, NAME, "Не те условия", "Не брать", "Выкуп", "Долг", None))
    return book


@pytest.mark.parametrize("leaf", ["Наименование", "Значение", "Условия работы"])
def test_terms_in_merged_group_keep_parent_and_do_not_pick_singular(leaf):
    book = _work_group(leaf)
    export = _verify(book, columns=("ФИО", "Код", "Условия работы"), visible=((NAME, "1234", "Выкуп"),))
    assert export.rows == ((NAME, "Выкуп", "Долг"),)
    with pytest.raises(ContractSourceError, match="видимыми"):
        _verify(book, columns=("ФИО", "Условия работы"), visible=((NAME, "Не те условия"),))


@pytest.mark.parametrize("leaf,other", [
    ("Дата окончания", "Дата"), ("Условие работы", "Дата"),
    ("Наименование", "Значение"), ("Прежние условия работы", "Условие работы"),
])
def test_terms_group_without_one_proven_value_is_rejected(leaf, other):
    with pytest.raises(ContractSourceError, match="Условия работы"):
        _verify(_work_group(leaf, other))


def test_group_title_is_not_a_value_when_the_first_leaf_is_blank():
    with pytest.raises(ContractSourceError, match="Условия работы"):
        _verify(_work_group("Дата", None))


def test_unmerged_blank_parent_does_not_inherit_terms():
    book = _work_group("Значение")
    book.active.unmerge_cells("D1:E1")
    with pytest.raises(ContractSourceError, match="Условия работы"):
        _verify(book)


def test_diagnostics_distinguish_singular_and_plural_without_cell_contents(caplog):
    import logging

    book = _flat()
    book.active["C1"] = "Условие работы"
    book.active["D1"] = "Условия работы ЧАСТНАЯ_МЕТКА"
    with caplog.at_level(logging.INFO, logger="zakaz.driver_excel"):
        with pytest.raises(ContractSourceError, match="Условия работы"):
            _verify(book)
    assert "Условие работы" in caplog.text and "условия работы ?" in caplog.text.casefold()
    assert "candidate types" in caplog.text and "(3, 's', 1)" in caplog.text
    assert "ЧАСТНАЯ_МЕТКА".casefold() not in caplog.text.casefold()
    assert NAME not in caplog.text and "Выкуп" not in caplog.text


@pytest.mark.parametrize("heading", ["Услов\u200bия работы", "\ufeffУсловия\u00a0работы", "Условия работы:"])
def test_terms_layout_characters_are_not_business_qualifiers(heading):
    book = _flat()
    book.active["C1"] = heading
    assert _verify(book).rows == ((NAME, "Выкуп", "первая\nвторая"),)


def _native_terms_book(first, second):
    book = Workbook()
    sheet = book.active
    sheet.append(("Наименование", "Код", first, second, "Работа с задолженностью", None, "Комментарий"))
    sheet.append((None, None, None, None, "Дата", "Комментарий", None))
    for ref in ("A1:A2", "B1:B2", "C1:C2", "D1:D2", "E1:F1", "G1:G2"):
        sheet.merge_cells(ref)
    sheet.append((NAME, 1234, "Первое", "Второе", None, "Долг", "Не брать"))
    return book


@pytest.mark.parametrize("base", ["Alpha", "Beta", "Gamma"])
@pytest.mark.parametrize("first,second,expected", [
    ("Условие работы", "Условие работы Яндекс Про", "Первое"),
    ("Условие работы Яндекс Про", "Условие работы", "Второе"),
    ("Условие работы", "Условия работы", "Второе"),
])
def test_native_generic_work_terms_use_caption_not_position(base, first, second, expected):
    result = _verify(_native_terms_book(first, second), base=base)
    assert result.rows == ((NAME, expected, "Долг"),)
    assert result.projection().decode().splitlines()[0] == "Водитель\tУсловия работы\t" + DEBT


@pytest.mark.parametrize("first,second", [
    ("Условие работы", "Условие работы"),
    ("Условие работы Яндекс Про", "Условие работы Яндекс Такси"),
    ("Условие работы Яндекс Про", "Дата изменения условия работы"),
])
def test_native_terms_are_not_selected_by_partial_match(first, second):
    with pytest.raises(ContractSourceError, match="Условия работы"):
        _verify(_native_terms_book(first, second))


def test_header_paths_are_independent_from_form_column_order():
    export = _verify(_flat(), form_headers=("Наименование", "Код", "Условия работы", DEBT))
    assert export.rows == ((NAME, "Выкуп", "первая\nвторая"),)


def test_unicode_and_tab_text_survive_projection_and_window_check():
    book = _flat()
    book.active["E2"] = "первая\tдеталь\nвторая"
    result = _verify(book, visible=((NAME, "первая деталь вторая"),), columns=("ФИО", DEBT))
    assert result.rows[0][2] == "первая\tдеталь\nвторая"


@pytest.mark.parametrize("heading", [
    "РаботаСЗадолженностью.Комментарий", "Работа с задолженностью\nКомментарий",
    "РаботаСЗадолженностьюКомментарий", "Комментарий (РаботаСЗадолженностью)",
])
def test_explicit_technical_paths_are_not_generic_comments(heading):
    book = _flat()
    book.active["C1"] = "УсловияРаботы"
    book.active["E1"] = heading
    assert _verify(book).rows == ((NAME, "Выкуп", "первая\nвторая"),)
    book.active["E1"] = "ПрочаяРаботаСЗадолженностьюКомментарий"
    with pytest.raises(ContractSourceError, match="задолженностью"):
        _verify(book)


def test_flat_comment_needs_positional_and_value_proof_from_form():
    book = _flat()
    book.active["E1"] = "Комментарий"
    with pytest.raises(ContractSourceError, match="задолженностью"):
        _verify(book, form_headers=HEADERS)
    result = _verify(
        book, columns=("ФИО", DEBT),
        visible=((NAME, "первая вторая"),), form_headers=HEADERS,
    )
    assert result.rows[0][2] == "первая\nвторая"
    with pytest.raises(ContractSourceError, match="видимыми"):
        _verify(book, columns=("ФИО", DEBT), visible=((NAME, "посторонний"),), form_headers=HEADERS)


@pytest.mark.parametrize("error_value", ["#N/A", "#DIV/0!"])
def test_ignores_only_unrelated_data_errors_without_shifting_projection(error_value):
    book = _flat()
    sheet = book.active
    sheet["C2"] = None
    sheet["D2"] = error_value
    sheet.append((1235, OTHER, "Аренда", "обычный комментарий"))
    columns = ("ФИО", "Код", "Условия работы", DEBT)
    result = _verify(
        book, columns=columns, expected_count=2,
        visible=((NAME, "1 234", "", "первая вторая"),),
    )
    assert result.rows == ((NAME, "", "первая\nвторая"), (OTHER, "Аренда", ""))
    assert result.projection().decode().split("\r\n") == [
        f"Водитель\tУсловия работы\t{DEBT}",
        f'{NAME}\t\t"первая\nвторая"',
        f"{OTHER}\tАренда\t",
        "",
    ]
    with pytest.raises(ContractSourceError, match="видимыми"):
        _verify(book, columns=columns, visible=((OTHER, "1235", "Аренда", "обычный комментарий"),))


@pytest.mark.parametrize("error_value", ["#N/A", ""])
def test_unreadable_unused_header_preserves_positions_and_never_supplies_a_field(error_value):
    book = _flat()
    book.active["D1"] = error_value
    book.active["D1"].data_type = "e"
    result = _verify(book, expected_count=1)
    assert result.rows == ((NAME, "Выкуп", "первая\nвторая"),)
    book.active["E1"] = "Комментарий"
    with pytest.raises(ContractSourceError, match="задолженностью"):
        _verify(book, columns=("ФИО", DEBT), visible=((NAME, "первая вторая"),),
                form_headers=("Код", "ФИО", "Условия работы", "", DEBT))


@pytest.mark.parametrize(("column", "label"), [
    ("A", "контрольное поле"), ("B", "ФИО"), ("C", "Условия работы"),
])
def test_unreadable_witness_or_required_heading_is_not_inferred(column, label):
    book = _flat()
    book.active[column + "1"] = "#N/A"
    with pytest.raises(ContractSourceError, match=label):
        _verify(book)


def test_unreadable_leaf_does_not_inherit_debt_group():
    book = Workbook()
    sheet = book.active
    sheet.append(("Код", "ФИО", "Условия работы", "Работа с задолженностью"))
    sheet.merge_cells("D1:E1")
    sheet.append((None, None, None, "Дата", "#N/A"))
    sheet.append((1234, NAME, "Выкуп", None, "не брать"))
    with pytest.raises(ContractSourceError, match="задолженностью"):
        _verify(book)


def test_rejects_formula_even_in_unrelated_data_column():
    book = _flat()
    book.active["D2"] = "=1+1"
    with pytest.raises(ContractSourceError, match="формул"):
        _verify(book)


@pytest.mark.parametrize("error_value", ["#N/A", ""], ids=["excel-error", "empty-error"])
@pytest.mark.parametrize(("coordinate", "message"), [
    pytest.param("A2", r"ошибк\w* яче", id="form-code"),
    pytest.param("B2", r"ошибк\w* яче", id="name"),
    pytest.param("C2", r"ошибк\w* яче", id="terms"),
    pytest.param("E2", r"ошибк\w* яче", id="debt-comment"),
    pytest.param("E1", r"задолженностью", id="required-header"),
    pytest.param("G2", "границ", id="outside-headers"),
])
def test_rejects_excel_errors_outside_unrelated_data_columns(coordinate, message, error_value):
    book = _flat()
    cell = book.active[coordinate]
    cell.value = error_value
    cell.data_type = "e"
    with pytest.raises(ContractSourceError, match=message) as error:
        _verify(book)
    assert "#N/A" not in str(error.value)


@pytest.mark.parametrize(("cell", "value", "message"), [
    ("B1", "Постороннее поле", "ФИО"),
    ("C1", "Постороннее поле", "Условия работы"),
    ("E1", "Комментарий", "задолженностью"),
    ("D1", DEBT, "задолженностью"),
    ("G2", "=1+1", "формул"),
    ("G2", "Посторонние данные", "границ"),
])
def test_bad_structure_does_not_expose_cells(cell, value, message):
    book = _flat()
    book.active[cell] = value
    with pytest.raises(ContractSourceError, match=message) as error:
        _verify(book)
    assert NAME not in str(error.value)
    assert "Посторонние данные" not in str(error.value)


def test_check_count_and_missing_or_separated_rows():
    book = _flat()
    for settings, message in (
        ({"expected_count": 2}, "количество"),
        ({"visible": ((NAME, "9999"),)}, "видимыми"),
    ):
        with pytest.raises(ContractSourceError, match=message):
            _verify(book, **settings)
    book.active.append((1235, None, "Заполненное поле"))
    with pytest.raises(ContractSourceError, match="ФИО"):
        _verify(book)
    book.active.delete_rows(3)
    book.active["B4"] = OTHER
    with pytest.raises(ContractSourceError, match="пустая строка"):
        _verify(book)


def test_reject_merged_data_rows_and_extra_hidden_data_sheet():
    book = _flat()
    book.active.append((5, OTHER))
    book.active.merge_cells("C2:C3")
    with pytest.raises(ContractSourceError, match="объединённые ячейки"):
        _verify(book)
    other = _flat()
    hidden = other.create_sheet("Скрытый лист")
    hidden.sheet_state = "hidden"
    hidden["A1"] = "Тестовая строка"
    with pytest.raises(ContractSourceError, match="один лист с данными"):
        _verify(other)


@pytest.mark.parametrize(("data", "kind"), [
    (b"", "пуст"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "XLS/OLE"),
    (b"<html><table></table></html>", "HTML"),
    (b"<?xml version='1.0'?><Workbook/>", "XML"),
    (b"plain text", "неизвестный"),
    (b"PK\x03\x04bogus", "ZIP"),
])
def test_wrong_container_reports_safe_kind(data, kind):
    with pytest.raises(ContractSourceError, match=kind):
        _verify(data)


def test_zip_without_excel_manifest_has_specific_diagnostic():
    content = BytesIO()
    with ZipFile(content, "w") as archive:
        archive.writestr("not-a-workbook.txt", "Тестовая строка")
    with pytest.raises(ContractSourceError, match="ZIP.*не XLSX"):
        _verify(content.getvalue())


def test_zip_with_too_many_members_has_specific_diagnostic(monkeypatch):
    data = BytesIO(_bytes(_flat()))
    with ZipFile(data, "a") as archive:
        monkeypatch.setattr(driver_excel, "_MAX_MEMBERS", len(archive.infolist()))
        archive.writestr("extra.xml", "<extra/>")
    with pytest.raises(ContractSourceError, match="слишком много частей"):
        _verify(data.getvalue())


def test_zip_with_duplicate_member_has_specific_diagnostic():
    data = BytesIO(_bytes(_flat()))
    with ZipFile(data, "a") as archive:
        name = "[Content_Types].xml"
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr(name, archive.read(name))
    with pytest.raises(ContractSourceError, match="повторяющиеся имена"):
        _verify(data.getvalue())


def test_zip_over_expanded_size_limit_has_specific_diagnostic(monkeypatch):
    data = _bytes(_flat())
    with ZipFile(BytesIO(data)) as archive:
        expanded_size = sum(member.file_size for member in archive.infolist())
    monkeypatch.setattr(driver_excel, "_MAX_EXPANDED_BYTES", expanded_size - 1)
    with pytest.raises(ContractSourceError, match="распакованном виде"):
        _verify(data)


def test_large_worksheet_budget_does_not_extend_to_metadata(monkeypatch):
    data = _bytes(_flat())
    with ZipFile(BytesIO(data)) as archive:
        other = sum(i.file_size for i in archive.infolist() if i.filename != "xl/worksheets/sheet1.xml")
    monkeypatch.setattr(driver_excel, "_MAX_METADATA_BYTES", other)
    assert len(_verify(data).rows) == 1
    monkeypatch.setattr(driver_excel, "_MAX_METADATA_BYTES", other - 1)
    with pytest.raises(ContractSourceError, match="служебных данных"):
        _verify(data)


def test_second_visible_sheet_with_only_an_error_cannot_be_ignored():
    book = _flat()
    book.create_sheet("Другой лист")["H1"] = "#N/A"
    with pytest.raises(ContractSourceError, match="один лист с данными"):
        _verify(book)


def test_cached_sheet_range_cannot_hide_actual_driver_rows():
    original = BytesIO(_bytes(_flat()))
    patched = BytesIO()
    with ZipFile(original) as source, ZipFile(patched, "w") as target:
        for name in source.namelist():
            contents = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                contents = contents.replace(b'<dimension ref="A1:E2"', b'<dimension ref="A1:B1"')
            target.writestr(name, contents)
    assert _verify(patched.getvalue(), expected_count=1).rows == ((NAME, "Выкуп", "первая\nвторая"),)
