import asyncio
import hashlib
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import FleetVehicle
from zakaz.storage import Base, DraftRow, FillJobRow
from zakaz.vehicle_attachments import (
    AttachmentBlobRow,
    AttachmentLine,
    AttachmentLineRow,
    AttachmentParse,
    AttachmentRow,
    VehicleAttachmentStore,
)

FILE = dict(vehicle_code="001", source_id="file-1", filename="Заказ-наряд №12.pdf", content=b"original",
            media_type="application/pdf")
ORDER = AttachmentParse("parsed", (
    AttachmentLine("work", "Замена ГБЦ", Decimal("1"), "шт", Decimal("1100.25"), Decimal("1100.25")),
    AttachmentLine("material", "Фильтр 10%_A", Decimal("2.5"), "л", article="ABC123", section="Заказчик"),
    AttachmentLine("work", "Проверка", Decimal(1), "усл", Decimal(0), Decimal(0)),
), order_number="12", order_date=date(2026, 8, 17), total=Decimal("1100.25"))


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'archive.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    store = VehicleAttachmentStore(async_sessionmaker(engine, expire_on_commit=False))
    try:
        yield store
    finally:
        await engine.dispose()


async def test_archive_survives_fleet_replacement_and_keeps_distinct_vehicle_file_identities(store):
    fleet = HistoryStore(store.sessions)
    await fleet.replace_fleet((FleetVehicle("001", "Е555ЕЕ000"), FleetVehicle("002", "В111ВВ001")))
    now = datetime.now(UTC)
    await fleet.replace_current_fleet((FleetVehicle("001", "А111АА000", "Авто", "1100000001"),),
                                      started_at=now)
    active_file = FILE | {"vehicle_code": "0 01"}
    assert await store.put(**active_file, parsed=ORDER) == "added"
    assert await store.put(**active_file, parsed=ORDER) == "unchanged"
    assert await store.put(**(FILE | {"vehicle_code": "002"})) == "added"
    assert await store.put(**(active_file | {"source_id": "file-2"})) == "added"
    assert (await store.get("002", "file-1")).registration is None
    await fleet.replace_current_fleet((FleetVehicle("003", "Е555ЕЕ000", "Авто", "1100000003"),),
                                      started_at=now + timedelta(seconds=1))
    saved = await store.get("0 01", "file-1")
    assert saved.content == b"original" and saved.parsed == ORDER and saved.registration == "А111АА000"
    assert saved.imported_at.utcoffset().total_seconds() == 0
    assert await store.put(**active_file) == "unchanged"
    infos = await store.list_for_vehicle("0 01")
    assert [info.source_id for info in infos] == ["file-1", "file-2"]
    assert infos[0].order_number == "12" and infos[0].size_bytes == 8
    assert (await store.list_for_vehicle("002"))[0].sha256 == saved.sha256
    async with store.sessions() as session:
        for model, expected in [(AttachmentBlobRow, 1), (AttachmentRow, 3), (AttachmentLineRow, 3),
                                (DraftRow, 0), (FillJobRow, 0)]:
            assert await session.scalar(select(func.count()).select_from(model)) == expected


async def test_original_versions_keep_own_parse_and_only_current_lines_are_searchable(store):
    await store.put(**FILE, parsed=ORDER)
    changed = FILE | {"filename": "ЗК №12.xlsx", "content": b"replacement"}
    assert await store.put(**changed) == "updated"
    current = await store.get("001", "file-1")
    assert current.revision == 2 and current.content == b"replacement" and current.parsed is None
    assert await store.get("001", "file-1", revision=3) is None
    assert (await store.get("001", "file-1", revision=1)).parsed == ORDER
    assert not await store.search("ГБЦ")
    initial = AttachmentParse("unreadable", detail="формат не поддерживается")
    assert await store.put(**changed, parsed=initial) == "updated"
    assert (await store.list_for_vehicle("001"))[0].parse_status == "unreadable"
    assert await store.parsed_for_hash(current.sha256) == initial
    assert await store.parsed_for_hash("0" * 64) is None
    partial = AttachmentParse("partial", (AttachmentLine("work", "Новая строка"),))
    assert await store.put(**changed, parsed=partial) == "updated"
    assert (await store.search("новая", kind="work"))[0].line.amount is None
    assert (await store.parsed_for_hash(hashlib.sha256(b"original").hexdigest())) == ORDER


async def test_search_distinguishes_unknown_and_zero_and_preserves_precision(store):
    await store.put(**FILE, registration="А111АА000", parsed=ORDER)
    assert (await store.search("гБц", registration="A111AA000", total=Decimal("1100.2500")))[0].line == ORDER.lines[0]
    assert (await store.search("bc12", kind="material"))[0].line == ORDER.lines[1]
    assert (await store.search("%_"))[0].line.section == "Заказчик"
    assert await store.search("фильтр", amount=Decimal(0)) == []
    assert [m.line for m in await store.search(amount=Decimal("0.00"))] == [ORDER.lines[2]]
    assert not await store.search("ГБЦ", vehicle_code="002")
    precise = Decimal("1234567890123456789.1234567")
    parsed = AttachmentParse("partial", (AttachmentLine("work", "Сумма", amount=precise),), total=precise)
    await store.put(**FILE, parsed=parsed)
    assert (await store.search(total=precise, amount=precise))[0].line.amount == precise


async def test_concurrent_replay_and_failed_update_are_atomic(store):
    results = await asyncio.gather(*(store.put(**FILE, parsed=ORDER) for _ in range(5)))
    assert sorted(results) == ["added", *(["unchanged"] * 4)]
    invalid = AttachmentParse("partial", (AttachmentLine("work", ""),), total=Decimal(1))
    with pytest.raises(ValueError, match="название"):
        await store.put(**FILE, parsed=invalid)
    assert (await store.get("001", "file-1")).parsed == ORDER
    with pytest.raises(ValueError):
        await store.put(**(FILE | {"content": b"version 2"}), parsed=invalid)
    assert await store.parsed_for_hash(hashlib.sha256(b"version 2").hexdigest()) is None
    assert (await store.list_for_vehicle("001"))[0].revision == 1
