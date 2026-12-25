"""Cross the Telegram, queue and 1C boundaries using local fixtures, never a live browser."""
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_bot_editing import editing, review_button  # noqa: F401
from test_order_route import PLAN0, PLATE, RECORD, VIN, Beta
from test_saved_order_pdf_delivery import (
    current_notice,
    document,
    eventually,
    media_edits,
    receipt_flow,
)
from test_service import service  # noqa: F401
from test_supplier_pdf import ORDER
from test_test_order_save import DOCUMENT_NUMBER, save_reader, wait_job  # noqa: F401

from zakaz.fleet_store import HistoryStore
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.oil_store import apply_pdf_mileage_adjustment, refresh_pdf_mileage
from zakaz.one_c_fill import PLAN, prepare_fill, validate_pdf_payload
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.one_c_worker import OneCReadError, OneCUnavailableError
from zakaz.supplier_pdf import _parse_pages


async def test_alpha_only_no_live_directory_for_intake_or_save(editing, save_reader, monkeypatch):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch)
    reader = editing.controller.one_c_reader
    save_reader.order_vehicle.side_effect = TimeoutError("Автомобили")
    draft = supplier().model_copy(update={"mileage": 120000})
    intake = await reader.prepare_supplier_history(draft)
    assert intake.order_history_base == "Alpha"
    assert (await reader.route_order(prepare_fill(intake, test_save=True), intake)).target_base == "Alpha"
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "done")
    assert job.saved_number == DOCUMENT_NUMBER
    filled = save_reader.save_test_order.await_args.args[0]
    assert filled.target_base == "Alpha" and filled.route is None
    assert filled.header.recovered_plate_certificate == "9900123456"
    save_reader.order_vehicle.assert_not_awaited()
    assert all(call.kwargs.get("base", "Alpha") == "Alpha" for call in save_reader.history.await_args_list)


@pytest.mark.parametrize("previous", ["unconfirmed", "Beta", "Alpha"])
async def test_alpha_only_retry_does_not_consult_beta_or_open_directory(service, previous):  # noqa: F811
    raw = SimpleNamespace(order_vehicle=AsyncMock(), history=AsyncMock())
    store = HistoryStore(service.sessions)
    reader = CachedHistoryReader(store, raw)
    draft = supplier().model_copy(update={"mileage": 123456, "order_history_base": previous})
    plan = prepare_fill(draft, test_save=True)
    assert await reader.route_order(plan, draft) == plan
    assert plan.target_base == "Alpha" and plan.route is None
    assert (plan.header.station, plan.header.warehouse) == ("ДЕМОСЕРВИС", "ЦЕНТРАЛЬНЫЙ СКЛАД")
    raw.order_vehicle.assert_not_awaited()
    raw.history.assert_not_awaited()


async def test_parked_beta_document_never_opens_or_moves_to_alpha(service):  # noqa: F811
    from zakaz.order_route import confirm_route

    raw = SimpleNamespace(history=AsyncMock(), save_test_order=AsyncMock(), recheck_order=AsyncMock(),
                          preview_fill=AsyncMock())
    reader = CachedHistoryReader(HistoryStore(service.sessions), raw)
    route = confirm_route(PLATE, RECORD.model, VIN, RECORD, Beta)
    pinned = replace(PLAN0, route=route, target_base="Beta")
    for operation in (reader.route_order(pinned, supplier()), reader.preview_fill(pinned),
                      reader.save_test_order(pinned, AsyncMock()), reader.recheck_order(pinned, DOCUMENT_NUMBER, None),
                      reader.saved_order_pdf(PLATE, DOCUMENT_NUMBER, day=pinned.header.date,
                                             mileage=pinned.header.mileage, base="Beta", route=route)):
        with pytest.raises(OneCReadError, match="приостановлена"):
            await operation
    for operation in vars(raw).values():
        operation.assert_not_called()


@pytest.mark.parametrize(("base", "trip"), [("Beta", False), ("Beta", True), ("Alpha", False)])
async def test_bot_delivery_uses_only_bound_database(editing, save_reader, monkeypatch, base, trip):  # noqa: F811
    store = await receipt_flow(editing, save_reader, monkeypatch, multi_base=True)
    plate = editing.record.content.plate

    async def vehicle(plate, *, base):
        card = RECORD if base == "Alpha" else Beta
        if trip and base == "Alpha":
            card = replace(card, division="Выкуп", vehicle_status="Служебная поездка")
        return replace(card, registration=plate)

    if base == "Beta":
        save_reader.order_vehicle.side_effect = vehicle
    day = prepare_fill(editing.record.content, test_save=True).header.date.strftime("%d.%m.%Y")
    order = OrderCandidate(DOCUMENT_NUMBER, f"{day} 13:15:30", plate, mileage=123456)
    expected = document(order, certificate=Beta.registration_certificate if base == "Beta" else "9900123456")
    if base == "Beta":
        # Even a complete cache hit for the same key in Alpha is off limits.
        monkeypatch.setattr(store, "orders_by_number", AsyncMock(side_effect=AssertionError("Alpha cache")))
    async def history(plate, **kwargs):
        return (order,) if kwargs.get("saved_order") else ()

    save_reader.history.side_effect = history
    save_reader.history_order_with_pdf.return_value = expected
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "done")
    pinned = PLAN.validate_python(job.prepared_plan)
    assert pinned.target_base == base and pinned.route and pinned.route.plate == plate
    if trip:
        assert pinned.route.division == "Выкуп" and pinned.route.vehicle_status == "Служебная поездка"
    actual = save_reader.save_test_order.await_args.args[0]
    assert actual.target_base == base and actual.route == pinned.route
    assert actual.header.recovered_plate_certificate == ("2222222222" if base == "Beta" else "9900123456")

    async def attached():
        return media_edits(editing) and not await current_notice(editing)

    await eventually(attached)
    (message,) = media_edits(editing)
    assert message.media.media.data == expected.pdf
    assert f"\nБаза 1С · {base}\n" in message.media.caption
    options = {"base": base} if base == "Beta" else {}
    save_reader.history_order_with_pdf.assert_awaited_once_with(order, saved_order=True, **options)
    assert all(call.kwargs.get("base", "Alpha") == base for call in save_reader.history.await_args_list)
    save_reader.save_test_order.assert_awaited_once()


@pytest.mark.parametrize("missing", ["division", "session", "vin"])
async def test_no_fallback_to_alpha(editing, save_reader, monkeypatch, missing):  # noqa: F811
    await receipt_flow(editing, save_reader, monkeypatch, multi_base=True)

    async def lookup(plate, *, base):
        if base == "Alpha":
            return replace(RECORD, registration=plate, division=None if missing == "division" else "Филиал Б")
        if missing == "session":
            raise OneCUnavailableError("Войдите в Beta.")
        return replace(Beta, registration=plate, vin="XTA12345678901239")

    save_reader.order_vehicle.side_effect = lookup
    await editing.callback(review_button(editing.save_card), message=editing.save_card)
    job = await wait_job(editing, "test_save", "failed")
    assert not job.commit_started and not job.saved_number
    assert {"division": "подразделение", "session": "Beta", "vin": "VIN"}[missing] in job.detail
    save_reader.history.assert_not_awaited()
    save_reader.save_test_order.assert_not_awaited()
    save_reader.history_order_with_pdf.assert_not_awaited()


async def test_separate_beta_queue_estimates_do_not_become_real_readings(service):  # noqa: F811
    import json

    from zakaz.order_vehicle_photo import estimated_order_marks
    from zakaz.storage import ServiceMeta

    day = date(2026, 12, 15)
    marker_name = "order.estimate.Beta.44"
    value = {"plate": PLATE, "date": day.isoformat(), "mileage": 288000}
    async with service.sessions.begin() as s:
        s.add(ServiceMeta(key=marker_name, value=json.dumps(value)))
    async with service.sessions.begin() as s:
        at = await estimated_order_marks(s, {PLATE}, base="Beta")
        assert at.contains(PLATE, day, "26121580001", 288000)
        assert not at.contains(PLATE, day, "26121580001", 288001)
        (await s.get(ServiceMeta, marker_name)).value = json.dumps({**value, "number": "26121580001"})
    async with service.sessions() as s:
        at = await estimated_order_marks(s, {PLATE}, base="Beta")
        assert at.contains(PLATE, day, "26121580001", 288000)
        assert not at.contains(PLATE, day, "26121580002", 288000)
        assert not (await estimated_order_marks(s, {PLATE})).contains(PLATE, day, "26121580001", 288000)
        assert not (await estimated_order_marks(s, set(), base="Beta")).saved


def supplier():
    draft = _parse_pages([ORDER], "p")
    return draft.model_copy(update={"plate": PLATE, "plate_raw": PLATE, "model": RECORD.model, "vin": VIN,
                                    "mileage": 1, "source_date": date(2026, 12, 8)})


@pytest.mark.parametrize("record", [RECORD, replace(RECORD, division="Выкуп", vehicle_status="Служебная поездка")])
async def test_estimate_uses_beta_only_and_checks_again_before_opening(service, record):  # noqa: F811
    store = HistoryStore(service.sessions)
    origin = OrderCandidate("26110180001", "01.11.2026 10:00:00", PLATE, mileage=90000, vin=VIN)
    # A higher, newer reading in Alpha must never be treated as an Beta reading.
    await store.save_history(PLATE, (replace(origin, mileage=180000, date="02.11.2026 10:00:00"),))
    raw = SimpleNamespace(order_vehicle=AsyncMock(side_effect=lambda p, *, base: record if base == "Alpha" else Beta),
                          history=AsyncMock(return_value=(origin,)))
    reader = CachedHistoryReader(store, raw, multi_base=True)
    draft = apply_pdf_mileage_adjustment(await reader.prepare_supplier_history(supplier()))
    assert draft.order_history_base == "Beta" and draft.mileage == 100000
    async with service.sessions() as session:
        assert (await refresh_pdf_mileage(session, draft)).photo_mileage_basis.mileage == 90000
    plan = await reader.route_order(prepare_fill(draft, test_save=True), draft)
    assert plan.target_base == "Beta" and plan.route.target_certificate == Beta.registration_certificate
    record_only = CachedHistoryReader(store, raw)
    with pytest.raises(OneCReadError, match="другой базы"):
        await record_only.route_order(prepare_fill(draft, test_save=True), draft)
    assert (plan.header.warehouse, plan.header.station) == ("", "")
    for wrong in (replace(plan.header, warehouse="ЦЕНТРАЛЬНЫЙ СКЛАД"),
                  replace(plan.header, station="ДЕМОСЕРВИС"), replace(plan.header, station=None)):
        with pytest.raises(OneCReadError):
            validate_pdf_payload(draft, PLAN.dump_python(replace(plan, header=wrong), mode="json"), "test_save")
    assert validate_pdf_payload(draft, PLAN.dump_python(plan, mode="json"), "test_save") == plan
    if record.division == "Филиал Б":
        raw.order_vehicle.side_effect = lambda p, *, base: (
            replace(record, vehicle_status="На линии") if base == "Alpha" else Beta
        )
        assert await reader.route_order(plan, draft) == plan
    with pytest.raises(OneCReadError, match="другой базы"):
        await reader.route_order(plan, draft.model_copy(update={"order_history_base": "Alpha"}))
    assert all(call.kwargs["base"] == "Beta" for call in raw.history.await_args_list)
    raw.history.return_value = (replace(origin, mileage=95000),)
    with pytest.raises(OneCReadError, match="основа"):
        await reader.route_order(plan, draft)
    raw.order_vehicle.side_effect = None
    if record.vehicle_status == "Служебная поездка":
        raw.order_vehicle.return_value = replace(record, vehicle_status="На линии")
        with pytest.raises(OneCReadError, match="изменились"):
            await reader.route_order(plan, draft)
    raw.order_vehicle.return_value = replace(RECORD, division="Север", vehicle_status="На линии")
    with pytest.raises(OneCReadError, match="изменились"):
        await reader.route_order(plan, draft)


async def test_legacy_recheck_uses_alpha_without_looking_up_current_division(service):  # noqa: F811
    store = HistoryStore(service.sessions)
    reader = CachedHistoryReader(store, SimpleNamespace(order_vehicle=AsyncMock(), recheck_order=AsyncMock()))
    from datetime import UTC, datetime

    await store.replace_current_fleet((FleetVehicle("101", PLATE, registration_certificate="9900123456"),),
                                      started_at=datetime.now(UTC))
    await reader.recheck_order(PLAN0, DOCUMENT_NUMBER, object())
    reader.reader.order_vehicle.assert_not_awaited()
    assert reader.reader.recheck_order.await_args.args[0].target_base == "Alpha"


async def test_foreign_cached_or_live_pdf_cannot_be_attached_even_for_same_order(service):  # noqa: F811
    from zakaz.one_c_fill import OrderRoute

    route = OrderRoute("Север", PLATE, "1111111111", "1111111111", VIN)
    order = OrderCandidate(DOCUMENT_NUMBER, "15.12.2026 10:11:12", PLATE, mileage=100000)
    store = HistoryStore(service.sessions)
    store.orders_by_number = AsyncMock(return_value=(order,))
    store.document = AsyncMock(return_value=document(order, certificate="2222222222"))
    raw = SimpleNamespace(history=AsyncMock(return_value=(order,)),
                          history_order_with_pdf=AsyncMock(return_value=document(order, certificate="")))
    reader = CachedHistoryReader(store, raw)
    result = await reader.saved_order_pdf(PLATE, order.number, day=date(2026, 12, 15), mileage=100000, route=route)
    assert result is None
    raw.history_order_with_pdf.assert_awaited_once()


async def test_pending_history_does_not_allow_a_lower_alpha_reading(service):  # noqa: F811
    from datetime import UTC, datetime

    store = HistoryStore(service.sessions)
    await store.replace_current_fleet((RECORD,), started_at=datetime.now(UTC))
    old = OrderCandidate("26110180001", "01.11.2026 10:00:00", PLATE, mileage=90000, vin=VIN)
    await store.save_history(PLATE, (old,))
    raw = SimpleNamespace(order_vehicle=AsyncMock(return_value=replace(RECORD, division="Север", vehicle_status="На линии")))
    reader = CachedHistoryReader(store, raw)
    draft = supplier().model_copy(update={"mileage": 30000, "order_history_base": "unconfirmed"})
    with pytest.raises(OneCReadError, match="пробег"):
        await reader.route_order(prepare_fill(draft, test_save=True), draft)
