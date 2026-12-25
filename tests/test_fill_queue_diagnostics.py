import logging
import re
import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_local_bot_launch import KIT, import_helper

from zakaz.fill_dispatch import FillQueueRunner
from zakaz.fill_jobs import FillJobStore
from zakaz.storage import Base


@pytest.fixture
def console(caplog):
    formatter = import_helper("queue_diagnostic_formatter", KIT / "run_local_bot.py").SafeConsoleFormatter(())
    caplog.set_level(logging.INFO, logger="zakaz.fill_dispatch")

    def messages():
        records = [r for r in caplog.records if r.name == "zakaz.fill_dispatch"]
        assert all(not r.exc_info and "PRIVATE" not in r.getMessage() for r in records)
        return [formatter.format(r) for r in records]

    return messages


def _runner(store):
    never = AsyncMock(side_effect=AssertionError("unexpected external action"))
    return FillQueueRunner(store, never, never, never, save_test=never, recheck=never)


def _check_failure(lines, stage, error, sqlite):
    assert len(lines) == 3
    assert lines[0].startswith("WARNING: zakaz.fill_dispatch._work:")
    assert re.fullmatch(
        rf"INFO: Fill queue failure: stage={stage} error={error} sqlite={sqlite} elapsed_ms=\d+",
        lines[1],
    )
    assert re.fullmatch(r"INFO: Fill queue check succeeded: stage=claim elapsed_ms=\d+", lines[2])


async def test_empty_queue_read_lock_repeats_once_then_logs_first_success(tmp_path, console):
    path = tmp_path / "synthetic.sqlite3"
    engine = create_async_engine(
        URL.create("sqlite+aiosqlite", database=str(path)), connect_args={"timeout": 0.05},
    )
    try:
        async with engine.begin() as conn:
            assert (await conn.exec_driver_sql("PRAGMA journal_mode=delete")).scalar() == "delete"
            await conn.run_sync(Base.metadata.create_all)
        runner = _runner(FillJobStore(async_sessionmaker(engine, expire_on_commit=False)))
        # A SELECT with unread rows holds a shared lock even on an unrelated table.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as reader:
            cursor = reader.execute("SELECT name FROM sqlite_schema")
            assert cursor.fetchone()
            waits = []

            async def idle(event):
                waits.append("backoff" if event is runner.stopping else "empty")
                if len(waits) == 2:
                    cursor.close()
                if len(waits) == 4:
                    runner.stopping.set()

            runner._idle = idle
            await runner._work()
            assert waits == ["backoff", "backoff", "empty", "empty"]
            runner.fill.assert_not_awaited()
        _check_failure(console(), "claim", "OperationalError", "BUSY")
    finally:
        await engine.dispose()


async def _run_steps(steps, *, execution=None):
    store = SimpleNamespace(claim=AsyncMock(side_effect=steps))
    runner = _runner(store)
    if execution is not None:
        runner._run_claim = AsyncMock(side_effect=execution)

    async def idle(event):
        if store.claim.await_count >= len(steps):
            runner.stopping.set()

    runner._idle = idle
    await runner._work()
    assert store.claim.await_count == len(steps)
    runner.fill.assert_not_awaited()


async def test_healthy_polling_is_silent(console):
    await _run_steps([None, None, None])
    assert console() == []


async def test_execution_failure_is_not_reported_as_job_recovery(console):
    job = SimpleNamespace(held_form_token=None, id="PRIVATE-JOB")
    private_error = type("PRIVATE_EXCEPTION_NAME", (Exception,), {})
    error = private_error("PRIVATE TEXT")
    error.sqlite_errorcode = sqlite3.SQLITE_BUSY  # Not an SQLite error.
    await _run_steps([job, job, None, None], execution=[error, error])
    _check_failure(console(), "execute", "other", "-")


@pytest.mark.parametrize(("code", "label"), [
    (sqlite3.SQLITE_LOCKED_SHAREDCACHE, "LOCKED"),
    (sqlite3.SQLITE_BUSY_RECOVERY, "BUSY"),
    (sqlite3.SQLITE_READONLY, str(sqlite3.SQLITE_READONLY)),
    ("PRIVATE ERROR CODE", "-"),
])
async def test_original_sqlite_error_only_and_no_statement_or_parameters(console, code, label):
    original = sqlite3.OperationalError("PRIVATE-DETAIL")
    original.sqlite_errorcode = code
    wrapped = OperationalError("SELECT PRIVATE-SQL", ("PRIVATE-ID",), original)
    await _run_steps([wrapped, wrapped, None, None])
    _check_failure(console(), "claim", "OperationalError", label)


async def test_new_failure_after_success_is_reported_again(console):
    error = TimeoutError("PRIVATE")
    await _run_steps([error, None, error, None])
    lines = console()
    _check_failure(lines[:3], "claim", "TimeoutError", "-")
    _check_failure(lines[3:], "claim", "TimeoutError", "-")


async def test_elapsed_time_is_for_the_failed_step_not_the_previous_poll(console, monkeypatch):
    ticks = iter([1.0, 9.0, 9.25, 30.0, 30.125])
    monkeypatch.setattr("zakaz.fill_dispatch.monotonic", lambda: next(ticks))
    error = sqlite3.OperationalError("PRIVATE")
    error.sqlite_errorcode = sqlite3.SQLITE_LOCKED
    await _run_steps([SimpleNamespace(held_form_token=None), None], execution=[error])
    lines = console()
    _check_failure(lines, "execute", "OperationalError", "LOCKED")
    assert lines[1].endswith("elapsed_ms=250")
    assert lines[2].endswith("elapsed_ms=125")
