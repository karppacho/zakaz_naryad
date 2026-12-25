"""Passive session recovery: no live browser, 1C data, or network."""

import asyncio
import logging
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from test_fleet_store import store as store

from zakaz import fleet_sync, one_c_fleet, one_c_worker
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCBackgroundDeferred, OneCReadWorker, OneCUnavailableError


class Tab:
    def __init__(self, state="ready", base="Beta"):
        self.url = f"https://one-c.example.invalid:8443/{base}/ru/"
        self.frames = [self]
        self.state = state

    def is_closed(self):
        return False

    def locator(self, selector):
        if self.state == "broken":
            raise RuntimeError("PRIVATE browser detail")
        visible = {
            "#themesCellLimiter:visible": self.state in {"ready", "modal"},
            'input[type="password"]:visible, #authWindow:visible': self.state == "login",
            "#modalSurface:visible": self.state == "modal",
        }
        return SimpleNamespace(count=lambda: int(visible[selector]))


@pytest.fixture
def session(monkeypatch):
    browser = object.__new__(one_c_worker._BrowserSession)
    browser.context = SimpleNamespace(pages=[Tab(base="Alpha"), Tab(base="Gamma"), Tab("loading")])
    browser.launcher = SimpleNamespace(login_url=lambda url: False)
    browser._use_native_contract_pager = False
    monkeypatch.setattr(one_c_fleet, "fleet_vehicles", Mock(return_value=("rows",)))
    return browser


@pytest.mark.parametrize("outcome", ["ready", "replace", "loading", "fill", "stop", "cutoff", "refreshed"])
async def test_one_passive_wait_releases_worker_and_rechecks_before_export(session, monkeypatch, outcome):
    start = datetime(2026, 12, 23, 19, tzinfo=UTC)
    left = [300]
    busy = [False]
    stamp = [None]
    monkeypatch.setattr(fleet_sync, "_night_budget", lambda: left[0])
    monkeypatch.setattr(fleet_sync, "seconds_until_background_window", lambda: 0 if left[0] else 1)
    tab = session.context.pages[-1]
    reads = []

    async def read(**kwargs):
        reads.append(kwargs["base"])
        return session.current_fleet_vehicles(threading.Event(), **kwargs)

    store = SimpleNamespace(current_fleet_time=AsyncMock(side_effect=lambda **kw: stamp[0]),
                            replace_current_fleet=AsyncMock())
    reader = SimpleNamespace(current_fleet_vehicles=read, fleet_excel_enabled=False)
    cache = fleet_sync.CachedHistoryReader(store, reader, fill_queue_busy=AsyncMock(side_effect=lambda: busy[0]))

    async def wait(seconds):
        assert seconds == 2 and not cache._browser.locked() and not cache._bulk_scanning
        assert reads == ["Beta"]
        if outcome == "stop":
            raise asyncio.CancelledError
        if outcome == "replace":
            session.context.pages[-1] = Tab()
        if outcome != "loading":
            tab.state = "ready"
        busy[0] = outcome == "fill"
        left[0] = 0 if outcome == "cutoff" else 298
        stamp[0] = start if outcome == "refreshed" else None

    monkeypatch.setattr(fleet_sync, "asyncio", SimpleNamespace(sleep=wait, timeout=asyncio.timeout))
    if outcome in {"ready", "refreshed"}:
        await cache._refresh_auxiliary_fleet("Beta", start)
    elif outcome in {"replace", "loading"}:
        with pytest.raises(one_c_worker.FleetSessionUnavailable) as caught:
            await cache._refresh_auxiliary_fleet("Beta", start)
        assert caught.value.reason == ("tab_changed" if outcome == "replace" else "workspace_loading")
    else:
        with pytest.raises(asyncio.CancelledError if outcome == "stop" else OneCBackgroundDeferred):
            await cache._refresh_auxiliary_fleet("Beta", start)
    assert reads == ["Beta"] * (2 if outcome in {"ready", "replace", "loading"} else 1)
    if outcome == "ready":
        one_c_fleet.fleet_vehicles.assert_called_once()
        assert one_c_fleet.fleet_vehicles.call_args.args[0] is tab
        store.replace_current_fleet.assert_awaited_once()
    else:
        one_c_fleet.fleet_vehicles.assert_not_called()
        store.replace_current_fleet.assert_not_awaited()


@pytest.mark.parametrize(("state", "reason"), [
    ("missing", "missing_tab"), ("login", "login_required"), ("modal", "blocked_dialog"),
    ("duplicate", "multiple_sessions"), ("broken", "unreadable"), ("loading", "workspace_loading"),
    ("redirect", "login_required"), ("foreign", "missing_tab"), ("restore", "restore_required"),
])
def test_uncertain_session_never_starts_export(session, state, reason):
    tab = session.context.pages[-1]
    if state == "missing":
        tab.url += "?untrusted"
    elif state == "duplicate":
        tab.state = "ready"
        session.context.pages.append(Tab())
    elif state == "redirect":
        tab.url = "https://one-c.example.invalid:8443/Beta/login/Index"
    elif state == "foreign":
        tab.url = "https://example.test/Beta/login/Index"
    elif state == "restore":
        tab.state = "ready"
        session._contract_restore_pending = {"Beta": (Tab(), Mock())}
    else:
        tab.state = state
    with pytest.raises(OneCUnavailableError) as caught:
        session.current_fleet_vehicles(threading.Event(), base="Beta")
    assert caught.value.reason == reason
    assert "PRIVATE" not in str(caught.value)
    assert (caught.value.loading_tab is not None) == (state == "loading")
    one_c_fleet.fleet_vehicles.assert_not_called()


def test_cancel_before_passive_check_never_exports(session):
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(OneCBackgroundDeferred):
        session.current_fleet_vehicles(cancelled, base="Beta")
    one_c_fleet.fleet_vehicles.assert_not_called()


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
async def test_first_attempt_and_recovery_do_not_start_a_worker(tmp_path, base):
    factory = Mock(side_effect=AssertionError("unexpected start"))
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=factory)
    with pytest.raises(OneCBackgroundDeferred):
        await worker.current_fleet_vehicles(base=base)
    await worker.close()
    with pytest.raises(OneCBackgroundDeferred):
        await worker.current_fleet_vehicles(base=base)
    factory.assert_not_called()


async def test_blocked_session_keeps_snapshot_and_rejoins_without_reloading_peers(
    store, monkeypatch, caplog,
):
    start = datetime(2026, 12, 23, 19, tzinfo=UTC)
    now = [start]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0].astimezone(tz)

    monkeypatch.setattr(fleet_sync, "datetime", Clock)
    caplog.set_level(logging.INFO, logger="zakaz.fleet_sync")
    old = FleetVehicle("001", "А101АА77", "old", "0000000001")
    new = FleetVehicle("001", "А101АА77", "new", "0000000001")
    await store.replace_current_fleet((old,), base="Beta", started_at=start - timedelta(days=1))
    previous = await store.current_fleet_snapshot(base="Beta")
    calls = []

    async def read(*, base, evidence):
        calls.append(base)
        if base == "Beta":
            assert evidence.previous_codes == {"001"}
            if now[0] < start + timedelta(minutes=30):
                raise one_c_worker.FleetSessionUnavailable(base, "login_required")
        return (new,)

    reader = SimpleNamespace(current_fleet_vehicles=read, fleet_excel_enabled=True)
    cache = fleet_sync.CachedHistoryReader(store, reader)
    await store.scheduled_from(start.date())
    await store.set_sync_day(start.date(), review_pdfs=True)
    cache.has_night_pair = AsyncMock(return_value=True)
    cache.sync_fleet = AsyncMock(return_value=fleet_sync.SyncStats(index_complete=True, current_catalogue_complete=True))
    budgets = []
    elapsed = [0]
    monkeypatch.setattr(fleet_sync, "monotonic", lambda: elapsed[0])

    async def review(stats, day, *, pdf_seconds=2700):
        budgets.append(pdf_seconds)
        if len(budgets) == 1:
            elapsed[0] += 800
            now[0] += timedelta(seconds=800)

    cache._review_pdfs = review
    delays = []

    async def sleep(delay):
        delays.append(delay)
        if len(delays) <= 2:
            assert await store.current_fleet_snapshot(base="Beta") == previous
            now[0] += timedelta(seconds=delay)
            elapsed[0] += delay
        elif len(delays) == 3:
            now[0] = start + timedelta(hours=5)
        else:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await fleet_sync.run_scheduled_sync(cache, sleep=sleep)
    assert delays[:2] == [100, 900]
    assert budgets == [900, 900, 2700]
    assert calls == ["Alpha", "Beta", "Gamma", "Beta", "Beta"]
    assert await store.current_fleet_time(base="Beta") == start + timedelta(minutes=30)
    assert caplog.text.count("reason=login_required") == 1
    assert caplog.text.count("Beta session recovered") == 1
    assert caplog.text.count("scope=Alpha waiting_sessions=Beta") == 2
    assert caplog.text.count("scope=Alpha waiting_sessions=-") == 1
