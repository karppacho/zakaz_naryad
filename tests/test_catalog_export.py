from io import BytesIO

import pytest
from openpyxl import Workbook

from zakaz.catalog_export import CatalogCandidates, material_text_for_grid, parse_catalog_export
from zakaz.contract_check_source import ContractSourceError


def _book(*rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    return book


def _bytes(book):
    target = BytesIO()
    book.save(target)
    return target.getvalue()


def test_works_tsv_accepts_names_only_without_merging_equal_names():
    source = "\ufeffАвтоработы\r\nНаименование\r\nРегулировка\r\nРегулировка\r\n123\r\n"

    assert parse_catalog_export(source, kind="works") == (
        ("Регулировка", "", ""), ("Регулировка", "", ""), ("123", "", ""),
    )


_NOMENCLATURE = "Наименование\tКод\tБренд\tАртикул\tУслуга\tОстаток\n"


@pytest.mark.parametrize("visible_name", ['"Корпус"', "Корпус"])
def test_material_quotes_need_exact_source_and_grid_evidence(visible_name):
    from zakaz.one_c_pick_catalog import _extend

    text = ("Номенклатура\r\n" + _NOMENCLATURE +
            '"Две\r\nстроки"\t01\t\t\tНет\t0\r\n'
            'Другая\nстрока\t02\t\t\tНет\t1\n'
            '"Корпус"\t03\tМарка\t004\tНет\t0\nВсего строк: 3')
    candidates = material_text_for_grid(text)
    verified = []
    grid = [["Две строки", "01", "", ""], ["Другая строка", "02", "", ""],
            [visible_name, "03", "004", "Марка"]]
    assert _extend([], grid, candidates, verified) == 3
    assert verified[-1] == (visible_name, "03", "004")
    assert parse_catalog_export(_NOMENCLATURE + '"Корпус"\t03\tМарка\t004\tНет\t0',
                                kind="materials") == (("Корпус", "03", "004"),)


@pytest.mark.parametrize(("source", "visible"), [
    ("Корпус", ['"Корпус"', "03", "004", "Марка"]),
    ('"Корпус"', ['"Корпус"', "03", "004"]),
    ('"Корпус"', ['"Корпус"', "03", "004", "Другое"]),
    ('"Корпус"', ['"Корпус"', "3", "004", "Марка"]),
    ('"Корпус"', ['"Корпус"', "03", "4", "Марка"]),
    ('"Корпус"', ['"Корпус 2"', "03", "004", "Марка"]),
    ('"Корпус\tновый"', ['"Корпус новый"', "03", "004", "Марка"]),
])
def test_material_quotes_never_invent_an_unverified_name(source, visible):
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    candidates = material_text_for_grid(_NOMENCLATURE + source + "\t03\tМарка\t004\tНет\t0")
    with pytest.raises(OneCReadError):
        _extend([], [visible], candidates, [])


@pytest.mark.parametrize("separator", ["\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\ufeff"])
def test_grid_does_not_equate_control_characters_with_spaces(separator):
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    plain, control = "Деталь А", f"Деталь{separator}А"
    for source, visible in ((plain, control), (control, plain)):
        candidates = material_text_for_grid(_NOMENCLATURE + source + "\t\t\t\tНет\t0")
        with pytest.raises(OneCReadError):
            _extend([], [[visible, "", "", ""]], candidates, [])


def test_material_mismatch_distinguishes_shift_without_logging_names_or_reordering(caplog):
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    candidates = material_text_for_grid(_NOMENCLATURE + "Секрет-А\t\t\t\tНет\t0\nСекрет-Б\t\t\t\tНет\t0")
    with caplog.at_level("INFO"), pytest.raises(OneCReadError):
        _extend([], [["Секрет-Б", "", "", ""], ["Секрет-А", "", "", ""]], candidates, [])
    assert "field_matches=[0, 1, 1]" in caplog.text
    assert "adjacent_match=next" in caplog.text
    assert "Секрет" not in caplog.text


def test_native_material_tabs_are_candidates_only_for_complete_grid_check():
    source = (_NOMENCLATURE +
              "Одна\tвставка\t0001\tБренд\t0002\tНет\t\n"
              "Две\tвставки\tвнутри\t\t\t\tНет\t5\n"
              '"Штатная\tкавычка"\t012\t\t003\tНет\t0\n'
              "Всего строк: 3")
    with pytest.raises(ContractSourceError, match="табличная строка"):
        parse_catalog_export(source, kind="materials")
    candidates = material_text_for_grid(source)
    assert candidates.wide_rows == 2
    expected = (
        ("Одна\tвставка", "0001", "0002"), ("Две\tвставки\tвнутри", "", ""),
        ("Штатная\tкавычка", "012", "003"),
    )
    assert len(candidates.options) == len(expected)
    for options, item in zip(candidates.options, expected, strict=True):
        assert item in options


@pytest.mark.parametrize("line", [
    "Масло\t\t001\tБренд\t004\tНет\t0",
    "\tМасло\t001\tБренд\t004\tНет\t0",
    "Масло\t001\tБренд\tТМ\t004\tНет\t0",
    "Масло\t001\tБренд\t004\tНет\t0\t",
])
def test_boundary_or_brand_tab_requires_grid_disambiguation(line):
    source = _NOMENCLATURE + line
    with pytest.raises(ContractSourceError, match="табличная строка"):
        parse_catalog_export(source, kind="materials")
    candidates = material_text_for_grid(source)
    assert candidates.wide_rows == 1
    assert ("Масло", "001", "004") in candidates.options[0]


@pytest.mark.parametrize("line", [
    "Масло\tДВС\t001\tБренд\t004\tДа\t0",
    "Масло\tДВС\t001\tБренд\t004\t\t0",
    "Масло\t001\tБренд\t004\tНет",
    "Масло\t=1\t001\tБренд\t004\tНет\t0",
    'Масло\t"оборвано\t001\tБренд\t004\tНет\t0',
])
def test_grid_material_parse_does_not_skip_or_pad_bad_rows(line):
    with pytest.raises(ContractSourceError):
        material_text_for_grid(_NOMENCLATURE + line)


def test_material_name_repair_requires_known_column_layout():
    with pytest.raises(ContractSourceError):
        material_text_for_grid("Наименование\tКод\tАртикул\nФото\tтовара\t001\t004")


def test_unquoted_line_break_is_a_candidate_only_with_matching_material_row():
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    text = (_NOMENCLATURE + "До\t1\t\t\tНет\t0\r\n"
            "Две\r\nстроки\t0003\t\t004\tНет\t0\r\n"
            "Перенос\n\t0007\tБренд\tТМ\t009\tНет\t0\nВсего строк: 3")
    with pytest.raises(ContractSourceError):
        parse_catalog_export(text, kind="materials")
    candidates = material_text_for_grid(text)
    assert candidates.split_names == 2
    assert candidates.wide_rows == 1
    visible = [["До", "1", ""], ["Две строки", "0003", "004"], ["Перенос", "0007", "009", "Бренд ТМ"]]
    verified = []
    assert _extend([], visible, candidates, verified) == 3
    assert verified == [("До", "1", ""), ("Две\nстроки", "0003", "004"), ("Перенос", "0007", "009")]
    visible[1][0] = "строки"
    with pytest.raises(OneCReadError):
        _extend([], visible, candidates, [])


@pytest.mark.parametrize("broken", [
    "Оборвано", "Оборвано\nВсего строк: 1", "Оборвано\nстрока\t2",
    "Оборвано\n" + _NOMENCLATURE, "Оборвано\nстрока\t01\t\t02\tДа\t0",
    "=1\nстрока\t01\t\t02\tНет\t0", "Всего строк: 1\nстрока\t01\t\t02\tНет\t0",
    "Оборвано\nстрока\t01\t\t02\tНет\t0\nВсего строк: 3",
])
def test_one_field_never_justifies_skipping_a_record_or_a_bad_footer(broken, caplog):
    with caplog.at_level("INFO"), pytest.raises(ContractSourceError):
        material_text_for_grid(_NOMENCLATURE + "До\t1\t\t\tНет\t0\n" + broken)
    assert "Оборвано" not in caplog.text


def test_broken_name_requires_first_column_and_independent_service_flag():
    for data in ("Наименование\tКод\tАртикул\nНе\nтак\t1\t2",
                 "Код\tНаименование\tАртикул\tУслуга\nНе\nтак\t1\t2\tНет"):
        with pytest.raises(ContractSourceError):
            material_text_for_grid(data)


def test_ambiguous_grid_match_never_picks_first_candidate():
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    choices = (("Масло ДВС", "001", "04"), ("Масло\tДВС", "001", "04"))
    verified = []
    with pytest.raises(OneCReadError):
        _extend([], [["Масло ДВС", "001", "04"]], CatalogCandidates((choices,)), verified)
    assert verified == []


def test_disjoint_tabs_in_brand_and_article_require_a_joint_grid_witness():
    from zakaz.one_c_pick_catalog import _extend
    from zakaz.one_c_worker import OneCReadError

    fields = ["Деталь", "", " \tБренд", "AB\t42", "Нет"] + [""] * 10
    headers = _NOMENCLATURE.rstrip("\n") + "\t" + "\t".join(f"Поле{i}" for i in range(9))
    data = headers + "\n" + "\t".join(fields)
    with pytest.raises(ContractSourceError):
        parse_catalog_export(data, kind="materials")
    candidates = material_text_for_grid(data)
    assert ("Деталь", "", "AB\t42") in candidates.options[0]
    verified = []
    _extend([], [["Деталь", "", "AB 42", "Бренд"]], candidates, verified)
    assert verified == [("Деталь", "", "AB\t42")]
    for wrong in (["Деталь", "", "42", "Бренд"], ["Деталь", "", "AB 42", "Другое"],
                  ["Деталь", "", "AB 42"], ["Деталь", "", "AB 41", "Бренд"]):
        with pytest.raises(OneCReadError):
            _extend([], [wrong], candidates, [])


def test_materials_tsv_projects_headers_and_keeps_original_identifiers_and_quotes():
    source = (
        "Номенклатура\nКод\tКомментарий\tАртикул\tУслуга\tНаименование\n"
        '000023\t"две\nстроки"\t0012-A\tНет\t"Фильтр ""А""\tугольный"\n'
        "\tпустые реквизиты\t\tfalse\tСайлентблок\n"
        "0\tявный ноль\t0\t0\tЗаглушка\n"
        "Всего строк: 3\n"
    )

    assert parse_catalog_export(source, kind="materials") == (
        ('Фильтр "А"\tугольный', "000023", "0012-A"),
        ("Сайлентблок", "", ""),
        ("Заглушка", "0", "0"),
    )


def test_native_materials_xlsx_reorders_columns_accepts_sparse_rows_and_preserves_zeros():
    book = _book(
        ("Номенклатура",),
        ("Наименование", "Услуга", "Артикул", "Код", "Доп. поле"),
        ("Фильтр", False, "0012A", 2, "Дополнительное значение"),
        ("Фильтр", 0),
        ("Гайка", "Нет", 0, "0000000000000001"),
        ("Всего: 3",),
    )
    book.active.merge_cells("A1:E1")
    book.active["D3"].number_format = "000000"

    assert parse_catalog_export(_bytes(book), kind="materials") == (
        ("Фильтр", "000002", "0012A"), ("Фильтр", "", ""), ("Гайка", "0000000000000001", "0"),
    )


def test_native_works_xlsx_checks_optional_service_flag():
    book = _book(
        ("Наименование", "Услуга", "Код"),
        ("Регулировка", True, "001"),
        ("Промывка", 1, None),
    )

    assert parse_catalog_export(_bytes(book), kind="works") == (
        ("Регулировка", "001", ""), ("Промывка", "", ""),
    )


@pytest.mark.parametrize(("source", "kind", "message"), [
    ("", "works", "заголовков"),
    ("Наименование\n", "works", "нет элементов"),
    ("Номенклатура\nНаименование\nФильтр", "works", "заголовков"),
    ("Наименование\tКод\nФильтр\t001", "materials", "заголовков"),
    ("Наименование\tКод\t  Код \nРабота\t1\t2", "works", "повторяется заголовок"),
    ("Наименование\tУслуга\nРабота\tНет", "works", "признак услуги"),
    ("Наименование\tУслуга\nРабота\t", "works", "признак услуги"),
    ("Наименование\tКод\tАртикул\tУслуга\nФильтр\t1\t001\tДа", "materials", "признак услуги"),
    ("Наименование\tКод\nЧувствительные данные", "works", "повреждена табличная строка"),
    ('Наименование\tКод\n"Чувствительные данные\t1', "works", "повреждена текстовая"),
    ("Наименование\tКод\nЧувствительные данные\t =1", "works", "формула"),
    ("Наименование\nРабота\x00", "works", "недопустимый"),
    ("Наименование\nРабота\nВсего: 2", "works", "итоговый счётчик"),
    ("Наименование\nРабота\nВсего: 1\nДругая", "works", "итоговый счётчик"),
])
def test_invalid_tsv_is_rejected_without_leaking_cell_values(source, kind, message):
    with pytest.raises(ContractSourceError, match=message) as error:
        parse_catalog_export(source, kind=kind)
    assert "Чувствительные данные" not in str(error.value)


@pytest.mark.parametrize(("row", "number_format", "message"), [
    (("Работа", "1", "=2+2"), "General", "формулы"),
    (("Работа", "1", "#N/A"), "General", "ошибка ячейки"),
    ((17, "1", None), "General", "тип значения"),
    (("Работа", 1.2, None), "General", "тип значения"),
    (("Работа", 10**15, None), "General", "тип значения"),
    (("Работа", 1, None), "0.00", "тип значения"),
    (("Работа", 1, None, "незаявленный столбец"), "General", "повреждена табличная строка"),
])
def test_invalid_xlsx_cells_are_rejected(row, number_format, message):
    book = _book(("Наименование", "Код", "Комментарий"), row)
    book.active["B2"].number_format = number_format

    with pytest.raises(ContractSourceError, match=message):
        parse_catalog_export(_bytes(book), kind="works")


@pytest.mark.parametrize("problem", ["extra_sheet", "hidden_sheet", "gap", "merge"])
def test_ambiguous_xlsx_layout_is_rejected(problem):
    book = _book(("Наименование", "Код"), ("Работа", "001"))
    if problem in {"extra_sheet", "hidden_sheet"}:
        sheet = book.create_sheet("Другое")
        sheet.append(("дополнительные данные",))
        if problem == "hidden_sheet":
            sheet.sheet_state = "hidden"
    elif problem == "gap":
        book.active["A4"] = "Работа"
    else:
        book.active.merge_cells("A2:A3")

    with pytest.raises(ContractSourceError):
        parse_catalog_export(_bytes(book), kind="works")


def test_invalid_xlsx_container_does_not_fall_back_to_text():
    data = _bytes(_book(("Наименование",), ("Работа",)))

    for malformed in (b"<html>not an export</html>", data[:-80], b""):
        with pytest.raises(ContractSourceError, match="XLSX"):
            parse_catalog_export(malformed, kind="works")
