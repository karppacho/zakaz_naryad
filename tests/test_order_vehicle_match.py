"""Verify exact order/card evidence on ephemeral SQLite databases."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_fleet_store import ORDER, PLATE, form
from test_one_c_pdf import printed_form

from zakaz.config import Settings
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_worker import HistoryOrderDocument
from zakaz.order_vehicle_match import apply_order_vehicle_matches, printed_vehicle_vin
from zakaz.order_vin_sync import backfill_cached_order_vins
from zakaz.storage import Base, FleetOrderRow, FleetVehicleRow, OilVehicleRow

VIN = "XTA219010B0001234"
OTHER_VIN = "XWEHN512BK0001234"
STS = "0123456789"
CODE = "0011"


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'matches.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions.begin() as session:
        for code, sts in (("0 011", STS), ("0 012", "9876543210")):
            session.add(FleetVehicleRow(code=code, registration=PLATE, model="", plate=PLATE))
            session.add(OilVehicleRow(code=code.replace(" ", ""), registration_certificate=sts,
                                      plate=PLATE, model="", gearbox=""))
    try:
        yield HistoryStore(sessions)
    finally:
        await engine.dispose()


def key(order):
    return {"plate": order.plate, "number": order.number, "order_date": order.date}


def live_form(order):
    return {**key(order), "source": "Alpha / Автосервис / Заказ-наряд", "vehicle_display": f"{PLATE} - {STS}"}


def proposal(order, basis="last_order_certificate", *, source=None, master=False):
    record = {**key(order), "vin": order.vin, "vin_conflict": False, "basis": basis,
              "card_code": CODE, "sts": STS, "source_order": key(source) if source else None}
    if master:
        record["master_card"] = {"code": CODE, "plate": PLATE, "sts": STS, "vin": VIN, "source": "fixture",
                                 "unique_vin_for_plate": True, "other_cards_missing_vin": []}
    return record


def document(order, vin=VIN, certificate=STS):
    snap = form(order).snapshot.model_copy(update={"vehicle_display": f"{PLATE} - {certificate}",
                                                   "source_identity_verified": True})
    raw = printed_form(f"ЗАКАЗ-НАРЯД № {order.number} от {order.date.split()[0]}", f"Гос. №: {order.plate}",
                       f"VIN : {vin}   Класс: в", "Перечень работ")
    return HistoryOrderDocument(snap, raw)


async def apply(store, record, **kwargs):
    result = await apply_order_vehicle_matches(store.sessions, [record], **kwargs)
    return result[(record["plate"], record["number"], record["order_date"])]


async def state(store, order=ORDER):
    async with store.sessions() as session:
        row = await session.get(FleetOrderRow, (order.plate, order.number, order.date))
        return row.vin, row.vin_conflict, row.vehicle_code, row.vehicle_match_evidence


async def legacy_other(store, order, source, checked_at):
    evidence = {"basis": "other_order_same_vin", "source_order": key(source), "sts": STS, "source": "Alpha",
                "checked_at": checked_at.isoformat(), "master_vin": VIN, "master_source": "earlier catalogue",
                "unique_vin_for_plate": False}
    async with store.sessions.begin() as session:
        row = await session.get(FleetOrderRow, (order.plate, order.number, order.date))
        row.vehicle_code, row.vehicle_match_evidence = CODE, evidence
    return evidence


@pytest.mark.parametrize(("cell", "expected"), [
    ("VIN : ХTA219010B0001234   Класс: в", "ХTA219010B0001234"),
    ("VIN : \u00a0\u00a0\u00a0 Класс: в", ""),
    ("VIN :", None), ("VIN : Класс: в", None), ("VIN : частичный Класс: в", None),
    (f"VIN : {VIN}\nVIN : {OTHER_VIN}", None), (f"Перечень работ\nVIN : {VIN}", None),
])
def test_raw_printed_vehicle_vin(cell, expected):
    assert printed_vehicle_vin(PLATE, f"Гос. №: {PLATE}\n{cell}") == expected


async def test_certificate_link_survives_repeat_and_work_changes_but_is_revoked_on_vin_conflict(store):
    order = replace(ORDER, vin=VIN)
    await store.save_history(PLATE, (order,))
    assert await store.save_document(order, document(order))
    record = proposal(order, source=order)
    now = datetime.now(UTC)
    assert await apply(store, record, checked_at=now) == "applied"
    assert await apply(store, record, checked_at=now + timedelta(seconds=1)) == "unchanged"
    _, _, code, evidence = await state(store)
    assert (code, evidence["basis"], evidence["checked_at"]) == (CODE, "last_order_certificate", now.isoformat())
    assert evidence["source_order"] == key(order)
    await store.save_register((order,), (PLATE,), started_at=now + timedelta(seconds=2))
    await store.save_history(PLATE, (replace(order, reason="новые работы"),), started_at=now + timedelta(seconds=3))
    assert (await state(store))[2:] == (CODE, evidence)
    await store.save_history(PLATE, (replace(order, vin=OTHER_VIN),), started_at=now + timedelta(seconds=4))
    assert await state(store) == (None, True, None, None)
    assert await apply(store, record) == "rejected"


async def test_other_order_and_master_verify_facts_and_preserve_strongest_proof(store):
    older, newest = replace(ORDER, number="99", vin=VIN), replace(ORDER, number="100", vin=VIN)
    await store.save_history(PLATE, (newest, older))
    assert await store.save_document(older, document(older))
    other = proposal(newest, "other_order_same_vin", source=older)
    assert await apply(store, {**other, "source_order": key(newest)}) == "rejected"
    assert await apply(store, {**other, "source_order": {**key(older), "order_date": "01.01.2000"}}) == "rejected"
    assert await apply(store, {**other, "sts": "9876543210", "card_code": "0012"}) == "rejected"
    assert await apply(store, other) == "rejected"
    other = proposal(newest, "other_order_same_vin", source=older, master=True)
    other["master_card"]["unique_vin_for_plate"] = False
    assert await apply(store, other) == "rejected"
    other["master_card"]["unique_vin_for_plate"] = True
    assert await apply(store, other) == "applied"
    assert (await state(store, newest))[-1]["source_order"] == key(older)
    master = proposal(newest, "master_full_vin", master=True)
    assert await apply(store, {**master, "master_card": {**master["master_card"], "vin": OTHER_VIN}}) == "rejected"
    assert await apply(store, master) == "applied"
    assert await apply(store, other) == "unchanged"
    assert (await state(store, newest))[-1]["basis"] == "master_full_vin"
    assert await store.save_document(newest, document(newest, OTHER_VIN))
    assert await state(store, newest) == (None, True, None, None)


async def test_empty_vin_requires_same_order_certificate_and_independent_master(store):
    await store.save_history(PLATE, (ORDER,))
    full_vin = proposal(ORDER, "master_full_vin", master=True)
    assert await apply(store, full_vin) == "rejected"
    rec = proposal(ORDER, "reconciled_vehicle_card", master=True)
    assert await apply(store, rec) == "rejected"
    assert await store.save_document(ORDER, document(ORDER, ""))
    certificate_only = proposal(ORDER)
    assert await apply(store, certificate_only) == "applied"
    assert (await state(store))[:3] == (None, False, CODE)
    assert await apply(store, {**rec, "master_card": {**rec["master_card"], "sts": "9876543210"}}) == "rejected"
    assert await apply(store, rec) == "applied"
    vin, conflict, code, evidence = await state(store)
    assert (vin, conflict, code, evidence["sts"], evidence["master_vin"]) == (VIN, False, CODE, STS, VIN)
    assert await apply(store, rec) == "unchanged"
    assert await apply(store, certificate_only) == "unchanged"


@pytest.mark.parametrize("old_basis", ["other_order_same_vin", "master_full_vin"])
async def test_current_order_certificate_can_correct_wrong_card_but_two_direct_sources_cannot_overwrite(store, old_basis):
    source, target = [replace(ORDER, number=n, vin=VIN) for n in ("0001", "0002")]
    await store.save_history(PLATE, (source, target))
    await store.save_document(source, document(source))
    previous = datetime.now(UTC)
    if old_basis == "other_order_same_vin":
        await legacy_other(store, target, source, previous)
    else:
        assert await apply(store, proposal(target, old_basis, master=True), checked_at=previous) == "applied"
    corrected = {**proposal(target, source=target), "card_code": "0012", "sts": "9876543210",
                 "order_form": {**live_form(target), "vehicle_display": f"{PLATE} - 9876543210"}}
    assert await apply(store, corrected, checked_at=previous) == "rejected"
    assert await apply(store, {**corrected, "order_form": live_form(target)}) == "rejected"
    assert await apply(store, corrected, checked_at=previous + timedelta(seconds=1)) == "applied"
    vin, conflict, code, evidence = await state(store, target)
    assert (vin, conflict, code, evidence["basis"], evidence["sts"]) == (
        VIN, False, "0012", "last_order_certificate", "9876543210")
    assert evidence["source_order"] == key(target) and "master_vin" not in evidence
    competing = {**proposal(target, source=target), "order_form": live_form(target)}
    assert await apply(store, competing, checked_at=previous + timedelta(seconds=2)) == "rejected"
    assert (await state(store, target))[2:] == (code, evidence)


@pytest.mark.parametrize("basis", ["other_order_same_vin", "master_full_vin"])
async def test_indirect_match_requires_explicit_complete_alternative_vins(store, basis):
    source, target = [replace(ORDER, number=n, vin=VIN) for n in ("0001", "0002")]
    await store.save_history(PLATE, (source, target))
    await store.save_document(source, document(source))
    record = proposal(target, basis, source=source if basis == "other_order_same_vin" else None, master=True)
    record["master_card"].pop("other_cards_missing_vin")
    assert await apply(store, record) == "rejected"
    record["master_card"]["other_cards_missing_vin"] = ["0012"]
    assert await apply(store, record) == "rejected"
    assert (await state(store, target))[:3] == (VIN, False, None)
    record["master_card"]["other_cards_missing_vin"] = []
    assert await apply(store, record) == "applied"


async def test_own_cached_certificate_promotes_other_order_to_direct_when_vin_is_duplicated(store):
    source, target = [replace(ORDER, number=n, vin=VIN) for n in ("0001", "0002")]
    await store.save_history(PLATE, (source, target))
    await store.save_document(source, document(source))
    await store.save_document(target, document(target))
    record = proposal(target, "other_order_same_vin", source=source, master=True)
    record["master_card"]["unique_vin_for_plate"] = False
    assert await apply(store, record) == "applied"
    evidence = (await state(store, target))[-1]
    assert (evidence["basis"], evidence["source_order"]) == ("last_order_certificate", key(target))


async def test_targeted_revocation_requires_same_legacy_link_and_two_locally_known_master_cards(store):
    source, target = [replace(ORDER, number=n, vin=VIN) for n in ("0001", "0002")]
    await store.save_history(PLATE, (source, target))
    await store.save_document(source, document(source))
    then = datetime.now(UTC)
    old = await legacy_other(store, target, source, then)
    when = then + timedelta(seconds=1)
    first = {"code": CODE, "plate": PLATE, "vin": VIN}
    second = {**first, "code": "0012"}
    request = {**key(target), "action": "revoke_ambiguous_other_order", "vin": VIN, "card_code": CODE, "sts": STS,
               "source_order": key(source), "expected_checked_at": old["checked_at"], "master_source": "fixture",
               "duplicate_cards": [first, second]}
    assert await apply(store, request, checked_at=then) == "rejected"
    for bad in ({"vin": OTHER_VIN}, {"card_code": "0012"}, {"sts": "9876543210"},
                {"source_order": key(target)}, {"expected_checked_at": when.isoformat()},
                {"duplicate_cards": [first, first]}, {"duplicate_cards": [first, {**second, "code": "9999"}]},
                {"duplicate_cards": [first, {**second, "plate": "Х321ВА000"}]},
                {"duplicate_cards": [first, {**second, "vin": OTHER_VIN}]}):
        assert await apply(store, {**request, **bad}, checked_at=when) == "rejected"
    assert await state(store, target) == (VIN, False, CODE, old)
    assert await apply(store, request, checked_at=when) == "revoked"
    vin, conflict, code, evidence = await state(store, target)
    assert (vin, conflict, code, evidence["duplicate_codes"]) == (VIN, False, None, sorted([CODE, "0012"]))
    assert evidence["previous_source_order"] == key(source)
    assert await apply(store, request, checked_at=when) == "unchanged"
    valid = proposal(target, "other_order_same_vin", source=source, master=True)
    assert await apply(store, valid, checked_at=then) == "rejected"
    direct = {**proposal(target, source=target), "order_form": live_form(target)}
    assert await apply(store, direct, checked_at=when + timedelta(seconds=1)) == "applied"
    direct_evidence = (await state(store, target))[-1]
    assert await apply(store, {**request, "expected_checked_at": direct_evidence["checked_at"]},
                       checked_at=when + timedelta(seconds=2)) == "rejected"
    assert await state(store, target) == (VIN, False, CODE, direct_evidence)


async def test_targeted_revocation_does_not_remove_a_card_supported_by_a_newly_cached_order(store):
    source, target = [replace(ORDER, number=n, vin=VIN) for n in ("0001", "0002")]
    await store.save_history(PLATE, (source, target))
    then = datetime.now(UTC)
    old = await legacy_other(store, target, source, then)
    await store.save_document(target, document(target))
    request = {**key(target), "action": "revoke_ambiguous_other_order", "vin": VIN, "card_code": CODE, "sts": STS,
               "source_order": key(source), "expected_checked_at": old["checked_at"], "master_source": "fixture",
               "duplicate_cards": [{"code": c, "plate": PLATE, "vin": VIN} for c in (CODE, "0012")]}
    assert await apply(store, request, checked_at=then + timedelta(seconds=1)) == "rejected"
    assert (await state(store, target))[:3] == (VIN, False, CODE)


async def test_live_order_certificate_confirms_card_without_populating_vin_or_cache(store):
    await store.save_history(PLATE, (ORDER,))
    record = proposal(ORDER, master=True)
    record["master_card"]["unique_vin_for_plate"] = False
    record["order_form"] = {**live_form(ORDER), "plate": "A123BC00"}
    assert await apply(store, record) == "applied"
    vin, conflict, code, evidence = await state(store)
    assert (vin, conflict, code, evidence["basis"], evidence["sts"]) == (
        None, False, CODE, "last_order_certificate", STS)
    assert evidence["order_form"] == live_form(ORDER)
    assert evidence["source_order"] == key(ORDER)
    async with store.sessions() as session:
        row = await session.get(FleetOrderRow, (ORDER.plate, ORDER.number, ORDER.date))
        assert row.snapshot is row.pdf is row.document_at is None
    assert await apply(store, record) == "unchanged"


@pytest.mark.parametrize("override", [
    {"source": ""}, {"source": "Alpha / Автомобили"}, {"number": "другой"},
    {"order_date": "05.11.2026"}, {"order_date": "05.11.2026 08:45:31"}, {"plate": "А123ВС001"},
    {"vehicle_display": ""}, {"vehicle_display": PLATE}, {"vehicle_display": f"А123ВС001 - {STS}"},
    {"vehicle_display": f"{PLATE} - 9876543210"},
])
async def test_live_order_form_requires_its_full_key_and_matching_vehicle(store, override):
    await store.save_history(PLATE, (ORDER,))
    record = {**proposal(ORDER), "order_form": {**live_form(ORDER), **override}}
    assert await apply(store, record) == "rejected"
    assert await state(store) == (None, False, None, None)


async def test_live_form_does_not_override_cached_document_or_mismatched_index(store):
    await store.save_history(PLATE, (ORDER,))
    assert await store.save_document(ORDER, document(ORDER, VIN, "9876543210"))
    record = {**proposal(ORDER), "order_form": live_form(ORDER)}
    assert await apply(store, record) == "rejected"
    async with store.sessions.begin() as session:
        row = await session.get(FleetOrderRow, (ORDER.plate, ORDER.number, ORDER.date))
        row.snapshot = None
    assert await apply(store, record) == "rejected"  # Partial cache still needs source verification.
    async with store.sessions.begin() as session:
        row = await session.get(FleetOrderRow, (ORDER.plate, ORDER.number, ORDER.date))
        row.pdf = None
        row.summary = row.summary.replace(ORDER.number, "00607")
    assert await apply(store, record) == "rejected"
    assert (await state(store))[2:] == (None, None)


async def test_live_form_cannot_identify_date_only_index_or_another_order(store):
    no_time = replace(ORDER, number="00607", date=ORDER.date.split()[0])
    await store.save_history(PLATE, (no_time, ORDER))
    assert await apply(store, {**proposal(no_time), "order_form": live_form(no_time)}) == "rejected"
    wrong = {**proposal(ORDER, source=no_time), "order_form": live_form(ORDER)}
    assert await apply(store, wrong) == "rejected"


async def test_live_form_preserves_single_digit_hour_when_that_is_the_exact_index_key(store):
    order = replace(ORDER, date="05.11.2026 0:00:02")
    await store.save_history(PLATE, (order,))
    assert await apply(store, {**proposal(order), "order_form": live_form(order)}) == "applied"
    assert (await state(store, order))[-1]["source_order"]["order_date"] == order.date


@pytest.mark.parametrize("how", ["register", "pdf", "snapshot", "cached_pdf"])
async def test_conflict_on_other_order_withdraws_only_links_depending_on_it(store, how):
    source, a, b = [replace(ORDER, number=str(number), vin=VIN) for number in range(3)]
    await store.save_history(PLATE, (source, a, b))
    assert await store.save_document(source, document(source))
    assert await apply(store, proposal(source, source=source)) == "applied"
    await legacy_other(store, a, source, datetime.now(UTC))
    corroborated = proposal(b, "other_order_same_vin", source=source, master=True)
    corroborated["master_card"]["unique_vin_for_plate"] = True
    assert await apply(store, corroborated) == "applied"
    if how == "register":
        await store.save_history(PLATE, (replace(source, vin=OTHER_VIN), a, b))
    elif how == "pdf":
        assert await store.save_document(source, document(source, OTHER_VIN))
    elif how == "snapshot":
        snapshot = document(source).snapshot.model_copy(update={"vin": OTHER_VIN})
        await store.save_snapshot(source, snapshot, started_at=datetime.now(UTC))
    else:
        legacy = document(source, OTHER_VIN)
        async with store.sessions.begin() as session:
            row = await session.get(FleetOrderRow, (source.plate, source.number, source.date))
            row.snapshot = legacy.snapshot.model_dump(mode="json")
            row.pdf = legacy.pdf
        result = await backfill_cached_order_vins(store, keys=[(source.plate, source.number, source.date)])
        assert result.conflicts == 1
    assert await state(store, source) == (None, True, None, None)
    assert await state(store, a) == (VIN, False, None, None)
    vin, conflict, code, evidence = await state(store, b)
    assert (vin, conflict, code, evidence["basis"]) == (VIN, False, CODE, "master_full_vin")
    assert "source_order" not in evidence


async def test_visual_vin_requires_same_raw_print_and_master(store):
    await store.save_history(PLATE, (ORDER,))
    raw = "ХTA219010B0001234"
    assert await store.save_document(ORDER, document(ORDER, raw))
    rec = proposal(ORDER, "reconciled_vehicle_card", master=True)
    rec["master_card"].update(raw_vin=raw, printed_vin=VIN, vin_evidence="matching_visual_vins")
    assert await apply(store, rec) == "rejected"
    rec["master_card"]["printed_vin"] = raw
    assert await apply(store, rec) == "applied"
    assert (await state(store))[-1]["printed_vin"] == raw


async def test_master_only_requires_explicit_uniqueness_and_fresh_master_to_restore_link(store):
    observed = replace(ORDER, vin=VIN)
    await store.save_history(PLATE, (observed,))
    rec = proposal(observed, "master_full_vin", master=True)
    master = rec["master_card"]
    start = datetime.now(UTC)
    del master["unique_vin_for_plate"]
    assert await apply(store, rec, checked_at=start) == "rejected"
    master["unique_vin_for_plate"] = False
    assert await apply(store, rec, checked_at=start) == "rejected"
    master["unique_vin_for_plate"] = True
    assert await apply(store, rec, checked_at=start) == "applied"
    assert await apply(store, rec, checked_at=start + timedelta(seconds=1)) == "unchanged"
    master["unique_vin_for_plate"] = False
    assert await apply(store, rec, checked_at=start + timedelta(milliseconds=500)) == "rejected"
    assert await apply(store, rec, checked_at=start + timedelta(seconds=2)) == "revoked"
    assert (await state(store))[:3] == (VIN, False, None)
    master["unique_vin_for_plate"] = True
    assert await apply(store, rec, checked_at=start + timedelta(seconds=1)) == "rejected"
    assert await apply(store, rec, checked_at=start + timedelta(seconds=3)) == "applied"


async def test_same_document_certificate_survives_loss_of_master_uniqueness(store):
    observed = replace(ORDER, vin=VIN)
    await store.save_history(PLATE, (observed,))
    assert await store.save_document(observed, document(observed))
    rec = proposal(observed, source=observed, master=True)
    now = datetime.now(UTC)
    assert await apply(store, rec, checked_at=now) == "applied"
    rec["master_card"]["unique_vin_for_plate"] = False
    assert await apply(store, rec, checked_at=now + timedelta(seconds=2)) == "applied"
    assert (await state(store))[-1]["unique_vin_for_plate"] is False
    rec["master_card"]["unique_vin_for_plate"] = True
    assert await apply(store, rec, checked_at=now + timedelta(seconds=1)) == "rejected"
    assert (await state(store))[2] == CODE


async def test_mixed_master_without_pdf_requires_a_known_strict_order_vin(store):
    observed = replace(ORDER, vin=VIN)
    await store.save_history(PLATE, (observed,))
    rec = proposal(observed, "master_full_vin", master=True)
    rec["master_card"]["raw_vin"] = "ХТА219010В0001234"
    assert await apply(store, rec) == "applied"
    rec["master_card"]["raw_vin"] = "ЖТА219010В0001234"
    assert await apply(store, rec) == "rejected"
    assert (await state(store))[:3] == (VIN, False, CODE)


async def test_mixed_master_cannot_supply_missing_vin_when_original_cell_is_empty(store):
    await store.save_history(PLATE, (ORDER,))
    assert await store.save_document(ORDER, document(ORDER, ""))
    assert await apply(store, proposal(ORDER, source=ORDER)) == "applied"
    rec = proposal(ORDER, "reconciled_vehicle_card", master=True)
    rec["master_card"]["raw_vin"] = "ХТА219010В0001234"
    assert await apply(store, rec) == "rejected"
    assert (await state(store))[:3] == (None, False, CODE)


async def test_concurrent_retries_and_ambiguous_local_certificate(store):
    order = replace(ORDER, vin=VIN)
    await store.save_history(PLATE, (order,))
    rec = proposal(order, "master_full_vin", master=True)
    results = await asyncio.gather(apply(store, rec), apply(store, rec))
    assert sorted(results) == ["applied", "unchanged"]
    async with store.sessions.begin() as session:
        await session.execute(sa.update(OilVehicleRow).values(registration_certificate=STS))
    assert await apply(store, rec) == "rejected"
    assert (await state(store))[2] == CODE


@pytest.mark.parametrize("orm_created_first", [False, True])
def test_migration_0018_round_trip_and_direct_start(tmp_path, orm_created_first):
    target = tmp_path / "alembic.db"
    root = Path(__file__).resolve().parents[1]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "migrations"))
    cfg.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{target}"),
                          configure_logger=False)
    engine = sa.create_engine(f"sqlite:///{target}")
    try:
        if orm_created_first:
            with engine.begin() as conn:
                Base.metadata.create_all(conn)
            command.stamp(cfg, "0017_order_vin")
        else:
            command.upgrade(cfg, "0017_order_vin")
        with engine.begin() as conn:
            conn.exec_driver_sql("INSERT INTO vehicle_histories VALUES ('P','2026-01-01')")
            conn.exec_driver_sql("INSERT INTO fleet_orders(plate, number, order_date, summary, vin) "
                                 "VALUES ('P','N','D','{}',?)", (VIN,))
        command.upgrade(cfg, "0018_order_vehicle_match")
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT vin, vehicle_code, vehicle_match_evidence FROM fleet_orders").one() == (
                VIN, None, None)
        command.downgrade(cfg, "0017_order_vin")
        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT vin FROM fleet_orders").scalar_one() == VIN
            assert "vehicle_code" not in {col["name"] for col in sa.inspect(conn).get_columns("fleet_orders")}
    finally:
        engine.dispose()
