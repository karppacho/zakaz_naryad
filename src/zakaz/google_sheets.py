"""Publish the repair register to a dedicated, application-owned Google Sheets tab."""

import asyncio
import json
import math
import re
import secrets
from datetime import date
from decimal import Decimal
from pathlib import Path

import aiohttp

_HEADERS = ("Дата", "Гос номер", "Марка/модель", "Причина обращения", "Сумма ремонта итого")
_TITLE = "Ремонты 1С"
_REGISTER_METADATA_TAG = "zakaz.repairs.v1.rows"
_METADATA_TAG = "zakaz.repairs.v2.rows"
_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_TOKEN_URI = "https://oauth2.googleapis.com/token"
_EPOCH = date(1899, 12, 30)
_META_FIELDS = ("sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)),"
                "developerMetadata(metadataId,metadataKey,metadataValue,visibility,location(sheetId)))")

RepairRow = tuple[date | None, str, str, str, Decimal | None]


class SheetsPublishError(RuntimeError):
    """The published sheet could not be safely refreshed."""

    def __init__(self, message: str, *, status: int | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


def _access_token(path: Path) -> str:
    try:
        from google.auth.transport.requests import Request
        from google.oauth2.service_account import Credentials
        from requests import Session
    except ImportError:
        raise SheetsPublishError("Установите дополнительный пакет zakaz[sheets].") from None
    try:
        info = json.loads(path.read_text(encoding="utf-8-sig"))
        if info["type"] != "service_account" or info["token_uri"] != _TOKEN_URI:
            raise ValueError("Unexpected credentials type or token endpoint")
        credentials = Credentials.from_service_account_info(info, scopes=[_SCOPE])
        with Session() as session:
            request = Request(session=session)

            def bounded_request(*args, **kwargs):
                return request(*args, **(kwargs | {"timeout": 20}))

            credentials.refresh(bounded_request)
        if not credentials.token:
            raise ValueError("Empty Google access token")
        return credentials.token
    except Exception:
        raise SheetsPublishError("Не удалось авторизовать сервисный аккаунт Google Sheets.") from None


def _text(value: str) -> dict:
    return {"userEnteredValue": {"stringValue": value}} if value else {}


def _number(value: int | Decimal) -> dict:
    number = float(value)
    if not math.isfinite(number):
        raise SheetsPublishError("В выгрузке найдено недопустимое числовое значение.")
    return {"userEnteredValue": {"numberValue": number}}


def _sheet_rows(rows: tuple[RepairRow, ...]) -> list[dict]:
    cells = [{"values": [_text(value) for value in _HEADERS]}]
    for day, plate, model, reason, total in rows:
        # A date before the spreadsheet epoch keeps its source spelling as text.
        date_cell = {}
        if day is not None:
            date_cell = (_number((day - _EPOCH).days) if day >= _EPOCH
                         else _text(day.strftime("%d.%m.") + f"{day.year:04d}"))
        cells.append({"values": [date_cell, _text(plate), _text(model), _text(reason),
                                 _number(total) if total is not None else {}]})
    return cells


def _owner_for(sheet: dict) -> dict | None:
    markers = [entry for entry in sheet.get("developerMetadata", ())
               if entry["metadataKey"] in (_REGISTER_METADATA_TAG, _METADATA_TAG)]
    if len(markers) > 1:
        raise SheetsPublishError("У вкладки Google Sheets несколько меток выгрузки.")
    if not markers:
        return None
    owner, = markers
    if (owner["visibility"] != "PROJECT" or owner["location"].get("sheetId") != sheet["properties"]["sheetId"]
            or not re.fullmatch(r"[1-9][0-9]{0,7}", owner["metadataValue"])):
        raise SheetsPublishError("У вкладки Google Sheets повреждена метка выгрузки.")
    return owner


def _sheet_requests(sheets: list[dict], cells: list[dict]) -> tuple[list[dict], bool]:
    by_title = next((sheet for sheet in sheets if sheet["properties"]["title"] == _TITLE), None)
    owned = [(sheet, owner) for sheet in sheets if (owner := _owner_for(sheet)) is not None]
    if (by_title is not None and (len(owned) != 1 or owned[0][0] is not by_title)) or (
        by_title is None and owned
    ):
        raise SheetsPublishError("Не удалось подтвердить отдельную вкладку «Ремонты 1С» для выгрузки.")

    count = len(cells)
    requests = []
    if by_title is None:
        sheet_ids = {sheet["properties"]["sheetId"] for sheet in sheets}
        sheet_id = secrets.randbelow(2**31 - 1) + 1
        while sheet_id in sheet_ids:
            sheet_id = secrets.randbelow(2**31 - 1) + 1
        requests.extend((
            {"addSheet": {"properties": {"sheetId": sheet_id, "title": _TITLE,
                                         "gridProperties": {"rowCount": max(2, count), "columnCount": len(_HEADERS),
                                                            "frozenRowCount": 1}}}},
            {"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": _METADATA_TAG, "metadataValue": str(count),
                "location": {"sheetId": sheet_id}, "visibility": "PROJECT",
            }}},
        ))
        update_through = count
    else:
        sheet, owner = owned[0]
        sheet_id = sheet["properties"]["sheetId"]
        size = sheet["properties"]["gridProperties"]
        update_through = max(count, min(int(owner["metadataValue"]), size["rowCount"]))
        for dimension, more in (("ROWS", count - size["rowCount"]),
                                ("COLUMNS", len(_HEADERS) - size["columnCount"])):
            if more > 0:
                requests.append({"appendDimension": {"sheetId": sheet_id, "dimension": dimension, "length": more}})
        requests.append({"updateDeveloperMetadata": {
            "dataFilters": [{"developerMetadataLookup": {"metadataId": owner["metadataId"]}}],
            # Migrate the existing register in the same batch as its first
            # combined report. Older clients then reject the occupied tab.
            "developerMetadata": {"metadataKey": _METADATA_TAG, "metadataValue": str(count)},
            "fields": "metadataKey,metadataValue",
        }})
    requests.append({"updateCells": {
        "range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": update_through,
                  "startColumnIndex": 0, "endColumnIndex": len(_HEADERS)},
        "rows": cells, "fields": "userEnteredValue",
    }})
    if count > 1:
        requests.append({"repeatCell": {
            "range": {"sheetId": sheet_id, "startRowIndex": 1, "endRowIndex": count,
                      "startColumnIndex": 0, "endColumnIndex": 1},
            "cell": {"userEnteredFormat": {"numberFormat": {"type": "DATE", "pattern": "dd.mm.yyyy"}}},
            "fields": "userEnteredFormat.numberFormat",
        }})
    return requests, by_title is None


class SheetsPublisher:
    def __init__(self, spreadsheet_id: str, credentials_path: Path):
        if not re.fullmatch(r"[A-Za-z0-9_-]{20,128}", spreadsheet_id):
            raise ValueError("Некорректный идентификатор Google-таблицы.")
        self.spreadsheet_id = spreadsheet_id
        self.url = f"https://sheets.googleapis.com/v4/spreadsheets/{spreadsheet_id}"
        self.credentials_path = credentials_path
        self._lock = asyncio.Lock()

    async def verify_rows(self, rows: tuple[RepairRow, ...]) -> int:
        """Read literal cells, including blanks, amounts and dates, in the managed A:E range."""
        expected = _sheet_rows(rows)
        token = await asyncio.to_thread(_access_token, self.credentials_path)
        params = {"ranges": f"'{_TITLE}'!A:E", "fields": (
            "sheets(properties(sheetId,title),developerMetadata(metadataKey,metadataValue,visibility,location(sheetId)),"
            "data(startRow,startColumn,rowData(values(userEnteredValue))))"
        )}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=180)) as session:
            payload = await self._request(session, "GET", self.url, params=params,
                                          headers={"Authorization": f"Bearer {token}"})
        sheets = payload.get("sheets", [])
        if len(sheets) != 1 or sheets[0]["properties"]["title"] != _TITLE:
            raise SheetsPublishError("Не удалось проверить вкладку с ремонтами.")
        sheet = sheets[0]
        owner = _owner_for(sheet)
        if not owner or int(owner["metadataValue"]) != len(expected):
            raise SheetsPublishError("Количество строк отчёта отличается от опубликованного.")
        grids = sheet.get("data", [])
        if len(grids) != 1 or grids[0].get("startRow", 0) or grids[0].get("startColumn", 0):
            raise SheetsPublishError("Не удалось прочитать весь диапазон отчёта.")
        actual = grids[0].get("rowData", [])
        for index in range(max(len(expected), len(actual))):
            cells = actual[index].get("values", []) if index < len(actual) else []
            wanted = expected[index]["values"] if index < len(expected) else []
            for column in range(len(_HEADERS)):
                value = cells[column].get("userEnteredValue") if column < len(cells) else None
                target = wanted[column].get("userEnteredValue") if column < len(wanted) else None
                if value != target:
                    raise SheetsPublishError(f"Строка {index + 1}, столбец {column + 1}: значение в отчёте отличается.")
        return int(sheet["properties"]["sheetId"])

    async def publish(self, rows: tuple[RepairRow, ...]) -> None:
        """Replace the owned range and its recorded length in one atomic API batch."""
        async with self._lock:
            token = await asyncio.to_thread(_access_token, self.credentials_path)
            cells = _sheet_rows(rows)
            # A large initial mirror uses one atomic batch. Google may process
            # a write for up to 180 seconds before responding.
            async with aiohttp.ClientSession(
                headers={"Authorization": f"Bearer {token}"},
                timeout=aiohttp.ClientTimeout(total=195, connect=15),
                json_serialize=lambda body: json.dumps(body, ensure_ascii=False, separators=(",", ":")),
            ) as session:
                for attempt in range(3):
                    creating = False
                    try:
                        metadata = await self._request(session, "GET", self.url, params={"fields": _META_FIELDS})
                        requests, creating = _sheet_requests(metadata.get("sheets", []), cells)
                        await self._request(session, "POST", self.url + ":batchUpdate", json={"requests": requests})
                        return
                    except SheetsPublishError as exc:
                        # A timeout can arrive after the batch committed. Re-read
                        # the tab's owner and extent before the next attempt.
                        if attempt == 2 or not (exc.retryable or (creating and exc.status == 400 and attempt == 0)):
                            raise
                        await asyncio.sleep(2**attempt)

    @staticmethod
    async def _request(session, method: str, url: str, **kwargs) -> dict:
        try:
            async with session.request(method, url, allow_redirects=False, **kwargs) as response:
                if response.status in (401, 403, 404):
                    raise SheetsPublishError(
                        "Google Sheets не подтвердил доступ. Проверьте права сервисного аккаунта и Sheets API.",
                        status=response.status,
                    )
                if response.status != 200:
                    raise SheetsPublishError(
                        f"Google Sheets вернул HTTP {response.status}.", status=response.status,
                        retryable=response.status == 429 or response.status >= 500,
                    )
                return await response.json() if method == "GET" else {}
        except (aiohttp.ClientError, TimeoutError, ValueError):
            raise SheetsPublishError("Связь с Google Sheets прервалась.", retryable=True) from None
