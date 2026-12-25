"""Identify the destination from Alpha; never derive it from a failed lookup."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Literal

from zakaz.domain import Draft, normalize_vehicle_model, source_vin
from zakaz.one_c_fill import FillPlan, OrderRoute, destination_plan
from zakaz.one_c_search import FleetVehicle, validated_plate
from zakaz.one_c_worker import OneCReadError


def _unclear(label: str) -> bool:
    return (not label or not any(c.isalpha() for c in label)
            or label in {"не указано", "не указана", "не указан", "нет", "не выбрано", "не выбран",
                         "не определено", "не определен", "не определён", "пусто", "не заполнено",
                         "подразделение", "подразделение тс", "статус тс", "null", "none"}
            or any(c in label for c in ("…", "...", "/", "|", ";", "<", ">")))


def choose_base(division: str | None, vehicle_status: str | None = None, *,
                _legacy: bool = False) -> Literal["Alpha", "Beta"]:
    label = " ".join((division or "").split()).casefold()
    status = " ".join((vehicle_status or "").split()).casefold()
    if label == "филиал б" or status == "служебная поездка":
        return "Beta"
    if _unclear(label) or "филиал б" in label:
        raise OneCReadError("Не подтверждено подразделение ТС в Alpha. Проверьте карточку автомобиля.")
    if not (_legacy and vehicle_status is None) and (_unclear(status) or "служебная поездка" in status):
        raise OneCReadError("Не подтверждён статус ТС в Alpha. Проверьте карточку автомобиля.")
    return "Alpha"


def route_base(route: OrderRoute) -> Literal["Alpha", "Beta"]:
    return choose_base(route.division, route.vehicle_status, _legacy=True)


def _certificate(card: FleetVehicle, plate: str, model: str, base: str) -> str:
    certificate = "".join((card.registration_certificate or "").split())
    if (not card.code.strip() or validated_plate(card.registration) != plate or not model
            or normalize_vehicle_model(card.model) != model or not re.fullmatch(r"[0-9]{10}", certificate)):
        raise OneCReadError(f"В {base} не подтверждены госномер, модель и СТС. Проверьте машину.")
    return certificate


def confirm_route(plate: str, model: str | None, vin: str | None,
                  record: FleetVehicle, target: FleetVehicle) -> OrderRoute:
    division = " ".join((record.division or "").split())
    status = " ".join((record.vehicle_status or "").split())
    base = choose_base(division, status)
    model_key = normalize_vehicle_model(model or record.model)
    origin = _certificate(record, plate, model_key, "Alpha")
    destination = _certificate(target, plate, model_key, base)
    if base == "Alpha" and record != target:
        raise OneCReadError("Изменилась карточка автомобиля в Alpha.")
    ids = {source_vin(v) for v in (vin, record.vin, target.vin) if v and v.strip()}
    if None in ids or len(ids) > 1:
        raise OneCReadError("Не совпадает VIN в заказе и справочниках 1С. Проверьте машину.")
    if base == "Beta" and (not source_vin(target.vin) or not (source_vin(vin) or source_vin(record.vin))):
        raise OneCReadError("Не удалось подтвердить VIN машины в Beta по заказу или карточке Alpha.")
    return OrderRoute(division, plate, origin, destination, next(iter(ids), None), status)


def validate_route(plan: FillPlan, draft: Draft | None = None) -> None:
    route = plan.route
    if route is None:
        if plan.target_base != "Alpha":
            raise OneCReadError("Для Beta отсутствует подтверждённое подразделение Alpha.")
        return  # Unbound plan or a historical Alpha operation.
    if (route_base(route) != plan.target_base or not route.plate
            or validated_plate(route.plate) != route.plate or route.plate != plan.header.plate
            or not all(re.fullmatch(r"[0-9]{10}", cert)
                       for cert in (route.record_certificate, route.target_certificate))
            or plan.target_base == "Alpha" and route.record_certificate != route.target_certificate
            or plan.target_base == "Beta" and not source_vin(route.vin)
            or route.vin and source_vin(route.vin) != route.vin
            or draft is not None and (draft.plate != route.plate
                                      or draft.vin and source_vin(draft.vin) != route.vin)):
        raise OneCReadError("Изменилась машина или база заказ-наряда. Проверьте карточку в 1С.")


async def read_route(reader, plate: str, model: str | None, vin: str | None) -> OrderRoute:
    if not plate or validated_plate(plate) != plate:
        raise OneCReadError("Для выбора базы 1С нужен полный госномер.")
    record = await reader.order_vehicle(plate, base="Alpha")
    base = choose_base(record.division, record.vehicle_status)
    target = record if base == "Alpha" else await reader.order_vehicle(plate, base=base)
    return confirm_route(plate, model, vin, record, target)


async def routed_plan(reader, plan: FillPlan, draft: Draft) -> FillPlan:
    validate_route(plan, draft)
    route = await read_route(reader, plan.header.plate, plan.header.model, draft.vin)
    if plan.header.recovered_plate_certificate not in (None, route.record_certificate):
        raise OneCReadError("СТС исходной карточки не совпадает с Alpha.")
    base = route_base(route)
    if plan.route is not None:
        # A status change may leave the destination unchanged. Preserve the pinned
        # evidence, while still comparing the live destination and identity.
        if base != plan.target_base or replace(route, vehicle_status=plan.route.vehicle_status) != plan.route:
            raise OneCReadError("После выбора базы изменились база, подразделение или реквизиты ТС. Проверьте заказ.")
        return plan
    result = destination_plan(plan, route)
    validate_route(result, draft)
    return result
