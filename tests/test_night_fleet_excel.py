"""Nightly XLSX sync through the read worker and a temporary SQLite cache."""

import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

from test_fleet_store import store as store

from zakaz import fleet_sync
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCReadError, OneCReadWorker


async def test_night_xlsx_uses_per_base_snapshot_and_retries_only_the_failed_base(store, tmp_path, monkeypatch):
    cutoff = datetime(2026, 12, 21, 19, tzinfo=UTC)
    captured_at = cutoff + timedelta(minutes=15)
    previous_at = cutoff - timedelta(days=1)

    class NightClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return captured_at.astimezone(tz)

    monkeypatch.setattr(fleet_sync, "datetime", NightClock)
    new_fleet = {
        "Alpha": FleetVehicle("001", "А101АА77", "Alpha new", "0000000001"),
        "Beta": FleetVehicle("002", "А102АА77", "Beta new", "0000000002"),
        "Gamma": FleetVehicle("003", "А103АА77", "Gamma new", "0000000003"),
    }
    for base in ("Alpha", "Beta"):
        previous = replace(new_fleet[base], code=f"00 {new_fleet[base].code[-1]}", model=f"{base} old")
        await store.replace_current_fleet((previous,), base=base, started_at=previous_at)
    previous_beta = await store.current_fleet_snapshot(base="Beta")
    assert await store.current_fleet_snapshot(base="Gamma") is None

    read_calls = []

    async def run_night(*, fail_beta):
        def read_fleet(_cancelled, *, base, prefer_excel, evidence):
            read_calls.append((base, prefer_excel, getattr(evidence, "previous_codes", None)))
            if base == "Beta" and fail_beta:
                raise OneCReadError("Beta export failed")
            if evidence is not None:
                evidence.source = "xlsx"
                evidence.expected_count = None
            return (new_fleet[base],)

        backend = Mock()
        backend.pump.side_effect = lambda: time.sleep(0.005)
        backend.current_fleet_vehicles.side_effect = read_fleet
        worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend, fleet_excel_enabled=True)
        try:
            await worker.start()  # As in bot startup; an Beta-only retry cannot launch a worker.
            cached = fleet_sync.CachedHistoryReader(store, worker)
            await fleet_sync._night_catalogues(cached, cutoff, reconcile=None)
        finally:
            await worker.close()

    await run_night(fail_beta=True)

    assert read_calls == [
        ("Alpha", True, frozenset({"001"})),
        ("Beta", True, frozenset({"002"})),
        ("Gamma", True, frozenset()),
    ]
    assert await store.current_fleet_snapshot(base="Beta") == previous_beta
    assert await store.current_fleet_time(base="Beta") == previous_at
    confirmed = {}
    for base in ("Alpha", "Gamma"):
        snapshot = await store.current_fleet_snapshot(base=base)
        assert snapshot["base"] == base
        assert [(row["code"], row["model"]) for row in snapshot["vehicles"]] == [
            (new_fleet[base].code, new_fleet[base].model),
        ]
        assert await store.current_fleet_time(base=base) == captured_at
        confirmed[base] = snapshot

    read_calls.clear()
    await run_night(fail_beta=False)

    assert read_calls == [("Beta", True, frozenset({"002"}))]
    snapshot = await store.current_fleet_snapshot(base="Beta")
    assert [(row["code"], row["model"]) for row in snapshot["vehicles"]] == [("002", "Beta new")]
    assert await store.current_fleet_time(base="Beta") == captured_at
    for base, snapshot in confirmed.items():
        assert await store.current_fleet_snapshot(base=base) == snapshot
