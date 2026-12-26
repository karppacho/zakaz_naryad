import pytest

from zakaz.contract_check_source import ContractSourceError
from zakaz.one_c_fleet_export import parse_fleet_export
from zakaz.one_c_search import FleetVehicle

HEAD = "Код\tМодель\tГос. номер\tКомментарий\tVIN\tСТС\tПодразделение ТС\tСтатус ТС"


def _read(text, sample, *, at_start=True, at_end=True):
    witness = {"headers": ["Код", "Гос. номер", "Модель"], "rows": sample,
               "atStart": at_start, "atEnd": at_end}
    return parse_fleet_export(text, witness=witness, current=True, include_division=True)


def test_native_fleet_retains_padded_code_empty_identity_and_raw_text_comments():
    text = HEAD.replace("Гос. номер", "Гос номер").replace("\tСТС\t", "\tСвидетельство о регистрации\t") + (
        "\r\n0001\tМодель 1\tХ505ХХ001\tдлинный\r\n"
        "комментарий\r\nиз трёх строк\tZZZAC2NHХLK000509\t0012345678\tОсновное\tНа линии\r\n"
        "0002\tМодель 2\t\t\"цитата\r\nпродолжение\"\t\t\tРезерв\t\r\n"
        "\t\t2\t\t\t\t\t"
    )
    sample = [["0001", "Х505ХХ001", "Модель 1", "0012345678", "ZZZAC2NHХLK000509", "Основное", "На линии"],
              ["0002", "", "Модель 2", "", "", "Резерв", ""]]

    assert _read(text, sample) == (
        FleetVehicle("0001", "Х505ХХ001", "Модель 1", "0012345678", "ZZZAC2NHХLK000509", "Основное", "На линии"),
        FleetVehicle("0002", "", "Модель 2", "", "", "Резерв", ""),
    )


def test_current_window_is_not_mistaken_for_entire_native_catalogue():
    source = HEAD + "\n0001\tМодель 1\tХ505ХХ001\t\t\t\tОсновное\t"
    sample = [["0001", "Х505ХХ001", "Модель 1", None, None, None, None]]

    with pytest.raises(ContractSourceError, match="видимым строкам"):
        _read(source, sample, at_end=False)


def test_native_empty_catalogue_is_confirmed_by_matching_zero_count():
    assert _read(HEAD + "\n\t\t0\t\t\t\t\t", []) == ()


def test_missing_vin_column_is_not_interpreted_as_empty_vins():
    header = HEAD.replace("\tVIN", "")
    text = header + "\n0001\tМодель 1\tХ505ХХ001\t\t1012345678\tОсновное\t"

    with pytest.raises(ContractSourceError, match="обязательные столбцы"):
        _read(text, [["0001", "Х505ХХ001", "Модель 1", "1012345678", None, None, None]])


@pytest.mark.parametrize(("ending", "error"), [
    ("\t\t2\t\t\t\t\t", "итоговое количество"),
    ("0001\tМодель 2\t\t\t\t\tРезерв\t", "повторяющийся код"),
    ("0002\tМодель 2\t\tобрезано", "границы многострочного комментария"),
])
def test_native_export_rejects_bad_count_duplicate_code_and_truncation(ending, error):
    text = HEAD + "\n0001\tМодель 1\tХ505ХХ001\t\t\t\tОсновное\t\n" + ending

    with pytest.raises(ContractSourceError, match=error):
        _read(text, [["0001", "Х505ХХ001", "Модель 1", None, None, None, None]])


@pytest.mark.parametrize("total", ["Всего строк: 1", "Всего строк:\t1", "Итого строк: 1"])
def test_explicit_row_count_in_native_file(total):
    data = HEAD + "\n0001\tМодель 1\tХ505ХХ001\t\t\t\tОсновное\t\n" + total
    rows = _read(data, [["0001", "Х505ХХ001", "Модель 1", None, None, None, None]])
    assert len(rows) == 1
    with pytest.raises(ContractSourceError):
        _read(data[:-1] + "2", [["0001", "Х505ХХ001", "Модель 1", None, None, None, None]])
