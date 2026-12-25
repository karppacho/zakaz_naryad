import logging
from datetime import timezone

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import CONTRACT_COLUMNS, ContractSourceError

DISTINCT_ROWS = tuple(
    (f"SYNTHETIC-{index}", "01.01.2020", "Активен", f"ТС-{index}", f"Водитель-{index}",
     "01.01.2020", "02.01.2020")
    for index in range(1, 6)
)


ROWS = (*DISTINCT_ROWS[:2], DISTINCT_ROWS[1], *DISTINCT_ROWS[2:])


def export(rows):
    return "\n".join("\t".join(row) for row in (CONTRACT_COLUMNS, *rows)).encode("utf-8")


@pytest.fixture
def grid():
    collector = browser.ContractGridCollector("contracts")
    collector.add_page(CONTRACT_COLUMNS, ROWS, at_start=True, at_end=True)
    return collector.finish()


@pytest.mark.parametrize(
    ("text_rows", "expected_checks"),
    [
        pytest.param((*ROWS[:2], *ROWS[3:]), (True, True, False, False), id="different-count"),
        pytest.param((ROWS[1], *ROWS[1:]), (False, True, False, False), id="different-first"),
        pytest.param((*ROWS[:-1], ROWS[-2]), (True, False, False, False), id="different-last"),
        pytest.param((ROWS[0], ROWS[3], ROWS[2], ROWS[1], *ROWS[4:]), (True, True, False, True), id="middle-reordered"),
        pytest.param((*ROWS[:3], ("DIFFERENT", *ROWS[3][1:]), *ROWS[4:]), (True, True, False, False), id="middle-content-changed"),
        pytest.param((*ROWS[:2], ROWS[3], *ROWS[3:]), (True, True, False, False), id="multiplicity-changed"),
    ],
)
def test_mismatched_export_logs_only_counts_and_matches(grid, text_rows, expected_checks, caplog):
    caplog.set_level(logging.INFO, logger=browser.__name__)
    with pytest.raises(ContractSourceError, match="^contracts: текстовая выгрузка расходится с полным списком 1С$"):
        browser._matched_export("contracts", export(text_rows), grid)

    first_match, last_match, ordered_match, same_rows = expected_checks
    assert [record.getMessage() for record in caplog.records if record.name == browser.__name__] == [
        f"Contract pilot: contracts export does not match grid (text_rows={len(text_rows)}, "
        f"grid_rows={len(ROWS)}, first_match={first_match}, last_match={last_match}, ordered_match={ordered_match}, "
        f"same_rows={same_rows})"
    ]


def test_identical_export_preserves_original_content_and_grid_proof(grid, caplog):
    caplog.set_level(logging.INFO, logger=browser.__name__)
    raw = export(ROWS)

    captured = browser._matched_export("contracts", raw, grid)

    assert captured.raw == raw
    assert captured.witness is grid
    assert captured.captured_at.tzinfo is timezone.utc
    assert captured.witness.as_proof().keys() == {
        "row_count", "first_row_sha256", "last_row_sha256", "ordered_rows_sha256",
        "method", "at_start", "at_end",
    }
    assert not [record for record in caplog.records if record.name == browser.__name__]
