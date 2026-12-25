import csv
import hashlib
import io
from datetime import datetime, timezone

import pytest

from zakaz.contract_check_source import ContractSourceError
from zakaz.contract_drivers import read_projection
from zakaz.driver_grid import DriverGridAccumulator

ATTEMPT = "a0000000000040008000000000000001"
CAPTURED = datetime(2026, 12, 18, 12, tzinfo=timezone.utc)
HEAD = ("ФИО", "Код", "Условия работы", "Работа с задолженностью → Комментарий")
ROWS = (
    ("  Тестовый Первый  ", "00A", "аренда", "проверено"),
    ("Тестовый Второй", "00B", "", "строка\nвторая строка"),
    ("Тестовый Второй", "00C", "выкуп", ""),
    ("Тестовый Четвёртый", "00D", "", ""),
)


def _collector():
    return DriverGridAccumulator("Alpha", ATTEMPT)


@pytest.mark.parametrize("witness", [ROWS[1:3], (ROWS[0], ROWS[2])])
def test_source_window_can_cross_a_page_seam_but_cannot_skip_a_row(witness):
    collector = _collector()
    collector.add(HEAD, ROWS[:2], 4, at_start=True, at_end=False)
    collector.add(HEAD, ROWS[1:], 4, at_start=False, at_end=True)
    if witness == ROWS[1:3]:
        assert len(collector.finish(CAPTURED, witness=witness).rows) == 4
    else:
        with pytest.raises(ContractSourceError, match="исходное окно"):
            collector.finish(CAPTURED, witness=witness)


def _source_hash(columns, rows):
    output = io.StringIO(newline="")
    csv.writer(output, delimiter="\t", lineterminator="\r\n").writerows((columns, *rows))
    return hashlib.sha256(output.getvalue().encode()).hexdigest()


@pytest.mark.parametrize("count", [None, 4])
def test_collects_confirmed_pages_and_keeps_source_count_and_projections_separate(count):
    collector = _collector()
    collector.add(HEAD, ROWS[:3], count, at_start=True, at_end=False)
    collector.add(HEAD, ROWS[1:], count, at_start=False, at_end=True)
    report = collector.finish(CAPTURED)

    assert (report.base, report.attempt_id, report.captured_at) == ("Alpha", ATTEMPT, CAPTURED)
    assert report.expected_count == count
    assert report.source_sha256 == _source_hash(HEAD, ROWS)
    assert report.rows == (
        ("Тестовый Первый", "аренда", "проверено"),
        ("Тестовый Второй", "", "строка\nвторая строка"),
        ("Тестовый Второй", "выкуп", ""),
        ("Тестовый Четвёртый", "", ""),
    )
    assert read_projection(report.projection()) == report.rows
    assert b"00A" not in report.projection()


@pytest.mark.parametrize("label", ["Ф. И. О.", "Наименование", "Наименование водителя", "Водитель"])
def test_accepts_proven_single_page_and_driver_name_headings(label):
    collector = _collector()
    collector.add((label, *HEAD[1:]), ROWS[:1], 1, at_start=True, at_end=True)
    assert collector.finish(CAPTURED).rows == (("Тестовый Первый", "аренда", "проверено"),)


@pytest.mark.parametrize(("columns", "rows", "count", "start"), [
    ((*HEAD[:3], "Комментарий"), ROWS[:1], 1, True),
    (HEAD[:3], ROWS[:1], 1, True),
    (("ФИО", "Код", "Код", HEAD[3]), ROWS[:1], 1, True),
    (HEAD, (), None, True),
    (HEAD, (HEAD,), None, True),
    (HEAD, (ROWS[0][:-1],), None, True),
    (HEAD, ((" ", *ROWS[0][1:]),), None, True),
    (HEAD, (("Имя", " ", "", ""),), None, True),
    (HEAD, (("Имя", "001", "", "sensitive\x00value"),), None, True),
    (HEAD, (("Имя", "001", "", None),), None, True),
    (HEAD, (ROWS[0], ("Имя", "0 0a", "", "")), None, True),
    (HEAD, ROWS[:1], True, True),
    (HEAD, ROWS[:1], 0, True),
    (HEAD, ROWS[:2], 1, True),
    (HEAD, ROWS[:1], 2, True),
    (HEAD, ROWS[:1], 1, False),
])
def test_refuses_unproven_start_columns_codes_rows_or_total(columns, rows, count, start):
    collector = _collector()
    with pytest.raises(ContractSourceError) as error:
        collector.add(columns, rows, count, at_start=start, at_end=True)
    assert "sensitive" not in str(error.value)
    with pytest.raises(ContractSourceError):
        collector.finish(CAPTURED)


@pytest.mark.parametrize(("columns", "rows", "count", "start"), [
    (HEAD, ROWS[3:], 4, False),  # no overlap
    (HEAD, ROWS[:3], 4, False),  # repeated viewport
    (HEAD, ROWS[2:], 4, True),   # restarted from the beginning
    (HEAD, ROWS[2:], 5, False),   # explicit total changed
    (HEAD, ROWS[2:], None, False), # explicit total disappeared
    (("Водитель", *HEAD[1:]), ROWS[2:], 4, False),
    (HEAD, ((*ROWS[2][:3], "другой комментарий"), ROWS[3]), 4, False),
    (HEAD, (ROWS[2], ROWS[0]), 4, False),  # duplicate outside the seam
])
def test_refuses_wrong_seam_and_cannot_restart_a_failed_attempt(columns, rows, count, start):
    collector = _collector()
    collector.add(HEAD, ROWS[:3], 4, at_start=True, at_end=False)
    with pytest.raises(ContractSourceError):
        collector.add(columns, rows, count, at_start=start, at_end=True)
    with pytest.raises(ContractSourceError):
        collector.add(HEAD, ROWS[2:], 4, at_start=False, at_end=True)


def test_refuses_finish_before_end_even_when_row_count_matches():
    collector = _collector()
    collector.add(HEAD, ROWS, 4, at_start=True, at_end=False)
    with pytest.raises(ContractSourceError):
        collector.finish(CAPTURED)


def test_refuses_add_after_end_and_repeat_finish():
    collector = _collector()
    collector.add(HEAD, ROWS, None, at_start=True, at_end=True)
    collector.finish(CAPTURED)
    with pytest.raises(ContractSourceError):
        collector.finish(CAPTURED)
    with pytest.raises(ContractSourceError):
        collector.add(HEAD, ROWS, None, at_start=True, at_end=True)


def test_refuses_naive_time_and_invalid_source_identity():
    with pytest.raises(ContractSourceError):
        DriverGridAccumulator("other", ATTEMPT)
    with pytest.raises(ContractSourceError):
        DriverGridAccumulator("Alpha", "not-an-attempt")
    collector = _collector()
    collector.add(HEAD, ROWS, None, at_start=True, at_end=True)
    with pytest.raises(ContractSourceError):
        collector.finish(CAPTURED.replace(tzinfo=None))
