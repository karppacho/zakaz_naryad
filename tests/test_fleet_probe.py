"""One explicit local request; no browser, network or production data."""
import asyncio
import json
import os
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, call

import pytest
from test_fleet_store import store as store

from zakaz.contract_check_source import BASES
from zakaz.fleet_probe import fleet_probe_loop, probe_fleets
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCBackgroundDeferred, OneCReadError, OneCReadWorker

CAR = FleetVehicle("00 01", "А123ВС00", "Test", "1111111111", "XTA210990Y1234567")
OTHER = FleetVehicle("2", "", "Second", "", "")


def service(store):
    worker = SimpleNamespace(current_fleet_vehicles=AsyncMock(return_value=(CAR, OTHER)))
    return CachedHistoryReader(store, worker, fill_queue_busy=AsyncMock(return_value=False))


async def test_probe_classifies_rejected_cells_without_logging_identifiers(store, caplog):
    from dataclasses import replace

    import zakaz.fleet_probe as probe

    cached = service(store)
    values = (None, "ХTA210990Y1234567", "XTA210990Y123456", "XTA21099OY1234567",
              "0" * 17, "XTA210990Y12 34567", "XTA210990Y123456!", "  ")
    cars = (CAR, *(replace(CAR, code=f"test-key-{n}", vin=v) for n, v in enumerate(values)))
    cached.reader.current_fleet_vehicles.return_value = cars
    with caplog.at_level("INFO", logger=probe.__name__):
        response = await probe_fleets(cached)
    row = response["Alpha"]
    assert (row["blank_vin"], row["unresolved_vin"]) == (1, 7)
    assert (row["visual_vin"], row["vin_review"]) == (1, 6)
    assert row["vin_issues"] == {"unread": 1, "non_ascii": 1, "length": 2, "forbidden_letter": 1,
                                 "placeholder": 1, "whitespace": 1, "other_character": 1}
    for token in (CAR.registration, CAR.registration_certificate, CAR.vin, "test-key-", *values[1:-1]):
        assert token not in caplog.text and token not in str(response)
    assert await store.current_fleet_snapshot(base="Alpha") is None
    issues = probe.rejected_vin_details(cars)
    assert len(issues) == 7
    assert issues["test-key-1"]["positions"] == {"non_ascii": [1]}
    assert issues["test-key-1"]["visual_candidate"] is True
    assert issues["test-key-3"]["positions"] == {"forbidden_letter": [9]}
    assert issues["test-key-5"]["length"] == 18
    assert not issues["test-key-2"]["visual_candidate"]
    assert all(v not in str(issues) for v in values[1:-1])


async def test_probe_distinguishes_changes_between_two_rejected_spellings(store):
    from dataclasses import replace

    from zakaz.fleet_probe import _comparison

    mixed = replace(CAR, vin="Х" + CAR.vin[1:])
    for base in BASES:
        await store.replace_current_fleet((mixed,), base=base, started_at=datetime.now(UTC))
        old = await store.current_fleet_snapshot(base=base)
        assert not any(_comparison(base, (mixed,), old)["changed"].values())
        changed = _comparison(base, (replace(mixed, vin=mixed.vin[:-1] + "9"),), old)
        assert changed["changed"]["vin_visual"] == 1
        assert changed["changed"]["vin"] == 0


async def test_probe_accepts_late_request_once_and_never_mutates_snapshots(store, tmp_path):
    cached = service(store)
    stamp = datetime(2026, 12, 15, tzinfo=UTC)
    for base in BASES:
        await store.replace_current_fleet((CAR,), started_at=stamp, base=base)
    before = [await store.current_fleet_snapshot(base=b) for b in BASES]
    # Simulate a request for a previous launch. The listener must not consume it.
    stale = tmp_path / "old.ready"
    stale.touch()
    sleeps = 0

    async def tick(_):
        nonlocal sleeps
        sleeps += 1
        if sleeps == 3:
            gate = next(tmp_path.glob("*.waiting"))
            os.utime(gate, (1, 1))
            gate.rename(gate.with_suffix(".ready"))
        elif sleeps > 4:
            raise asyncio.CancelledError
        else:
            assert cached.reader.current_fleet_vehicles.await_count == (0 if sleeps < 3 else 3)

    with pytest.raises(asyncio.CancelledError):
        await fleet_probe_loop(cached, tmp_path, sleep=tick)
    assert cached.reader.current_fleet_vehicles.await_args_list == [call(base=b, probe=True, evidence=ANY) for b in BASES]
    assert stale.exists() and not list(tmp_path.glob("*.waiting"))
    assert len(list(tmp_path.glob("*.consumed"))) == 1
    result, = tmp_path.glob("*.result.json")
    text = result.read_text("utf-8")
    assert CAR.registration not in text and CAR.vin not in text and CAR.registration_certificate not in text
    by_base = json.loads(text)["bases"]
    for base in BASES:
        assert by_base[base]["codes"] == 2 and by_base[base]["added"] == 1
        assert by_base[base]["blank_vin"] == 1 and by_base[base]["missing"] == 0
    assert [await store.current_fleet_snapshot(base=b) for b in BASES] == before


async def test_probe_reports_actual_source_for_each_directory(store):
    cached = service(store)

    async def read(*, base, probe, evidence):
        assert probe
        evidence.source = dict(zip(BASES, ("xlsx", "text", "grid"), strict=True))[base]
        if base == "Alpha":
            evidence.expected_count = 1
        return (CAR,)

    cached.reader.current_fleet_vehicles.side_effect = read
    results = await probe_fleets(cached)
    assert [results[base]["source"] for base in BASES] == ["xlsx", "text", "grid"]
    assert results["Alpha"]["form_count"] == 1
    assert results["Beta"]["form_count"] is None


async def test_probe_validates_each_base_without_leaking_errors(store):
    cached = service(store)
    cached.reader.current_fleet_vehicles.side_effect = [(CAR,), OneCReadError(CAR.registration), (CAR, CAR)]
    result = await probe_fleets(cached)
    assert result["Alpha"]["codes"] == 1 and result["Alpha"]["previous"] is None
    assert result["Beta"] == {"error": "OneCReadError"}
    assert result["Gamma"] == {"error": "ValueError"}
    assert CAR.registration not in str(result)
    for base in BASES:
        assert await store.current_fleet_snapshot(base=base) is None


@pytest.mark.parametrize("busy", ["browser", "queue", "worker", "after-first"])
async def test_probe_yields_to_existing_work_and_does_not_replay(store, busy):
    cached = service(store)
    if busy == "browser":
        await cached._browser.acquire()
    if busy == "queue":
        cached._fill_queue_busy.return_value = True
    if busy == "worker":
        cached.reader.current_fleet_vehicles.side_effect = OneCBackgroundDeferred()
    if busy == "after-first":
        cached._fill_queue_busy.side_effect = [False, True]
    result = await probe_fleets(cached)
    assert cached.reader.current_fleet_vehicles.await_count == int(busy in ("worker", "after-first"))
    assert result["Beta"] == result["Gamma"] == {"deferred": True}


async def test_probe_cancellation_releases_browser_without_starting_next_base(store):
    cached = service(store)
    cached.reader.current_fleet_vehicles.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await probe_fleets(cached)
    assert not cached._browser.locked()
    cached.reader.current_fleet_vehicles.assert_awaited_once_with(base="Alpha", probe=True, evidence=ANY)


async def test_probe_uses_only_existing_worker_and_does_not_restart_it(store, tmp_path):
    backend = Mock()
    backend.pump.side_effect = lambda: time.sleep(0.005)
    backend.current_fleet_vehicles.return_value = (CAR,)
    reader = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend)
    cached = CachedHistoryReader(store, reader)
    assert all(row == {"deferred": True} for row in (await probe_fleets(cached)).values())
    backend.start.assert_not_called()
    try:
        await reader.start()
        report = await probe_fleets(cached)
        assert [row["codes"] for row in report.values()] == [1, 1, 1]
        assert all(c.kwargs.get("prefer_excel") is True for c in backend.current_fleet_vehicles.call_args_list)
        assert [c.kwargs.get("base", "Alpha") for c in backend.current_fleet_vehicles.call_args_list] == list(BASES)
    finally:
        await reader.close()
    assert all(row == {"deferred": True} for row in (await probe_fleets(cached)).values())
    backend.start.assert_called_once()
    backend.close.assert_called_once()


@pytest.mark.parametrize("enabled", [False, True])
async def test_scheduled_fleet_excel_is_opt_in(tmp_path, enabled):
    backend = Mock()
    backend.pump.side_effect = lambda: time.sleep(0.005)
    backend.current_fleet_vehicles.return_value = (CAR,)
    reader = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend,
                            **({"fleet_excel_enabled": True} if enabled else {}))
    try:
        for base in BASES:
            assert await reader.current_fleet_vehicles(base=base) == (CAR,)
            assert backend.current_fleet_vehicles.call_args.kwargs.get("prefer_excel", False) is enabled
    finally:
        await reader.close()


async def test_probe_restart_does_not_replay_an_interrupted_request(store, tmp_path):
    cached = service(store)
    cached.reader.current_fleet_vehicles.side_effect = asyncio.CancelledError

    async def request(_):
        gate, = tmp_path.glob("*.waiting")
        gate.rename(gate.with_suffix(".ready"))

    async def stop(_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await fleet_probe_loop(cached, tmp_path, sleep=request)
    with pytest.raises(asyncio.CancelledError):
        await fleet_probe_loop(cached, tmp_path, sleep=stop)
    cached.reader.current_fleet_vehicles.assert_awaited_once_with(base="Alpha", probe=True, evidence=ANY)
    assert len(list(tmp_path.glob("*.consumed"))) == 1
    assert not list(tmp_path.glob("*.result.json"))


async def test_probe_report_file_failure_does_not_repeat_or_disable_listener(store, tmp_path, monkeypatch):
    cached = service(store)
    path_type = type(tmp_path)
    rename = path_type.rename
    served = 0

    def fail_publish(path, target):
        if path.suffix == ".tmp":
            raise PermissionError
        return rename(path, target)

    async def tick(seconds):
        nonlocal served
        if seconds == 5:
            return
        if served:
            raise asyncio.CancelledError
        gate, = tmp_path.glob("*.waiting")
        gate.rename(gate.with_suffix(".ready"))
        served += 1

    monkeypatch.setattr(path_type, "rename", fail_publish)
    with pytest.raises(asyncio.CancelledError):
        await fleet_probe_loop(cached, tmp_path, sleep=tick)
    assert cached.reader.current_fleet_vehicles.await_count == 3
    assert len(list(tmp_path.glob("*.consumed"))) == 1
