from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tools.import_service_oils import (
    GEARBOX_CORRECTION,
    GEARBOX_INTERVAL,
    HEADERS,
    import_data,
    standards_from_rows,
)
from zakaz.domain import Draft
from zakaz.oil_store import (
    OilSpec,
    lookup_oil,
    normalize_fleet_vehicle,
    remember_oil,
    unambiguous_plate,
)
from zakaz.storage import (
    Base,
    FleetVehicleRow,
    OilStandardRow,
    OilVehicleRow,
    ServiceMeta,
    VehicleOilAnswerRow,
)

PLATE = "А123ВС003"
VIN = "XTA219010A0000001"
SPEC = OilSpec("Масло 5W-40", Decimal("4.5"))


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'oils.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


def card(code, model="TENET T7", gearbox="АКПП", certificate="1234567890"):
    return OilVehicleRow(code=code, plate=PLATE, registration_certificate=certificate,
                         model=model, gearbox=gearbox)


def standard(gearbox="АКПП", litres="4.5"):
    return OilStandardRow(model_key="TENET T7", make="TENET", model="T7", gearbox=gearbox,
                          engine_oil=SPEC.name, engine_litres=litres,
                          gearbox_oil="DSG/DCT" if gearbox == "АКПП" else None,
                          gearbox_litres="7" if gearbox == "АКПП" else None)


async def test_lookup_uses_exact_card_gear_and_allows_unique_short_model(sessions):
    async with sessions.begin() as session:
        session.add_all([card("1"), standard(), standard("МКПП", "5")])
    async with sessions.begin() as session:
        draft = Draft(plate=PLATE, model="T7")
        assert await lookup_oil(session, draft, "engine") == SPEC
        assert await lookup_oil(session, draft, "gearbox") == OilSpec("DSG/DCT", Decimal("7"))
        assert await lookup_oil(session, Draft(plate=PLATE, model="T7 Plus"), "engine") is None
        (await session.get(OilVehicleRow, "1")).gearbox = ""
        assert await lookup_oil(session, draft, "engine") is None
        assert await lookup_oil(session, draft, "gearbox") is None
        (await session.get(OilStandardRow, ("TENET T7", "МКПП"))).engine_litres = "4.50"
        assert await lookup_oil(session, draft, "engine") == SPEC


async def test_unique_plate_uses_granta_card_and_gearbox_across_make_spellings(sessions):
    async with sessions.begin() as session:
        manual = standard("МКПП", "4")
        manual.model_key, manual.make, manual.model = "LADA GRANTA", "Lada", "Granta"
        automatic = standard("АКПП", "5")
        automatic.model_key, automatic.make, automatic.model = "VAZ GRANTA", "VAZ", "Granta"
        session.add_all([manual, automatic, card("2489", "LADA (ВАЗ) Granta", "МКПП"),
                         FleetVehicleRow(code="2 489", registration=PLATE, plate=PLATE, model="ВАЗ Granta")])
    async with sessions.begin() as session:
        for model in (None, "VAZ Granta", "ВАЗ Granta", "Лада Granta", "LADA (ВАЗ) Granta"):
            assert await lookup_oil(session, Draft(plate=PLATE, model=model), "engine") == OilSpec(SPEC.name, Decimal(4))
        for model in ("VAZ Vesta", "VAZ Granta Sport"):
            assert await lookup_oil(session, Draft(plate=PLATE, model=model), "engine") is None
        # A previous import may still have the old make in its primary key.
        (await session.get(OilVehicleRow, "2489")).gearbox = "АКПП"
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == OilSpec(SPEC.name, Decimal(5))


async def test_lookup_oil_recognizes_vaz_with_ocr_digit_in_make(sessions):
    async with sessions.begin() as session:
        manual = standard("МКПП", "4")
        manual.model_key, manual.make, manual.model = "LADA LARGUS", "Lada", "Largus"
        session.add_all([manual, card("2408", "LADA Largus", "МКПП")])
    async with sessions.begin() as session:
        for model in ("BA3 Largus", "ВA3 Largus", "BА3 Largus", "ВА3 Largus"):
            assert await lookup_oil(session, Draft(plate=PLATE, model=model), "engine") == OilSpec(
                SPEC.name, Decimal(4),
            )
        for model in ("EBA3 Largus", "BA30 Largus", "BA3 Vesta", "BA3 Largus Cross"):
            assert await lookup_oil(session, Draft(plate=PLATE, model=model), "engine") is None


@pytest.mark.parametrize(("code", "model", "certificate"), [
    ("2", "BELGEE X70", "1234567890"),
    ("1", "Geely Atlas", "1234567890"),
    ("1", "BELGEE X70", "2222222222"),
])
async def test_official_photo_model_and_oil_ignore_incompatible_ancillary_card(sessions, code, model, certificate):
    async with sessions.begin() as session:
        official = FleetVehicleRow(code="1", registration=f"{PLATE} - 1234567890", plate=PLATE, model="BELGEE X70")
        false_gear_standard = standard("АКПП")
        false_gear_standard.model_key = "BELGEE X70"
        false_gear_standard.engine_litres = "19"
        correct_standard = standard("", "6")
        correct_standard.model_key = "BELGEE X70"
        session.add_all([official, card(code, model, "АКПП", certificate), false_gear_standard, correct_standard])
        draft = Draft(plate=PLATE, model="Geely Atlas", ocr_engine="openai:test",
                      service_oil_card_model="BELGEE X70")
        corrected = await normalize_fleet_vehicle(session, draft, photo=True)
        assert corrected.model == "BELGEE X70"
        assert corrected.service_oil_card_model is None
        assert draft.model == "Geely Atlas"
        assert await lookup_oil(session, draft, "engine") is None
        assert await lookup_oil(session, draft, "gearbox") is None
        await session.delete(false_gear_standard)
        assert await lookup_oil(session, draft, "engine") == OilSpec(SPEC.name, Decimal("6"))
        assert await remember_oil(session, draft, "engine", SPEC)
        remembered = await session.get(VehicleOilAnswerRow, ("card:1:1234567890", "engine"))
        assert remembered is not None and remembered.model_key == "BELGEE X70"
        assert await lookup_oil(session, corrected, "engine") == SPEC


@pytest.mark.parametrize(("fleet_count", "warning"), [
    (0, None),
    (2, None),
    (1, "Сверьте госномер: А123ВС003 или А123ВС004"),
    (1, "Регион читается как 00? или 004."),
])
async def test_photo_model_and_oil_do_not_assume_unproven_registration(sessions, fleet_count, warning):
    async with sessions.begin() as session:
        session.add_all(FleetVehicleRow(code=str(i), registration=PLATE, plate=PLATE, model="BELGEE X70")
                        for i in range(1, fleet_count + 1))
        draft = Draft(plate=PLATE, plate_raw=PLATE, model="Geely Atlas", ocr_engine="openai:test",
                      uncertainties=[warning] if warning else [])
        assert await normalize_fleet_vehicle(session, draft, photo=True) is draft
        if fleet_count:
            assert await lookup_oil(session, draft, "engine") is None
            assert not await remember_oil(session, draft, "engine", SPEC)


async def test_old_oil_import_cannot_restore_card_missing_from_complete_catalogue(sessions):
    async with sessions.begin() as session:
        session.add_all([card("1"), standard(), ServiceMeta(key="fleet.catalogue_at", value="2026-12-03")])
        draft = Draft(plate=PLATE, model="TENET T7", ocr_engine="openai:test")
        assert await normalize_fleet_vehicle(session, draft, photo=True) is draft
        assert await lookup_oil(session, draft, "engine") is None
        assert not await remember_oil(session, draft, "engine", SPEC)


async def test_new_order_oil_uses_only_unique_current_card(sessions):
    from datetime import UTC, datetime, timedelta

    from zakaz.fleet_store import HistoryStore
    from zakaz.one_c_search import FleetVehicle

    current = FleetVehicle("1", PLATE, "TENET T7", "1234567890")
    previous = FleetVehicle("2", PLATE, "BELGEE X70", "2222222222")
    store = HistoryStore(sessions)
    await store.replace_fleet((previous, current))
    async with sessions.begin() as session:
        session.add_all([card("1"), card("2", "BELGEE X70", "АКПП", "2222222222"), standard()])
    order = Draft(plate=PLATE, model="TENET T7")
    async with sessions() as session:
        assert await lookup_oil(session, order, "engine") is None
    started = datetime.now(UTC)
    await store.replace_current_fleet((current,), started_at=started)
    async with sessions() as session:
        assert await lookup_oil(session, order, "engine") == SPEC
        assert set(await session.scalars(select(FleetVehicleRow.code))) == {"1", "2"}
    await store.replace_current_fleet((current, previous), started_at=started + timedelta(seconds=1))
    async with sessions() as session:
        assert await lookup_oil(session, order, "engine") is None


async def test_nonvehicle_uncertainty_does_not_prevent_official_model(sessions):
    async with sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", registration=PLATE, plate=PLATE, model="BELGEE X70"))
        draft = Draft(plate=PLATE, model="Geely Atlas", ocr_engine="openai:test",
                      uncertainties=["Номер заказа и региональная надбавка не читаются."])
        corrected = await normalize_fleet_vehicle(session, draft, photo=True)
        assert corrected.model == "BELGEE X70" and corrected.uncertainties == draft.uncertainties


async def test_unknown_plate_answer_survives_vin_and_card_but_not_plate_reuse(sessions):
    async with sessions.begin() as session:
        assert await remember_oil(session, Draft(plate=PLATE), "engine", SPEC)
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE, vin=VIN), "engine") is None
        assert await lookup_oil(session, Draft(vin=VIN), "engine") is None
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN), "engine", SPEC)
        assert await lookup_oil(session, Draft(vin=VIN), "engine") == SPEC
        assert await lookup_oil(session, Draft(plate=PLATE), "gearbox") is None
    async with sessions.begin() as session:
        session.add(card("1"))
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        assert await lookup_oil(session, Draft(plate=PLATE, vin=VIN), "engine") == SPEC
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN), "engine", SPEC)
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == SPEC
    async with sessions.begin() as session:
        await session.delete(await session.get(OilVehicleRow, "1"))
        session.add(card("2", certificate="2222222222"))
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        different = OilSpec("Другое масло", Decimal("6"))
        assert await remember_oil(session, Draft(plate=PLATE), "engine", different)
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == different
        assert await lookup_oil(session, Draft(vin=VIN), "engine") == SPEC


async def test_learned_for_vin_can_be_found_after_plate_known_and_conflicts_are_preserved(sessions):
    async with sessions.begin() as session:
        assert await remember_oil(session, Draft(vin=VIN), "engine", SPEC)
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE, vin=VIN), "engine") == SPEC
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN), "engine", SPEC)
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == SPEC
        assert not await remember_oil(session, Draft(plate=PLATE), "engine",
                                      OilSpec("Другое масло", Decimal("5")))


async def test_duplicate_plates_and_incompatible_models_are_not_used_for_automatic_oil(sessions):
    async with sessions.begin() as session:
        session.add_all([card("1"), card("2", certificate="2222222222"), standard()])
    async with sessions.begin() as session:
        draft = Draft(plate=PLATE, model="TENET T7")
        assert await lookup_oil(session, draft, "engine") is None
        assert not await remember_oil(session, draft, "engine", SPEC)
        draft.vin = VIN
        assert await lookup_oil(session, draft, "engine") is None
        assert await remember_oil(session, draft, "engine", SPEC)
        assert await lookup_oil(session, draft, "engine") == SPEC
        assert await lookup_oil(session, Draft(vin=VIN), "engine") == SPEC
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        await session.delete(await session.get(OilVehicleRow, "2"))
        draft.model = "TENET T7 Plus"
        assert await lookup_oil(session, draft, "engine") is None


async def test_incomplete_engine_rule_and_gearbox_mismatch_ask_for_oil(sessions):
    async with sessions.begin() as session:
        row = standard("МКПП")
        row.engine_oil = None
        row.engine_litres = None
        session.add_all([card("1", gearbox="Вариатор"), standard(), row])
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        assert await lookup_oil(session, Draft(plate=PLATE), "gearbox") is None


async def test_known_gearbox_requires_matching_or_model_wide_engine_rule(sessions):
    async with sessions.begin() as session:
        session.add_all([card("1", gearbox="МКПП"), standard("АКПП")])
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        session.add(standard("", "4"))
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == OilSpec(SPEC.name, Decimal(4))


async def test_reimport_replaces_only_the_refreshed_gearbox_under_its_canonical_model(sessions):
    async with sessions.begin() as session:
        url = session.bind.url
        for gear, litres in [("МКПП", "3"), ("АКПП", "5")]:
            old = standard(gear, litres)
            old.model_key, old.make, old.model = "VAZ GRANTA", "VAZ", "Granta"
            session.add(old)
    row = ("ВАЗ", "Granta", "МКПП", "", "", "Sintec", 4)
    norms = standards_from_rows([HEADERS, row, ("Lada", *row[1:-1], "4,00")])
    assert len(norms) == 1
    vehicle = dict(code="1", plate=PLATE, model="LADA (ВАЗ) Granta", gearbox="МКПП", registration_certificate="")
    for _ in range(2):
        await import_data(url, norms, [vehicle])
    async with sessions.begin() as session:
        assert await session.get(OilStandardRow, ("VAZ GRANTA", "МКПП")) is None
        assert await session.get(OilStandardRow, ("VAZ GRANTA", "АКПП")) is not None
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == OilSpec("Sintec", Decimal(4))


async def test_two_distinct_vins_once_shared_plate_never_learn_a_third_answer(sessions):
    async with sessions.begin() as session:
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN), "engine", SPEC)
        assert await remember_oil(session, Draft(plate=PLATE, vin="XTA219010A0000002"), "engine",
                                  OilSpec("Другое масло", Decimal("5")))
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") is None
        assert not await remember_oil(session, Draft(plate=PLATE), "engine", SPEC)
        assert await session.scalar(select(func.count()).select_from(VehicleOilAnswerRow)) == 2


async def test_import_is_idempotent_and_binds_first_card_without_an_intervening_order(sessions):
    async with sessions.begin() as session:
        assert await remember_oil(session, Draft(plate=PLATE, model="Lada Granta"), "gearbox", SPEC)
        url = session.bind.url
    rows = standards_from_rows([HEADERS, ("Lada", "Granta", "МКПП", "", "", "Sintec", 4)])
    vehicle = dict(code="100", model="LADA (ВАЗ) Granta", gearbox="МКПП", plate=PLATE,
                   registration_certificate="1000000001")
    await import_data(url, rows, [vehicle])
    await import_data(url, rows, [vehicle])
    vehicle.update(code="200", registration_certificate="2000000002")
    await import_data(url, rows, [dict(vehicle, code="100", plate="А125ВС003"), vehicle])
    async with sessions.begin() as session:
        assert await session.scalar(select(func.count()).select_from(OilStandardRow)) == 1
        assert await lookup_oil(session, Draft(plate=PLATE), "gearbox") is None
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == OilSpec("Sintec", Decimal("4"))


async def test_display_never_writes_or_promotes_a_plate_only_oil(sessions):
    async with sessions.begin() as session:
        assert await remember_oil(session, Draft(plate=PLATE), "engine", SPEC)
        url = session.bind.url
    rows = standards_from_rows([HEADERS, ("TENET", "T7", "АКПП", "", "", "Sintec", 4)])
    vehicle = dict(code="11", model="TENET T7", gearbox="АКПП", plate=PLATE,
                   registration_certificate="1000000001")
    await import_data(url, rows, [vehicle])
    async with sessions.begin() as session:
        initial = (await session.execute(select(VehicleOilAnswerRow.__table__))).all()
        assert initial[0].card is None and initial[0].vin is None
        for draft in (Draft(plate=PLATE), Draft(plate=PLATE, vin=VIN), Draft(vin=VIN)):
            assert await lookup_oil(session, draft, "engine") is None
    async with sessions.begin() as session:
        assert (await session.execute(select(VehicleOilAnswerRow.__table__))).all() == initial
        assert await remember_oil(session, Draft(plate=PLATE, vin=VIN), "engine", SPEC)
    async with sessions.begin() as session:
        assert await lookup_oil(session, Draft(plate=PLATE), "engine") == SPEC
        assert await lookup_oil(session, Draft(vin=VIN), "engine") == SPEC


def test_excel_rejects_half_an_oil_pair_and_contradictory_configurations():
    bad = ("Lada", "Largus", "АКПП", "", "", "Sintec", None)
    with pytest.raises(ValueError, match="строке Excel 2"):
        standards_from_rows([HEADERS, bad])
    with pytest.raises(ValueError, match="два разных норматива"):
        standards_from_rows([HEADERS, (*bad[:-1], "4,5"), (*bad[:-1], 5)])


async def test_excel_import_stores_gearbox_interval_without_touching_existing_vehicle_cards(sessions):
    headers = (*HEADERS, GEARBOX_CORRECTION, GEARBOX_INTERVAL)
    row = ("Lada", "Granta", "АКПП", "Масло КПП", 4, "Моторное масло", 5)
    async with sessions.begin() as session:
        url = session.bind.url
        session.add(card("1", gearbox="АКПП"))
    imported = standards_from_rows([headers, (*row, "МКПП", "40 000")])
    await import_data(url, imported, [])
    await import_data(url, standards_from_rows([HEADERS, (*row[:2], "МКПП", *row[3:])]), [])
    async with sessions() as session:
        norm = await session.get(OilStandardRow, ("LADA GRANTA", "МКПП"))
        assert norm.gearbox_interval_km == 40000
        assert norm.gearbox_oil == "Масло КПП"
        assert (await session.get(OilVehicleRow, "1")).gearbox == "АКПП"
        assert await session.get(OilStandardRow, ("LADA GRANTA", "АКПП")) is None


@pytest.mark.parametrize("interval", [0, -100, "40000,5", "NaN"])
def test_excel_rejects_invalid_gearbox_interval(interval):
    with pytest.raises(ValueError, match="положительным целым"):
        standards_from_rows([(*HEADERS, GEARBOX_INTERVAL),
                             ("Lada", "Granta", "МКПП", None, None, "Моторное масло", 4, interval)])


@pytest.mark.parametrize(("raw", "plate", "expected"), [
    ("А1230С00", "А123ОС00", "А123ОС00"),
    ("а123ос00", "А123ОС00", "А123ОС00"),
    # The edited plate must still agree with the reading.
    ("А1230С00", "А123ВС00", None),
    ("А1230С00", "А1230С00", None),
])
def test_unambiguous_plate_accepts_the_zero_read_as_the_letter_o(raw, plate, expected):
    draft = Draft(plate_raw=raw, plate=plate, ocr_engine="openai:test")
    assert unambiguous_plate(draft) == expected
