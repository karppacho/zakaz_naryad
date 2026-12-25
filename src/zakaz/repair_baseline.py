"""Keep a register that was verified against the published report for archive refreshes."""

import asyncio
import gzip
import os
import tempfile
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, Field

from zakaz.repair_export import RegisterRepair, read_register_for_comparison

if TYPE_CHECKING:
    from zakaz.fleet_store import HistoryStore
    from zakaz.google_sheets import SheetsPublisher


class PublishedRegister(BaseModel):
    schema_version: Literal[1] = 1
    spreadsheet_id: str
    checked_at: AwareDatetime
    entries: tuple[RegisterRepair, ...] = Field(alias="register")


def baseline_path(store: "HistoryStore") -> Path | None:
    url = store.sessions.kw["bind"].url
    if (url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:"
            or url.database.startswith("file:")):
        return None
    database = Path(url.database).resolve()
    return database.with_name(database.name + ".repairs-register.json.gz")


def save_baseline(path: Path, register: tuple[RegisterRepair, ...], checked_at: datetime, *, spreadsheet_id: str) -> None:
    data = PublishedRegister(spreadsheet_id=spreadsheet_id, checked_at=checked_at, register=register)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", delete=False) as temporary:
        temp_path = Path(temporary.name)
    try:
        with gzip.open(temp_path, "wt", encoding="utf-8", compresslevel=3) as stream:
            stream.write(data.model_dump_json(by_alias=True))
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


def load_baseline(path: Path, *, spreadsheet_id: str) -> tuple[datetime, tuple[RegisterRepair, ...]] | None:
    try:
        with gzip.open(path, "rb") as stream:
            snapshot = PublishedRegister.model_validate_json(stream.read())
    except FileNotFoundError:
        return None
    if snapshot.spreadsheet_id != spreadsheet_id:
        return None
    return snapshot.checked_at, snapshot.entries


async def verify_published_register(store: "HistoryStore", publisher: "SheetsPublisher") -> int:
    """Bootstrap only from cell-for-cell equality with the existing, register-only report."""
    path = baseline_path(store)
    checked_at = await store.register_time()
    if path is None or checked_at is None:
        raise ValueError("Не найдена локальная база со сверенным журналом ремонтов.")
    register = await read_register_for_comparison(store)
    await publisher.verify_rows(tuple(row.row for row in register))
    if checked_at != await store.register_time() or register != await read_register_for_comparison(store):
        raise ValueError("Журнал изменился во время проверки. Повторите сверку.")
    await asyncio.to_thread(save_baseline, path, register, checked_at, spreadsheet_id=publisher.spreadsheet_id)
    return len(register)
