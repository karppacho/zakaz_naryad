import asyncio
import hashlib
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_one_c_pdf import printed_form
from test_one_c_worker import history_case, loading_history_tables  # noqa: F401

from zakaz.config import Settings
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_worker import (
    HistoryOrderDocument,
    OneCUnavailableError,
    OrderVehicleReadError,
    _HistoryTablesLoading,
)
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.order_vehicle_check import check_order_vehicles_once, run_order_vehicle_check
from zakaz.storage import Base, FleetOrderRow

PLATE = "А123ВС77"
ORDER = OrderCandidate("0001", "01.12.2026 00:01:02", PLATE, mileage=1234)
OTHER = replace(ORDER, number="0002")
SECRET = b"fixture-secret"


async def test_loading_browser_gets_short_startup_retries(tmp_path, monkeypatch):
    import zakaz.order_vehicle_check as checks

    read = AsyncMock(side_effect=["deferred", "deferred", "deferred", "complete"])
    wait = AsyncMock()
    monkeypatch.setattr(checks, "check_order_vehicles_once", read)
    monkeypatch.setattr(checks.asyncio, "sleep", wait)
    await checks.run_order_vehicle_check(None, tmp_path / "request.json")
    assert [call.args[0] for call in wait.await_args_list] == [15, 45, 300]


def ref(order):
    return {"plate": order.plate, "number": order.number, "order_date": order.date}


def snapshot(order):
    return OneCSnapshot(document=SnapshotDocument(number=order.number, date=order.date.replace(" 00:", " 0:")),
                        plate=order.plate, mileage=order.mileage, vehicle_display=f"{order.plate} - 0987654321",
                        source_identity_verified=True)


def request(path, orders=(ORDER, OTHER), *, directory=False, prints=None):
    manifest = {"directory": directory, "orders": [ref(order) for order in orders]}
    if prints is not None:
        manifest["print_vins"] = [ref(order) for order in prints]
    path.write_text(json.dumps(manifest), encoding="utf-8")


def original(order, vin_field):
    return printed_form(f"ЗАКАЗ-НАРЯД № {order.number} от 01.12.2026", f"Гос. №: {order.plate}", vin_field)


def result(path):
    return json.loads(path.with_suffix(".result.json").read_text(encoding="utf-8"))


@pytest.fixture
async def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("zakaz.fleet_sync.seconds_until_background_window", lambda now=None: 0)
    monkeypatch.setattr("zakaz.fleet_sync._night_budget", lambda: 3600)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'fixture.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    store = HistoryStore(async_sessionmaker(engine))
    await store.save_history(PLATE, (ORDER, OTHER))
    source = SimpleNamespace(prefetch_history_order=AsyncMock(), check_order_vehicle=AsyncMock(side_effect=snapshot),
                             current_fleet_vehicles=AsyncMock(return_value=(
        FleetVehicle("0 001", PLATE, "private model", "0987654321", ""),
        FleetVehicle("0 002", "Н321ВХ77", "other model", "1111111111", "private-foreign-vin"),
    )))
    try:
        yield CachedHistoryReader(store, source), tmp_path / "input.json"
    finally:
        await engine.dispose()


async def test_exact_read_only_directory_and_signed_resume(setup):
    cache, path = setup
    await cache.store.replace_current_fleet(
        (FleetVehicle("99", PLATE, "Current model", "2222222222"),), started_at=datetime.now(UTC),
    )
    request(path, directory=True)
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    got = result(path)
    assert got["directory"]["total_count"] == 2 and got["directory"]["selected_count"] == 1
    assert got["directory"]["cards"] == [{"plate": PLATE, "code": "0001", "sts": "0987654321", "vin": ""}]
    assert "private" not in json.dumps(got) and SECRET.decode() not in json.dumps(got)
    assert all(r["status"] == "ok" for r in got["orders"])
    assert got["orders"][0]["order_form"] == {**ref(ORDER), "source": "Alpha / Автосервис / Заказ-наряд",
                                              "vehicle_display": f"{PLATE} - 0987654321"}
    async with cache.store.sessions() as session:
        row = await session.get(FleetOrderRow, (PLATE, ORDER.number, ORDER.date))
        assert row.vehicle_code is row.vehicle_match_evidence is row.pdf is row.snapshot is None
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    assert cache.reader.check_order_vehicle.await_count == 2 and cache.reader.current_fleet_vehicles.await_count == 1
    got["orders"][0]["order_form"]["vehicle_display"] = f"{PLATE} - 1111111111"
    path.with_suffix(".result.json").write_text(json.dumps(got), encoding="utf-8")
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    assert cache.reader.check_order_vehicle.await_count == 4 and result(path)["orders"][0]["order_form"] != got["orders"][0]["order_form"]
    request(path, (OTHER,))
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    assert cache.reader.check_order_vehicle.await_count == 5 and len(result(path)["orders"]) == 1
    cache.reader.prefetch_history_order.assert_not_awaited()


@pytest.mark.parametrize(("field", "status", "raw"), [
    ("VIN : ZZZAC2NHХLK000509", "confirmed", "ZZZAC2NHХLK000509"),
    ("VIN :    Класс: в", "blank", ""),
    ("Класс: в", "unreadable", None),
    ("VIN : ZZZZZZZZZZZZZZZZZ", "unreadable", None),
])
async def test_verified_original_only_for_requested_order_and_resume(setup, field, status, raw):
    cache, path = setup
    request(path, prints=[OTHER])
    pdf = original(OTHER, field)
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(snapshot(OTHER), pdf)
    expected = "partial" if status == "unreadable" else "complete"
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == expected
    first, selected = result(path)["orders"]
    assert "print_vin" not in first and selected["status"] == "ok"
    assert selected["print_vin"] == {"status": status, "raw_vin": raw, "pdf_sha256": hashlib.sha256(pdf).hexdigest()}
    cache.reader.prefetch_history_order.assert_awaited_once_with(OTHER)
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == expected
    assert cache.reader.prefetch_history_order.await_count == (2 if status == "unreadable" else 1)
    assert cache.reader.check_order_vehicle.await_count == 2
    async with cache.store.sessions() as session:
        row = await session.get(FleetOrderRow, (PLATE, OTHER.number, OTHER.date))
        assert row.vehicle_code is row.vin is row.pdf is row.snapshot is None


@pytest.mark.parametrize("mismatch", ["other_pdf", "other_certificate", "other_second", "no_identity"])
async def test_different_print_cannot_supply_vin_or_remove_original_form(setup, mismatch):
    cache, path = setup
    request(path, prints=[ORDER])
    altered = {"other_certificate": {"vehicle_display": f"{PLATE} - 1111111111"},
               "other_second": {"document": SnapshotDocument(number=ORDER.number, date="01.12.2026 00:01:03")},
               "no_identity": {"source_identity_verified": False}}
    doc = snapshot(ORDER).model_copy(update=altered.get(mismatch, {}))
    pdf = original(OTHER if mismatch == "other_pdf" else ORDER, "VIN : ZZZAC2NHXLK000509")
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(doc, pdf)
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "partial"
    item = result(path)["orders"][0]
    assert item["status"] == "ok" and item["order_form"]["vehicle_display"] == snapshot(ORDER).vehicle_display
    assert item["print_vin"] == {"status": "unreadable", "raw_vin": None, "pdf_sha256": None}


async def test_changed_print_selection_invalidates_checkpoint_and_auth_error_retries_only_pdf(setup):
    cache, path = setup
    request(path)
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    before = result(path)["request_sha256"]
    request(path, prints=[ORDER])
    cache.reader.prefetch_history_order.side_effect = OneCUnavailableError("private message")
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "deferred"
    state = result(path)
    assert state["request_sha256"] != before and state["orders"][0]["status"] == "ok"
    assert state["orders"][0]["print_vin"]["status"] == "unreadable"
    cache.reader.prefetch_history_order.side_effect = None
    cache.reader.prefetch_history_order.return_value = HistoryOrderDocument(snapshot(ORDER), original(ORDER, "VIN :    Класс: в"))
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    assert cache.reader.check_order_vehicle.await_count == 4  # Each form once per distinct request.
    assert cache.reader.prefetch_history_order.await_count == 2


@pytest.mark.parametrize("prints", [[OTHER], [ORDER, ORDER]])
async def test_print_selection_must_be_unique_and_listed_in_orders(setup, prints):
    cache, path = setup
    request(path, (ORDER,), prints=prints)
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "invalid_request"
    cache.reader.check_order_vehicle.assert_not_awaited()
    cache.reader.prefetch_history_order.assert_not_awaited()


async def test_deferred_pass_keeps_progress_and_read_errors_can_be_repaired(setup):
    cache, path = setup
    request(path, directory=True)
    cache.reader.current_fleet_vehicles.side_effect = OneCUnavailableError("sensitive source details")
    cache.reader.check_order_vehicle.side_effect = [snapshot(ORDER), OneCUnavailableError("auth")]
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "deferred"
    got = result(path)
    assert got["directory"]["status"] == "deferred"
    assert [r["status"] for r in got["orders"]] == ["ok", "deferred"]
    assert "sensitive" not in json.dumps(got)
    cache.reader.current_fleet_vehicles.side_effect = None
    cache.reader.check_order_vehicle.side_effect = [_HistoryTablesLoading("works", snapshot(OTHER))]
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "complete"
    assert cache.reader.check_order_vehicle.await_count == 3


@pytest.mark.parametrize("changes", [
    {"source_identity_verified": False}, {"plate": "Н321ВХ77"}, {"mileage": None}, {"mileage": 999},
    {"document": SnapshotDocument(number="0001", date="01.12.2026 00:01:03")},
    {"document": SnapshotDocument(number="0001", date="01.12.2026")},
    {"document": SnapshotDocument(number="0003", date=ORDER.date)}, {"vehicle_display": PLATE},
])
async def test_partial_snapshot_needs_same_full_document_and_vehicle(setup, changes):
    cache, path = setup
    request(path, (ORDER, replace(OTHER, number="absent")), prints=[ORDER])
    cache.reader.check_order_vehicle.side_effect = _HistoryTablesLoading("loading", snapshot(ORDER).model_copy(update=changes))
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "partial"
    rows = result(path)["orders"]
    assert [item["status"] for item in rows] == ["identity_mismatch", "not_indexed"]
    assert not any("order_form" in item for item in rows)
    cache.reader.check_order_vehicle.assert_awaited_once()
    cache.reader.prefetch_history_order.assert_not_awaited()


async def test_no_manifest_side_effects_and_default_off(setup):
    cache, path = setup
    assert Settings(_env_file=None).order_vehicle_check_path is None
    path.write_text(json.dumps({"orders": [ref(ORDER)], "output": str(path.parent / "foreign")}), encoding="utf-8")
    await run_order_vehicle_check(cache, path, checkpoint_key=SECRET)
    assert result(path)["status"] == "invalid_request" and not (path.parent / "foreign").exists()
    cache.reader.check_order_vehicle.assert_not_awaited()


async def test_private_result_has_only_operation_stage_and_error_class(setup):
    cache, path = setup
    request(path, (ORDER,))
    cache.reader.check_order_vehicle.side_effect = OrderVehicleReadError("list", TimeoutError("secret details"))
    assert await check_order_vehicles_once(cache, path, checkpoint_key=SECRET) == "partial"
    item = result(path)["orders"][0]
    assert (item["status"], item["stage"], item["error_type"]) == ("read_error", "list", "TimeoutError")
    assert "secret details" not in json.dumps(item) and "order_form" not in item


async def test_one_shared_browser_and_authorization_pause(setup):
    cache, path = setup
    request(path)
    cache.reader.check_order_vehicle.side_effect = OneCUnavailableError("not signed in")
    async with cache._browser:
        task = asyncio.create_task(check_order_vehicles_once(cache, path, checkpoint_key=SECRET))
        await asyncio.sleep(.03)
        cache.reader.check_order_vehicle.assert_not_awaited()
    assert await task == "deferred"
    cache.reader.check_order_vehicle.assert_awaited_once()
    assert result(path)["orders"][1]["status"] == "pending"


def test_ordinary_native_reader_returns_typed_partial_without_printing(loading_history_tables):  # noqa: F811
    browser, row, state = loading_history_tables
    with pytest.raises(_HistoryTablesLoading) as failure:
        browser.read_history(row.plate, row, threading.Event())
    assert failure.value.snapshot.source_identity_verified and row.matches_snapshot(failure.value.snapshot)
    assert state.visits == ["general", "works"] and not state.exported
