from datetime import timedelta

import pytest
from sqlalchemy import delete, select
from test_stels_recovery import (
    CODE,
    CURRENT,
    DAY,
    END,
    NOW,
    OLD,
    PLATE,
    START,
    UID,
    VIN,
    Archive,
    H,
    _order,
    _prove,
    _track,
)
from test_stels_recovery import sessions as sessions

from zakaz.mileage_day import DayTrack
from zakaz.mileage_fleet import AUTO_IDENTITY_BASIS, StelsBindingPeriod
from zakaz.mileage_ledger import MileageLedger, StelsTrackVersion
from zakaz.stels import StelsObject
from zakaz.stels_archive import backfill
from zakaz.storage import FleetOrderRow

ONE_DAY = timedelta(days=1)


async def _include_previous_day(sessions):
    async with sessions.begin() as session:
        await session.execute(delete(FleetOrderRow).where(FleetOrderRow.number == "020"))
        session.add(_order("019", "18.11.2026", 20000))
    await _prove(sessions)


async def test_unattempted_day_precedes_an_eligible_partial_retry(sessions):
    await _include_previous_day(sessions)
    original = _track(DAY)
    partial = DayTrack(DAY, original.segments[:3], 4, START, START + 3 * H, "partial")
    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, partial, checked_at=NOW - ONE_DAY, binding_since=OLD)
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1

    states = await ledger.day_states(PLATE, UID, DAY - ONE_DAY, DAY, binding_since=OLD)
    assert states[DAY - ONE_DAY].checked_at == NOW
    assert states[DAY].checked_at == NOW - ONE_DAY
    assert len(archive.calls) == 1


async def test_fetch_respects_attempt_budget_even_when_save_reports_false(sessions, monkeypatch):
    await _include_previous_day(sessions)
    archive = Archive()

    async def concurrent_replacement(*_args, **_kwargs):
        return False

    monkeypatch.setattr(MileageLedger, "save_day", concurrent_replacement)

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 0
    assert len(archive.calls) == 1


async def test_covered_part_of_a_globally_partial_day_needs_no_refresh(sessions):
    noon = START + 12 * H
    await _prove(sessions, start=noon)
    complete = _track(DAY)
    partial = DayTrack(DAY, complete.segments[12:], 13, noon, END, "partial")
    await MileageLedger(sessions).save_day(PLATE, UID, partial, checked_at=NOW - ONE_DAY, binding_since=OLD)
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 0
    assert not archive.calls


async def test_continuous_history_keeps_context_on_both_sides_of_a_key_change(sessions):
    cut = START + 12 * H
    async with sessions.begin() as session:
        original = await session.get(StelsBindingPeriod, (PLATE, OLD))
        original.valid_to = cut
        session.add(StelsBindingPeriod(
            plate=PLATE, uid=UID, vehicle_code=CODE, valid_from=cut, valid_to=END + 8 * H,
            basis=AUTO_IDENTITY_BASIS,
        ))
    await _prove(sessions)
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=2) == 2

    assert archive.calls
    assert all(uid == UID and start < cut < end < CURRENT for uid, start, end in archive.calls)
    async with sessions() as session:
        assert set(await session.scalars(select(StelsTrackVersion.binding_since))) == {
            OLD.replace(tzinfo=None), cut.replace(tzinfo=None),
        }


@pytest.mark.parametrize("target_changed", [False, True])
async def test_inflight_registry_change_is_checked_for_the_target_only(sessions, target_changed):
    await _prove(sessions)

    class ChangingRegistry(Archive):
        async def list_objects(self):
            if not self.calls:
                return await super().list_objects()
            if target_changed:
                return [StelsObject(UID, PLATE, VIN)]
            return [*(await super().list_objects()), StelsObject("other", "А999АА77")]

    archive = ChangingRegistry()
    if target_changed:
        with pytest.raises(ValueError):
            await backfill(sessions, archive, PLATE, now=NOW, budget=1)
    else:
        assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1
    assert len(archive.calls) == 1
    async with sessions() as session:
        assert bool(list(await session.scalars(select(StelsTrackVersion)))) == (not target_changed)


async def test_partial_retries_prioritize_oldest_check_and_cooldown(sessions):
    await _include_previous_day(sessions)
    ledger = MileageLedger(sessions)
    for day, age in ((DAY - ONE_DAY, 2 * ONE_DAY), (DAY, ONE_DAY)):
        await ledger.save_day(
            PLATE, UID, DayTrack(day, (), 0, None, None, "no_data"), checked_at=NOW - age, binding_since=OLD,
        )
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1
    states = await ledger.day_states(PLATE, UID, DAY - ONE_DAY, DAY, binding_since=OLD)
    assert states[DAY - ONE_DAY].checked_at == NOW
    assert states[DAY].checked_at == NOW - ONE_DAY

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=2) == 1
    assert len(archive.calls) == 2


async def test_strict_midnight_gap_is_eligible_even_when_the_saved_day_is_complete(sessions):
    await _prove(sessions, start=START)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW - ONE_DAY, binding_since=OLD)
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1
    assert len(archive.calls) == 1
    assert archive.calls[0][1] == START


async def test_disjoint_proofs_for_one_day_use_separate_contexts_and_one_version(sessions):
    closed, resumed, end = START + 4 * H, START + 5 * H, START + 8 * H
    await _prove(sessions, end=closed)
    await _prove(sessions, start=resumed, end=end)
    archive = Archive()

    assert await backfill(sessions, archive, PLATE, now=NOW, budget=1) == 1

    assert len(archive.calls) == 2
    assert archive.calls[0][2] < closed < archive.calls[1][1] == resumed
    assert archive.calls[1][2] < end
    async with sessions() as session:
        [row] = await session.scalars(select(StelsTrackVersion))
        assert row.segment_count == 5


async def test_revocation_discovered_before_positions_leaves_track_api_unused(sessions):
    from zakaz.stels_assignment import revoke_assignment

    proof = await _prove(sessions)

    class Revoked(Archive):
        async def list_objects(self):
            assert await revoke_assignment(sessions, proof, now=NOW)
            return await super().list_objects()

    archive = Revoked()
    with pytest.raises(ValueError):
        await backfill(sessions, archive, PLATE, now=NOW, budget=1)
    assert not archive.calls
