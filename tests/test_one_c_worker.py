"""Local 1C reader thread lifecycle and scope; no production browser is contacted."""

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from zakaz.one_c_list import (
    IncompleteOrderNumberResult,
    NonUniqueOrderNumber,
    OrderNumberNotVisible,
    OrderNumberRowMismatch,
)
from zakaz.one_c_search import OrderCandidate, OrderChoices
from zakaz.one_c_worker import OneCReadError, OneCReadWorker, _BrowserSession, _load_helpers
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument


@pytest.mark.parametrize("fails", [True, False])
@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("kind", ["register", "current_fleet", "fleet"])
def test_bulk_reader_exports_once_without_resizing_the_window(monkeypatch, fails, native, kind, tmp_path):
    from zakaz.one_c_worker import _FleetReadScope

    browser = _BrowserSession(tmp_path, tmp_path, "")
    browser.launcher = SimpleNamespace(login_url=lambda url: False)
    browser._use_native_contract_pager = native
    page = SimpleNamespace(viewport_size={"width": 1280, "height": 720}, url="https://example.test/Alpha/ru/")
    monkeypatch.setattr(browser, "_page", lambda: page)
    stop = threading.Event()
    calls = []

    def export(source, launcher, cancelled, **options):
        calls.append(options)
        assert source is page and cancelled is stop
        if kind == "current_fleet":
            assert isinstance(launcher, _FleetReadScope) and launcher.base == "Alpha"
            assert launcher.allowed_url(page.url) and not launcher.allowed_url("https://example.test/Beta/ru/")
            assert options.pop("background") is True
            # Ordinary catalogue jobs must not opt in to the Excel pilot or collect probe evidence.
            assert options.pop("prefer_excel") is False
            assert options.pop("evidence") is None
        else:
            assert launcher is browser.launcher
        if native:
            assert options.pop("native_format") == browser._native_contract_format
            assert options.pop("native_caption") == browser._native_contract_caption
        if kind == "register":
            assert options.pop("include_unindexed") is True
        assert options == ({"current": True} if kind == "current_fleet" else {})
        if fails:
            raise OneCReadError("Источник временно недоступен")
        return ()

    monkeypatch.setattr("zakaz.one_c_register.order_register", export)
    monkeypatch.setattr("zakaz.one_c_fleet.fleet_vehicles", export)
    read = {"register": browser.order_register, "current_fleet": browser.current_fleet_vehicles,
            "fleet": browser.fleet_vehicles}[kind]
    if fails:
        with pytest.raises(OneCReadError):
            read(stop)
    else:
        assert read(stop) == ()
    assert len(calls) == 1


@pytest.mark.parametrize("error_type,expected", [
    (None, True),
    (OrderNumberNotVisible, False),
    (NonUniqueOrderNumber, None),
    (IncompleteOrderNumberResult, None),
    (OrderNumberRowMismatch, None),
    (OneCReadError, None),
])
def test_verify_register_order_reads_only_a_fresh_exact_number(monkeypatch, tmp_path, error_type, expected):
    browser = _BrowserSession(tmp_path, tmp_path, "")
    browser.launcher = object()
    page = object()
    monkeypatch.setattr(browser, "_page", lambda: page)
    order = OrderCandidate("00000000001", "01.12.2026 10:11:12", "А123ВС77", mileage=12000)
    cancelled = threading.Event()
    calls = []

    def lookup(source, launcher, selected, stop, *, refresh):
        assert (source, launcher, selected, stop) == (page, browser.launcher, order, cancelled)
        assert refresh is True
        calls.append(selected)
        if error_type is not None:
            raise error_type("test read failure")
        return object(), {"rows": []}, 0

    monkeypatch.setattr("zakaz.one_c_list.find_single_order_number", lookup)
    if expected is None:
        with pytest.raises(error_type, match="test read failure"):
            browser.verify_register_order(order, cancelled)
    else:
        assert browser.verify_register_order(order, cancelled) is expected
    assert calls == [order]


async def test_worker_reopens_after_source_startup_failure_without_restart(tmp_path):
    failed, healthy = Backend(startup_failure=OSError("browser offline")), Backend()
    backends = iter((failed, healthy))
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: next(backends))
    try:
        with pytest.raises(OneCReadError):
            await worker.start()
        await asyncio.to_thread(worker._thread.join, 2)
        with pytest.raises(OneCReadError):
            await worker.start()
        worker._retry_after = 0
        result = await worker.read_current("А123ВС799")
        assert result.plate == "А123ВС799"
    finally:
        await worker.close()


def snapshot():
    return OneCSnapshot(
        document=SnapshotDocument(number="TEST-001", date="01.02.2026 12:00:00"),
        vehicle_display="А123ВС799", plate="А123ВС799", mileage=123456,
    )


class Backend:
    def __init__(self, *, block=False, failure=None, startup_failure=None, ignore_cancel=False):
        self.release = threading.Event()
        self.started_reading = threading.Event()
        self.closed = threading.Event()
        self.calls = []
        self.failure, self.startup_failure = failure, startup_failure
        self.ignore_cancel = ignore_cancel
        if not block:
            self.release.set()

    def start(self):
        self.calls.append(("start", threading.get_ident()))
        if self.startup_failure:
            raise self.startup_failure

    def pump(self):
        self.closed.wait(0.002)

    def read_current(self, plate, cancelled):
        self.calls.append(("read", threading.get_ident(), plate))
        self.started_reading.set()
        while not self.release.wait(0.002):
            if cancelled.is_set() and not self.ignore_cancel:
                raise OneCReadError("Проверка отменена.")
        if self.failure:
            raise self.failure
        return snapshot()

    def close(self):
        self.calls.append(("close", threading.get_ident()))
        self.closed.set()


def worker(backend, **kwargs):
    return OneCReadWorker(Path("unused-profile"), Path("unused-helpers"), "unused-url",
                          _backend_factory=lambda: backend, **kwargs)


async def has_started(backend):
    assert await asyncio.to_thread(backend.started_reading.wait, 1)


async def test_held_order_protects_alpha_until_reply_or_manual_close(monkeypatch):
    from zakaz.one_c_fill_evidence import SaveControl, SaveEvidence
    from zakaz.one_c_worker import OneCFillWaiting

    backend = Backend()
    occupied = True
    monkeypatch.setattr("zakaz.one_c_test_save.held_mileage_form_open", lambda candidate: occupied)
    resumed = []

    def save(plan, control, cancelled):
        resumed.append((control.prior_evidence.held_form_token, control.retain_mileage_form))
        return "continued"

    def read_catalogue(_cancelled, *, base):
        assert occupied and base in ("Beta", "Gamma")
        return (base,)

    backend.save_test_order = save
    backend.current_fleet_vehicles = read_catalogue
    reader = worker(backend)
    try:
        with pytest.raises(OneCFillWaiting, match="уточнения пробега"):
            await reader.preview_fill(None)
        with pytest.raises(OneCReadError, match="уточнения пробега"):
            await reader.read_current("А123ВС799")
        with pytest.raises(OneCReadError, match="уточнения пробега"):
            await reader.current_fleet_vehicles()
        for base in ("Beta", "Gamma"):
            assert await reader.current_fleet_vehicles(base=base) == (base,)
        with pytest.raises(OneCReadError, match="уточнения пробега"):
            await reader.collect_contract_base("Alpha")
        control = SaveControl(None, None, SaveEvidence(101, held_form_token="test-held"), retain_mileage_form=True)
        assert await reader.save_test_order(None, control) == "continued"
        assert resumed == [("test-held", True)]
        occupied = False
        assert (await reader.read_current("А123ВС799")).mileage == 123456
    finally:
        await reader.close()


async def test_all_browser_operations_stay_on_one_thread_and_normalize_plate():
    backend = Backend()
    reader = worker(backend)
    caller = threading.get_ident()
    try:
        await asyncio.gather(reader.start(), reader.start())
        result = await reader.read_current("a123bc799")
        assert result.plate == "А123ВС799"
    finally:
        await reader.close()
    assert [item[0] for item in backend.calls] == ["start", "read", "close"]
    assert len({item[1] for item in backend.calls}) == 1
    assert backend.calls[0][1] != caller
    assert backend.calls[1][2] == "А123ВС799"


async def test_busy_admission_rejects_a_second_request_without_browser_work():
    backend = Backend(block=True)
    reader = worker(backend)
    task = asyncio.create_task(reader.read_current("А123ВС799"))
    await has_started(backend)
    try:
        with pytest.raises(OneCReadError, match="уже выполняет"):
            await reader.read_current("В456ЕХ799")
        backend.release.set()
        assert (await task).plate == "А123ВС799"
    finally:
        backend.release.set()
        await reader.close()
    assert sum(item[0] == "read" for item in backend.calls) == 1


async def test_timeout_does_not_admit_work_while_browser_is_still_busy():
    backend = Backend(block=True, ignore_cancel=True)
    reader = worker(backend, _request_timeout=0.03)
    try:
        with pytest.raises(OneCReadError, match="не ответила вовремя"):
            await reader.read_current("А123ВС799")
        with pytest.raises(OneCReadError, match="уже выполняет"):
            await reader.read_current("А123ВС799")
    finally:
        backend.release.set()
        await reader.close()
    assert backend.closed.is_set()


async def test_explicit_register_borrows_only_an_idle_running_worker():
    from zakaz.one_c_worker import OneCBackgroundDeferred

    backend = Backend(block=True)
    backend.order_register = lambda cancelled: ("register",)
    backend.read_history = lambda plate, selected, cancelled, *, refresh: (plate, refresh)
    reader = worker(backend)
    plate = "А123ВС799"
    order = OrderCandidate("00000000001", "01.12.2026 10:11:12", plate)
    verified = []

    def verify(selected, cancelled):
        assert not cancelled.is_set()
        verified.append((selected, threading.get_ident()))
        return True

    backend.verify_register_order = verify
    try:
        with pytest.raises(OneCBackgroundDeferred):
            await reader.order_register(probe=True)
        with pytest.raises(OneCBackgroundDeferred):
            await reader.verify_register_order(order, probe=True)
        assert not backend.calls
        job = asyncio.create_task(reader.read_current(plate))
        await has_started(backend)
        with pytest.raises(OneCBackgroundDeferred):
            await reader.history(plate, background=True, refresh=True, probe=True)
        with pytest.raises(OneCBackgroundDeferred):
            await reader.verify_register_order(order, probe=True)
        backend.release.set()
        await job
        assert await reader.order_register(probe=True) == ("register",)
        assert await reader.history(plate, background=True, refresh=True, probe=True) == (plate, True)
        assert await reader.verify_register_order(order, probe=True) is True
        assert verified == [(order, backend.calls[0][1])]
    finally:
        backend.release.set()
        await reader.close()


@pytest.mark.parametrize("verify_order", [False, True])
async def test_night_deadline_cancels_register_and_releases_worker_for_one_vehicle(monkeypatch, verify_order):
    from zakaz import fleet_sync
    from zakaz.one_c_worker import OneCBackgroundDeferred

    backend = Backend()
    stopped = threading.Event()

    def register(cancelled):
        backend.started_reading.set()
        if cancelled.wait(3):
            stopped.set()
        return ()

    backend.order_register = register
    backend.verify_register_order = lambda order, cancelled: register(cancelled)
    reader = worker(backend)
    order = OrderCandidate("00000000001", "01.12.2026 10:11:12", "А123ВС799")
    try:
        await reader.start()
        monkeypatch.setattr(fleet_sync, "_night_budget", lambda: 0.2)
        with pytest.raises(OneCBackgroundDeferred):
            if verify_order:
                await fleet_sync._night_read(reader.verify_register_order, order)
            else:
                await fleet_sync._night_read(reader.order_register)
        assert await asyncio.to_thread(stopped.wait, 2)
        async with asyncio.timeout(2):
            while reader._pending:
                await asyncio.sleep(0.01)
        assert await reader.read_current("А123ВС799") == snapshot()
    finally:
        await reader.close()
    assert backend.closed.is_set()


async def test_close_cancels_inflight_work_and_preserves_thread_cleanup():
    backend = Backend(block=True)
    reader = worker(backend)
    task = asyncio.create_task(reader.read_current("А123ВС799"))
    await has_started(backend)
    await reader.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert backend.closed.is_set()
    with pytest.raises(OneCReadError, match="Перезапустите"):
        await reader.read_current("А123ВС799")


@pytest.mark.parametrize("value", ["", "unknown", "А123ВС799-1234567890", None])
async def test_invalid_expected_plate_never_opens_a_browser(value):
    backend = Backend()
    reader = worker(backend)
    with pytest.raises(OneCReadError, match="номер автомобиля"):
        await reader.read_current(value)
    await reader.close()
    assert backend.calls == []


@pytest.mark.parametrize("startup", [True, False])
async def test_private_browser_errors_are_replaced_with_safe_messages(startup):
    secret = "password-secret https://private.example/?token=cookie-secret"
    backend = Backend(**{"startup_failure" if startup else "failure": RuntimeError(secret)})
    reader = worker(backend)
    try:
        with pytest.raises(OneCReadError) as result:
            await reader.read_current("А123ВС799")
        assert "secret" not in str(result.value)
        assert "private.example" not in str(result.value)
    finally:
        await reader.close()
    assert backend.closed.is_set()


def payload(plate="А123ВС799"):
    def table(kind):
        heading = "Работа" if kind == "works" else "Номенклатура"
        return {"columns": [{"index": 0, "text": heading, "visible": True}],
                "rows": [{"index": 0, "cells": ["Тестовая позиция"]}]}
    return {
        "schema": "zakaz.local-document.v1", "created_at": "2026-02-01T09:00:00+00:00",
        "document": {"number": "TEST-001", "date": "01.02.2026 12:00:00"},
        "sections": {"general": {"fields": {"vehicle": plate + " - 1234567890", "mileage": "123456"}},
                     "works": table("works"), "materials": table("materials")},
    }


def browser_backend(*, plate="А123ВС799", fail_on_section=None):
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    page, frame = object(), SimpleNamespace(current=None, evaluate=lambda _, arg=None: "fallback" if arg else {})
    tabs, paths, guarded = [], [], []

    class Session:
        def __init__(self, initial_metadata, *, history, material_sections):
            self.required_fields = {"vehicle"} if history else {"vehicle", "mileage", "counterparty", "reason", "warehouse"}

        def save_current(self, incoming, directory, validate, allowed_url, *, expected_section):
            validate(incoming)
            assert frame.current == expected_section
            if frame.current == fail_on_section:
                raise RuntimeError("password-and-session-secret")
            path = directory / "document.json"
            paths.append(path)
            path.write_text(json.dumps(payload(plate)), encoding="utf-8")
            return path

    def tab(_page, _frame, _prefix, label, kind, cancelled, *, required_fields):
        assert not cancelled.is_set()
        tabs.append(label)
        frame.current = kind

    backend._page_and_form = lambda: (page, frame, "form7")
    backend._tab = tab
    backend.document = SimpleNamespace(DocumentReadSession=Session, DOCUMENT_READ_SCRIPT="metadata",
                                       SectionLoading=type("SectionLoading", (Exception,), {}),
                                       DocumentReadBlocked=type("DocumentReadBlocked", (Exception,), {}))
    backend.launcher = SimpleNamespace(collect_report=lambda incoming: guarded.append(incoming),
                                       allowed_url=lambda _url: True)
    return backend, tabs, paths, guarded


def test_readonly_job_visits_only_the_three_tabs_and_removes_temporary_snapshots():
    backend, tabs, paths, guarded = browser_backend()
    result = backend.read_current("А123ВС799", threading.Event())
    assert tabs == ["Общие данные", "Автоработы", "Материалы заказчика"]
    assert len(guarded) == 3
    assert result.plate == "А123ВС799"
    assert result.source_complete is False and result.source_identity_verified is False
    assert len(result.works) == 1 and len(result.materials) == 1
    assert all(not path.exists() and not path.parent.exists() for path in paths)


@pytest.mark.parametrize("changed", [None, "seconds", "prefix", "tab", "mileage", "vehicle"])
def test_vehicle_reference_reads_general_only_and_rechecks_after_switching_tabs(changed):
    browser, tabs, _, _ = browser_backend()
    page, frame, prefix = browser._page_and_form()
    order = OrderCandidate("0001", "01.12.2026 10:11:12", "А123ВС77", mileage=12000)
    vehicle = f"{order.plate} - 0012345678"
    initial = {"number": order.number, "date": order.date, "form_prefix": prefix, "identity_verified": True,
               "general": {}, "native_heading": {"tab_id": "original"}}
    general = {**initial, "general": {"vehicle": vehicle, "mileage": "12 000"}}
    final = {**general, "general": dict(general["general"])}
    if changed == "seconds":
        final["date"] = order.date[:-2] + "13"
    elif changed == "prefix":
        final["form_prefix"] = "form8"
    elif changed == "tab":
        final["native_heading"] = {"tab_id": "another"}
    elif changed == "mileage":
        general["general"]["mileage"] = final["general"]["mileage"] = "99000"
    elif changed == "vehicle":
        final["general"]["vehicle"] = f"{order.plate} - 9999999999"
    reads = iter((initial, general, final))
    frame.evaluate = lambda _: next(reads)
    browser.document._identity = lambda meta, **_: meta
    if changed:
        with pytest.raises(OneCReadError):
            browser._vehicle_order_form(page, order, threading.Event())
    else:
        result = browser._vehicle_order_form(page, order, threading.Event())
        assert result.vehicle_display == vehicle and result.mileage == 12000
    assert tabs == ["Общие данные"]


@pytest.fixture
def history_case(monkeypatch):
    backend, tabs, _, _ = browser_backend()
    page, _, _ = backend._page_and_form()
    backend._page = lambda: page
    backend.document._identity = lambda _, *, history: {"number": "TEST-001", "date": "01.02.2026 12:00:00"}
    row = OrderCandidate("TEST-001", "01.02.2026", "А123ВС799", mileage=123456)
    state = SimpleNamespace(on_list=False, searches=[], opened=[], choices=OrderChoices((row,), True))

    def find_orders(current_page, launcher, plate, cancelled):
        assert current_page is page and not cancelled.is_set()
        state.searches.append(plate)
        state.on_list = True
        return state.choices

    def open_order(current_page, launcher, candidate, cancelled, *, expected_choices):
        assert expected_choices == state.choices and state.on_list and not cancelled.is_set()
        state.opened.append(candidate)
        state.on_list = False

    module = ModuleType("zakaz.one_c_list")
    module.find_orders = find_orders
    module.open_order = open_order
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return backend, tabs, state, row


def test_history_newest_first_with_stable_ties_and_no_card_opened(history_case):
    backend, tabs, state, row = history_case
    older = replace(row, date="31.12.2025")
    same_time = replace(row, date="01.02.2026 07:00:00", number="TEST-002")
    latest = replace(same_time, number="TEST-003")
    state.choices = OrderChoices((row, latest, older, same_time), True)
    result = (latest, same_time, row, older)
    assert backend.read_history(row.plate, None, threading.Event()) == result
    state.choices = OrderChoices(tuple(reversed(state.choices.candidates)), True)
    assert backend.read_history(row.plate, None, threading.Event()) == result
    state.choices = OrderChoices((), True)
    assert backend.read_history(row.plate, None, threading.Event()) == ()
    assert not tabs and not state.opened


async def test_plate_search_uses_history_worker_queue_and_deduplicates_full_plates(history_case, monkeypatch):
    browser, _, _, _ = history_case
    calls = []
    variants = ["м501от797", "М501ОТ797", "m501aa77"]

    def find_plates(page, launcher, query, cancelled):
        assert page is browser._page() and launcher is browser.launcher
        assert not cancelled.is_set()
        calls.append((query, threading.get_ident()))
        return variants

    monkeypatch.setattr(sys.modules["zakaz.one_c_list"], "find_plates", find_plates, raising=False)
    backend = Backend()
    backend.search_plates = browser.search_plates
    reader = worker(backend)
    try:
        with pytest.raises(OneCReadError, match="три цифры"):
            await reader.search_plates("/history")
        assert not backend.calls
        assert await reader.search_plates("m-501") == ("М501АА77", "М501ОТ797")
        variants.clear()
        assert await reader.search_plates("501от") == ()
        assert calls == [("М501", backend.calls[0][1]), ("501ОТ", backend.calls[0][1])]
    finally:
        await reader.close()


@pytest.mark.parametrize("incorrect", ["А012АА501", "М501", None])
def test_plate_search_rejects_the_entire_list_if_any_result_is_unrelated(history_case, monkeypatch, incorrect):
    backend, _, _, _ = history_case
    monkeypatch.setattr(sys.modules["zakaz.one_c_list"], "find_plates",
                        lambda *_: ("М501АА77", incorrect), raising=False)
    with pytest.raises(OneCReadError, match="подтвердить номера"):
        backend.search_plates("501", threading.Event())


async def test_partial_search_uses_history_timeout_and_blocks_concurrent_full_history():
    backend = Backend(block=True, ignore_cancel=True)
    reader = worker(backend, _history_timeout=0.04)

    def slow_search(plate, cancelled):
        backend.read_current(plate, cancelled)
        return ()

    backend.search_plates = slow_search
    try:
        with pytest.raises(OneCReadError, match="не ответила вовремя"):
            await asyncio.wait_for(reader.search_plates("м501"), timeout=1)
        with pytest.raises(OneCReadError, match="уже выполняет"):
            await reader.history("М501ОТ797")
    finally:
        backend.release.set()
        await reader.close()


def test_history_selection_reopens_list_and_detects_changed_or_removed_rows(history_case):
    backend, tabs, state, row = history_case
    other = replace(row, number="TEST-002")
    state.choices = OrderChoices((row, other), True)
    assert row in backend.read_history(row.plate, None, threading.Event())
    state.choices = OrderChoices((other, row), True)
    result = backend.read_history(row.plate, row, threading.Event())
    assert row.matches_snapshot(result) and state.opened == [row] and not state.on_list
    for changed in ((replace(row, mileage=123457),), (other,)):
        state.choices = OrderChoices(changed, True)
        with pytest.raises(OneCReadError, match="строка списка изменилась"):
            backend.read_history(row.plate, row, threading.Event())
    assert state.searches == [row.plate] * 4 and state.opened == [row] and len(tabs) == 3


async def test_history_pdf_is_exported_for_selected_card_before_releasing_browser(history_case, monkeypatch):
    browser, tabs, state, row = history_case
    backend = Backend(block=True)
    backend.read_history_order_with_pdf = browser.read_history_order_with_pdf
    reader = worker(backend)
    data = b"%PDF-1.7\norder TEST-001\n%%EOF"
    calls = []

    def export(current, selected, cancelled):
        calls.append((current, selected, threading.get_ident(), tuple(tabs), tuple(state.opened)))
        backend.started_reading.set()
        if not backend.release.wait(2) or cancelled.is_set():
            raise RuntimeError("cancelled")
        return data

    module = SimpleNamespace(export_history_pdf=export)
    monkeypatch.setitem(sys.modules, "zakaz.one_c_pdf", module)
    task = asyncio.create_task(reader.history_order_with_pdf(row))
    try:
        await has_started(backend)
        with pytest.raises(OneCReadError, match="уже выполняет"):
            await reader.history(row.plate)
        backend.release.set()
        document = await task
        assert document.pdf == data and row.matches_snapshot(document.snapshot)
        assert len(tabs) == 3
        assert calls == [(browser, row, backend.calls[0][1], tuple(tabs), (row,))]
        state.choices = OrderChoices((), True)
        with pytest.raises(OneCReadError, match="строка списка изменилась"):
            await reader.history_order_with_pdf(row)
        assert len(calls) == 1
    finally:
        backend.release.set()
        await reader.close()


def test_history_pdf_failure_keeps_card_and_cancellation_discards_export(history_case, monkeypatch, caplog):
    browser, _, _, row = history_case
    cancelled = threading.Event()

    def failed_export(*_):
        raise RuntimeError("private 1C response")

    def cancelled_export(*_):
        cancelled.set()
        return b"%PDF-1.7\nlate result\n%%EOF"

    module = SimpleNamespace(export_history_pdf=failed_export)
    monkeypatch.setitem(sys.modules, "zakaz.one_c_pdf", module)
    with caplog.at_level("INFO"):
        document = browser.read_history_order_with_pdf(row.plate, row, cancelled)
    assert document.pdf is None and row.matches_snapshot(document.snapshot)
    assert "private 1C response" not in caplog.text

    module.export_history_pdf = cancelled_export
    with pytest.raises(OneCReadError, match="отменён"):
        browser.read_history_order_with_pdf(row.plate, row, cancelled)


@pytest.fixture
def loading_history_tables(history_case, monkeypatch):
    browser, _, _, row = history_case
    groups = ("customer_materials", "sto_materials")
    sections = ("general", "works", *groups)
    state = SimpleNamespace(loading={"works"}, captured={}, visits=[], exported=[], pdf=b"verified",
                            heading=row.number, verified=True, plate=row.plate, changed=None)

    class Blocked(Exception):
        bot_message = "Форма изменилась."

    class Loading(Blocked):
        bot_message = "Вкладка не успела загрузиться."

    def identity(*_, **kwargs):
        return {"number": state.heading, "date": "01.02.2026 12:00:00", "form_prefix": "form7",
                "identity_verified": state.verified}

    def capture(page, frame, prefix, session, directory, kind, cancelled):
        state.visits.append(kind)
        if state.changed == kind:
            raise Blocked()
        if kind in state.loading:
            raise Loading()
        doc = payload(state.plate)
        section = doc["sections"][kind if kind in ("general", "works") else "materials"]
        if kind != "general":
            section["counter"] = {"expected": 1}
            section["rows"][0]["cells"][0] = kind
        state.captured[kind] = section
        missing = [name for name in sections if name not in state.captured]
        doc.update(document=identity(), sections=state.captured, status={
            "missing_sections": missing, "sections_complete": not missing, "row_counts_verified": not missing,
        })
        path = directory / "partial.json"
        path.write_text(json.dumps(doc), encoding="utf-8")
        return path

    def export(current, selected, cancelled):
        assert current is browser and selected == row and not cancelled.is_set()
        state.exported.append(row)
        if state.pdf is None:
            raise ValueError("unavailable")
        return state.pdf

    browser._history_material_sections = lambda *_: groups
    browser._read_section = capture
    browser.document.DocumentReadBlocked, browser.document.SectionLoading = Blocked, Loading
    browser.document._identity = identity
    monkeypatch.setitem(sys.modules, "zakaz.one_c_pdf", SimpleNamespace(export_history_pdf=export))
    return browser, row, state


@pytest.mark.parametrize("missing", [
    {"works"}, {"customer_materials"}, {"sto_materials"}, {"works", "customer_materials", "sto_materials"},
])
def test_history_pdf_keeps_verified_rows_when_tables_are_still_loading(loading_history_tables, missing):
    browser, row, state = loading_history_tables
    state.loading = missing
    result = browser.read_history_order_with_pdf(row.plate, row, threading.Event())
    snapshot = result.snapshot
    assert result.pdf == state.pdf and state.exported == [row]
    assert state.visits == ["general", "works", "customer_materials", "sto_materials"]
    assert snapshot.source_identity_verified and not snapshot.source_row_counts_verified
    assert ("works.row_count_unverified" in snapshot.issues) == ("works" in missing)
    assert ("materials.row_count_unverified" in snapshot.issues) == bool(missing - {"works"})
    assert [item.name for item in snapshot.works] == ([] if "works" in missing else ["works"])
    assert [(item.name, item.material_group) for item in snapshot.materials] == [
        (kind, group) for kind, group in [("customer_materials", "customer"), ("sto_materials", "sto")]
        if kind not in missing
    ]


def test_incomplete_history_requires_a_verified_pdf_and_other_reads_still_fail(loading_history_tables):
    browser, row, state = loading_history_tables
    with pytest.raises(OneCReadError, match="Автоработы"):
        browser.read_history(row.plate, row, threading.Event())
    assert state.visits == ["general", "works"] and not state.exported
    state.captured.clear()
    state.pdf = None
    with pytest.raises(OneCReadError, match="Автоработы"):
        browser.read_history_order_with_pdf(row.plate, row, threading.Event())
    assert state.exported == [row]


@pytest.mark.parametrize(("field", "value"), [
    ("loading", {"general"}), ("changed", "customer_materials"), ("heading", "OTHER"),
    ("plate", "М321АА77"), ("verified", False),
])
def test_incomplete_history_does_not_export_ambiguous_order(loading_history_tables, field, value):
    browser, row, state = loading_history_tables
    setattr(state, field, value)
    with pytest.raises(OneCReadError):
        browser.read_history_order_with_pdf(row.plate, row, threading.Event())
    assert not state.exported


def test_document_switch_after_last_loading_table_blocks_pdf(loading_history_tables, monkeypatch):
    browser, row, state = loading_history_tables
    state.loading = {"sto_materials"}
    original = browser._read_section

    def capture(page, frame, prefix, session, directory, kind, cancelled):
        try:
            return original(page, frame, prefix, session, directory, kind, cancelled)
        finally:
            if kind == "sto_materials":
                state.heading = "OTHER"

    monkeypatch.setattr(browser, "_read_section", capture)
    with pytest.raises(OneCReadError, match="отличаются"):
        browser.read_history_order_with_pdf(row.plate, row, threading.Event())
    assert not state.exported


@pytest.mark.parametrize("reason", ["truncated", "wrong_plate", "duplicate", "day_precision_overlap"])
def test_incomplete_or_nonunique_history_cannot_open_even_by_selection(history_case, reason):
    backend, tabs, state, row = history_case
    rows = {
        "truncated": (row,),
        "wrong_plate": (row, replace(row, plate="Т999ТТ77")),
        "duplicate": (row, row),
        "day_precision_overlap": (row, replace(row, date=row.date + " 14:00:00")),
    }
    state.choices = OrderChoices(rows[reason], reason != "truncated")
    for selected in (None, row):
        with pytest.raises(OneCReadError, match="полный список"):
            backend.read_history(row.plate, selected, threading.Event())
    assert not state.opened and not tabs


def test_row_that_opens_wrong_document_stops_before_reading_its_tables(history_case):
    backend, tabs, state, row = history_case
    for wrong in (replace(row, number="TEST-002"), replace(row, date="01.02.2026 11:59:59")):
        state.choices = OrderChoices((wrong,), True)
        with pytest.raises(OneCReadError, match="другая карточка"):
            backend.read_history(row.plate, wrong, threading.Event())
    assert not tabs


def test_history_material_layout_requires_consistent_ids_and_captions():
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    good = {"ids": 1, "captions": 1, "valid": True}
    absent = {"ids": 0, "captions": 0, "valid": False}

    def layout(probes):
        frame = SimpleNamespace(evaluate=lambda _, args: probes[(args["pageName"], args["label"])])
        return backend._history_material_sections(frame, "form2")

    legacy = ("МатериалыСТО", "Материалы заказчика")
    customer = ("МатериалыЗаказчика", "Материалы заказчика")
    sto = ("МатериалыСТО", "Материалы СТО")
    mirrored_sto = ("МатериалыЗаказчика", "Материалы СТО")
    assert layout({legacy: good, customer: {**absent, "captions": 1}, sto: {**absent, "ids": 1},
                   mirrored_sto: absent}) == ("materials",)
    crossed = {**good, "valid": False}
    modern = {legacy: crossed, customer: good, sto: good, mirrored_sto: crossed}
    assert layout(modern) == ("customer_materials", "sto_materials")
    assert layout({legacy: good, customer: crossed, sto: crossed, mirrored_sto: good}) == ("materials", "sto_on_customer_grid")
    with pytest.raises(OneCReadError, match="вкладки материалов"):
        layout({**modern, sto: {**good, "captions": 2, "valid": False}})


async def test_worker_routes_history_and_selection_to_same_browser_thread():
    backend = Backend()
    candidate = OrderCandidate("TEST-003", "13.10.2026", "Т123АА77")

    def read_history(plate, selected, cancelled):
        backend.calls.append(("history", threading.get_ident(), selected))
        assert plate == candidate.plate and not cancelled.is_set()
        return snapshot() if selected else (candidate,)

    backend.read_history = read_history
    reader = worker(backend)
    try:
        assert await reader.history("т123-aa77") == (candidate,)
        assert await reader.history_order(candidate) == snapshot()
    finally:
        await reader.close()
    assert {call[1] for call in backend.calls} == {backend.calls[0][1]}


async def test_finished_browser_job_is_available_when_result_is_published():
    backend = Backend(block=True)
    reader = worker(backend)
    pending_when_delivered = []
    try:
        first = asyncio.create_task(reader.read_current("А123ВС799"))
        await has_started(backend)
        reader._job.result.add_done_callback(lambda _: pending_when_delivered.append(reader._pending))
        backend.release.set()
        await first
        await reader.read_current("А123ВС799")
        assert pending_when_delivered == [False]
    finally:
        backend.release.set()
        await reader.close()


def test_mismatching_vehicle_stops_after_general_without_reading_other_tables():
    backend, tabs, paths, _ = browser_backend(plate="В456ЕХ799")
    with pytest.raises(OneCReadError, match="другая машина") as error:
        backend.read_current("А123ВС799", threading.Event())
    assert "В456ЕХ799" not in str(error.value)
    assert tabs == ["Общие данные"]
    assert all(not path.exists() and not path.parent.exists() for path in paths)


def test_changing_document_error_is_sanitized_and_temporary_files_are_removed():
    backend, tabs, paths, _ = browser_backend(fail_on_section="works")
    with pytest.raises(OneCReadError) as error:
        backend.read_current("А123ВС799", threading.Event())
    assert "Автоработы" in str(error.value) and "secret" not in str(error.value)
    assert tabs == ["Общие данные", "Автоработы"]
    assert all(not path.exists() and not path.parent.exists() for path in paths)


def test_tab_navigation_rejects_business_actions_and_cancellation_before_accessing_ui():
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    with pytest.raises(OneCReadError, match="не относится"):
        backend._tab(None, None, "form7", "Записать", "save", threading.Event())
    cancelled = threading.Event()
    cancelled.set()
    with pytest.raises(OneCReadError, match="отменена"):
        backend._tab(None, None, "form7", "Общие данные", "general", cancelled)


def test_closing_login_popup_does_not_close_the_remaining_main_page():
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    state = {"popup_closed": False, "main_pumped": False}

    def closing_popup(_milliseconds):
        state["popup_closed"] = True
        raise RuntimeError("private-login-popup-error")

    popup = SimpleNamespace(is_closed=lambda: state["popup_closed"], wait_for_timeout=closing_popup)
    main = SimpleNamespace(is_closed=lambda: False,
                           wait_for_timeout=lambda _: state.update(main_pumped=True))
    backend.context = SimpleNamespace(pages=[main, popup])
    backend.pump()
    backend.pump()
    assert state["main_pumped"]


def test_authentication_tab_is_not_confused_with_the_single_open_document():
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    frame = SimpleNamespace(url="https://example/Alpha/ru/", evaluate=lambda _: {"form_prefix": "form7"})
    document = SimpleNamespace(url=frame.url, is_closed=lambda: False, frames=[frame])
    login = SimpleNamespace(url="https://example/Alpha/login/Index", is_closed=lambda: False)
    guarded = []
    backend.context = SimpleNamespace(pages=[login, document])
    backend.document = SimpleNamespace(DOCUMENT_READ_SCRIPT="metadata")
    backend.launcher = SimpleNamespace(
        allowed_url=lambda _: True, login_url=lambda url: "/login/" in url,
        collect_report=lambda page: guarded.append(page),
    )
    selected, selected_frame, prefix = backend._page_and_form()
    assert selected is document and selected_frame is frame and prefix == "form7"
    assert guarded == [document]
    backend.context.pages.append(SimpleNamespace(url=frame.url, is_closed=lambda: False))
    with pytest.raises(OneCReadError, match="одну вкладку"):
        backend._page_and_form()


def test_tab_click_uses_observed_page_name_and_waits_for_its_visible_grid():
    backend = _BrowserSession(Path("unused"), Path("unused"), "unused")
    selectors, requests, clicks = [], [], []

    def locator(selector):
        selectors.append(selector)
        return SimpleNamespace(count=lambda: 1)

    def evaluate_handle(_script, request):
        requests.append(request)
        tab = SimpleNamespace(click=lambda **_: clicks.append("click"))
        return SimpleNamespace(as_element=lambda: tab, dispose=lambda: None)

    backend.document = SimpleNamespace(DOCUMENT_READ_SCRIPT="metadata", REQUIRED_FIELDS={"vehicle"})
    backend.launcher = SimpleNamespace(collect_report=lambda _page: None)
    frame = SimpleNamespace(locator=locator, evaluate_handle=evaluate_handle, evaluate=lambda _: {"form_prefix": "form7"})
    backend._tab(None, frame, "form7", "Материалы заказчика", "materials", threading.Event())
    assert requests == [{"prefix": "form7", "label": "Материалы заказчика", "pageName": "МатериалыСТО"}]
    assert selectors == ['[id="form7_ЗапчастиИМатериалыСобственные"]:visible']
    assert clicks == ["click"]


def test_startup_preserves_tls_sandbox_and_dedicated_profile_without_inheriting_app_secrets(tmp_path, monkeypatch):
    import zakaz.one_c_worker as module

    calls = {}
    page = SimpleNamespace(url="https://allowed/Alpha/ru/", is_closed=lambda: False)
    context = SimpleNamespace(
        pages=[page], set_default_timeout=lambda value: calls.update(timeout=value),
        close=lambda: calls.update(context_closed=True),
    )

    def launch(profile, **kwargs):
        calls.update(profile=profile, options=kwargs)
        return context

    driver = SimpleNamespace(
        chromium=SimpleNamespace(launch_persistent_context=launch),
        stop=lambda: calls.update(driver_stopped=True),
    )
    api = ModuleType("playwright.sync_api")
    api.sync_playwright = lambda: SimpleNamespace(start=lambda: driver)
    package = ModuleType("playwright")
    package.__path__ = []
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", api)
    launcher = SimpleNamespace(
        ONE_C_URL=page.url, allowed_url=lambda url: url.startswith("https://allowed/"),
        login_url=lambda _url: False, find_chrome=lambda: Path("test-chrome.exe"),
    )
    monkeypatch.setattr(module, "_load_helpers", lambda _path: (object(), launcher))
    monkeypatch.setattr(module.os, "environ", {
        "ZAKAZ_BOT_TOKEN": "bot-secret", "GEMINI_API_KEY": "key-secret",
        "GOOGLE_API_KEY": "google-secret", "GH_TOKEN": "github-secret",
        "AWS_ACCESS_KEY_ID": "aws-secret", "PWDEBUG": "1", "DEBUG": "pw:protocol",
        "PATH": "public-path", "https_proxy": "https://proxyguard.example",
        "LOCALAPPDATA": str(tmp_path / "local"),
    })
    profile = tmp_path / ".private/chrome"
    backend = _BrowserSession(profile, tmp_path / "helpers", page.url)
    backend.start()
    backend.close()
    options = calls["options"]
    assert options["ignore_https_errors"] is False
    assert options["chromium_sandbox"] is True
    assert options["headless"] is False and options["accept_downloads"] is False
    assert options["channel"] == "chrome" and options["executable_path"] == "test-chrome.exe"
    if module.os.name == "nt":
        assert options["args"] == ["--force-renderer-accessibility"]
    assert calls["profile"] == str(profile.resolve())
    assert options["env"] == {"PATH": "public-path", "https_proxy": "https://proxyguard.example",
                              "LOCALAPPDATA": str(tmp_path / "local")}
    assert calls["context_closed"] and calls["driver_stopped"]


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Optional sandbox-capable Chromium integration")
def test_real_browser_reads_three_tabs_without_writes_or_retained_json(tmp_path):
    root = Path(__file__).resolve().parents[1]
    chromium = shutil.which("chromium")
    python = sys._base_executable
    if sys.platform == "win32":
        _, launcher = _load_helpers(root / "tools/windows_1c")
        chromium = launcher.find_chrome() or chromium
        python = sys.executable
    if not chromium:
        pytest.skip("Needs Chrome or Chromium")
    available = subprocess.run([python, "-c", "import playwright.sync_api"], capture_output=True)
    if available.returncode:
        pytest.skip("Needs Playwright in the browser test interpreter")
    script = r'''
import sys
import threading
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from playwright.sync_api import sync_playwright
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError, _BrowserSession, _load_helpers

def grid(root, headings, values):
    def line(items):
        return '<div class="gridLine">' + ''.join('<div class="gridBox"><div class="gridBoxTitle"><div class="gridBoxText">' + str(value) + '</div></div></div>' for value in items) + '</div>'
    return '<div class="grid" id="form7_' + root + '"><div class="gridContent"><div class="gridHead">' + line(headings) + '</div><div class="gridBody">' + line(values) + '</div><div class="gridHead gridFoot">' + line(['FOOTER-SECRET'] * len(headings)) + '</div></div></div>'

fields = {'ТС1':'А123ВС799 - 1234567890', 'Пробег':'123456', 'Контрагент':'Тестовый контрагент', 'ПричинаОбращения':'Тестовая причина', 'Склад':'Тестовый склад'}
general = ''.join('<input id="form7_' + name + '_i0" value="' + value + '">' for name, value in fields.items())
html = """
<meta charset="utf-8">
<style>.gridBox{min-height:12px}.panel{display:none}.gridBoxTitle{min-height:12px}</style>
<h1>Заказ-наряд TEST-001 от 01.02.2026 12:00:00</h1>
<div id="form7_container"><div id="form7_Страницы">
<button onclick="openTab('general')">Общие данные</button>
<button onclick="openTab('works')">Автоработы (1)</button>
<button onclick="openTab('materials')">Материалы заказчика (1)</button>
<button onclick="window.saved=true">Записать</button>
<div class="panel" id="general">GENERAL_FIELDS<input id="form7_Телефон_i0" value="PHONE-SECRET"><input type="password" style="display:none" value="PASSWORD-SECRET"></div>
<div class="panel" id="works">WORKS_GRID</div><div class="panel" id="materials">MATERIALS_GRID</div>
</div></div><script>
window.visited=[];window.saved=false;
function openTab(name){window.visited.push(name);document.querySelectorAll('.panel').forEach(el=>el.style.display=el.id===name?'block':'none')}
openTab('materials');window.visited=[];
</script>
"""
html = html.replace('GENERAL_FIELDS',general).replace('WORKS_GRID',grid('НеисправностиИРаботы',['Работа','Количество факт','Цена','Сумма'],['Тестовая работа','1,00','100,00','100,00'])).replace('MATERIALS_GRID',grid('ЗапчастиИМатериалыСобственные',['Номенклатура','Артикул','Единица измерения','Количество факт'],['Тестовый материал','TEST-1','шт','2,00']))
with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=sys.argv[2],headless=True,chromium_sandbox=True)
    context=browser.new_context(ignore_https_errors=False)
    context.set_default_timeout(5000)
    page=context.new_page()
    page.route('**/*',lambda route:route.fulfill(status=200,content_type='text/html',body=html))
    page.goto('https://one-c.example.invalid:8443/Alpha/ru/')
    backend=_BrowserSession(Path(sys.argv[3])/'unused-profile',Path(sys.argv[4]),page.url)
    backend.document,backend.launcher=_load_helpers(Path(sys.argv[4]))
    backend.context=context
    result=backend.read_current('А123ВС799',threading.Event())
    assert page.evaluate('window.visited')==['general','works','materials']
    assert page.evaluate('window.saved') is False
    assert result.plate=='А123ВС799' and result.mileage==123456
    assert result.works[0].price==100 and result.materials[0].quantity_actual==2
    assert result.source_row_counts_verified is True and result.source_complete is False
    serialized=result.model_dump_json()
    assert 'SECRET' not in serialized
    # 1C can display the grid before it finishes rendering its column headers.
    page.evaluate("""() => {
        window.originalOpenTab = openTab;
        openTab = name => {
            window.originalOpenTab(name);
            if (name !== 'works') return;
            const head = document.querySelector('#works .gridHead');
            const row = head.firstElementChild;
            row.remove();
            setTimeout(() => head.append(row), 600);
        };
        window.visited = [];
    }""")
    result=backend.read_current('А123ВС799',threading.Event())
    assert result.source_row_counts_verified and len(result.works)==1
    assert page.evaluate('window.visited')==['general','works','materials']
    page.evaluate("() => { openTab = window.originalOpenTab }")
    # Observed 1C markup: nested text wrappers belong to one clickable tab.
    # Its internal page name for customer materials is "МатериалыСТО".
    page.evaluate("""() => {
        const pages = document.getElementById('form7_Страницы');
        const header = document.createElement('div');
        header.id = 'tabHeader_form7_Страницы';
        header.className = 'tabs tabsH tabsTop';
        pages.prepend(header);
        const names = ['ОбщиеДанные', 'Автоработы', 'МатериалыСТО'];
        const kinds = ['general','works','materials'];
        pages.querySelectorAll('button').forEach((button, i) => {
            if (i >= names.length) return;
            const tab = document.createElement('div');
            tab.id = 'thpage_form7_' + names[i];
            tab.className = 'tabsItem';
            const text = button.textContent;
            tab.innerHTML = '<div class="tabsItemHeader"><span>' + text + '</span><span>' + text + '</span></div>';
            tab.onclick = () => openTab(kinds[i]);
            header.append(tab);
            button.remove();
        });
        const body = document.getElementById('form7_container');
        const clone = body.cloneNode(true);
        clone.hidden = true;
        document.body.append(clone);
        const sibling = document.createElement('div');
        sibling.id = 'form7_Страницы_div';
        body.after(sibling);
        sibling.append(pages);
        body.hidden = true;
        window.visited = [];
    }""")
    result=backend.read_current('А123ВС799',threading.Event())
    assert page.evaluate('window.visited')==['general','works','materials']
    assert result.works[0].price==100 and result.materials[0].quantity_actual==2
    # CSS-generated labels are visible in Chrome's accessibility tree while
    # innerText and aria-label on both the tab and its header are empty.
    page.add_style_tag(content='.tabsItemHeader span::before { content: attr(data-caption) }')
    page.evaluate("""() => {
        const tabs=document.querySelector('#form7_Страницы_div .tabs');
        for (const span of tabs.querySelectorAll('.tabsItemHeader span')) {
            span.dataset.caption=span.textContent;
            span.textContent='';
        }
        window.visited=[];
    }""")
    result=backend.read_current('А123ВС799',threading.Event())
    assert page.evaluate('window.visited')==['general','works','materials']
    assert not page.evaluate('window.saved')
    def refused():
        page.evaluate('window.visited=[]')
        try:
            backend._tab(page,page.main_frame,'form7','Материалы заказчика','materials',threading.Event())
        except OneCReadError as exc:
            assert 'найти нужную вкладку' in str(exc), str(exc)
        else:
            raise AssertionError('Unexpected tab was accepted')
        assert page.evaluate('window.visited')==[] and not page.evaluate('window.saved')
    page.evaluate("""() => {
        const last=document.querySelector('#form7_Страницы_div .tabs').lastElementChild;
        last.querySelector('span').dataset.caption='Материалы СТО (1)';
    }""")
    refused()
    page.evaluate("""() => {
        const last=document.querySelector('#form7_Страницы_div .tabs').lastElementChild;
        last.querySelector('span').dataset.caption=last.querySelector('span:last-child').dataset.caption;
    }""")
    page.evaluate("""() => {
        const bar=document.querySelector('#form7_Страницы_div .tabs');
        const copy=bar.lastElementChild.cloneNode(true);
        copy.onclick=()=>openTab('wrong');
        bar.append(copy);
    }""")
    refused()
    page.evaluate("""() => {
        const bar=document.querySelector('#form7_Страницы_div .tabs');
        bar.lastElementChild.remove();
        bar.lastElementChild.textContent='Материалы СТО (1)';
        bar.insertAdjacentHTML('afterend','<button onclick="window.saved=true">Материалы заказчика (1)</button>');
    }""")
    refused()
    # Fallback has no eligible control. Similar captions in grids, editable fields,
    # other forms and commands must never drive a click.
    page.set_content("""<div id="form7_Страницы_div" onclick="">
        <div class="grid"><button>Материалы заказчика (1)</button></div>
        <div contenteditable="true"><button>Материалы заказчика (1)</button></div>
        <div id="form8_container"><button>Материалы заказчика (1)</button></div>
        <button aria-label="Записать"><span>Материалы заказчика (1)</span></button>
        <button>Записать<span>Материалы заказчика (1)</span></button>
    </div><script>window.saved=false;document.onclick=()=>window.saved=true</script>""")
    refused()
    # In the older form-only layout, a fieldset radio label is also a tab control.
    page.set_content('<div id="form7_container"><fieldset><label><input type="radio" '
                     'onchange="window.opened=true"><strong>Общие данные</strong></label></fieldset>'
                     + general + '</div>')
    backend._tab(page,page.main_frame,'form7','Общие данные','general',threading.Event())
    assert page.evaluate('window.opened') is True
    # Two native forms use the same page IDs but assign opposite visible
    # material roles. Both grids contain the same part under different quantities.
    candidate = OrderCandidate('TEST-001','01.02.2026','А123ВС799')
    for mirrored, empty in ((False, False), (True, False), (False, True), (True, True)):
        page.set_content(html)
        page.add_style_tag(content='.tabsItemHeader span::before{content:attr(data-caption)}.gridLineEmpty{height:20px}')
        page.evaluate("""({mirrored,empty}) => {
            const pages = document.getElementById('form7_Страницы');
            const bar = document.createElement('div');
            bar.id = 'tabHeader_form7_Страницы';
            pages.prepend(bar);
            const second = document.getElementById('materials').cloneNode(true);
            second.id = 'additional';
            second.querySelector('.grid').id = 'form7_ЗапчастиИМатериалы';
            second.querySelector('.gridBody .gridBox:last-child .gridBoxText').textContent = '3,00';
            pages.append(second);
            pages.querySelectorAll('button').forEach(button => {if(button.textContent!=='Записать')button.remove()});
            const captions = ['Общие данные','Автоработы (1)',mirrored?'Материалы заказчика':'Материалы СТО',
                              mirrored?'Материалы СТО':'Материалы заказчика'];
            const names = ['ОбщиеДанные','Автоработы','МатериалыСТО','МатериалыЗаказчика'];
            const panels = ['general','works','materials','additional'];
            names.forEach((name,i) => {
                const tab = document.createElement('div');
                tab.className='tabsItem';
                tab.id='thpage_form7_'+name;
                tab.innerHTML='<div class="tabsItemHeader"><span></span></div>';
                tab.querySelector('span').dataset.caption=captions[i];
                tab.onclick=()=>openTab(panels[i]);
                bar.append(tab);
            });
            if(empty) for(const id of ['materials','additional']) {
                document.querySelector('#'+id+' .gridBody').innerHTML='<div class="gridLine gridLineEmpty"></div>';
            }
            openTab('general');window.visited=[];
        }""", {"mirrored":mirrored, "empty":empty})
        result=backend.read_current(candidate.plate,threading.Event(),expected=candidate)
        assert page.evaluate('window.visited') == ['general','works',*(('materials','additional') if mirrored else ('additional','materials'))]
        assert not page.evaluate('window.saved')
        if empty:
            assert not result.materials and 'materials.row_count_unverified' not in result.issues
        else:
            first,second=result.materials
            assert first.name==second.name and (first.material_group,second.material_group)==('customer','sto')
            assert (first.quantity_actual,second.quantity_actual)==((2,3) if mirrored else (3,2))
    assert not list(Path(sys.argv[3]).rglob('*.json'))
    backend.close()
    browser.close()
print('synthetic-worker-read: passed')
'''
    result = subprocess.run(
        [python, "-c", script, str(root / "src"), chromium, str(tmp_path),
         str(root / "tools/windows_1c")], capture_output=True, text=True, timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "synthetic-worker-read: passed" in result.stdout
