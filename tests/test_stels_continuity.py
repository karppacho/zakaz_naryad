"""An agreed historical cutoff is not permission to move future kilometres."""
from datetime import timedelta

import pytest
import test_stels_recovery as fixture
from sqlalchemy import select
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
    H,
    _order,
    _track,
)

from zakaz.engine_due import evaluate
from zakaz.engine_due_stels import collect_stels
from zakaz.mileage_daily import run_daily
from zakaz.mileage_fleet import MileageVehicle, StelsBindingEvidence, StelsBindingPeriod, _utc
from zakaz.mileage_ledger import MileageLedger
from zakaz.mileage_recovery_commands import review
from zakaz.stels import StelsObject

sessions = fixture.sessions


async def baseline(sessions):
    from zakaz.stels_baseline import accept_history
    return await accept_history(sessions, through=NOW, now=NOW)


class Client:
    def __init__(self):
        self.rows = [StelsObject(UID, PLATE, PLATE + " " + VIN)]

    async def list_objects(self):
        return self.rows

    async def positions(self, *args):
        raise AssertionError("Не запрашивать незавершённые сутки или чужие треки")


async def test_history_release_transitions_keep_the_same_vehicle_and_do_not_invite(sessions):
    from zakaz.stels_observation import StelsObservation

    ledger = MileageLedger(sessions)
    await ledger.save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    [before] = await review(sessions, NOW)
    assert before["next"] == "confirm_installation"
    assert (await baseline(sessions))["accepted"] == 1
    [first] = await review(sessions, NOW)
    assert first["estimate_km"] == 20240
    client = Client()
    for i, label in enumerate([PLATE, VIN[-6:], PLATE], start=1):
        now = NOW + i * H
        client.rows = [StelsObject(UID, label, PLATE + " " + VIN)]
        await run_daily(sessions, client, now=now)
        async with sessions() as s:
            evidence = await s.get(StelsBindingEvidence, PLATE)
            assert _utc(evidence.verified_since) == CURRENT
            assert _utc(evidence.verified_at) == now
            assert (await s.get(MileageVehicle, PLATE)).gps_km == 240
            events = list(await s.scalars(select(StelsObservation)))
            assert len(events) == i + 1 and all(e.vin == VIN and e.uid == UID for e in events)
        [current] = await review(sessions, now)
        assert current["estimate_km"] == 20240
        assert [a.action for a in evaluate(await collect_stels(sessions, now), {}).alerts] == ["verify"]


async def test_missing_check_cuts_at_last_observation_not_at_restart(sessions):
    await baseline(sessions)
    next_run = NOW + 12 * H - timedelta(minutes=5)
    await run_daily(sessions, Client(), now=next_run)
    async with sessions() as s:
        old = await s.get(StelsBindingPeriod, (PLATE, CURRENT))
        assert old.valid_to and _utc(old.valid_to) == NOW
        assert _utc((await s.get(StelsBindingEvidence, PLATE)).verified_since) == next_run
    from zakaz.stels_recovery import load_recovery

    recovered = (await load_recovery(sessions, next_run))[PLATE]
    assert max(w.end for w in recovered.prior(next_run)) == NOW


async def test_history_acceptance_never_fills_a_gap_or_adds_path_before_repair(sessions):
    await baseline(sessions)
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    async with sessions.begin() as s:
        s.add(_order("021", "20.11.2026 12:00:00", 20100, "Шиномонтаж"))
    [row] = await review(sessions, NOW)
    assert row["gps_km"] == 120 and row["estimate_km"] == 20220
    assert row["services"]["engine"]["confirmed_since_service_km"] == 10100
    assert row["services"]["gearbox"]["estimated_since_service_km"] == 10220
    assert (await baseline(sessions))["already_applied"]
    assert row == (await review(sessions, NOW))[0]


async def test_missing_history_after_acceptance_is_not_stationary(sessions):
    await baseline(sessions)
    [row] = await review(sessions, NOW)
    assert row["next"] == "check_archive" and row["estimate_km"] is None
    assert row["gaps"] == ((END - 24 * H, END),)
    assert not evaluate(await collect_stels(sessions, NOW), {}).alerts


async def test_real_daily_transfer_does_not_move_yesterdays_track_to_the_new_car(sessions):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle
    from zakaz.stels_observation import last_observations
    from zakaz.stels_recovery import load_recovery

    new_plate, new_code, new_vin = "Х456УР799", "V20", "XTA219010N1765432"
    await MileageLedger(sessions).save_day(PLATE, UID, _track(DAY), checked_at=NOW, binding_since=OLD)
    await baseline(sessions)
    store = HistoryStore(sessions)
    cars = (FleetVehicle(CODE, PLATE, "Car", "1111111111", VIN),
            FleetVehicle(new_code, new_plate, "Car", "2222222222", new_vin))
    for base in ("Alpha", "Beta", "Gamma"):
        await store.replace_current_fleet(cars, started_at=NOW + H, base=base)
    client = Client()
    client.rows = [StelsObject(UID, new_plate, f"{new_plate} VIN {new_vin}")]
    now = NOW + 2 * H
    for _ in range(2):
        await run_daily(sessions, client, now=now)
        async with sessions() as session:
            previous = await session.get(MileageVehicle, PLATE)
            current = await session.get(MileageVehicle, new_plate)
            assert previous.uid is None and previous.gps_km is None
            assert current.uid == UID and current.gps_km is None
            assert _utc((await session.get(StelsBindingPeriod, (PLATE, CURRENT))).valid_to) == NOW
            obs = await last_observations(session)
            assert obs[PLATE].checked_at == NOW
            assert obs[new_plate].binding_since == now and obs[new_plate].vin == new_vin
        assert not await load_recovery(sessions, now)
        assert not evaluate(await collect_stels(sessions, now), {}).alerts


async def test_car_vin_change_cannot_extend_a_stable_plate(sessions):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle

    await baseline(sessions)
    now = NOW + H
    other = "XTA219010N1765432"
    client = Client()
    client.rows = [StelsObject(UID, PLATE, f"{PLATE} VIN {other}")]
    for base in ("Alpha", "Beta", "Gamma"):
        await HistoryStore(sessions).replace_current_fleet(
            (FleetVehicle(CODE, PLATE, "Car", "1111111111", other),), started_at=now, base=base,
        )
    await run_daily(sessions, client, now=now)
    async with sessions() as session:
        assert (await session.get(MileageVehicle, PLATE)).status == "binding_review"
        assert _utc((await session.get(StelsBindingPeriod, (PLATE, CURRENT))).valid_to) == NOW
    assert not evaluate(await collect_stels(sessions, now), {}).alerts


async def test_cannot_use_manual_confirmation_to_forge_a_blanket_decision(sessions):
    from zakaz.stels_assignment import Assignment, record_assignment
    from zakaz.stels_baseline import BASELINE_SOURCE

    with pytest.raises(ValueError):
        await record_assignment(sessions, Assignment(PLATE, UID, CODE, VIN, OLD, CURRENT, BASELINE_SOURCE), now=NOW)


def test_cli_requires_explicit_approval_cutoff(tmp_path):
    from rich.text import Text
    from typer.testing import CliRunner

    from zakaz.cli import app

    db = tmp_path / "copy.db"
    db.touch()
    result = CliRunner().invoke(app, ["mileage-accept-history", "--database", str(db)])
    assert result.exit_code == 2 and "--through" in Text.from_ansi(result.output).plain
    assert db.stat().st_size == 0


async def test_last_verified_part_survives_a_later_missed_check(sessions):
    from zakaz.stels_recovery import load_recovery

    await baseline(sessions)
    client = Client()
    await run_daily(sessions, client, now=NOW + H)
    resumed = NOW + 11 * H
    await run_daily(sessions, client, now=resumed)
    plan = (await load_recovery(sessions, resumed))[PLATE]
    assert max(w.end for w in plan.prior(resumed)) == NOW + H
    assert not any(w.end > NOW + H and w.start < resumed for w in plan.prior(resumed))


async def test_first_strong_check_cannot_inherit_an_unseeded_previous_day(sessions):
    from zakaz.stels_baseline import BASELINE_KEY
    from zakaz.storage import ServiceMeta

    async with sessions.begin() as s:
        s.add(ServiceMeta(key=BASELINE_KEY, value=NOW.isoformat()))
    client = Client()
    client.rows = [StelsObject(UID, VIN[-6:], PLATE)]
    later = NOW + 11 * H
    await run_daily(sessions, client, now=later)
    async with sessions() as s:
        assert _utc((await s.get(StelsBindingEvidence, PLATE)).verified_since) == later


async def test_return_from_a_vin_binding_to_direct_starts_a_new_period(sessions):
    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle
    from zakaz.stels_recovery import load_recovery

    await baseline(sessions)
    new_plate, new_code, new_vin = "Х456УР799", "V20", "XTA219010N1765432"
    cars = (FleetVehicle(CODE, PLATE, "Car", "1111111111", VIN),
            FleetVehicle(new_code, new_plate, "Car", "2222222222", new_vin))
    for base in ("Alpha", "Beta", "Gamma"):
        await HistoryStore(sessions).replace_current_fleet(cars, started_at=NOW + H, base=base)
    client = Client()
    client.rows = [StelsObject(UID, new_plate, f"{new_plate} VIN {new_vin}")]
    await run_daily(sessions, client, now=NOW + 2 * H)
    await run_daily(sessions, Client(), now=NOW + 3 * H)
    async with sessions() as s:
        assert (await s.get(MileageVehicle, new_plate)).uid is None
        assert _utc((await s.get(StelsBindingEvidence, PLATE)).verified_since) == NOW + 3 * H
    recovery = await load_recovery(sessions, NOW + 3 * H)
    assert set(recovery) == {PLATE}
    assert max(w.end for w in recovery[PLATE].prior(NOW + 3 * H)) == NOW


async def test_midnight_start_does_not_import_previous_owners_interpolated_segment():
    from zakaz.mileage_day import fetch_day
    from zakaz.stels import GpsPoint

    class Crossing:
        async def positions(self, uid, start, end):
            return [GpsPoint(START + timedelta(minutes=m), 55, 37 + m / 1000)
                    for m in (-10, 10, 20) if start <= START + timedelta(minutes=m) <= end]

    track = await fetch_day(Crossing(), UID, DAY, now=NOW, not_before=START)
    assert sum(end - start for start, end, _ in track.segments) == 600_000
    assert track.first_at == START + timedelta(minutes=10)
