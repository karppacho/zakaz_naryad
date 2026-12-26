"""Only filtered, current cards can authorize telemetry, even with an older history index."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.active_fleet import load_active_fleet
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_search import FleetVehicle
from zakaz.storage import Base, FleetVehicleRow

PLATE = "А123ВС00"
SECOND = "В456ЕК000"
VIN = "XTA219010B0001234"
OTHER = "XWEHN512BK0001234"
NOW = datetime(2026, 12, 16, tzinfo=UTC)


@pytest.fixture
async def store(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fleet.db'}")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine)
        async with sessions.begin() as session:
            session.add_all(FleetVehicleRow(code=key, plate=PLATE, model="Old", registration=PLATE)
                            for key in ("1", "99"))
        yield HistoryStore(sessions)
    finally:
        await engine.dispose()


def car(code, plate=PLATE, vin=VIN, certificate="1234567890"):
    return FleetVehicle(code=code, registration=plate, model="Granta", registration_certificate=certificate, vin=vin)


async def active(store, at=NOW + timedelta(minutes=2)):
    async with store.sessions() as session:
        return await load_active_fleet(session, suffix_at=at)


async def test_visual_vin_can_veto_but_never_confirm_a_binding(store):
    mixed = "Х" + VIN[1:]
    await store.replace_current_fleet((car("1", vin=mixed),), started_at=NOW)
    fleet = await active(store)
    assert fleet.unique(PLATE).vin is None and not fleet.suffix_is_unique(VIN)
    await store.replace_current_fleet((car("2", SECOND),), base="Beta", started_at=NOW)
    assert (await active(store)).conflicts == {PLATE, SECOND}


async def test_visual_conflict_cannot_be_merged_by_certificate_and_plate(store):
    await store.replace_current_fleet((car("1"),), started_at=NOW)
    await store.replace_current_fleet((car("2", vin="Х" + OTHER[1:]),), base="Beta", started_at=NOW)
    assert (await active(store)).conflicts == {PLATE}


async def test_an_unidentified_visual_owner_cannot_silently_disappear(store):
    await store.replace_current_fleet((car("1"),), started_at=NOW)
    await store.replace_current_fleet((car("2", "no plate", "Х" + VIN[1:]), car("3", SECOND, OTHER)),
                                      base="Beta", started_at=NOW)
    assert (await active(store)).conflicts == {PLATE}


@pytest.mark.parametrize("invalid", ["Х" + VIN[2:], "Х" * 17, "О" + VIN[1:], "Х" + VIN[1:6] + " " + VIN[7:]])
async def test_malformed_vin_cannot_fall_back_to_plate_or_a_peer(store, invalid):
    await store.replace_current_fleet((car("1", vin=invalid),), started_at=NOW)
    await store.replace_current_fleet((car("2"),), base="Beta", started_at=NOW)
    fleet = await active(store)
    assert PLATE in fleet.conflicts and not fleet.codes(PLATE)


async def test_never_use_old_directory_even_when_current_missing_or_plate_retired(store):
    assert not (await active(store)).cards
    await store.replace_current_fleet((car("1"),), started_at=NOW)
    assert (await active(store)).codes(PLATE) == ["1"]
    await store.replace_current_fleet((car("2", SECOND),), started_at=NOW + timedelta(days=1))
    assert not (await active(store)).codes(PLATE)


async def test_same_vin_in_two_bases_is_one_car_and_codes_remain_local(store):
    await store.replace_current_fleet((car("1"),), started_at=NOW)
    await store.replace_current_fleet((car("7", certificate="9988776655"),), base="Beta", started_at=NOW)
    await store.replace_current_fleet((car("1", SECOND, OTHER),), base="Gamma", started_at=NOW)
    fleet = await active(store)
    assert fleet.codes(PLATE) == ["1"]
    assert fleet.cards[PLATE][0].certificate == "1234567890"
    assert fleet.codes(SECOND) == ["Gamma:1"]
    assert not fleet.suffix_is_unique(VIN)  # Distinct VINs share the same six digits.


async def test_cached_suffix_requires_all_three_readable_catalogues_and_unique_tail(store):
    for base in ("Alpha", "Beta"):
        await store.replace_current_fleet((car("1"),), started_at=NOW, base=base)
    assert not (await active(store)).suffix_is_unique(VIN)
    third = car("2", SECOND, "XWEHN512BK0009876")
    await store.replace_current_fleet((third, car("3", "no plate", None)), started_at=NOW, base="Gamma")
    assert not (await active(store)).suffix_is_unique(VIN)
    await store.replace_current_fleet((third, car("3", "no plate", OTHER)),
                                      started_at=NOW + timedelta(minutes=1), base="Gamma")
    assert not (await active(store)).suffix_is_unique(VIN)
    await store.replace_current_fleet((third,), started_at=NOW + timedelta(minutes=2), base="Gamma")
    assert (await active(store)).suffix_is_unique(VIN)
    assert not (await active(store, NOW)).suffix_is_unique(VIN)  # future Gamma
    assert not (await active(store, NOW + timedelta(hours=26, seconds=1))).suffix_is_unique(VIN)


@pytest.mark.parametrize(("problem", "allow"), [
    ("ХWEHN512BK0009876", True), ("ХWEHN512B0009876", True),
    ("Х" + OTHER[1:], False), (OTHER[1:], False), ("", True), (None, False),
])
async def test_suffix_veto_is_local_to_a_real_competitor(store, problem, allow):
    for base in ("Alpha", "Beta"):
        await store.replace_current_fleet((car("1"),), started_at=NOW, base=base)
    safe = car("2", "М666ХО00", "XWEHN512BK0007654")
    await store.replace_current_fleet((safe, car("3", SECOND, problem)), started_at=NOW, base="Gamma")
    fleet = await active(store)
    assert fleet.suffix_is_unique(VIN) is allow
    assert fleet.suffix_is_unique(safe.vin) is (problem is not None)
    assert not fleet.suffix_is_unique(OTHER)
    assert not (await active(store, NOW + timedelta(hours=27))).suffix_is_unique(VIN)


async def test_duplicate_or_unreadable_same_plate_cannot_inherit_a_good_suffix(store):
    for base in ("Alpha", "Beta"):
        await store.replace_current_fleet((car("1"),), started_at=NOW, base=base)
    for i, peer in enumerate([car("3", vin=""), car("3", vin="Х" + VIN[1:]), car("3", vin=VIN[1:])]):
        await store.replace_current_fleet((peer, car("2", SECOND, "XWEHN512BK0007654")),
                                          started_at=NOW + timedelta(minutes=i), base="Gamma")
        assert not (await active(store)).suffix_is_unique(VIN)
    await store.replace_current_fleet((car("1"), car("2")), base="Gamma", started_at=NOW + timedelta(minutes=3))
    assert not (await active(store, NOW + timedelta(minutes=3))).suffix_is_unique(VIN)


@pytest.mark.parametrize(("plate","vin"), [(PLATE, OTHER), (SECOND, VIN)])
async def test_cross_base_identifier_conflicts_are_not_silently_resolved(store, plate, vin):
    await store.replace_current_fleet((car("1"),), started_at=NOW)
    await store.replace_current_fleet((car("9", plate, vin),), started_at=NOW, base="Gamma")
    fleet = await active(store)
    assert not fleet.codes(PLATE) and not fleet.codes(plate)
    assert {plate, PLATE} == fleet.conflicts


async def test_local_duplicates_survive_and_must_not_be_resolved_by_auxiliary_card(store):
    await store.replace_current_fleet((car("1"), car("2")), started_at=NOW)
    await store.replace_current_fleet((car("9"),), started_at=NOW, base="Beta")
    assert len((await active(store)).codes(PLATE)) != 1


async def test_tracker_label_with_another_vin_does_not_override_active_card(store):
    from zakaz.maintenance_monitor import verified_object_bindings
    from zakaz.stels import StelsObject

    await store.replace_current_fleet((car("1"),), started_at=NOW)
    fleet = await active(store)
    for vin in (VIN, OTHER):
        tracker = StelsObject("tracker", PLATE, f"{PLATE} {vin}")
        verified = verified_object_bindings([tracker], {PLATE: "tracker"}, active=fleet)
        assert (PLATE in verified) is (vin == VIN)
