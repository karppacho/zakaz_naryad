"""Atomic local copies of catalogue lists."""

import asyncio
import csv
import hashlib
import io
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import count
from pathlib import Path
from typing import Literal

import xlrd
from pydantic import TypeAdapter
from sqlalchemy import delete, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.catalog import CatalogItem, CatalogSnapshot, load_optional_catalog
from zakaz.one_c_search import OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.storage import OneCCatalogItemRow, OneCCatalogRow

CatalogKind = Literal["materials", "works"]


@dataclass(frozen=True)
class StoredCatalog:
    snapshot: CatalogSnapshot
    complete: bool
    origin: str = "list"


@dataclass(frozen=True)
class CatalogStatus:
    source_sha256: str
    count: int
    complete: bool
    imported_at: datetime
    origin: str


def _status(row: OneCCatalogRow) -> CatalogStatus:
    timestamp = row.imported_at
    if timestamp.tzinfo is None:  # SQLite stores UTC without its timezone.
        timestamp = timestamp.replace(tzinfo=UTC)
    return CatalogStatus(row.source_sha256, row.item_count, row.complete, timestamp, row.origin)


def _json_sha256(data: object) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


async def _lock_catalog_for_import(
    session: AsyncSession, kind: CatalogKind, status: CatalogStatus, content_sha256: str,
) -> tuple[OneCCatalogRow, bool]:
    # Inserting first also serializes concurrent first imports on both supported databases.
    statement = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    inserted = (await session.execute(statement(OneCCatalogRow).values(
        kind=kind, origin=status.origin, source_sha256=status.source_sha256, content_sha256=content_sha256,
        item_count=status.count, imported_at=status.imported_at, complete=status.complete,
    ).on_conflict_do_nothing(index_elements=["kind"]).returning(OneCCatalogRow.kind))).scalar_one_or_none()
    row = (await session.scalars(select(OneCCatalogRow).where(OneCCatalogRow.kind == kind)
                                 .with_for_update())).one()
    return row, inserted is not None


async def _replace_items(session: AsyncSession, kind: CatalogKind, items: list[CatalogItem]) -> None:
    await session.execute(delete(OneCCatalogItemRow).where(OneCCatalogItemRow.kind == kind))
    await session.execute(insert(OneCCatalogItemRow), [
        dict(kind=kind, ordinal=i, local_id=item.id, name=item.name, code=item.code, article=item.article)
        for i, item in enumerate(items)])


async def read_catalog(session: AsyncSession, kind: CatalogKind) -> StoredCatalog | None:
    # One SELECT also gives readers a coherent list while an import commits.
    stmt = (select(OneCCatalogRow, OneCCatalogItemRow)
            .join(OneCCatalogItemRow, OneCCatalogRow.kind == OneCCatalogItemRow.kind)
            .where(OneCCatalogRow.kind == kind).order_by(OneCCatalogItemRow.ordinal)
            .execution_options(populate_existing=True))
    rows = (await session.execute(stmt)).all()
    if not rows:
        return None
    status = _status(rows[0][0])
    if len(rows) != status.count:
        raise ValueError("Количество строк в справочнике не совпало с проверенной выгрузкой.")
    items = [CatalogItem(id=row.local_id, name=row.name, code=row.code, article=row.article) for _, row in rows]
    return StoredCatalog(CatalogSnapshot(source_sha256=status.source_sha256,
                                        imported_at=status.imported_at, items=items), status.complete, status.origin)


async def read_material_source(session: AsyncSession, legacy_file: Path, *, strict=False) -> StoredCatalog | None:
    stored = await read_catalog(session, "materials")
    if stored is not None:
        return stored
    snapshot = await asyncio.to_thread(load_optional_catalog, legacy_file, strict=strict)
    return StoredCatalog(snapshot, complete=False) if snapshot else None


def _cell_text(value) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def load_catalog_export(path: Path, kind: CatalogKind) -> CatalogSnapshot:
    """Read the saved 1C list (.xls or UTF-8 CSV) or the bot's material JSON snapshot."""
    if kind not in {"materials", "works"}:
        raise ValueError("Справочник должен быть materials или works.")
    raw = path.read_bytes()
    extension = path.suffix.casefold()
    if extension == ".json" and kind == "materials":
        return CatalogSnapshot.model_validate_json(raw)
    if extension == ".xls":
        try:
            book = xlrd.open_workbook(file_contents=raw, on_demand=True)
        except xlrd.XLRDError as exc:
            raise ValueError("Не удалось прочитать файл XLS. Сохраните таблицу в формате Excel 97–2003.") from exc
        try:
            if book.nsheets != 1:
                raise ValueError("Для загрузки нужен один лист справочника.")
            sheet = book.sheet_by_index(0)
            rows = [sheet.row_values(i) for i in range(sheet.nrows)]
        finally:
            book.release_resources()
    elif extension == ".csv":
        table = raw.decode("utf-8-sig")
        try:
            delimiter = csv.Sniffer().sniff(table.splitlines()[0], delimiters=";,\t").delimiter
        except (csv.Error, IndexError):
            delimiter = ","
        rows = list(csv.reader(io.StringIO(table, newline=""), delimiter=delimiter, strict=True))
    else:
        raise ValueError("Нужен XLS или CSV (UTF-8). Для материалов подходит также JSON-снимок бота.")
    if not rows:
        raise ValueError("Выгрузка справочника пуста.")
    headers = [_cell_text(v) for v in rows[0]]
    with_service_flag = len(headers) == 4 and set(headers) == {"Наименование", "Код", "Артикул", "Услуга"}
    if with_service_flag:
        valid = True
    elif kind == "materials":
        valid = len(headers) == 3 and set(headers) == {"Наименование", "Код", "Артикул"}
    else:
        valid = headers in (["Наименование"], ["Наименование", "Код"], ["Код", "Наименование"])
    if not valid:
        raise ValueError("Проверьте колонки списка: для материалов Наименование, Код, Артикул; "
                         "для авторабот Наименование и при наличии Код.")
    digest = hashlib.sha256(raw).hexdigest()
    items = []
    for index, values in enumerate(rows[1:], 1):
        # Existing material aliases were confirmed against import_catalog's XLS representation.
        fields = ([str(v).strip() for v in values] if kind == "materials" and extension == ".xls"
                  else [_cell_text(v) for v in values])
        if not any(fields):
            continue
        if len(fields) != len(headers):
            raise ValueError(f"Не совпадает число колонок в строке {index + 1}.")
        row = dict(zip(headers, fields, strict=True))
        if not row["Наименование"]:
            raise ValueError(f"Нет наименования в строке {index + 1}.")
        if with_service_flag:
            expected = {"да", "1", "true"} if kind == "works" else {"нет", "0", "false"}
            if row["Услуга"].casefold() not in expected:
                raise ValueError(f"Признак услуги в строке {index + 1} не соответствует типу справочника.")
        items.append(CatalogItem(id=f"{digest[:12]}:{index}", name=row["Наименование"],
                                 code=row.get("Код", ""), article=row.get("Артикул", "")))
    return CatalogSnapshot(source_sha256=digest, items=items)


def work_hints_from_history(source_db: Path) -> tuple[CatalogSnapshot, int]:
    """Collect individually observed names from identified orders; an order can have unseen rows."""
    names = set()
    contributing_documents = 0
    candidate = TypeAdapter(OrderCandidate)
    uri = source_db.resolve(strict=True).as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as connection:
        connection.execute("PRAGMA query_only = ON")
        for summary, payload in connection.execute(
                "SELECT summary, snapshot FROM fleet_orders WHERE snapshot IS NOT NULL"):
            order = candidate.validate_json(summary)
            snapshot = OneCSnapshot.model_validate_json(payload)
            if not snapshot.source_identity_verified or not order.matches_snapshot(snapshot):
                continue
            if "works.row_count_mismatch" in snapshot.issues or "works.truncated" in snapshot.issues:
                continue
            observed = {row.name.strip() for index, row in enumerate(snapshot.works)
                        if row.name and row.name.strip() and f"works.{index}.truncated" not in snapshot.issues}
            if observed:
                names.update(observed)
                contributing_documents += 1
    labels = sorted(names)
    encoded = json.dumps(["archive-work-hints", labels], ensure_ascii=False).encode()
    digest = hashlib.sha256(encoded).hexdigest()
    return CatalogSnapshot(source_sha256=digest, items=[
        CatalogItem(id=f"{digest[:12]}:{i}", name=name) for i, name in enumerate(labels, 1)
    ]), contributing_documents


class CatalogStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def status(self, kind: CatalogKind) -> CatalogStatus | None:
        async with self.sessions() as session:
            row = await session.get(OneCCatalogRow, kind)
            return _status(row) if row else None

    async def _snapshot(self, kind: CatalogKind) -> CatalogSnapshot | None:
        async with self.sessions() as session:
            result = await read_catalog(session, kind)
            return result.snapshot if result else None

    async def works(self) -> CatalogSnapshot | None:
        return await self._snapshot("works")

    async def materials(self) -> CatalogSnapshot | None:
        return await self._snapshot("materials")

    async def replace(self, kind: CatalogKind, snapshot: CatalogSnapshot, *,
                      expected_count: int | None = None,
                      origin: Literal["list", "history"] = "list") -> CatalogStatus:
        """An independent row count from the unfiltered 1C list verifies completeness."""
        if kind not in {"materials", "works"} or not re.fullmatch(r"[0-9a-f]{64}", snapshot.source_sha256):
            raise ValueError("Не удалось определить справочник или версию исходной выгрузки.")
        if origin not in {"list", "history"} or origin == "history" and (kind != "works" or expected_count is not None):
            raise ValueError("Названия работ из истории можно загрузить только как неполные подсказки.")
        count = len(snapshot.items)
        if not count or expected_count is not None and expected_count != count:
            raise ValueError(f"В выгрузке {count} строк. Проверьте количество элементов списка в 1С.")
        if any(not item.name.strip() or not item.id.strip() or len(item.id) > 100 for item in snapshot.items):
            raise ValueError("У каждой строки должны быть название и локальный ID длиной до 100 символов.")
        if len({item.id for item in snapshot.items}) != count:
            raise ValueError("В выгрузке повторяются локальные ID строк.")
        checksum = _json_sha256([item.model_dump() for item in snapshot.items])
        stamp = snapshot.imported_at
        if stamp.tzinfo is None:
            raise ValueError("У даты снимка нет часового пояса.")
        stamp = stamp.astimezone(UTC)
        complete = expected_count is not None
        async with self.sessions.begin() as session:
            row, new = await _lock_catalog_for_import(
                session, kind, CatalogStatus(snapshot.source_sha256, count, complete, stamp, origin), checksum,
            )
            if not new and row.source_sha256 == snapshot.source_sha256:
                if row.content_sha256 != checksum or row.origin != origin:
                    raise ValueError("Содержимое строк изменилось при прежнем идентификаторе выгрузки.")
                row.complete = row.complete or complete
                return _status(row)
            if not new and row.complete and not complete:
                raise ValueError("Для замены проверенного справочника сверяйте число элементов с полным списком 1С.")
            if not new and row.origin == "list" and origin == "history":
                raise ValueError("Исторические подсказки не могут заменить выгрузку справочника 1С.")
            row.source_sha256, row.content_sha256 = snapshot.source_sha256, checksum
            row.item_count, row.imported_at, row.complete, row.origin = count, stamp, complete, origin
            await _replace_items(session, kind, snapshot.items)
            return _status(row)

    async def replace_verified_list(
        self, kind: CatalogKind, rows: tuple[tuple[str, str, str], ...], *,
        expected_count: int, started_at: datetime,
    ) -> CatalogStatus:
        """Store a complete Alpha list; an older read must not overwrite a newer one."""
        if kind not in ("materials", "works") or not isinstance(rows, tuple):
            raise ValueError("Нужен список строк справочника материалов или работ.")
        if type(expected_count) is not int or expected_count <= 0 or len(rows) != expected_count:
            raise ValueError("Количество строк выгрузки не совпало с числом элементов списка 1С.")
        for entry in rows:
            if (not isinstance(entry, tuple) or len(entry) != 3
                    or not all(isinstance(value, str) and "\x00" not in value for value in entry)
                    or not entry[0].strip()):
                raise ValueError("В строке справочника нужны текстовые наименование, код и артикул.")
        if not isinstance(started_at, datetime) or started_at.utcoffset() is None:
            raise ValueError("У даты начала выгрузки нет часового пояса.")
        stamp = started_at.astimezone(UTC)
        current_counts = Counter(rows)
        async with self.sessions.begin() as session:
            row, new = await _lock_catalog_for_import(
                session, kind, CatalogStatus("", expected_count, True, stamp, "list"), "",
            )
            if not new and _status(row).imported_at >= stamp:
                return _status(row)

            previous = (await session.execute(
                select(OneCCatalogItemRow.name, OneCCatalogItemRow.code,
                       OneCCatalogItemRow.article, OneCCatalogItemRow.local_id)
                .where(OneCCatalogItemRow.kind == kind)
            )).all()
            previous_counts = Counter((name, code, article) for name, code, article, _ in previous)
            if current_counts != previous_counts:
                # Include the parent version so reverting the list cannot revive stale choices.
                ordered = sorted(rows)
                digest = _json_sha256(("alpha-list", kind, row.source_sha256, ordered))
                stable_ids = {
                    (name, code, article): local_id for name, code, article, local_id in previous
                    if previous_counts[(name, code, article)] == current_counts[(name, code, article)] == 1
                }
                old_ids = {local_id for _, _, _, local_id in previous}
                new_ids = (f"night:{digest}:{i}" for i in count())
                items = []
                for name, code, article in ordered:
                    local_id = stable_ids.get((name, code, article))
                    if local_id is None:
                        local_id = next(candidate for candidate in new_ids if candidate not in old_ids)
                    items.append(CatalogItem(id=local_id, name=name, code=code, article=article))
                row.source_sha256 = digest
                row.content_sha256 = _json_sha256([item.model_dump() for item in items])
                await _replace_items(session, kind, items)
            row.item_count, row.imported_at, row.complete, row.origin = expected_count, stamp, True, "list"
            return _status(row)
