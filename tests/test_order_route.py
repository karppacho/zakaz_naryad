from dataclasses import replace
from datetime import date

import pytest

from zakaz.one_c_fill import PLAN, FillHeader, FillPlan, OrderRoute
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCReadError
from zakaz.order_route import choose_base, confirm_route, validate_route

PLATE = "Р123СУ797"
VIN = "XTA12345678901234"
RECORD = FleetVehicle("1", PLATE, "BELGEE X70", "1111111111", VIN, "Филиал Б")
Beta = FleetVehicle("2", PLATE, "BELGEE X70", "2222222222", VIN)
PLAN0 = FillPlan(FillHeader(date(2026, 12, 15), PLATE, None, RECORD.model, 100000, "ТО", True),
                 (), (), (), write_requested=True)


def test_division_decides_and_target_uses_its_own_certificate():
    assert choose_base("  ФИЛИАЛ Б  ") == "Beta"
    assert choose_base("Север", "На линии") == "Alpha"
    assert choose_base("Выкуп", "Служебный автомобиль") == "Alpha"
    route = confirm_route(PLATE, RECORD.model, VIN, RECORD, Beta)
    assert route == OrderRoute("Филиал Б", PLATE, "1111111111", "2222222222", VIN, "")
    plan = replace(PLAN0, route=route, target_base="Beta")
    validate_route(PLAN.validate_python(PLAN.dump_python(plan, mode="json")))
    with pytest.raises(OneCReadError):
        validate_route(replace(plan, target_base="Alpha"))
    with pytest.raises(OneCReadError):
        validate_route(replace(plan, route=None))
    with pytest.raises(OneCReadError):
        validate_route(replace(plan, header=replace(plan.header, plate="В456ВВ777")))


@pytest.mark.parametrize("division", [None, "", "   ", "—", "Не указано", "Филиал Б / Север"])
def test_missing_or_unclear_division_never_defaults_to_alpha(division):
    with pytest.raises(OneCReadError):
        choose_base(division)


@pytest.mark.parametrize("change", [{"vin": "XTA12345678901235"}, {"model": "Другая"},
                                    {"registration_certificate": None}, {"registration": "В456ВВ777"}])
def test_cross_base_identity_conflict_stops(change):
    with pytest.raises(OneCReadError):
        confirm_route(PLATE, RECORD.model, VIN, RECORD, replace(Beta, **change))


@pytest.mark.parametrize(("division", "status"), [
    ("Выкуп", "Служебная поездка"), (None, "  СЛУЖЕБНАЯ\u00a0  поездка  "),
    ("Филиал Б", "На линии"), ("Филиал Б", None), ("Филиал Б", "Служебная поездка"),
])
def test_either_alpha_attribute_is_sufficient(division, status):
    assert choose_base(division, status) == "Beta"
    record = replace(RECORD, division=division, vehicle_status=status)
    route = confirm_route(PLATE, RECORD.model, VIN, record, Beta)
    assert route.vehicle_status == " ".join((status or "").split())
    plan = replace(PLAN0, route=route, target_base="Beta")
    validate_route(PLAN.validate_python(PLAN.dump_python(plan, mode="json")))
    with pytest.raises(OneCReadError):
        validate_route(replace(plan, target_base="Alpha"))


@pytest.mark.parametrize("status", [
    None, "", "—", "Не указан", "Служебная поездка / На линии",
    "Служебная поез…", "Не служебная поездка", "Статус ТС",
])
def test_unconfirmed_status_never_defaults_to_alpha(status):
    with pytest.raises(OneCReadError):
        choose_base("Выкуп", status)


def test_frozen_016_plan_preserves_the_base_without_status():
    route = OrderRoute("Выкуп", PLATE, "1111111111", "1111111111", VIN)
    payload = PLAN.dump_python(replace(PLAN0, route=route), mode="json")
    payload["route"].pop("vehicle_status", None)
    validate_route(PLAN.validate_python(payload))
    with pytest.raises(OneCReadError):
        confirm_route(PLATE, RECORD.model, VIN, replace(RECORD, division="Выкуп"),
                      replace(RECORD, division="Выкуп"))
