from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from zakaz import google_sheets as sheets

_DOCUMENT_ID = "SAMPLE_spreadsheet_id_123"
_ROW = (date(2026, 11, 19), "А123АВ000", "EXEED LX", "=1+1", Decimal("62000.10"))


def _owned(*, title=sheets._TITLE, actual=5, written=4, columns=5):
    return {"properties": {"title": title, "sheetId": 41,
                           "gridProperties": {"rowCount": actual, "columnCount": columns}},
            "developerMetadata": [{"metadataId": 19, "metadataKey": sheets._METADATA_TAG, "visibility": "PROJECT",
                                   "metadataValue": str(written), "location": {"sheetId": 41}}]}


@pytest.fixture
def publisher(monkeypatch):
    monkeypatch.setattr(sheets, "_access_token", lambda _: "synthetic-token")
    return sheets.SheetsPublisher(_DOCUMENT_ID, Path("synthetic-key.json"))


def test_cells_store_text_as_literal_and_keep_blank_distinct_from_zero():
    rows = sheets._sheet_rows((_ROW, (date(120, 1, 2), "А123АВ000", "", "", None),
                              (date(2026, 11, 19), "А123АВ000", "", "", Decimal(0))))
    assert len(rows[0]["values"]) == 5
    assert rows[1]["values"][3] == {"userEnteredValue": {"stringValue": "=1+1"}}
    assert rows[1]["values"][4] == {"userEnteredValue": {"numberValue": 62000.10}}
    assert rows[2]["values"][0] == {"userEnteredValue": {"stringValue": "02.01.0120"}}
    assert all(not cell for cell in rows[2]["values"][2:])
    assert rows[3]["values"][4] == {"userEnteredValue": {"numberValue": 0}}


def test_owned_write_clears_only_old_export_extent_and_does_not_change_columns_after_e():
    requests, creating = sheets._sheet_requests([_owned(actual=12, written=5, columns=26)], sheets._sheet_rows((_ROW,)))
    assert not creating
    values = next(req["updateCells"] for req in requests if "updateCells" in req)
    assert values["range"] == {"sheetId": 41, "startRowIndex": 0, "endRowIndex": 5,
                               "startColumnIndex": 0, "endColumnIndex": 5}
    assert values["fields"] == "userEnteredValue"
    assert len(values["rows"]) == 2
    assert requests[0]["updateDeveloperMetadata"]["developerMetadata"]["metadataValue"] == "2"


async def test_retry_after_commit_verifies_new_sheet_and_replaces_same_cells(publisher, monkeypatch):
    owned = _owned(actual=2, written=2)
    # The first POST writes but its response is lost. The retry must get fresh
    # metadata and replace the same numeric and literal cell values.
    calls = AsyncMock(side_effect=[{"sheets": []}, sheets.SheetsPublishError("timeout", retryable=True),
                                   {"sheets": [owned]}, {}])
    monkeypatch.setattr(publisher, "_request", calls)
    pause = AsyncMock()
    monkeypatch.setattr(sheets.asyncio, "sleep", pause)
    await publisher.publish((_ROW,))
    assert [c.args[1] for c in calls.await_args_list] == ["GET", "POST", "GET", "POST"]
    first, second = (calls.await_args_list[i].kwargs["json"]["requests"] for i in (1, 3))
    assert list(first[0]) == ["addSheet"]
    assert any("createDeveloperMetadata" in req for req in first)
    assert not any("addSheet" in req for req in second)
    assert second[1]["updateCells"]["rows"][1]["values"][-1] == {"userEnteredValue": {"numberValue": 62000.10}}
    pause.assert_awaited_once_with(1)


@pytest.mark.parametrize("tab", [
    {"properties": {"title": sheets._TITLE, "sheetId": 0}},
    _owned(title="Изменённое имя"),
])
async def test_tab_with_matching_title_only_or_matching_owner_only_is_left_alone(publisher, monkeypatch, tab):
    calls = AsyncMock(return_value={"sheets": [tab]})
    monkeypatch.setattr(publisher, "_request", calls)
    with pytest.raises(sheets.SheetsPublishError, match="отдельную вкладку"):
        await publisher.publish((_ROW,))
    assert calls.await_count == 1 and calls.await_args.args[1] == "GET"


def test_atomic_growth_and_formatting():
    requests, creating = sheets._sheet_requests([_owned(written=2, actual=2, columns=4)],
                                                sheets._sheet_rows((_ROW, _ROW)))
    assert not creating
    assert requests[0]["appendDimension"] == {"sheetId": 41, "dimension": "ROWS", "length": 1}
    assert requests[1]["appendDimension"] == {"sheetId": 41, "dimension": "COLUMNS", "length": 1}
    assert requests[-1]["repeatCell"]["cell"]["userEnteredFormat"]["numberFormat"] == {
        "type": "DATE", "pattern": "dd.mm.yyyy",
    }


def test_upgrade_keeps_the_sheet_id_and_retires_the_register_only_marker():
    existing = _owned(actual=2, written=2)
    existing["developerMetadata"][0]["metadataKey"] = sheets._REGISTER_METADATA_TAG
    requests, creating = sheets._sheet_requests([existing], sheets._sheet_rows(((None, "", "", "На сверку", None),)))
    assert not creating and not any("addSheet" in req for req in requests)
    marker = requests[0]["updateDeveloperMetadata"]
    assert marker["developerMetadata"] == {"metadataKey": sheets._METADATA_TAG, "metadataValue": "2"}
    assert marker["fields"] == "metadataKey,metadataValue"
    grid = requests[1]["updateCells"]
    assert grid["range"]["sheetId"] == 41
    assert grid["rows"][1]["values"] == [{}, {}, {}, sheets._text("На сверку"), {}]


@pytest.mark.parametrize("wrong", ["formula", "extra_row", "zero_instead_of_blank", None])
async def test_verify_reads_literal_values_and_full_extent(publisher, monkeypatch, wrong):
    data = (_ROW, (None, "", "", "На сверку", None))
    remote = _owned(actual=8, written=3)
    grid = sheets._sheet_rows(data)
    remote["data"] = [{"rowData": grid}]
    if wrong == "formula":
        grid[1]["values"][3] = {"userEnteredValue": {"formulaValue": "=1+1"}}
    if wrong == "extra_row":
        grid.append({"values": [sheets._text("добавлено пользователем")]})
    if wrong == "zero_instead_of_blank":
        grid[2]["values"][4] = sheets._number(0)
    calls = AsyncMock(return_value={"sheets": [remote]})
    monkeypatch.setattr(publisher, "_request", calls)
    if wrong:
        with pytest.raises(sheets.SheetsPublishError, match="значение"):
            await publisher.verify_rows(data)
    else:
        assert await publisher.verify_rows(data) == 41
    assert calls.await_count == 1 and calls.await_args.args[1] == "GET"
