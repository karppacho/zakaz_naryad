import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier

import pytest
from test_contract_check_pilot import Reader
from typer.testing import CliRunner

from zakaz import contract_check_pilot as pilot
from zakaz.cli import app
from zakaz.contract_check_source import BASES


@pytest.fixture
def now(monkeypatch):
    stamp = datetime(2026, 12, 14, 14, tzinfo=pilot.MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: stamp)
    return stamp


def test_cli_once_uses_a_separate_marker_and_legacy_flag_stays_optional(tmp_path, now):
    runner = CliRunner()
    once = runner.invoke(app, ["contract-collect", str(tmp_path / "once"), "--once"])
    normal = runner.invoke(app, ["contract-collect", str(tmp_path / "normal")])

    assert once.exit_code == 0, once.output
    assert normal.exit_code == 0, normal.output
    once_dir = tmp_path / "once" / now.date().isoformat()
    normal_dir = tmp_path / "normal" / now.date().isoformat()
    assert (once_dir / "requested-once").read_bytes() == b""
    assert not (once_dir / "requested").exists()
    assert (normal_dir / "requested").read_bytes() == b""
    assert not (normal_dir / "requested-once").exists()


async def test_once_failure_still_checks_other_bases_without_retry(tmp_path, now):
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=True)
    reader = Reader(now)
    reader.offline.add("Beta")

    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert reader.called == list(BASES)
    assert json.loads((run / "Beta/state.json").read_text(encoding="utf-8"))["detail"] == "Fixture"
    for base in ("Alpha", "Gamma"):
        report = json.loads((run / base / "report.json").read_text(encoding="utf-8"))
        assert report["complete"] is True
        assert report["as_of"] == day.isoformat()

    restarted = Reader(now)
    assert not await pilot.run_requested_pilot(restarted, tmp_path, day)
    assert not restarted.called


async def test_bot_loop_consumes_once_marker_and_does_not_poll_claimed_requests(tmp_path, now, monkeypatch):
    day = now.date()
    pilot.request_contract_pilot(tmp_path, day, once=True)
    reader = Reader(now)
    attempts = []
    original_run = pilot.run_requested_pilot

    async def record_attempt(*args):
        attempts.append(day)
        return await original_run(*args)

    delays = []

    async def tick(delay):
        delays.append(delay)
        if len(delays) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(pilot, "run_requested_pilot", record_attempt)
    monkeypatch.setattr(pilot.asyncio, "sleep", tick)
    reader.offline.add("Beta")

    with pytest.raises(asyncio.CancelledError):
        await pilot.contract_pilot_loop(reader, tmp_path)

    assert reader.called == list(BASES)
    assert attempts == [day]
    assert delays == [5, 5]


async def test_concurrent_workers_cannot_both_claim_the_pass(tmp_path, now):
    day = now.date()
    pilot.request_contract_pilot(tmp_path, day, once=True)
    first, second = Reader(now), Reader(now)
    entered, finish = asyncio.Event(), asyncio.Event()
    do_collect = first.collect_contract_base

    async def wait_on_first_base(base):
        entered.set()
        await finish.wait()
        return await do_collect(base)

    first.collect_contract_base = wait_on_first_base
    task = asyncio.create_task(pilot.run_requested_pilot(first, tmp_path, day))
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert not await pilot.run_requested_pilot(second, tmp_path, day)
        assert not second.called
    finally:
        finish.set()
        assert await task

    assert first.called == list(BASES)


@pytest.mark.parametrize("stop", ["removed", "conflict", "midnight", "interrupted"])
async def test_stopped_pass_never_restarts(tmp_path, now, monkeypatch, stop):
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=True)
    reader = Reader(now)
    do_collect = reader.collect_contract_base

    async def stop_after_first_base(base):
        capture = await do_collect(base)
        if stop == "interrupted":
            raise asyncio.CancelledError
        if stop == "removed":
            (run / "requested-once").unlink()
        if stop == "conflict":
            (run / "requested").touch()
        if stop == "midnight":
            monkeypatch.setattr(pilot, "_today", lambda: now + timedelta(days=1))
        return capture

    reader.collect_contract_base = stop_after_first_base
    if stop == "interrupted":
        with pytest.raises(asyncio.CancelledError):
            await pilot.run_requested_pilot(reader, tmp_path, day)
    else:
        assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert reader.called == ["Alpha"]
    assert (run / "started-once").is_file()
    assert (run / "Alpha/report.json").is_file() is (stop in {"removed", "conflict"})

    monkeypatch.setattr(pilot, "_today", lambda: now)
    restarted = Reader(now)
    assert not await pilot.run_requested_pilot(restarted, tmp_path, day)
    assert not restarted.called
    for flags in ([], ["--once"]):
        result = CliRunner().invoke(app, ["contract-collect", str(tmp_path), *flags])
        assert result.exit_code == 1
        assert "уже начат" in result.output


async def test_pending_yesterday_is_not_claimed_and_today_is_independent(tmp_path, now, monkeypatch):
    old_day = now.date()
    old_run = pilot.request_contract_pilot(tmp_path, old_day, once=True)
    tomorrow = now + timedelta(days=1)
    monkeypatch.setattr(pilot, "_today", lambda: tomorrow)
    reader = Reader(tomorrow)

    assert not await pilot.run_requested_pilot(reader, tmp_path, old_day)
    assert not (old_run / "started-once").exists()
    assert not reader.called
    pilot.request_contract_pilot(tmp_path, tomorrow.date(), once=True)
    assert await pilot.run_requested_pilot(reader, tmp_path, tomorrow.date())
    assert reader.called == list(BASES)


def test_normal_and_once_requests_cannot_be_created_concurrently(tmp_path, now):
    ready = Barrier(2)

    def request(once):
        ready.wait(timeout=3)
        try:
            pilot.request_contract_pilot(tmp_path, now.date(), once=once)
        except ValueError:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(request, [True, False]))
    run = tmp_path / now.date().isoformat()
    assert results.count(True) == 1
    assert (run / "requested").is_file() is results[1]
    assert (run / "requested-once").is_file() is results[0]


@pytest.mark.parametrize("once_first", [False, True])
async def test_conflicting_marker_blocks_creation_and_execution(tmp_path, now, once_first):
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=once_first)
    with pytest.raises(ValueError):
        pilot.request_contract_pilot(tmp_path, day, once=not once_first)
    # A legacy command or external edit can bypass the new creation gate.
    (run / ("requested" if once_first else "requested-once")).touch()
    reader = Reader(now)
    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert not reader.called


@pytest.mark.parametrize("archived_only", [False, True])
async def test_once_refuses_previous_results_for_the_date(tmp_path, now, archived_only):
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day)
    assert await pilot.run_requested_pilot(Reader(now), tmp_path, day)
    (run / "requested").unlink()
    if archived_only:
        run.rename(tmp_path / "earlier-results")
    with pytest.raises(ValueError, match="результат"):
        pilot.request_contract_pilot(tmp_path, day, once=True)


async def test_once_continues_if_one_local_step_fails(tmp_path, now, monkeypatch):
    day = now.date()
    pilot.request_contract_pilot(tmp_path, day, once=True)
    run_base = pilot._run_base
    attempted = []

    async def run_with_io_error(reader, directory, day, base):
        attempted.append(base)
        if base == "Alpha":
            raise OSError("fixture disk error")
        return await run_base(reader, directory, day, base)

    monkeypatch.setattr(pilot, "_run_base", run_with_io_error)
    reader = Reader(now)
    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert attempted == list(BASES)
    assert reader.called == ["Beta", "Gamma"]


async def test_storage_failure_after_claim_cannot_trigger_a_delayed_read(tmp_path, now, monkeypatch):
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=True)
    reader = Reader(now)

    def fail_to_read(*args):
        raise PermissionError("fixture-history-data")

    with monkeypatch.context() as patch:
        patch.setattr(pilot.ContractCheckHistory, "latest_run", fail_to_read)
        with pytest.raises(ValueError, match="Хранилище пилота недоступно"):
            await pilot.run_requested_pilot(reader, tmp_path, day)
    assert (run / "started-once").is_file()
    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert not reader.called


@pytest.mark.parametrize("problem", ["invalid", "denied"])
def test_once_cli_refuses_unavailable_history_without_exposing_details(tmp_path, now, monkeypatch, problem):
    history_path = tmp_path / "history.sqlite3"
    private_detail = "fixture-history-data"
    if problem == "invalid":
        history_path.write_text(private_detail, encoding="utf-8")
    else:
        def fail_to_read(*args):
            raise PermissionError(private_detail)

        monkeypatch.setattr(pilot.ContractCheckHistory, "latest_run", fail_to_read)

    result = CliRunner().invoke(app, ["contract-collect", str(tmp_path), "--once"])
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Хранилище пилота недоступно" in result.output
    assert private_detail not in result.output
    run = tmp_path / now.date().isoformat()
    assert not (run / "requested-once").exists()
    assert not (run / "started-once").exists()
