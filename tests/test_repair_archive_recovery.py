"""Only the combined repair report may resolve ambiguous legacy attachments."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from io import BytesIO

import pytest
from pypdf import PdfWriter
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_repair_attachment_plate import word

from zakaz import repair_attachment_plate, vehicle_attachment_parse
from zakaz.fleet_store import HistoryStore
from zakaz.repair_attachment_plate import AttachmentHeader
from zakaz.repair_export import load_archive_repair_export
from zakaz.repair_merge import RegisterRepair
from zakaz.storage import Base
from zakaz.vehicle_attachment_parse import RECOVERED_RECEIPT, RECOVERED_WORK_GRID
from zakaz.vehicle_attachments import (
    AttachmentBlobRow,
    AttachmentLine,
    AttachmentParse,
    VehicleAttachmentStore,
)

DAY = date(2026, 3, 5)
NOW = datetime(2026, 3, 5, tzinfo=UTC)
PLATE, OTHER = "А123ВС00", "М501ОТ000"
CONTENT = b"%PDF-1.6 test"
TOTAL = Decimal(120)
ORDER = AttachmentParse("parsed", (AttachmentLine("work", "Осмотр", amount=TOTAL),), "88", DAY, TOTAL)
REGISTER = RegisterRepair(NOW, "89", PLATE, "Авто", "Осмотр", TOTAL)


@pytest.fixture
async def archive(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'example.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine)
        yield HistoryStore(sessions), VehicleAttachmentStore(sessions)
    finally:
        await engine.dispose()


async def _put(files, plate, parsed, *, filename="Заказ.pdf", content=CONTENT):
    await files.put(vehicle_code=plate, registration=plate, source_id="order", filename=filename,
                    content=content, parsed=parsed)


async def _export(store, *register):
    return await load_archive_repair_export(store, checked_at=NOW, register=register)


@pytest.mark.parametrize("printed", [PLATE, OTHER, None, "М111ММ00"])
async def test_one_binary_on_two_cars_only_an_explicit_match_resolves_it(archive, monkeypatch, printed):
    store, files = archive
    await _put(files, OTHER, ORDER)
    await _put(files, PLATE, ORDER)
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(printed))
    result = await _export(store)
    assert result.stats.archive_sources == 2
    if printed in (PLATE, OTHER):
        assert [(row[1], row[-1]) for row in result.rows] == [(printed, TOTAL)]
        assert result.stats.duplicate_attachments == 1
        assert result.stats.review_rows == 0
    else:
        assert result.stats.review_rows == 2
        assert all(row[-1] is None for row in result.rows)
    for plate in (OTHER, PLATE):
        assert (await files.get(plate, "order")).content == CONTENT


async def test_wrong_card_cannot_fill_register_or_hide_a_preliminary_filename(archive, monkeypatch):
    store, files = archive
    await _put(files, OTHER, ORDER, filename="Предварительный заказ.pdf")
    await _put(files, PLATE, ORDER)
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(PLATE))
    register = replace(REGISTER, number=ORDER.order_number, total=None)
    result = await _export(store, register)
    assert len(result.rows) == 2 and result.stats.filled_register_totals == 0
    assert "предварительный" in result.rows[-1][3] and all(row[-1] is None for row in result.rows)


@pytest.mark.parametrize("printed", [None, OTHER, PLATE])
async def test_cached_unreadable_is_recovered_without_mutating_sources(archive, monkeypatch, printed):
    store, files = archive
    await _put(files, PLATE, AttachmentParse("unreadable"))
    original = await files.get(PLATE, "order")

    def parse(filename, content, *, allow_ocr):
        assert not allow_ocr and content == CONTENT
        return replace(ORDER, detail=RECOVERED_WORK_GRID)

    monkeypatch.setattr(vehicle_attachment_parse, "parse_attachment", parse)
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(printed))
    result = await _export(store)
    assert result.rows[0][0] == DAY and "Осмотр" in result.rows[0][3]
    assert result.rows[0][-1] == (TOTAL if printed == PLATE else None)
    if printed != PLATE:
        assert "госномер" in result.rows[0][3]
    assert (await _export(store)).rows == result.rows
    assert (await files.get(PLATE, "order")) == original
    weak = await _export(store, REGISTER)
    assert [r[-1] for r in weak.rows] == [TOTAL, None]
    assert not weak.stats.matched_register


async def test_fresh_recovery_must_not_use_an_unconfirmed_plate(archive, monkeypatch):
    store, files = archive
    await _put(files, PLATE, replace(ORDER, detail=RECOVERED_WORK_GRID))
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(None))
    assert (await _export(store)).rows[0][-1] is None


async def test_corrupt_content_is_never_used_for_attribution(archive, monkeypatch):
    store, files = archive
    for plate in (PLATE, OTHER):
        await _put(files, plate, ORDER)
    async with store.sessions.begin() as session:
        await session.execute(update(AttachmentBlobRow).values(content=b"%PDF-1.6 fake"))
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(PLATE))
    assert (await _export(store)).stats.review_rows == 2


async def test_preliminary_word_heading_overrides_legacy_cache_and_neutral_filenames(archive):
    store, files = archive
    content = word("Предварительный заказ-наряд № 88 от 05.03.2026", "Гос.номер: " + PLATE)
    for plate in (OTHER, PLATE):
        await _put(files, plate, ORDER, filename="order.docx", content=content)
    result = await _export(store, replace(REGISTER, number="88", total=None))
    assert result.stats.review_rows == 1 and result.stats.filled_register_totals == 0
    assert "предварительный" in result.rows[-1][3]
    assert all(row[-1] is None for row in result.rows)


@pytest.mark.parametrize("change", [
    {"order_number": "89"}, {"order_date": date(2026, 3, 6)}, {"total": Decimal(20)},
    {"lines": (AttachmentLine("work", "Другое", amount=TOTAL),)}, {"status": "partial"},
    {"detail": None}, {},
])
async def test_cached_partial_fields_cannot_be_overwritten_by_a_conflicting_reparse(archive, monkeypatch, change):
    store, files = archive
    old = replace(ORDER, status="partial")
    await _put(files, PLATE, old)
    parsed = replace(replace(ORDER, detail=RECOVERED_RECEIPT), **change)
    monkeypatch.setattr(vehicle_attachment_parse, "parse_attachment", lambda *a, **k: parsed)
    monkeypatch.setattr(repair_attachment_plate, "read_attachment_header", lambda data: AttachmentHeader(PLATE))
    result = await _export(store)
    assert result.rows[0][0] == DAY and "Осмотр" in result.rows[0][3]
    assert result.rows[0][-1] == (None if change else TOTAL)
    assert (await files.get(PLATE, "order")).parsed == old


async def test_old_revisions_do_not_vouch_for_the_current_original(archive):
    store, files = archive
    for plate in (PLATE, OTHER):
        await _put(files, plate, ORDER, filename="order.docx",
                   content=word("Заказ-наряд № 88 от 05.03.2026", "Гос.номер: " + PLATE))
    assert (await _export(store)).stats.archive_amounts == 1
    for plate in (PLATE, OTHER):
        await _put(files, plate, ORDER, filename="order.docx",
                   content=word("Заказ-наряд № 88 от 05.03.2026", "Гос.номер: А ВС 77"))
    result = await _export(store)
    assert result.stats.review_rows == 2 and result.stats.archive_amounts == 0


def test_background_recheck_never_starts_ocr(monkeypatch):
    writer = PdfWriter()
    writer.add_blank_page(width=320, height=400)
    content = BytesIO()
    writer.write(content)
    monkeypatch.setattr(vehicle_attachment_parse, "_ocr_page", lambda *_: pytest.fail("unexpected OCR"))
    parsed = vehicle_attachment_parse.parse_attachment("scan.pdf", content.getvalue(), allow_ocr=False)
    assert parsed.status == "unreadable" and not parsed.lines
