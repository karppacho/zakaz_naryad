import csv
import hashlib
import io
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from zakaz import contract_check_source
from zakaz.contract_check import publish_contract_package
from zakaz.contract_check_source import (
    CONTRACT_COLUMNS,
    STATUS_COLUMNS,
    ContractGridCollector,
    ContractSourceError,
    contract_export_metadata,
    contract_export_witness,
    normalize_contract_plate,
    read_contract_snapshot,
)

MSK = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 8, 12, 15, tzinfo=MSK)
STARTED = NOW.replace(minute=0)
CAPTURED = STARTED.replace(minute=5)
RUN_ID = "check-20261208"
STATUS_ROWS = (
    ("А111АА000", "Колонна 1", "На линии", "Первый Водитель Тестовый"),
    ("М222ММ000", "Колонна 2", "На линии", ""),
    ("Т333ТТ000", "", "На линии", "Другой Водитель Тестовый"),
)
CONTRACT_ROWS = (
    ("00-01", "30.11.2026 9:02:01", "Действующий", "А111АА000 - 17",
     "Первый Водитель Тестовый", "01.12.2026", "06.12.2026"),
    ("00-002", "02.12.2026 10:11:12", "Дополнительное соглашение", "Т333ТТ000",
     "Другой Водитель Тестовый", "02.12.2026", "31.12.2026"),
    ("00-03", "03.12.2025 11:12:13", "Расторгнут", "Списан без номера",
     "Архивный Водитель Тестовый", "03.12.2025", "04.12.2025"),
)


def _tsv(headers, rows, encoding="utf-8-sig"):
    buffer = io.StringIO(newline="")
    csv.writer(buffer, delimiter="\t").writerows([headers, *rows])
    return buffer.getvalue().encode(encoding)


def _card(**overrides):
    return {
        "base": "Beta", "run_id": RUN_ID, "captured_at": NOW.isoformat(), "form": "Договор",
        "number": "00-01", "document_date": "2026-11-30T09:02:01", "plate": "A111AA000",
        "driver": "Первый Водитель Тестовый", "status": "Действующий",
        "starts_on": "01.12.2026", "ends_on": "06.12.2026", "extension_column": "Продлён до",
        "extension_table_complete": True, "extension_dates": [],
        **overrides,
    }


def _fixture(
    tmp_path, *, status_rows=STATUS_ROWS, contract_rows=CONTRACT_ROWS, cards=None,
    parent_reference="00-01",
):
    status_file = tmp_path / "statuses.tsv"
    status_file.write_bytes(_tsv(STATUS_COLUMNS, status_rows))
    contract_file = tmp_path / "contracts.tsv"
    columns = (*CONTRACT_COLUMNS, "Договор-основание")
    contract_file.write_bytes(_tsv(
        columns, [(*row, parent_reference if row[0] == "00-002" else "") for row in contract_rows],
        encoding="utf-16",
    ))
    exports = {}
    for kind, file in (("statuses", status_file), ("contracts", contract_file)):
        witness = contract_export_witness(kind, file.read_bytes())
        exports[kind] = contract_export_metadata(
            file, base="Beta", run_id=RUN_ID, kind=kind, captured_at=CAPTURED, witness=witness,
        )
    return tmp_path / "manifest.json", {
        "version": 1, "base": "Beta", "run_id": RUN_ID, "exports": exports, "cards": cards or [],
    }


def _read(path, manifest, *, base="Beta"):
    path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8-sig")
    return read_contract_snapshot(path, base=base, now=NOW, not_before=STARTED)


def test_read_verified_lists_and_attach_observed_extensions(tmp_path):
    path, manifest = _fixture(tmp_path, cards=[_card(extension_dates=["10.12.2026", "09.12.2026"])])
    result = _read(path, manifest)
    assert result.deadline_source == "cards"
    assert (result.base, result.run_id, result.captured_at) == ("Beta", RUN_ID, NOW)
    assert result.exports["contracts"]["proof"]["row_count"] == 3
    assert [row["division"] for row in result.status_rows] == ["Колонна 1", "Колонна 2", ""]
    assert result.status_rows[1]["driver"] == ""
    one, two, three = result.contract_rows
    assert (one["plate"], one["number"], one["ends_on"]) == ("А111АА000", "00-01", "2026-12-06")
    assert one["card_checked"] and one["extended_to"] == "2026-12-10"
    assert (two["kind"], two["parent_contract_number"], two["card_checked"]) == (
        "supplemental", "00-01", False,
    )
    assert two["parent_contract_date"] == "2026-11-30T09:02:01"
    assert three["plate"] == ""
    assert three["vehicle"] == "Списан без номера"


def test_empty_extension_grid_is_distinct_from_unchecked_card(tmp_path):
    path, manifest = _fixture(tmp_path, cards=[_card()])
    rows = _read(path, manifest).contract_rows
    assert rows[0]["card_checked"] is True
    assert rows[1]["card_checked"] is False
    assert rows[0]["extended_to"] is rows[1]["extended_to"] is None


def test_source_preserves_duplicate_and_unlinked_contract_rows(tmp_path):
    path, manifest = _fixture(tmp_path, contract_rows=(*CONTRACT_ROWS, CONTRACT_ROWS[2]))
    rows = _read(path, manifest).contract_rows
    assert len(rows) == 4
    assert rows[2] == rows[3]


def test_supplement_reference_requires_the_exact_document_timestamp(tmp_path):
    duplicate_number = (CONTRACT_ROWS[0][0], "29.11.2026 9:02:01", *CONTRACT_ROWS[0][2:])
    path, manifest = _fixture(
        tmp_path, contract_rows=(*CONTRACT_ROWS, duplicate_number),
        parent_reference="Договор аренды автомобиля 00-01 от 30.11.2026 09:02:01",
    )
    row = _read(path, manifest).contract_rows[1]
    assert row["parent_contract_number"] == "00-01"
    assert row["parent_contract_date"] == "2026-11-30T09:02:01"
    path, manifest = _fixture(
        tmp_path, parent_reference="Договор аренды автомобиля 00-01 от 30.11.2026 09:02:02",
    )
    row = _read(path, manifest).contract_rows[1]
    assert row["parent_contract_number"] is row["parent_contract_date"] is None
    assert row["parent_contract_reference"]


@pytest.mark.parametrize(
    ("raw", "plate"),
    [
        ("A111AA000 - 1234567890", "А111АА000"),
        ("a 111 aa-000", "А111АА000"),
        ("ММ22200", "ММ22200"),
        ("3333 TT 00 – 1234567890", "3333ТТ00"),
        ("А111АА000 - М222ММ000", ""),
        ("А111АА000 - модель", ""),
        ("А111АА", ""),
        ("А111АА00-7", ""),
        ("0А22277", ""),
        ("гараж А111АА000", ""),
    ],
)
def test_only_observed_whole_plate_formats_are_recognized(raw, plate):
    assert normalize_contract_plate(raw) == plate


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("base", "Alpha"),
        ("run_id", "older-run"),
        ("form", "Договоры"),
        ("filters", {"Статус": "На линии", "Подразделение": "Колонна 1"}),
        ("filters", {"На линии": "Да"}),
        ("search", "А111АА000"),
        ("selected_only", True),
        ("all_columns", False),
        ("captured_at", (STARTED - timedelta(seconds=1)).isoformat()),
        ("captured_at", (NOW + timedelta(seconds=1)).isoformat()),
        ("captured_at", "2026-12-08T12:05:00"),
        ("file", "../statuses.tsv"),
    ],
)
def test_rejects_mixed_stale_or_filtered_status_source(tmp_path, field, value):
    path, manifest = _fixture(tmp_path)
    manifest["exports"]["statuses"][field] = value
    with pytest.raises(ContractSourceError):
        _read(path, manifest)


def test_rejects_contract_export_with_active_filter_and_base_mismatch(tmp_path):
    path, manifest = _fixture(tmp_path)
    manifest["exports"]["contracts"]["filters"] = {"Статус": "Действующий"}
    with pytest.raises(ContractSourceError, match="contracts"):
        _read(path, manifest)
    with pytest.raises(ContractSourceError, match="manifest"):
        _read(path, manifest, base="Gamma")


def test_digest_and_witness_detect_different_status_file(tmp_path):
    path, manifest = _fixture(tmp_path)
    rows = (STATUS_ROWS[0], ("Х999ХХ000", *STATUS_ROWS[1][1:]), STATUS_ROWS[2])
    modified = _tsv(STATUS_COLUMNS, rows)
    (tmp_path / "statuses.tsv").write_bytes(modified)
    with pytest.raises(ContractSourceError, match="изменился"):
        _read(path, manifest)
    manifest["exports"]["statuses"]["sha256"] = hashlib.sha256(modified).hexdigest()
    with pytest.raises(ContractSourceError, match="полного списка"):
        _read(path, manifest)


def test_rejects_reuse_of_one_export_and_non_boolean_grid_boundaries(tmp_path):
    path, manifest = _fixture(tmp_path)
    proof = manifest["exports"]["statuses"]["proof"]
    proof["at_start"] = 1
    with pytest.raises(ContractSourceError, match="полноты"):
        _read(path, manifest)
    proof["at_start"] = True
    manifest["exports"]["contracts"]["sha256"] = manifest["exports"]["statuses"]["sha256"]
    with pytest.raises(ContractSourceError, match="одна выгрузка"):
        _read(path, manifest)


@pytest.mark.parametrize(
    "content",
    [
        _tsv(STATUS_COLUMNS, ()),
        _tsv(STATUS_COLUMNS, [STATUS_ROWS[0][:-1]]),
        _tsv(STATUS_COLUMNS, [tuple("" for _ in STATUS_COLUMNS)]),
        _tsv((*STATUS_COLUMNS, "Статус"), [(*STATUS_ROWS[0], "На линии")]),
        _tsv(CONTRACT_COLUMNS, CONTRACT_ROWS),
    ],
)
def test_rejects_empty_partial_or_wrong_tsv(content):
    with pytest.raises(ContractSourceError):
        contract_export_witness("statuses", content)


def _native_statuses(footer=None, *, earlier_footer=False):
    headers = (*STATUS_COLUMNS, "Примечание", "Примечание", *(f"Поле {i}" for i in range(44)))
    details = [(*row, "тестовое значение", "другое значение", *("" for _ in range(44)))
               for row in STATUS_ROWS]
    if footer is None:
        footer = (str(len(details)), *("" for _ in range(49)))
    rows = (details[0], footer, *details[1:]) if earlier_footer else (*details, footer)
    return headers, details, _tsv(headers, rows, encoding="utf-8").replace(b"\r\n", b"\n") + b"\n"


def test_native_statuses_keep_raw_export_and_match_independent_grid(tmp_path):
    headers, details, raw = _native_statuses()
    grid = ContractGridCollector("statuses")
    grid.add_page(headers, details[:2], at_start=True, at_end=False)
    grid.add_page(headers, details[1:], at_start=False, at_end=True)
    witness = grid.finish()
    original = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert witness.row_count == original.row_count == len(STATUS_ROWS)
    assert witness.ordered_rows_sha256 == original.ordered_rows_sha256

    contracts = _tsv(CONTRACT_COLUMNS, CONTRACT_ROWS)
    manifest_path = publish_contract_package(
        tmp_path, base="Beta", now=NOW, observations=[],
        entries={
            "statuses": (CAPTURED, raw, witness),
            "contracts": (CAPTURED, contracts, contract_export_witness("contracts", contracts)),
        },
    )
    saved = manifest_path.parent / "statuses.tsv"
    assert saved.read_bytes() == raw
    snapshot = read_contract_snapshot(manifest_path, base="Beta", now=NOW, not_before=STARTED)
    assert len(snapshot.status_rows) == len(STATUS_ROWS)
    assert snapshot.exports["statuses"]["sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(("position", "value", "additional", "earlier"), [
    (0, "2", None, False),
    (0, "03", None, False),
    (0, " 3", None, False),
    (0, "Итого: 3", None, False),
    (1, "3", None, False),
    (0, "3", " ", False),
    (0, "3", "лишняя ячейка", False),
    (0, "1", None, True),
])
def test_rejects_status_rows_that_only_resemble_the_native_total(position, value, additional, earlier):
    footer = [""] * 50
    footer[position] = value
    if additional is not None:
        footer[-1] = additional
    _, _, raw = _native_statuses(footer, earlier_footer=earlier)
    with pytest.raises(ContractSourceError):
        contract_export_witness("statuses", raw)


def test_contract_sources_still_reject_duplicate_optional_columns():
    headers = (*CONTRACT_COLUMNS, "Примечание", "Примечание")
    rows = [(*row, "", "") for row in CONTRACT_ROWS]
    with pytest.raises(ContractSourceError, match="повторяются"):
        contract_export_witness("contracts", _tsv(headers, rows))
    grid = ContractGridCollector("contracts")
    with pytest.raises(ContractSourceError, match="повторяются"):
        grid.add_page(headers, rows, at_start=True, at_end=True)


def _native_comment_rows():
    headers = [f"Столбец {i}" for i in range(50)]
    columns = (0, 2, 16, 15)
    for index, name in zip(columns, STATUS_COLUMNS, strict=True):
        headers[index] = name
    headers[29] = "Комментарий"
    records = []
    for detail in STATUS_ROWS:
        record = [""] * 50
        for index, value in zip(columns, detail, strict=True):
            record[index] = value
        record[29] = "начало"
        record[30] = "значение справа"
        records.append(record)
    return headers, records


def _unquoted_comment_statuses(problem=None):
    headers, details = _native_comment_rows()
    start = details[1][:30]
    continuation = ["продолжение", "", "другая строка"]
    end = ["конец", *details[1][30:]]
    footer = [str(len(details)), *([""] * 49)]
    if problem == "another_start":
        continuation.insert(0, "\t".join(details[0][:30]))
    elif problem == "isolated_plate":
        continuation[0] = details[0][0]
    elif problem == "isolated_count":
        continuation[0] = footer[0]
    elif problem == "count_in_closing_fragment":
        end[0] = footer[0]
    elif problem == "missing_end":
        end = []
    elif problem == "wrong_start_width":
        start = start[:-1]
    elif problem == "wrong_end_width":
        end = end[:-1]
    elif problem == "other_column":
        headers[28], headers[29] = headers[29], headers[28]
    elif problem == "duplicate_comment":
        headers[-1] = headers[29]
    elif problem == "required_after_comment":
        headers[16], headers[40] = headers[40], headers[16]
        details[1][16], details[1][40] = details[1][40], details[1][16]
        start, end = details[1][:30], ["конец", *details[1][30:]]
    elif problem == "wrong_total":
        footer[0] = "2"
    elif problem == "no_total":
        footer = []
    fields = [headers, details[0], start, *continuation, end, details[2], footer]
    return ("\n".join(row if isinstance(row, str) else "\t".join(row) for row in fields) + "\n").encode()


def test_native_unquoted_multiline_status_comment_matches_independent_projection():
    raw = _unquoted_comment_statuses()
    expected = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert contract_export_witness("statuses", raw) == expected


@pytest.mark.parametrize(
    ("first", "middle", "last"),
    [
        ("", ("", "продолжение"), ""),
        ("первая\tстрока", ("текст\tс\tтабами", ""), "закрытие"),
        ("начало", ("продолжение",), "закрытие\tкомментария"),
    ],
)
def test_native_comment_export_ignores_only_unneeded_fragments(first, middle, last):
    headers, details = _native_comment_rows()
    fields = [
        headers, details[0], [*details[1][:29], first], *middle,
        [last, *details[1][30:]], details[2], [str(len(details)), *([""] * 49)],
    ]
    raw = ("\r\n".join(row if isinstance(row, str) else "\t".join(row) for row in fields) + "\r\n").encode()
    expected = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    parsed = contract_check_source._tsv("statuses", raw)
    assert parsed.total == len(STATUS_ROWS)
    assert contract_export_witness("statuses", raw) == expected


def test_native_comment_cannot_hide_a_second_record_or_expose_data():
    headers, details = _native_comment_rows()
    malformed_record = ["sensitive-placeholder", *details[2][1:21]]
    fields = [
        headers, details[0], details[1][:30], malformed_record,
        [str(len(details) - 1), *([""] * 49)],
    ]
    raw = ("\n".join("\t".join(row) for row in fields) + "\n").encode()
    with pytest.raises(ContractSourceError, match=r"reason=comment_record_start.*line=4.*columns=21") as error:
        contract_export_witness("statuses", raw)
    assert "sensitive-placeholder" not in str(error.value)


@pytest.mark.parametrize("delta", [-1, 1])
def test_native_comment_does_not_accept_an_invalid_row_width(delta):
    headers, details = _native_comment_rows()
    details[1] = details[1][:-1] if delta < 0 else [*details[1], ""]
    rows = [*details, [str(len(details)), *([""] * 49)]]
    raw = ("\n".join("\t".join(row) for row in [headers, *rows]) + "\n").encode()
    with pytest.raises(ContractSourceError, match=r"reason=comment_(record_start|prefix_width)"):
        contract_export_witness("statuses", raw)


@pytest.mark.parametrize(("column", "value"), [(0, "А111АА000"), (16, "Свободен")])
def test_rejoined_native_statuses_still_require_the_exact_filter_and_unique_plates(column, value):
    headers, details = _native_comment_rows()
    details[2][column] = value
    fields = [
        headers, details[0], details[1][:30], ["конец", *details[1][30:]], details[2],
        [str(len(details)), *([""] * 49)],
    ]
    raw = ("\n".join("\t".join(row) for row in fields) + "\n").encode()
    with pytest.raises(ContractSourceError, match="строка статусов 3"):
        contract_export_witness("statuses", raw)


ATTEMPT = "a0000000000040008000000000000001"
OTHER_ATTEMPT = "b0000000000040008000000000000002"


def _direct_witness(kind, raw, *, base="Beta", attempt_id=ATTEMPT):
    return contract_check_source.direct_export_witness(
        kind, raw, base=base, attempt_id=attempt_id,
    )



def _native_reason_statuses(problem=None, *, include_comment=False):
    headers = list(contract_check_source.NATIVE_STATUS_COLUMNS["Alpha"])
    records = []
    for detail in STATUS_ROWS:
        record = [""] * len(headers)
        for column, value in zip(STATUS_COLUMNS, detail, strict=True):
            record[headers.index(column)] = value
        record[21:27] = ["Начало причины", "18.12.2026", "1\u00a0234", "", "2", "3"]
        records.append(record)
    footer = [str(len(records)), *([""] * (len(headers) - 1))]
    start = records[1][:22]
    middle = [["Продолжение причины"], []]
    end = ["Окончание причины", *records[1][22:]]
    closing_comment = []
    next_record = records[2]
    if include_comment:
        end[8] = "Начало комментария"
        closing_comment = ["Окончание комментария", *end[9:]]
        end = end[:9]
    if problem == "missing_suffix":
        end = []
    elif problem == "end_of_file":
        end = next_record = footer = []
    elif problem == "short_suffix":
        end = end[:-1]
    elif problem == "long_suffix":
        end.append("")
    elif problem == "date":
        end[1] = "31.11.2026"
    elif problem == "status_days":
        end[2] = ""
    elif problem == "substatus_days":
        end[4] = "sensitive-placeholder"
    elif problem == "overflow_days":
        end[3] = "sensitive-placeholder"
    elif problem == "new_record":
        end = records[2][:29]
        end[0] = "sensitive-placeholder"
    elif problem == "bad_prefix":
        start[16] = "Свободен"
    elif problem == "different_schema":
        headers[21], headers[20] = headers[20], headers[21]
    elif problem == "misleading_comment_width":
        start.extend([""] * 8)
        end = end[:21]
    elif problem == "unsafe_middle":
        middle = [["sensitive-placeholder", "another-column"]]
    elif problem == "wrong_total":
        footer[0] = "2"
    elif problem == "missing_total":
        footer = []
    elif problem == "duplicate_plate":
        next_record[0] = records[0][0]
    elif problem == "broken_comment":
        closing_comment = closing_comment[:-1]
    lines = [headers, records[0], start, *middle]
    lines.extend(line for line in (end, closing_comment, next_record, footer) if line)
    return ("\r\n".join("\t".join(line) for line in lines) + "\r\n").encode()


@pytest.mark.parametrize("include_comment", [False, True])
def test_direct_alpha_statuses_keep_every_row_with_unquoted_multiline_reason(include_comment):
    raw = _native_reason_statuses(include_comment=include_comment)
    witness = _direct_witness("statuses", raw, base="Alpha")
    expected = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert witness.row_count == witness.expected_count == len(STATUS_ROWS)
    assert witness.ordered_rows_sha256 == expected.ordered_rows_sha256


@pytest.mark.parametrize(("problem", "reason"), [
    ("missing_suffix", "reason_record_start"),
    ("end_of_file", "reason_no_end"),
    ("short_suffix", "reason_suffix_width"),
    ("long_suffix", "reason_suffix_width"),
    ("date", "reason_suffix_fields"),
    ("status_days", "reason_suffix_fields"),
    ("substatus_days", "reason_suffix_fields"),
    ("overflow_days", "reason_suffix_fields"),
    ("new_record", "reason_record_start"),
    ("bad_prefix", "reason_prefix_identity"),
    ("different_schema", "comment_prefix_width"),
    ("misleading_comment_width", "comment_prefix_fields"),
    ("unsafe_middle", "reason_suffix_width"),
    ("wrong_total", "status_total_mismatch_or_not_final"),
    ("missing_total", "status_total_missing"),
    ("duplicate_plate", "status_duplicate"),
    ("broken_comment", "comment_suffix_width"),
])
def test_direct_alpha_rejects_an_unconfirmed_boundary_or_total(problem, reason):
    raw = _native_reason_statuses(problem, include_comment=problem == "broken_comment")
    with pytest.raises(ContractSourceError, match=rf"reason={reason}(?:[,)]|$)") as error:
        _direct_witness("statuses", raw, base="Alpha")
    assert "sensitive-placeholder" not in str(error.value)


def _native_right_statuses(split_column, problem=None):
    headers = contract_check_source.NATIVE_STATUS_COLUMNS["Alpha"]
    records = []
    for detail in STATUS_ROWS:
        record = [""] * len(headers)
        for column, value in zip(STATUS_COLUMNS, detail, strict=True):
            record[headers.index(column)] = value
        record[22:27] = ["18.12.2026", "3", "", "3", ""]
        for index in (36, 40, 45, 46, 48, 49):
            record[index] = "18.12.2026"
        records.append(record)
    record = records[1]
    if problem == "invalid_sts":
        record[36] = "sensitive-placeholder"
    elif problem == "date_in_number":
        record[44] = "18.12.2026"
    elif problem == "bad_date":
        record[49] = "31.11.2026"
    elif problem == "no_date_after_break":
        record[48] = record[49] = ""
    prefix = [*record[:split_column - 1], "Начало поля"]
    suffix = ["sensitive-placeholder", *record[split_column:]]
    extra = []
    if problem == "short":
        suffix.pop()
    elif problem == "truncated_row":
        suffix[0] = records[2][0]
    elif problem == "ambiguous_middle":
        extra.append(["sensitive-placeholder", "another-column"])
    footer = [str(len(records) if problem != "total" else 2), *[""] * 49]
    if problem == "long":
        suffix.append("")
    elif problem == "duplicate":
        records[2][0] = records[0][0]
    fields = [headers, records[0], prefix, *extra, suffix, records[2], footer]
    return ("\n".join("\t".join(row) for row in fields) + "\n").encode()


@pytest.mark.parametrize("column", [31, 32, 39, 40, 43, 45, 48])
def test_native_right_text_break_requires_exact_layout_and_preserves_every_status(column):
    raw = _native_right_statuses(column)
    witness = _direct_witness("statuses", raw, base="Alpha")
    expected = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert witness.row_count == witness.expected_count == len(STATUS_ROWS)
    assert witness.ordered_rows_sha256 == expected.ordered_rows_sha256


@pytest.mark.parametrize(("column", "problem"), [
    (33, None), (47, None), (39, "short"), (31, "long"), (43, "long"), (43, "invalid_sts"),
    (43, "date_in_number"),
    (43, "bad_date"), (48, "no_date_after_break"), (43, "truncated_row"),
    (43, "ambiguous_middle"), (43, "total"), (43, "duplicate"),
])
def test_native_right_break_refuses_unconfirmed_layout_or_missing_rows(column, problem):
    raw = _native_right_statuses(column, problem)
    with pytest.raises(ContractSourceError) as error:
        _direct_witness("statuses", raw, base="Alpha")
    assert "sensitive-placeholder" not in str(error.value)


def test_native_status_boundary_failure_reports_fragment_shapes_without_values():
    raw = _native_right_statuses(43, "short")
    with pytest.raises(ContractSourceError) as error:
        _direct_witness("statuses", raw, base="Alpha")
    assert "prefix_columns=43" in str(error.value)
    assert "previous_fragment=4:7:partial" in str(error.value)
    assert "prior_partial=1" in str(error.value)
    assert "fragment_type=record_start" in str(error.value)
    assert "sensitive-placeholder" not in str(error.value)


def _direct_entries():
    statuses = _tsv(STATUS_COLUMNS, [*STATUS_ROWS, ("3", "", "", "")])
    columns = (*CONTRACT_COLUMNS, "Договор-основание", *(f"Поле {i}" for i in range(6)))
    contracts = _tsv(columns, [
        (*row, "00-01" if row[0] == "00-002" else "", *("" for _ in range(6))) for row in CONTRACT_ROWS
    ], encoding="utf-16")
    return {
        "statuses": (CAPTURED, statuses, _direct_witness("statuses", statuses)),
        "contracts": (
            CAPTURED, contracts,
            _direct_witness("contracts", contracts),
        ),
    }


def _direct_manifest(tmp_path, entries=None, *, observations=None):
    return publish_contract_package(
        tmp_path, base="Beta", now=NOW, observations=observations or [],
        entries=entries if entries is not None else _direct_entries(),
    )


@pytest.mark.parametrize("width", [45, 50])
def test_direct_status_count_handles_native_multiline_comments(width):
    raw = _unquoted_comment_statuses()
    if width == 45:
        # Gamma omits five columns to the left of the comment; the right hand
        # side (including its 20 columns after the comment) is unchanged.
        lines = [line.split("\t") for line in raw.decode().splitlines()]
        raw = ("\r\n".join(
            "\t".join(line[:20] + line[25:] if len(line) in (30, 50) else line) for line in lines
        ) + "\r\n\r\n").encode()
    witness = _direct_witness("statuses", raw)
    assert witness.method == "status_total"
    assert witness.expected_count == witness.row_count == 3
    original = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert witness.ordered_rows_sha256 == original.ordered_rows_sha256


@pytest.mark.parametrize("footer", [None, ("2", "", "", ""), ("3", "", "", "x"), ("3",)])
def test_direct_statuses_require_precise_count_footer(footer):
    with pytest.raises(ContractSourceError, match="statuses"):
        _direct_witness("statuses", _tsv(STATUS_COLUMNS, [*STATUS_ROWS, *([footer] if footer else [])]))


def test_direct_journal_records_actual_rows_without_claiming_an_independent_total():
    proof = _direct_witness("contracts", _tsv(CONTRACT_COLUMNS, CONTRACT_ROWS)).as_proof()
    assert proof["method"] == "journal_export" and proof["row_count"] == 3
    assert proof["expected_count"] is None and proof["count_source"] is None


@pytest.mark.parametrize(("method", "expected_count", "count_source"), [
    ("form_count", 3, "form_count"), ("form_count", None, None),
    ("form_count", 2, "form_count"), ("form_count", 3.0, "form_count"),
    ("form_count", 3, "parsed_rows"), ("journal_export", 3, None),
    ("journal_export", 3, "form_count"), ("journal_export", None, "parsed_rows"),
])
def test_v2_legacy_journal_proof_is_replayed_without_weakening_its_checks(
    tmp_path, method, expected_count, count_source,
):
    path = _direct_manifest(tmp_path)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    exports = manifest["exports"]
    exports["contracts"]["proof"].update(
        method=method, expected_count=expected_count, count_source=count_source,
    )
    run_id = contract_check_source.direct_package_run_id(manifest)
    manifest["run_id"] = exports["statuses"]["run_id"] = exports["contracts"]["run_id"] = run_id
    path.write_text(json.dumps(manifest), encoding="utf-8")
    if method == count_source == "form_count" and type(expected_count) is int and expected_count == 3:
        snapshot = read_contract_snapshot(path, base="Beta", now=NOW, not_before=STARTED)
        assert len(snapshot.contract_rows) == 3
    else:
        with pytest.raises(ContractSourceError, match="contracts"):
            read_contract_snapshot(path, base="Beta", now=NOW, not_before=STARTED)


def test_v2_round_trip_keeps_every_record_parent_and_original_bytes(tmp_path):
    entries = _direct_entries()
    path = _direct_manifest(tmp_path, entries)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    assert manifest["version"] == 2
    assert manifest["deadline_source"] == "journal"
    assert manifest["attempt_id"] == ATTEMPT
    assert path.parent.name == f"run-{manifest['run_id']}"
    snap = read_contract_snapshot(path, base="Beta", now=NOW, not_before=STARTED)
    assert snap.deadline_source == "journal"
    assert len(snap.status_rows) == len(snap.contract_rows) == 3
    assert [row["number"] for row in snap.contract_rows] == ["00-01", "00-002", "00-03"]
    assert snap.contract_rows[1]["parent_contract_number"] == "00-01"
    assert not any(row["card_checked"] for row in snap.contract_rows)
    for kind, (_, raw, witness) in entries.items():
        proof = manifest["exports"][kind]["proof"]
        assert proof["row_count"] == 3
        assert proof["expected_count"] == (3 if kind == "statuses" else None)
        assert proof["base"] == "Beta" and proof["attempt_id"] == ATTEMPT
        assert proof["method"] == witness.method
        assert "at_start" not in proof and "at_end" not in proof
        assert (path.parent / f"{kind}.tsv").read_bytes() == raw
    assert _direct_manifest(tmp_path, dict(reversed(tuple(entries.items())))) == path


@pytest.mark.parametrize("problem", [
    "different_attempt", "different_base", "mixed_method", "cards", "yesterday_msk", "removed_row",
    "changed_non_projected_cell", "changed_optional_parent", "duplicate_status", "tampered_proof",
])
def test_invalid_v2_pairs_cannot_publish(tmp_path, problem):
    entries = _direct_entries()
    stamp, raw, witness = entries["contracts"]
    observations = []
    if problem == "different_attempt":
        witness = replace(witness, attempt_id=OTHER_ATTEMPT)
    elif problem == "different_base":
        witness = replace(witness, base="Gamma")
    elif problem == "mixed_method":
        witness = contract_export_witness("contracts", raw)
    elif problem == "cards":
        observations = [_card()]
    elif problem == "yesterday_msk":
        stamp = datetime(2026, 12, 7, 20, 59, tzinfo=timezone.utc)
    elif problem == "removed_row":
        raw = _tsv(CONTRACT_COLUMNS, (CONTRACT_ROWS[0], CONTRACT_ROWS[2]))
    elif problem == "changed_non_projected_cell":
        raw = raw.decode("utf-16").replace("Поле 0", "Служебное поле").encode("utf-16")
    elif problem == "changed_optional_parent":
        raw = raw.decode("utf-16").replace("\t00-01\t", "\t00-03\t").encode("utf-16")
    elif problem == "tampered_proof":
        witness = replace(witness, ordered_rows_sha256="0" * 64)
    else:
        status_raw = _tsv(STATUS_COLUMNS, [STATUS_ROWS[0], STATUS_ROWS[0], ("2", "", "", "")])
        entries["statuses"] = (CAPTURED, status_raw, _direct_witness("statuses", status_raw))
    entries["contracts"] = (stamp, raw, witness)
    with pytest.raises(ValueError):
        _direct_manifest(tmp_path, entries, observations=observations)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("problem", [
    "forged_run_id", "changed_timestamp", "changed_count_source", "manual_proof", "wrong_day",
    "mixed_version", "added_card", "changed_sha", "unknown_proof_field", "mixed_attempts",
])
def test_v2_reader_revalidates_proof_and_recalculates_run_id(tmp_path, problem):
    path = _direct_manifest(tmp_path)
    manifest = json.loads(path.read_text(encoding="utf-8"))
    status = manifest["exports"]["statuses"]
    contracts = manifest["exports"]["contracts"]
    if problem == "forged_run_id":
        manifest["run_id"] = status["run_id"] = contracts["run_id"] = "1" * 64
    elif problem == "changed_timestamp":
        status["captured_at"] = STARTED.isoformat()
    elif problem == "changed_count_source":
        contracts["proof"]["count_source"] = "parsed_rows"
    elif problem == "manual_proof":
        contracts["proof"] = contract_export_witness("contracts", path.with_name("contracts.tsv").read_bytes()).as_proof()
    elif problem == "wrong_day":
        status["captured_at"] = "2026-12-07T20:59:00+00:00"
    elif problem == "mixed_version":
        manifest["version"] = 1
    elif problem == "added_card":
        manifest["cards"] = [_card()]
    elif problem == "unknown_proof_field":
        status["proof"]["at_end"] = True
    elif problem == "mixed_attempts":
        contracts["proof"]["attempt_id"] = OTHER_ATTEMPT
    else:
        file = path.with_name("contracts.tsv")
        raw = file.read_bytes().decode("utf-16").replace("Поле 0", "Другое поле").encode("utf-16")
        file.write_bytes(raw)
        contracts["sha256"] = hashlib.sha256(raw).hexdigest()
    if problem not in ("forged_run_id", "changed_timestamp"):
        manifest["run_id"] = status["run_id"] = contracts["run_id"] = contract_check_source.direct_package_run_id(
            manifest,
        )
    path.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ContractSourceError):
        read_contract_snapshot(path, base="Beta", now=NOW, not_before=STARTED - timedelta(days=1))


def test_same_export_bytes_but_another_attempt_gets_a_new_run(tmp_path):
    first = _direct_manifest(tmp_path)
    next_entries = {
        kind: (stamp, raw, replace(witness, attempt_id=OTHER_ATTEMPT))
        for kind, (stamp, raw, witness) in _direct_entries().items()
    }
    second = _direct_manifest(tmp_path, next_entries)
    assert first != second and first.is_file() and second.is_file()


def test_direct_pack_preserves_invalid_term_for_local_manual_check(tmp_path):
    entries = _direct_entries()
    first, second, third = CONTRACT_ROWS
    raw = _tsv(CONTRACT_COLUMNS, [(*first[:-1], "31.11.2026"), second, third])
    witness = _direct_witness("contracts", raw)
    entries["contracts"] = (CAPTURED, raw, witness)

    snapshot = read_contract_snapshot(_direct_manifest(tmp_path, entries), base="Beta", now=NOW, not_before=STARTED)
    assert snapshot.contract_rows[0]["ends_on"] == "31.11.2026"
    assert snapshot.contract_rows[1]["ends_on"] == "2026-12-31"


def test_direct_pack_rejects_document_without_exact_timestamp(tmp_path):
    entries = _direct_entries()
    first, second, third = CONTRACT_ROWS
    raw = _tsv(CONTRACT_COLUMNS, [(first[0], "30.11.2026", *first[2:]), second, third])
    witness = _direct_witness("contracts", raw)
    entries["contracts"] = (CAPTURED, raw, witness)
    with pytest.raises(ContractSourceError, match="дата и время"):
        _direct_manifest(tmp_path, entries)


def test_direct_witness_rejects_duplicate_journal_row_without_count():
    first, second, _ = CONTRACT_ROWS
    raw = _tsv(CONTRACT_COLUMNS, [first, second, second])
    with pytest.raises(ContractSourceError, match="повтор"):
        _direct_witness("contracts", raw)


def test_publish_checks_full_pair_before_calling_checkpoint(tmp_path):
    entries = _direct_entries()
    received = []

    def checkpoint(target):
        assert not target.exists()
        received.append(target)
        raise RuntimeError("interrupted before rename")

    with pytest.raises(RuntimeError, match="interrupted"):
        publish_contract_package(
            tmp_path, base="Beta", now=NOW, observations=[], entries=entries, before_publish=checkpoint,
        )
    assert len(received) == 1
    assert not list(tmp_path.iterdir())
    with pytest.raises(ContractSourceError):
        publish_contract_package(
            tmp_path, base="Gamma", now=NOW, observations=[], entries=entries, before_publish=checkpoint,
        )
    assert len(received) == 1
    assert not list(tmp_path.iterdir())
    assert _direct_manifest(tmp_path, entries).parent == received[0]


def test_regular_quoted_multiline_comment_is_still_one_tsv_record():
    headers, details = _native_comment_rows()
    details[1][29] = 'первая строка\n\nстрока с "кавычками" и \t табуляцией'
    raw = _tsv(headers, details)
    expected = contract_export_witness("statuses", _tsv(STATUS_COLUMNS, STATUS_ROWS))
    assert contract_export_witness("statuses", raw) == expected


@pytest.mark.parametrize("problem", [
    "another_start", "isolated_plate", "isolated_count", "count_in_closing_fragment", "missing_end",
    "wrong_start_width", "wrong_end_width", "other_column", "duplicate_comment", "required_after_comment",
    "wrong_total", "no_total",
])
def test_rejects_unconfirmed_unquoted_status_comment_boundaries(problem):
    with pytest.raises(ContractSourceError):
        contract_export_witness("statuses", _unquoted_comment_statuses(problem))


@pytest.mark.parametrize(
    "row",
    [
        ("А111АА000", "Другая колонна", "На линии", ""),
        ("Т333ТТ", "Другая колонна", "На линии", ""),
        ("Т333ТТ000", "Другая колонна", "Свободен", ""),
    ],
)
def test_status_row_pairs_and_exact_status_are_required(tmp_path, row):
    path, manifest = _fixture(tmp_path, status_rows=(STATUS_ROWS[0], row))
    with pytest.raises(ContractSourceError, match="строка статусов 2"):
        _read(path, manifest)


@pytest.mark.parametrize(
    "overrides",
    [
        {"base": "Alpha"},
        {"run_id": "older-run"},
        {"form": "Договоры"},
        {"driver": "Иной Водитель Тестовый"},
        {"plate": "А222АА000"},
        {"starts_on": "02.12.2026"},
        {"document_date": "2026-11-30T09:02:00"},
        {"status": "Расторгнут"},
        {"ends_on": "05.12.2026"},
        {"extension_column": "Создано"},
        {"extension_table_complete": False},
        {"extension_dates": [""]},
        {"captured_at": (CAPTURED - timedelta(seconds=1)).isoformat()},
    ],
)
def test_rejects_mismatched_or_partial_card(tmp_path, overrides):
    path, manifest = _fixture(tmp_path, cards=[_card(**overrides)])
    with pytest.raises(ContractSourceError, match="cards"):
        _read(path, manifest)


def test_rejects_card_if_multiple_register_rows_match(tmp_path):
    path, manifest = _fixture(
        tmp_path, contract_rows=(*CONTRACT_ROWS, CONTRACT_ROWS[0]), cards=[_card()],
    )
    with pytest.raises(ContractSourceError, match="однозначно"):
        _read(path, manifest)


def test_journal_may_already_reflect_the_confirmed_extension(tmp_path):
    changed = (*CONTRACT_ROWS[0][:-1], "14.12.2026")
    path, manifest = _fixture(
        tmp_path, contract_rows=(changed, *CONTRACT_ROWS[1:]),
        cards=[_card(extension_dates=["14.12.2026"])],
    )
    assert _read(path, manifest).contract_rows[0]["extended_to"] == "2026-12-14"


def test_grid_witness_compares_independent_ordered_rows(tmp_path):
    path, manifest = _fixture(tmp_path)
    grid = ContractGridCollector("statuses")
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[:2], at_start=True, at_end=False)
    with pytest.raises(ContractSourceError, match="конец"):
        grid.finish()
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[1:], at_start=False, at_end=True)
    witness = grid.finish()
    manifest["exports"]["statuses"] = contract_export_metadata(
        tmp_path / "statuses.tsv", base="Beta", run_id=RUN_ID,
        kind="statuses", captured_at=CAPTURED, witness=witness,
    )
    assert _read(path, manifest).exports["statuses"]["proof"]["method"] == "grid"
    (tmp_path / "statuses.tsv").write_bytes(_tsv(STATUS_COLUMNS, STATUS_ROWS[::2]))
    with pytest.raises(ContractSourceError, match="полного списка"):
        contract_export_metadata(
            tmp_path / "statuses.tsv", base="Beta", run_id=RUN_ID,
            kind="statuses", captured_at=CAPTURED, witness=witness,
        )


def test_grid_witness_accepts_pages_that_prepend_older_rows(tmp_path):
    grid = ContractGridCollector("statuses")
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[1:], at_start=True, at_end=False)
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[:2], at_start=False, at_end=True)
    witness = grid.finish()

    source = tmp_path / "statuses.tsv"
    source.write_bytes(_tsv(STATUS_COLUMNS, STATUS_ROWS))
    proof = contract_export_metadata(
        source, base="Beta", run_id=RUN_ID, kind="statuses", captured_at=CAPTURED, witness=witness,
    )
    assert proof["proof"]["row_count"] == len(STATUS_ROWS)


def test_grid_rejects_a_change_in_page_direction():
    grid = ContractGridCollector("statuses")
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[1:], at_start=True, at_end=False)
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[:2], at_start=False, at_end=False)
    with pytest.raises(ContractSourceError, match="разрыв"):
        grid.add_page(STATUS_COLUMNS, STATUS_ROWS[1:], at_start=False, at_end=True)


def test_grid_rejects_gap_and_duplicate_page(tmp_path):
    grid = ContractGridCollector("statuses")
    grid.add_page(STATUS_COLUMNS, STATUS_ROWS[:2], at_start=True, at_end=False)
    with pytest.raises(ContractSourceError, match="разрыв"):
        grid.add_page(STATUS_COLUMNS, STATUS_ROWS[2:], at_start=False, at_end=True)
    with pytest.raises(ContractSourceError, match="переход"):
        grid.add_page(STATUS_COLUMNS, STATUS_ROWS[:2], at_start=False, at_end=True)


@pytest.mark.parametrize(("base", "width"), [("Beta", 50), ("Alpha", 50), ("Gamma", 45)])
def test_native_output_requires_all_columns_including_repeated_headings_and_parent(base, width):
    from zakaz.contract_check_source import (
        NATIVE_CONTRACT_COLUMNS,
        NATIVE_STATUS_COLUMNS,
        verify_native_export_columns,
    )

    statuses = NATIVE_STATUS_COLUMNS[base]
    assert len(statuses) == width and len(NATIVE_CONTRACT_COLUMNS) == 14
    for kind, columns, missing in [
        ("statuses", statuses, "Дата выдачи"),
        ("contracts", NATIVE_CONTRACT_COLUMNS, "Договор-основание"),
    ]:
        verify_native_export_columns(kind, _tsv(columns, []), base=base)
        incomplete = list(columns)
        incomplete.remove(missing)
        for partial in (incomplete, [*incomplete, "Чужая колонка"]):
            with pytest.raises(ContractSourceError, match="столбц"):
                verify_native_export_columns(kind, _tsv(partial, []), base=base)
