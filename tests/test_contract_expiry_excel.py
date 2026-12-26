from datetime import date, timedelta
from io import BytesIO

import pytest
from openpyxl import load_workbook

from zakaz.contract_check_report import format_contract_report
from zakaz.contract_check_rules import reconcile_contracts
from zakaz.contract_expiry_excel import build_expiry_workbook

AS_OF = date(2026, 12, 17)
BASES = ("Alpha", "Beta", "Gamma")
DRIVER = "Примеров Иван Петрович"
OTHER_DRIVER = "Примерова Анна Ивановна"


def _snapshot(base, cases=(), *, as_of=AS_OF):
    statuses = [
        {"plate": plate, "driver": DRIVER, "status": "На линии", "division": "Тест"}
        for plate, contracts in cases
    ]
    contracts = [
        {
            "plate": plate,
            "driver": DRIVER,
            "status": "Действующий",
            "starts_on": (as_of - timedelta(days=1000)).isoformat(),
            "document_date": "2024-01-01T10:00:00",
            **contract,
        }
        for plate, rows in cases for contract in rows
    ]
    report = reconcile_contracts(
        base=base, as_of=as_of, status_rows=statuses, contract_rows=contracts,
        deadline_source="journal",
    )
    for vehicle in report["vehicles"]:
        for finding in vehicle["findings"]:
            for contract in finding["contracts"]:
                contract["driver_details"] = {
                    "match": "matched", "work_conditions": "", "debt_comment": "",
                }
    return report


def _contract(number, days, **fields):
    return {"number": number, "ends_on": (AS_OF - timedelta(days=days)).isoformat(), **fields}


@pytest.fixture
def reports():
    return {
        "Gamma": _snapshot("Gamma", [("В456ОР00", [
            _contract("001", 366), _contract("002", 365),
        ])]),
        "Beta": _snapshot("Beta", [("С123ОЕ00", [
            _contract("003", 31), _contract("004", 0, driver=OTHER_DRIVER),
            _contract("005", 1, status="Расторгнут"),
        ])]),
        "Alpha": _snapshot("Alpha", [
            ("А123ВС00", [_contract("006", 30)]),
            ("А124ВС00", [_contract("007", 2), _contract("008", 0)]),
        ]),
    }


def test_summary_counts_cases_and_documents_and_lists_only_selected_expired_contracts(reports):
    book = build_expiry_workbook(reports)

    assert book.sheetnames == ["Сводка", *BASES]
    summary = book["Сводка"]
    assert (summary["A5"].value, summary["C5"].value) == (4, 3)
    assert [cell.value for cell in summary[12]] == ["Итого", 3, 4, 1, 1, 1, 1]
    assert [summary[f"G{row}"].value for row in range(16, 20)] == [1, 1, 0, 2]
    assert book["Alpha"]["B6"].value == "006"
    assert book["Alpha"].max_row == 6
    assert book["Beta"]["B6"].value == "003"
    assert book["Beta"]["H6"].value == "004"
    assert book["Beta"].max_row == 6
    assert [book["Gamma"][f"B{row}"].value for row in (6, 7)] == ["001", "002"]
    assert [book["Gamma"][f"H{row}"].value for row in (6, 7)] == ["002", "001"]
    assert "другого водителя" in book["Beta"]["G6"].value
    assert "одного водителя" in book["Gamma"]["G6"].value
    assert (book["Gamma"]["C6"].value, book["Gamma"]["D6"].value) == (
        AS_OF - timedelta(days=366), 366,
    )


@pytest.mark.parametrize(("current", "reason"), [
    ([_contract("002", 0, driver="Примеров И. П.")], "В договоре неполное ФИО"),
    ([_contract("002", 0, driver="")], "В договоре неполное ФИО"),
    ([_contract("002", 0, driver=OTHER_DRIVER), _contract("003", 0, driver="Другое Имя")],
     "Подходят несколько договоров"),
    ([_contract("002", 0, driver=OTHER_DRIVER), _contract(
        "003", 0, driver=OTHER_DRIVER, kind="supplemental", parent_contract_number="999",
    )], "Не установлен основной договор допсоглашения"),
])
def test_unconfirmed_driver_difference_is_not_a_mismatch_in_text_or_excel(current, reason):
    reports = {base: _snapshot(base) for base in BASES}
    report = reports["Beta"] = _snapshot("Beta", [("С123ОЕ00", [_contract("001", 1), *current])])
    vehicle, = report["vehicles"]
    text = format_contract_report({
        **report, "vehicles_checked": 1, "contracts_read": 1 + len(current),
        "changes": {"open_count": 1, "unchanged_open_count": 0, "closed": [],
                    "new": [vehicle], "changed": [], "registry": {"open_count": 0, "closed": []}},
    })
    book = build_expiry_workbook(reports)

    assert reason in text and "другого водителя" not in text
    assert book["Beta"]["G6"].value == "Срок истёк\n" + reason
    assert set(book["Beta"]["H6"].value.splitlines()) == {
        row["number"] for row in current if row.get("kind") != "supplemental"
    }
    assert [book["Сводка"][f"G{row}"].value for row in range(16, 21)] == [1, 0, 0, 0, 1]


def test_december_4_one_expiry_and_no_mismatch_across_bases():
    day = date(2026, 12, 4)
    old = {"number": "001", "ends_on": "2026-12-03"}
    today = {"number": "001", "ends_on": "2026-12-04"}
    new = {"number": "002", "ends_on": "2026-12-07"}
    reports = {
        "Alpha": _snapshot("Alpha", [("С504ОЕ000", [old])], as_of=day),
        "Beta": _snapshot("Beta", [("С504ОЕ000", [today])], as_of=day),
        "Gamma": _snapshot("Gamma", [("С504ОЕ000", [old, new])], as_of=day),
    }

    book = build_expiry_workbook(reports)

    assert [book["Сводка"][f"G{row}"].value for row in range(16, 21)] == [1, 0, 0, 0, 1]
    assert book["Alpha"]["G6"].value == "Срок истёк"
    assert book["Beta"].max_row == book["Gamma"].max_row == 5
    assert reports["Gamma"]["vehicles"][0]["registry_contracts"][0]["number"] == "001"


def test_zero_results_still_have_all_database_sheets_and_headers():
    book = build_expiry_workbook({base: _snapshot(base) for base in BASES})

    assert book["Сводка"]["A5"].value == book["Сводка"]["C5"].value == 0
    for base in BASES:
        assert book[base].max_row == 5
        assert book[base].freeze_panes == "C6"
        assert book[base].auto_filter.ref == "A5:O5"
        assert book[base]["N5"].value == "Условия работы"
        assert book[base]["O5"].value == "Работа с задолженностью → Комментарий"


@pytest.mark.parametrize(
    ("match", "message"),
    [
        ("not_found", "Водитель не найден в справочнике"),
        ("ambiguous", "Найдено несколько водителей"),
        ("missing_name", "Не указано ФИО водителя"),
    ],
)
def test_unmatched_driver_details_are_not_confused_with_blank_values(reports, match, message):
    findings = reports["Beta"]["vehicles"][0]["findings"]
    findings[0]["contracts"][0]["driver_details"]["match"] = match

    book = build_expiry_workbook(reports)

    assert (book["Beta"]["N6"].value, book["Beta"]["O6"].value) == (message, message)
    assert (book["Gamma"]["N6"].value, book["Gamma"]["O6"].value) == (None, None)


def test_exact_multiline_data_roundtrips_as_text_with_no_external_links(reports):
    contract = reports["Beta"]["vehicles"][0]["findings"][0]["contracts"][0]
    work_conditions = '=HYPERLINK("https://example.invalid","Не открывать")'
    comment = "  первая строка  \r\n\r\n" + ("Длинное подтверждение без обрезки. " * 20) + "\nконец\n"
    contract["driver_details"].update(work_conditions=work_conditions, debt_comment=comment)
    contract["number"] = "@001"
    output = BytesIO()

    build_expiry_workbook(reports).save(output)
    output.seek(0)
    book = load_workbook(output)
    sheet = book["Beta"]

    assert (sheet["N6"].value, sheet["O6"].value) == (work_conditions, comment.replace("\r\n", "\n"))
    assert sheet["B6"].value == "@001"
    assert sheet["N6"].alignment.wrap_text and sheet["O6"].alignment.wrap_text
    assert sheet.row_dimensions[6].height > 75
    assert book["Сводка"]["A10"].hyperlink.location == "'Beta'!A1"
    for worksheet in book:
        for row in worksheet.iter_rows():
            for cell in row:
                assert cell.data_type != "f"
                if cell.hyperlink:
                    assert cell.hyperlink.location and cell.hyperlink.target is None


def test_requires_driver_details_only_for_rows_printed_in_excel(reports):
    findings = reports["Beta"]["vehicles"][0]["findings"]
    for finding in findings:
        if finding["outcome"] != "expired":
            del finding["contracts"][0]["driver_details"]
    build_expiry_workbook(reports)
    expired = next(row for row in findings if row["outcome"] == "expired")
    del expired["contracts"][0]["driver_details"]
    with pytest.raises(ValueError, match="Beta.*driver_details"):
        build_expiry_workbook(reports)


@pytest.mark.parametrize("defect", ["missing_base", "incomplete", "different_date"])
def test_refuses_partial_or_mixed_snapshots(reports, defect):
    if defect == "missing_base":
        del reports["Beta"]
    elif defect == "incomplete":
        reports["Beta"]["complete"] = False
    else:
        reports["Beta"]["as_of"] = "2026-12-16"

    with pytest.raises(ValueError):
        build_expiry_workbook(reports)


def test_fails_instead_of_silently_truncating_data_beyond_excel_cell_limit(reports):
    contract = reports["Beta"]["vehicles"][0]["findings"][0]["contracts"][0]
    contract["driver_details"]["debt_comment"] = "а" * 32768

    with pytest.raises(ValueError, match="32767"):
        build_expiry_workbook(reports)
