from datetime import datetime
from uuid import uuid4

import pytest

from zakaz.contract_check_source import MOSCOW, ContractSourceError
from zakaz.contract_drivers import attach_driver_details, verify_driver_export

NOW = datetime(2026, 12, 18, 12, tzinfo=MOSCOW)
NAME = "Тестов Иван Сергеевич"
HEAD = "Код\tНаименование\tУсловия работы\tКомментарий\tРабота с задолженностью.Комментарий"


def capture(text, **changes):
    args = dict(base="Beta", captured_at=NOW, attempt_id=uuid4().hex,
                visible=(("0001", NAME),), columns=("Код", "Наименование"))
    return verify_driver_export(text, **{**args, **changes})


def details(directory, driver=NAME, base="Beta"):
    contract = {"driver": driver, "base": base, "state": "expired"}
    result = {"base": base, "vehicles": [{
        "driver": "Другой Водитель", "outcome": "expired",
        "findings": [{"outcome": "expired", "contracts": [contract]}],
        "registry_contracts": [],
    }], "unlinked_contracts": []}
    attach_driver_details(result, directory)
    return contract["driver_details"]


@pytest.mark.parametrize("heading", [
    "Работа с задолженностью.Комментарий", "Комментарий (Работа с задолженностью)",
    "Работа с задолженностью → Комментарий",
])
def test_debt_comment_not_ordinary_and_keep_multiline(heading):
    header = HEAD.rsplit("\t", 1)[0] + "\t" + heading
    directory = capture(header + f'\n0001\t{NAME}\tВыкуп\tНЕ ТОТ\t"первая\nвторая"')
    assert details(directory, NAME + " А123ВС") == {
        "match": "matched", "work_conditions": "Выкуп", "debt_comment": "первая\nвторая",
    }
    assert details(directory, "Другой Водитель")["match"] == "not_found"
    assert details(directory, "")["match"] == "missing_name"
    with pytest.raises(ContractSourceError):
        details(directory, base="Gamma")


def test_ambiguous_names_do_not_leak_data_even_on_exact_spelling():
    directory = capture(HEAD + f"\n0001\t{NAME}\t1\t\tдолг\n0002\t{NAME} А123ВС00\t2\t\tиное")
    assert details(directory) == {"match": "ambiguous", "work_conditions": "", "debt_comment": ""}


def test_different_explicit_tags_do_not_match():
    directory = capture(HEAD + f"\n0001\t{NAME} 111\t1\t\tдолг", visible=(("0001", NAME + " 111"),))
    assert details(directory, NAME + " 111")["match"] == "matched"
    assert details(directory, NAME + " 222") == {
        "match": "not_found", "work_conditions": "", "debt_comment": "",
    }


def test_reject_short_rows_instead_of_joining_two_drivers():
    with pytest.raises(ContractSourceError, match="структура"):
        capture("Код\tНаименование\tУсловия работы\tРабота с задолженностью.Комментарий\tА\tБ"
                f"\n0001\t{NAME}\tТест\tдолг\tа\tб\n2\tДругой Водитель\tА\tБ\n3\tЕще Водитель\tВ")


def test_reject_truncated_driver_list_with_known_size():
    with pytest.raises(ContractSourceError, match="количество"):
        capture(HEAD + f"\n0001\t{NAME}\t1\t\tтест", expected_count=2)


def test_grouped_header_and_empty_verified_values():
    text = f"\t\t\t\tРабота с задолженностью\nКод\tНаименование\tУсловия работы\tКомментарий\tКомментарий\n0001\t{NAME}\t\tчужой\t"
    assert details(capture(text)) == {"match": "matched", "work_conditions": "", "debt_comment": ""}


def test_blank_parent_does_not_extend_debt_group_without_proof_from_form():
    text = ("\t\t\tРабота с задолженностью\t\n"
            "Код\tНаименование\tУсловия работы\tДата\tКомментарий\n"
            f"0001\t{NAME}\tАренда\t\tпроверяемый")
    with pytest.raises(ContractSourceError, match="задолженностью"):
        capture(text)
    headers = ("Код", "Наименование", "Условия работы", "Дата", "Работа с задолженностью → Комментарий")
    assert details(capture(text, form_headers=headers))["debt_comment"] == "проверяемый"


def test_explicit_debt_column_cannot_disagree_with_form_group():
    text = f"\t\t\tРабота с задолженностью\t\nКод\tНаименование\tУсловия работы\tКомментарий\tКомментарий\n0001\t{NAME}\t\tчужой\tнужен"
    headers = ("Код", "Наименование", "Условия работы", "Комментарий", "Работа с задолженностью → Комментарий")
    with pytest.raises(ContractSourceError):
        capture(text, form_headers=headers)


def test_full_driver_heading_and_private_structural_error():
    header = HEAD.replace("Наименование", "Наименование водителя")
    row = f"0001\t{NAME}\tВыкуп\tчужой\tдолг"
    columns = ("Код", "Наименование водителя")
    assert details(capture(header + "\n" + row, columns=columns))["debt_comment"] == "долг"
    with pytest.raises(ContractSourceError, match="row=3, columns=2, expected_columns=5") as caught:
        capture(header + "\n" + row + "\n0002\t" + NAME, columns=columns)
    assert NAME not in str(caught.value)


def test_flat_comment_needs_positional_evidence_from_the_same_form():
    text = f"Код\tНаименование\tУсловия работы\tКомментарий\tКомментарий\n0001\t{NAME}\tАренда\tне он\tнужен"
    with pytest.raises(ContractSourceError):
        capture(text)
    headers = ("Код", "Наименование", "Условия работы", "Комментарий", "Работа с задолженностью → Комментарий")
    assert details(capture(text, form_headers=headers))["debt_comment"] == "нужен"
    with pytest.raises(ContractSourceError):
        capture(text, form_headers=("ФИО", *headers[1:]))


@pytest.mark.parametrize("change", ["plain", "missing", "duplicate", "mismatch", "width", "empty", "wrong_base"])
def test_reject_unsafe_driver_source(change):
    row = f"0001\t{NAME}\tАренда\tобычный\tотдел"
    headers = {
        "plain": HEAD.replace("Работа с задолженностью.", ""),
        "missing": HEAD.replace("Условия работы", "Адрес"),
        "duplicate": HEAD.replace("\tКомментарий\t", "\tРабота с задолженностью.Комментарий\t"),
    }.get(change, HEAD)
    text = headers + "\n" + row
    if change == "width":
        text += "\tлишнее"
    if change == "empty":
        text = headers
    if change == "mismatch":
        text = text.replace("0001", "0002")
    with pytest.raises(ContractSourceError) as caught:
        capture(text, base="unknown" if change == "wrong_base" else "Beta")
    assert NAME not in str(caught.value)
