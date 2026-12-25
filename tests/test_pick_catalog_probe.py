"""Dry-run requests write aggregate reports, never catalogue items or status."""

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from test_fleet_store import store as store

from zakaz.catalog_store import CatalogStore
from zakaz.fleet_probe import fleet_probe_loop, probe_pick_catalogs
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_worker import OneCBackgroundDeferred, OneCReadError


async def test_pick_probe_isolated_protocol_counts_duplicates_without_import(store, tmp_path):
    duplicate = ("sensitive duplicate name", "sensitive code", "sensitive article")
    old = ("sensitive old name", "", "")
    new = ("sensitive new name", "", "")
    catalogue = CatalogStore(store.sessions)
    original = await catalogue.replace_verified_list(
        "works", (duplicate, duplicate, old), expected_count=3, started_at=datetime(2026, 12, 21, tzinfo=UTC),
    )
    before = await catalogue.works()
    worker = SimpleNamespace(pick_catalog=AsyncMock(side_effect=[
        SimpleNamespace(rows=(duplicate, new, new), expected_count=3, source="xlsx"),
        SimpleNamespace(rows=(new,), expected_count=1, source="grid"),
    ]))
    cached = CachedHistoryReader(store, worker)
    directory = tmp_path / "pick-catalogs"
    # Neither a vehicle request nor a previous process's pick request can trigger this probe.
    (tmp_path / "vehicle.ready").touch()
    directory.mkdir()
    (directory / "previous.ready").touch()

    async def request(_):
        remaining, = directory.glob("*.waiting")
        if worker.pick_catalog.await_count:
            raise asyncio.CancelledError
        remaining.rename(remaining.with_suffix(".ready"))

    with pytest.raises(asyncio.CancelledError):
        await fleet_probe_loop(cached, directory, sleep=request, pick_catalogs=True)
    assert worker.pick_catalog.await_args_list == [call("works", probe=True), call("materials", probe=True)]
    assert (tmp_path / "vehicle.ready").exists() and (directory / "previous.ready").exists()
    assert len(list(directory.glob("*.consumed"))) == 1
    result, = directory.glob("*.result.json")
    text = result.read_text("utf-8")
    assert "sensitive" not in text
    report = json.loads(text)
    assert report["started_at"] <= report["finished_at"] and "bases" not in report
    assert report["catalogs"] == {
        "works": {"source": "xlsx", "count": 3, "expected_count": 3, "added": 2, "missing": 2},
        "materials": {"source": "grid", "count": 1, "expected_count": 1, "added": None, "missing": None},
    }
    assert await catalogue.status("works") == original
    assert await catalogue.works() == before
    assert await catalogue.status("materials") is None


@pytest.mark.parametrize("stage, public_stage", [("restore", "restore"), ("private path", "read")])
async def test_pick_probe_redacts_errors_and_stages(store, stage, public_stage, caplog):
    error = OneCReadError("sensitive exception text")
    error.catalog_stage = stage
    worker = SimpleNamespace(pick_catalog=AsyncMock(side_effect=[
        error, SimpleNamespace(rows=(("item", "", ""),), expected_count=2, source="text"),
    ]))
    cached = CachedHistoryReader(store, worker)

    report = await probe_pick_catalogs(cached)

    assert report == {
        "works": {"error": "OneCReadError", "stage": public_stage},
        "materials": {"error": "ValueError", "stage": "compare"},
    }
    assert "sensitive" not in caplog.text and "private path" not in caplog.text
    assert await CatalogStore(store.sessions).status("materials") is None


async def test_pick_probe_leaves_both_lists_deferred_when_browser_becomes_busy(store):
    worker = SimpleNamespace(pick_catalog=AsyncMock(side_effect=OneCBackgroundDeferred))
    cached = CachedHistoryReader(store, worker)

    report = await probe_pick_catalogs(cached)

    assert report == {
        "works": {"deferred": True, "stage": "availability"},
        "materials": {"deferred": True, "stage": "availability"},
    }
    worker.pick_catalog.assert_awaited_once_with("works", probe=True)
