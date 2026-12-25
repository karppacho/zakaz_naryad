"""The shared repair report must not count an archival copy as a second expense."""

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.repair_export import (
    load_archive_repair_export,
    load_repair_export,
    read_register_for_comparison,
)
from zakaz.repair_merge import ArchiveRepair, RegisterRepair, merge_archive
from zakaz.storage import Base
from zakaz.vehicle_attachments import AttachmentLine, AttachmentParse, VehicleAttachmentStore

PLATE = "А123ВС77"
OTHER = "М501ОТ797"
DAY = date(2026, 11, 10)
STAMP = datetime(2026, 11, 10, 12)
TOTAL = Decimal("112.50")
REGISTER = RegisterRepair(STAMP, "0012", PLATE, "Модель", "Причина", TOTAL)
ARCHIVE = ArchiveRepair("001", "first", "a" * 64, PLATE, "Модель", "ЗК №12.pdf", "parsed", "12", DAY,
                        TOTAL, None, ("Ремонт",), (AttachmentLine("work", "Ремонт", amount=TOTAL),))


def test_only_strong_key_combines_and_can_complete_an_empty_register_total():
    for current in (REGISTER, replace(REGISTER, total=None)):
        rows, stats = merge_archive((current,), [ARCHIVE])
        assert rows == (REGISTER.row,)
        assert stats.matched_register == 1
        assert stats.filled_register_totals == int(current.total is None)
    rows, stats = merge_archive((REGISTER,), [replace(ARCHIVE, number="ЗН-0012")])
    assert rows[0] == REGISTER.row
    assert rows[1][-1] is None and "другим номером" in rows[1][3]
    assert stats.review_rows == 1 and stats.matched_register == 0


def test_same_number_different_vehicle_or_date_and_conflicting_charges():
    different_car = replace(ARCHIVE, registration=OTHER)
    rows, stats = merge_archive((REGISTER,), [different_car])
    assert [r[-1] for r in rows] == [TOTAL, TOTAL]
    assert stats.archive_amounts == 1
    for conflict in (replace(ARCHIVE, day=date(2026, 11, 9)), replace(ARCHIVE, total=Decimal(999))):
        rows, stats = merge_archive((REGISTER,), [conflict])
        assert rows[0] == REGISTER.row and rows[1][-1] is None
        assert stats.review_rows == 1


def test_same_binary_same_vehicle_once_different_vehicles_require_attribution():
    rows, counts = merge_archive((), [ARCHIVE, replace(ARCHIVE, source_id="other", vehicle_code="002")])
    assert len(rows) == 1 and rows[0][-1] == TOTAL and counts.duplicate_attachments == 1
    rows, counts = merge_archive((), [ARCHIVE, replace(ARCHIVE, registration=OTHER)])
    assert {r[1] for r in rows} == {PLATE, OTHER}
    assert all(r[-1] is None for r in rows) and counts.review_rows == 2
    rows, _ = merge_archive((), [replace(ARCHIVE, registration="A123BC 77")])
    assert rows[0][1] == PLATE


def test_reused_number_in_a_new_year_keeps_distinct_repairs_and_totals():
    earlier = replace(ARCHIVE, sha="older", number="0000169", day=date(2025, 6, 5), total=Decimal(39900),
                      lines=(AttachmentLine("work", "Бампер", amount=Decimal(39900)),))
    later = replace(ARCHIVE, number="0000169", day=date(2026, 5, 26), total=Decimal(11250),
                    lines=(AttachmentLine("work", "Крыло и дверь", amount=Decimal(11250)),))
    rows, counts = merge_archive((), [earlier, later])
    assert [r[-1] for r in rows] == [11250, 39900] and counts.archive_amounts == 2
    register = replace(REGISTER, when=datetime(2025, 6, 5), number="169", total=Decimal(39900))
    rows, counts = merge_archive((register,), [earlier, later])
    assert [r[-1] for r in rows] == [11250, 39900] and counts.matched_register == 1


def test_exact_match_that_supplies_an_amount_participates_in_weak_matches_in_any_order():
    weak = replace(ARCHIVE, sha="other", number="ЗН-55", source_id="other")
    for archive in ([weak, ARCHIVE], [ARCHIVE, weak]):
        rows, counts = merge_archive((replace(REGISTER, total=None),), archive)
        assert [r[-1] for r in rows] == [TOTAL, None]
        assert counts.matched_register == counts.filled_register_totals == counts.review_rows == 1


def test_different_originals_require_matching_contents_as_well_as_printed_identity():
    copy = replace(ARCHIVE, sha="b" * 64, source_id="b")
    rows, counts = merge_archive((), [ARCHIVE, copy])
    assert len(rows) == 1 and rows[0][-1] == TOTAL and counts.duplicate_attachments == 1
    changed = replace(copy, lines=(AttachmentLine("work", "Другая услуга", amount=TOTAL),))
    rows, counts = merge_archive((), [ARCHIVE, changed])
    assert len(rows) == 2 and counts.review_rows == 2
    assert all(r[-1] is None for r in rows)


def test_a_printed_total_requires_reconciled_lines_and_customer_parts_can_be_unpriced():
    for bad in (replace(ARCHIVE, lines=()), replace(ARCHIVE, total=Decimal("222")),
                replace(ARCHIVE, lines=(*ARCHIVE.lines, AttachmentLine("work", "Без суммы")))):
        rows, counts = merge_archive((), [bad])
        assert rows[0][-1] is None and counts.review_rows == 1
    free_part = AttachmentLine("material", "Фильтр заказчика", quantity=Decimal("1"))
    rows, counts = merge_archive((), [replace(ARCHIVE, lines=(*ARCHIVE.lines, free_part))])
    assert rows[0][-1] == TOTAL and counts.archive_amounts == 1


def test_preliminary_unreadable_and_partial_orders_visible_without_unproven_expenses():
    preliminary = replace(ARCHIVE, detail="Печатная форма: предварительный заказ-наряд")
    partial = replace(ARCHIVE, source_id="p", sha="p", number="14", status="partial")
    unknown = replace(ARCHIVE, source_id="u", sha="u", status="unreadable", number=None, day=None, total=None)
    rows, counts = merge_archive((), [unknown, partial, preliminary])
    assert counts.review_rows == len(rows) == 3 and counts.archive_amounts == 0
    assert all(r[-1] is None and "На сверку" in r[3] for r in rows)
    assert rows[-1][0] is None and unknown.filename in rows[-1][3]


async def test_report_loads_only_latest_attachment_revision_from_verified_base(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'live.db'}")
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        store = HistoryStore(sessions)
        files = VehicleAttachmentStore(sessions)
        checked = STAMP.replace(tzinfo=UTC)
        await store.replace_current_fleet((FleetVehicle("0 01", PLATE, "Авто", "1100000001"),),
                                          started_at=checked)
        await store.replace_fleet((FleetVehicle("002", OTHER, "Старая модель"),))
        registered = OrderCandidate("99", "01.11.2026", PLATE, total=Decimal(400), reason="ТО")
        await store.save_register((registered,), (), started_at=checked)
        source = dict(vehicle_code="0 01", registration=PLATE, source_id="native", filename="ЗК.pdf")
        for amount in ("70", "80"):
            parse = AttachmentParse("parsed", (AttachmentLine("work", "Осмотр", Decimal(1), "шт",
                                                              Decimal(amount), Decimal(amount)),),
                                    order_number="F18", order_date=DAY, total=Decimal(amount))
            await files.put(**source, content=amount.encode(), parsed=parse)
        retired = replace(parse, order_number="ARCHIVE-2")
        await files.put(**(source | {"vehicle_code": "002", "registration": OTHER}),
                        content=b"retired", parsed=retired)
        full = await load_repair_export(store, since=checked)
        base = await read_register_for_comparison(store)
        assert full.register == base
        assert [r[-1] for r in full.rows] == [Decimal(80), Decimal(80), Decimal(400)]
        assert "Осмотр" in full.rows[0][3] and full.rows[0][2] == "Авто"
        assert full.rows[1][1:3] == (OTHER, "") and "ARCHIVE-2" in full.rows[1][3]
        assert full.stats.archive_sources == full.stats.archive_amounts == 2
        assert (await load_archive_repair_export(store, register=base, checked_at=checked)).rows == full.rows
    finally:
        await engine.dispose()
