import asyncio
from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from tests.test_service import service  # noqa: F401
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import CatalogStore
from zakaz.storage import OneCCatalogRow

START = datetime(2026, 12, 21, 22, tzinfo=timezone(timedelta(hours=3)))
LATER = START + timedelta(minutes=5)


async def test_night_confirmation_preserves_legacy_version_and_row_order(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    legacy = CatalogSnapshot(source_sha256="b" * 64, imported_at=START, items=[
        CatalogItem(id="legacy-1", name="Работа"),
        CatalogItem(id="legacy-2", name="Работа"),
        CatalogItem(id="legacy-3", name="Другая работа", code="0001"),
    ])
    await store.replace("works", legacy)
    async with service.sessions() as session:
        content_sha = await session.scalar(select(OneCCatalogRow.content_sha256))

    confirmed = await store.replace_verified_list(
        "works", (("Другая работа", "0001", ""), ("Работа", "", ""), ("Работа", "", "")),
        expected_count=3, started_at=LATER,
    )

    assert confirmed.complete and confirmed.origin == "list"
    assert confirmed.imported_at == LATER.astimezone(UTC)
    assert confirmed.imported_at.tzinfo is UTC
    snapshot = await store.works()
    assert snapshot.source_sha256 == legacy.source_sha256
    assert snapshot.items == legacy.items
    async with service.sessions() as session:
        assert await session.scalar(select(OneCCatalogRow.content_sha256)) == content_sha


async def test_night_changes_reuse_only_unchanged_unique_ids(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    unchanged = ("Фильтр", "", "0005")
    changed = ("Фильтр", "01", "0005")
    duplicate = ("Одинаковая карточка", "", "")
    removed = ("Старая карточка", "", "")
    initial = (unchanged, changed, duplicate, duplicate, removed)
    before = await store.replace_verified_list("materials", initial, expected_count=5, started_at=START)
    old_items = (await store.materials()).items

    after = await store.replace_verified_list(
        "materials", (unchanged, ("Фильтр", "01", "0006"), duplicate),
        expected_count=3, started_at=LATER,
    )
    current = (await store.materials()).items
    old_ids = {item.id for item in old_items}
    old_unchanged = next(item for item in old_items if (item.name, item.code, item.article) == unchanged)

    assert before.source_sha256 != after.source_sha256
    assert after.count == 3
    assert old_ids & {item.id for item in current} == {old_unchanged.id}
    assert old_unchanged in current

    reverted = await store.replace_verified_list(
        "materials", initial, expected_count=5, started_at=LATER + timedelta(minutes=5),
    )
    assert reverted.source_sha256 not in {before.source_sha256, after.source_sha256}
    assert old_ids & {item.id for item in (await store.materials()).items} == {old_unchanged.id}


@pytest.mark.parametrize(("rows", "expected_count", "stamp"), [
    ((), 0, LATER),
    ((("Новая", "", ""),), 2, LATER),
    ((("Новая", "", ""),), True, LATER),
    ((("Новая", "", ""),), 1.0, LATER),
    ([("Новая", "", "")], 1, LATER),
    ((("Новая",),), 1, LATER),
    ((("Новая", None, ""),), 1, LATER),
    ((("  ", "001", "F1"),), 1, LATER),
    ((("Новая", "", ""),), 1, LATER.replace(tzinfo=None)),
])
async def test_night_rejects_unconfirmed_or_invalid_rows_without_replacing(service, rows, expected_count, stamp):  # noqa: F811
    store = CatalogStore(service.sessions)
    before = await store.replace_verified_list("works", (("Старая", "", ""),), expected_count=1, started_at=START)
    with pytest.raises(ValueError):
        await store.replace_verified_list("works", rows, expected_count=expected_count, started_at=stamp)
    assert await store.status("works") == before
    assert [item.name for item in (await store.works()).items] == ["Старая"]


async def test_racing_night_reads_keep_newest_snapshot_and_ignore_stale_attempts(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    newest, _ = await asyncio.gather(
        store.replace_verified_list("works", (("Новая", "", ""),), expected_count=1, started_at=LATER),
        store.replace_verified_list("works", (("Старая", "", ""),), expected_count=1, started_at=START),
    )

    assert await store.status("works") == newest
    assert [item.name for item in (await store.works()).items] == ["Новая"]
    assert await store.replace_verified_list(
        "works", (("Старая", "", ""),), expected_count=1, started_at=START,
    ) == newest


async def test_night_rejects_stale_list_after_manual_import_and_versions_same_count_changes(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    manual = await store.replace("materials", CatalogSnapshot(source_sha256="b" * 64, imported_at=LATER, items=[
        CatalogItem(id="legacy-1", name="Фильтр", article="001"),
    ]), expected_count=1)
    rows = (("Фильтр", "", "002"),)
    assert await store.replace_verified_list("materials", rows, expected_count=1, started_at=START) == manual
    assert (await store.materials()).items[0].id == "legacy-1"

    updated = await store.replace_verified_list(
        "materials", rows, expected_count=1, started_at=LATER + timedelta(minutes=5),
    )
    item, = (await store.materials()).items
    assert updated.count == manual.count
    assert updated.source_sha256 != manual.source_sha256
    assert item.id != "legacy-1"
    assert item.article == "002"


async def test_night_insert_failure_restores_previous_rows_and_metadata(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    before = await store.replace_verified_list(
        "materials", (("Старая", "", ""),), expected_count=1, started_at=START,
    )
    previous = await store.materials()
    async with service.sessions.begin() as session:
        await session.execute(text("""
            CREATE TRIGGER reject_test_item BEFORE INSERT ON one_c_catalog_items
            WHEN NEW.name = 'Отказ'
            BEGIN SELECT RAISE(ABORT, 'test insert failure'); END
        """))

    with pytest.raises(IntegrityError, match="test insert failure"):
        await store.replace_verified_list(
            "materials", (("Добавлена", "", ""), ("Отказ", "", "")), expected_count=2, started_at=LATER,
        )

    assert await store.status("materials") == before
    assert await store.materials() == previous
