"""An explicit write request must never be confused with a read-only probe."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from pydantic import ValidationError
from test_fleet_store import store as store

from zakaz import fleet_sync
from zakaz.catalog_import_once import serve_import_once
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.one_c_worker import OneCReadError


def _result(kind):
    return SimpleNamespace(rows=(("private " + kind, "0002", "0004"),), expected_count=1, source="text")


def _reader(store, pick, busy=None):
    return fleet_sync.CachedHistoryReader(store, SimpleNamespace(pick_catalog=pick), fill_queue_busy=busy,
                                          pick_catalogs_enabled=True)


def test_explicit_import_needs_separate_opt_in(tmp_path, monkeypatch):
    monkeypatch.delenv("ZAKAZ_ONE_C_CATALOG_IMPORT_ONCE_DIR", raising=False)
    normal = Settings(_env_file=None, one_c_read_enabled=True, one_c_pick_catalogs_enabled=True,
                      one_c_fleet_probe_dir=tmp_path)
    assert normal.one_c_catalog_import_once_dir is None
    with pytest.raises(ValidationError):
        Settings(_env_file=None, one_c_read_enabled=True, one_c_pick_catalogs_enabled=False,
                 one_c_catalog_import_once_dir=tmp_path)


async def _request(reader, directory):
    steps = 0

    async def claim(_):
        nonlocal steps
        waiting, = directory.glob("*.waiting")
        reader.reader.pick_catalog.assert_not_awaited()
        if steps == 0:
            waiting.with_suffix(".ready").touch()
        else:
            waiting.rename(waiting.with_suffix(".import"))
        steps += 1

    (directory / "previous.import").touch()
    await serve_import_once(reader, directory, sleep=claim)
    assert steps == 2 and (directory / "previous.import").exists()
    assert not list(directory.glob("*.waiting")) and len(list(directory.glob("*.consumed"))) == 1
    receipt, = directory.glob("*.result.json")
    text = receipt.read_text("utf-8")
    assert "private" not in text
    return json.loads(text)["catalogs"]


async def test_single_live_request_and_fresh_reads_do_not_consume_night(store, tmp_path, monkeypatch):
    monkeypatch.setattr(fleet_sync, "seconds_until_background_window", lambda *args: 100)
    pick = AsyncMock(side_effect=[_result("works"), _result("materials")])
    reader = _reader(store, pick)
    catalogue = CatalogStore(store.sessions)
    before = datetime.now(UTC)
    info = await _request(reader, tmp_path)
    assert pick.await_args_list == [call("works", probe=True), call("materials", probe=True)]
    for kind in ("works", "materials"):
        status = await catalogue.status(kind)
        assert status.complete and status.origin == "list" and status.count == 1
        assert status.imported_at >= before
        assert info[kind]["imported_at"] == status.imported_at.isoformat()
        assert info[kind]["count"] == 1
    assert (await catalogue.materials()).items[0].article == "0004"
    cutoff = datetime.now(UTC) + timedelta(hours=1)
    with pytest.raises(fleet_sync.OneCBackgroundDeferred):
        await reader.ensure_pick_catalogs(cutoff=cutoff)
    assert pick.await_count == 2
    monkeypatch.setattr(fleet_sync, "_night_budget", lambda: 60)
    monkeypatch.setattr(fleet_sync, "seconds_until_background_window", lambda *args: 0)
    pick.side_effect = [_result("works"), _result("materials")]
    await reader.ensure_pick_catalogs(cutoff=cutoff)
    assert pick.await_args_list[2:] == [call("works"), call("materials")]


@pytest.mark.parametrize("reason", ["queue", "short", "restore", "newer"])
async def test_partial_run_preserves_previous_materials(store, tmp_path, reason):
    catalog = CatalogStore(store.sessions)
    stamp = datetime.now(UTC) + timedelta(days=1 if reason == "newer" else -1)
    previous = await catalog.replace_verified_list("materials", (("original", "", ""),),
                                                   expected_count=1, started_at=stamp)
    error = OneCReadError("private message")
    error.catalog_stage = "restore"
    short = _result("materials")
    short.expected_count = 2
    pick = AsyncMock(side_effect=[_result("works"), error if reason == "restore" else short])
    reader = _reader(store, pick, AsyncMock(side_effect=[False, reason == "queue"]))
    result = await _request(reader, tmp_path)
    assert result["works"]["count"] == 1
    assert "imported_at" not in result["materials"]
    assert (await catalog.status("materials")) == previous
    assert (await catalog.materials()).items[0].name == "original"
    assert not reader._browser.locked() and not reader._bulk_scanning
    assert pick.await_count == (1 if reason in ("queue", "newer") else 2)


async def test_cancelled_and_stale_requests_never_restart(store, tmp_path):
    pick = AsyncMock()
    reader = _reader(store, pick)
    stale = None

    async def cancel(_):
        nonlocal stale
        waiting, = tmp_path.glob("*.waiting")
        if stale is None:
            stale = waiting.with_suffix(".import")
            waiting.rename(stale)
        else:
            assert stale.exists() and stale.stem != waiting.stem
        raise asyncio.CancelledError

    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await serve_import_once(reader, tmp_path, sleep=cancel)
        assert not list(tmp_path.glob("*.waiting"))
    pick.assert_not_awaited()


async def test_restore_failure_stops_before_second_list(store, tmp_path):
    error = OneCReadError("private form")
    error.catalog_stage = "restore"
    pick = AsyncMock(side_effect=error)
    result = await _request(_reader(store, pick), tmp_path)
    assert result["works"]["stage"] == "restore"
    assert result["materials"]["skipped"]
    pick.assert_awaited_once_with("works", probe=True)
    assert await CatalogStore(store.sessions).status("works") is None


async def test_interrupt_after_claim_releases_worker_and_does_not_replay(store, tmp_path):
    pick = AsyncMock(side_effect=[_result("works"), asyncio.CancelledError()])
    reader = _reader(store, pick)
    with pytest.raises(asyncio.CancelledError):
        await _request(reader, tmp_path)
    assert len(list(tmp_path.glob("*.consumed"))) == 1
    assert not list(tmp_path.glob("*.result.json"))
    assert not reader._browser.locked() and not reader._bulk_scanning
    catalog = CatalogStore(store.sessions)
    assert (await catalog.status("works")).complete
    assert await catalog.status("materials") is None

    async def cancel(_):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await serve_import_once(_reader(store, pick), tmp_path, sleep=cancel)
    assert pick.await_count == 2
    assert not list(tmp_path.glob("*.waiting"))
