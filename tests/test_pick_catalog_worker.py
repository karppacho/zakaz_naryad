"""Selection-list admission and browser dispatch with synthetic browser objects."""

import asyncio
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError
from test_one_c_worker import Backend, worker

from zakaz.config import Settings
from zakaz.one_c_worker import (
    OneCBackgroundDeferred,
    OneCReadError,
    OneCUnavailableError,
    _BrowserSession,
)


def test_pick_catalogs_are_opt_in_and_require_read(monkeypatch):
    monkeypatch.delenv("ZAKAZ_ONE_C_PICK_CATALOGS_ENABLED", raising=False)
    assert not Settings(_env_file=None, one_c_read_enabled=False).one_c_pick_catalogs_enabled
    with pytest.raises(ValidationError, match="включите чтение 1С"):
        Settings(_env_file=None, one_c_pick_catalogs_enabled=True, one_c_read_enabled=False)
    assert Settings(_env_file=None, one_c_pick_catalogs_enabled=True, one_c_read_enabled=True).one_c_pick_catalogs_enabled


async def test_probe_only_borrows_a_running_worker_and_checks_kind():
    backend = Backend()
    backend.pick_catalog = Mock(side_effect=lambda _, *, kind: (kind, threading.get_ident()))
    reader = worker(backend)
    for kind in ("catalog", "", None):
        with pytest.raises(OneCReadError, match="работ или материалов"):
            await reader.pick_catalog(kind)
    with pytest.raises(OneCBackgroundDeferred):
        await reader.pick_catalog("works", probe=True)
    assert not backend.calls
    try:
        assert await reader.pick_catalog("works") == ("works", backend.calls[0][1])
        assert await reader.pick_catalog("materials", probe=True) == ("materials", backend.calls[0][1])
        assert [entry.kwargs["kind"] for entry in backend.pick_catalog.call_args_list] == ["works", "materials"]
    finally:
        await reader.close()
    with pytest.raises(OneCBackgroundDeferred):
        await reader.pick_catalog("works", probe=True)
    assert [entry[0] for entry in backend.calls] == ["start", "close"]


async def test_pick_catalog_yields_to_an_inflight_fill():
    backend = Backend()
    backend.pick_catalog = Mock()
    entered, release = threading.Event(), threading.Event()

    def fill(_, cancelled):
        entered.set()
        while not release.wait(0.002) and not cancelled.is_set():
            pass
        return "fill"

    backend.preview_fill = fill
    reader = worker(backend)
    foreground = asyncio.create_task(reader.preview_fill(None))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        for probe in (False, True):
            with pytest.raises(OneCBackgroundDeferred):
                await reader.pick_catalog("works", probe=probe)
        backend.pick_catalog.assert_not_called()
    finally:
        release.set()
        try:
            assert await foreground == "fill"
        finally:
            await reader.close()


async def test_pick_catalog_timeout_uses_the_fleet_limit():
    backend = Backend()
    cancelled_by_worker = threading.Event()

    def pick(cancelled, *, kind):
        assert kind == "works"
        if cancelled.wait(2):
            cancelled_by_worker.set()

    backend.pick_catalog = pick
    reader = worker(backend, _fleet_timeout=0.1, _history_timeout=5)
    try:
        with pytest.raises(OneCUnavailableError, match="не ответила вовремя"):
            await reader.pick_catalog("works")
        assert await asyncio.to_thread(cancelled_by_worker.wait, 1)
    finally:
        await reader.close()


def test_browser_dispatch_keeps_alpha_scope_and_export_options(monkeypatch):
    capture = Mock(return_value=object())
    monkeypatch.setitem(sys.modules, "zakaz.one_c_pick_catalog", SimpleNamespace(read_pick_catalog=capture))
    page = SimpleNamespace(url="https://test.invalid/Alpha/")
    scope_login = Mock()
    native_caption = Mock()
    session = SimpleNamespace(
        _page=Mock(return_value=page), launcher=SimpleNamespace(login_url=scope_login),
        _export_options=Mock(return_value={"native_caption": native_caption}),
    )
    cancelled = threading.Event()

    assert _BrowserSession.pick_catalog(session, cancelled, kind="materials") is capture.return_value
    actual_page, scope, actual_cancelled = capture.call_args.args
    assert actual_page is page and actual_cancelled is cancelled
    assert scope.base == "Alpha" and scope.login_url is scope_login
    assert scope.allowed_url("https://test.invalid/Alpha/report")
    assert not scope.allowed_url("https://test.invalid/Beta/report")
    assert not scope.allowed_url("https://else.invalid/Alpha/report")
    assert capture.call_args.kwargs == {"kind": "materials", "native_caption": native_caption}
