"""VIN evidence is confined to the serviced car on the selected Alpha order."""

import pytest
from test_one_c_pdf import HEADING, ORDER, VEHICLE, printed_form

from zakaz.one_c_pdf import _verify_pdf
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.order_vin import (
    document_vin_candidates,
    normalize_order_vin,
    order_document_vin_from_text,
)

VIN = "WVWZZZ1JZXW000001"
SECOND = "WVWZZZ1JZXW000002"


def snapshot(**fields):
    return OneCSnapshot(
        document=SnapshotDocument(number=ORDER.number, date=ORDER.date),
        plate=ORDER.plate,
        **{"vehicle_display": f"{ORDER.plate} - 9912345678", **fields},
    )


@pytest.mark.parametrize("label", ["VIN :", "ВИН-номер:", "VIN код №", "ВИН автомобиля:"])
def test_reads_vehicle_vin_from_verified_native_pdf(label):
    data = printed_form(
        HEADING, f"Адрес:      {VEHICLE}", "Телефон:      Год выпуска: 2023",
        "Марка и модель: тестовая машина", f"{label} {VIN.lower()}    Тип: Б",
        "Перечень выполненных работ:", f"VIN: {SECOND}",
    )
    text = _verify_pdf(data, ORDER)

    assert order_document_vin_from_text(snapshot(), text) == VIN


def test_omitted_pdf_uses_explicit_snapshot_field_and_signed_vehicle_display():
    assert order_document_vin_from_text(snapshot(vin=VIN.lower())) == VIN
    for display in (f"{ORDER.plate}, ВИН: {VIN}", f"{ORDER.plate} - 9912345678 VIN: {VIN}"):
        assert document_vin_candidates(snapshot(vehicle_display=display)) == {VIN}


def test_preserves_distinct_readings_and_repeated_evidence_is_idempotent():
    doc = snapshot(vin=VIN, vehicle_display=f"{ORDER.plate}; VIN: {VIN}")
    agreeing = f"{VEHICLE}\nVIN: {VIN}\nVIN: {VIN}"
    assert document_vin_candidates(doc, agreeing) == {VIN}
    assert order_document_vin_from_text(doc, agreeing) == VIN

    conflicting = f"{VEHICLE}\nВИН: {SECOND}"
    assert document_vin_candidates(doc, conflicting) == {VIN, SECOND}
    assert order_document_vin_from_text(doc, conflicting) is None


@pytest.mark.parametrize("values", [f"{VIN} / {SECOND}", f"{VIN}; ВИН: {SECOND}", f"{VIN} VIN: {SECOND}"])
def test_conflicting_readings_in_one_vehicle_field(values):
    assert document_vin_candidates(snapshot(), f"{VEHICLE}\nVIN: {values}") == {VIN, SECOND}


@pytest.mark.parametrize("end", ["Перечень выполненных работ:", "Дополнительное оборудование:",
                                  "Сведения об оборудовании:", "Доп. оборудование:",
                                  "Материалы:", "Комментарий:", "Заказчик: Тест"])
def test_ignores_customer_equipment_body_and_unlabelled_serials(end):
    doc = snapshot(
        model=f"VIN: {SECOND}",
        vehicle_display=f"{ORDER.plate} — 9912345678; оборудование; VIN: {SECOND}",
    )
    text = (f"VIN: {SECOND}\n{VEHICLE}\nНомер двигателя: {VIN}\nКод клиента VIN: {VIN}\n"
            f"VIN оборудования: {VIN}\n{end}\nVIN: {SECOND}")
    assert document_vin_candidates(doc, text) == set()


def test_pdf_registration_for_another_car_cannot_supply_a_vin():
    assert order_document_vin_from_text(snapshot(), f"Гос. №: А123ВС00\nVIN: {VIN}") is None


@pytest.mark.parametrize("value", [None, 12345678901234567, "0" * 17, "X" * 17, VIN[:-1],
                                  VIN + "1", VIN[:-1] + "O", VIN[:-1] + "И"])
def test_malformed_values_and_placeholders_are_unknown(value):
    assert normalize_order_vin(value) is None
    if isinstance(value, str):
        assert document_vin_candidates(snapshot(), f"{VEHICLE}\nVIN: {value}") == set()
