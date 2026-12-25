import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.domain import Draft, WorkLine, validate_draft
from zakaz.fleet_store import HistoryStore
from zakaz.oil_store import normalize_fleet_vehicle
from zakaz.one_c_fill import prepare_fill
from zakaz.one_c_search import OrderCandidate
from zakaz.storage import Base, FleetOrderRow, FleetVehicleRow

PLATE = "К509ОН797"
VIN = "ZZZBB21B2PD000507"
OTHER_VIN = "ZZZBB21B2PD000508"
RAW_PLATE = "к509о?797"
PLATE_WARNING = "Госномер не прочитан однозначно"
MILEAGE_WARNING = "Пробег не прочитан однозначно"
PRICE_WARNING = "Сверьте цену в строке рядом с полем «госномер»."
WORK_WARNING = "В названии первой работы возможна орфография «шаровая»/«шаровой», но строка сохранена по фото."
SOURCE_MODEL = "Chery Tiggo"
FLEET_MODEL = "Chery Tiggo 4 Pro"


@pytest.fixture
async def store():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        yield HistoryStore(async_sessionmaker(engine))
    finally:
        await engine.dispose()


async def add_cards(store, *plates):
    async with store.sessions.begin() as session:
        session.add_all(
            FleetVehicleRow(code=str(index), registration=plate, plate=plate, model=FLEET_MODEL)
            for index, plate in enumerate(plates, start=1)
        )


async def add_history(store, plate, *vins):
    orders = tuple(
        OrderCandidate(str(index), f"{index:02}.11.2026", plate, vin=vin)
        for index, vin in enumerate(vins, start=1)
    )
    await store.save_history(plate, orders)


def partial_draft(**updates):
    return Draft.model_validate({
        "ocr_engine": "openai:test",
        "plate_raw": RAW_PLATE,
        "vin": VIN,
        "model": SOURCE_MODEL,
        "uncertainties": [PLATE_WARNING, MILEAGE_WARNING],
        **updates,
    })


def fillable_draft(**updates):
    return partial_draft(
        mileage=23000,
        total=1000,
        works=[WorkLine(name="Замена шаровой", quantity=1, price=1000, amount=1000, one_c_ref="work-1")],
        uncertainties=[],
        **updates,
    )


async def normalize(store, draft, *, photo=True):
    async with store.sessions() as session:
        return await normalize_fleet_vehicle(session, draft, photo=photo)


async def assert_unchanged(store, draft, *, photo=True):
    original = draft.model_copy(deep=True)
    assert await normalize(store, draft, photo=photo) == original


@pytest.mark.parametrize("vins", [(VIN,), (VIN, None, VIN)], ids=["one-order", "repeat-orders"])
async def test_photo_recovers_one_unreadable_letter_from_unique_card_and_vin_history(store, vins):
    await add_cards(store, PLATE, "К509ОН197")
    await add_history(store, PLATE, *vins)
    draft = partial_draft(uncertainties=[PLATE_WARNING, MILEAGE_WARNING, PRICE_WARNING])

    corrected = await normalize(store, draft)

    assert corrected.plate == PLATE
    assert corrected.model == FLEET_MODEL
    assert corrected.plate_raw == RAW_PLATE
    assert corrected.vin == VIN
    assert corrected.uncertainties == [MILEAGE_WARNING, PRICE_WARNING]
    assert draft.plate is None
    assert draft.uncertainties == [PLATE_WARNING, MILEAGE_WARNING, PRICE_WARNING]
    reloaded = Draft.model_validate_json(corrected.model_dump_json())
    assert await normalize(store, reloaded) == corrected


async def test_photo_recovers_plate_from_order_316_despite_ocr_guesses_at_the_unreadable_letter(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    draft = partial_draft(source_number="316", uncertainties=[
        "Госномер читается неуверенно: в середине может быть «х» или «ф».",
        WORK_WARNING,
        PLATE_WARNING,
        "Сверьте госномер: К509ОХ797 или К509ОФ797",
    ])

    corrected = await normalize(store, draft)

    assert corrected.plate == PLATE
    assert corrected.model == FLEET_MODEL
    assert corrected.plate_raw == RAW_PLATE
    assert corrected.uncertainties == [WORK_WARNING]
    reloaded = Draft.model_validate_json(corrected.model_dump_json())
    assert await normalize(store, reloaded) == corrected


async def test_photo_can_recover_plate_without_clearing_a_mixed_price_warning(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    note = "Госномер не прочитан однозначно; сверьте цену второй позиции"
    draft = partial_draft(uncertainties=[PLATE_WARNING, note])

    corrected = await normalize(store, draft)

    assert corrected.plate == PLATE
    assert corrected.model == FLEET_MODEL
    assert corrected.uncertainties == [note]
    assert await normalize(store, corrected) is corrected


@pytest.mark.parametrize("plates", [
    pytest.param((), id="no-card"),
    pytest.param((PLATE, PLATE), id="two-cards-same-plate"),
    pytest.param((PLATE, "К509ОВ797"), id="two-cards-different-plates"),
    pytest.param(("К509ОН197",), id="different-region"),
    pytest.param(("К508ОН797",), id="different-readable-digit"),
    pytest.param(("К509АН797",), id="different-readable-letter"),
])
async def test_photo_requires_one_card_matching_every_readable_plate_position(store, plates):
    await add_cards(store, *plates)
    history_plate = plates[0] if plates else PLATE
    await add_history(store, history_plate, VIN)
    draft = partial_draft()

    await assert_unchanged(store, draft)


@pytest.mark.parametrize("raw_plate", [
    pytest.param("К509??797", id="two-unreadable-characters"),
    pytest.param("К50?ОН797", id="unreadable-digit"),
    pytest.param("К509ОН?97", id="unreadable-region"),
    pytest.param("К509О?", id="missing-region"),
])
async def test_photo_only_recovers_one_letter_with_a_complete_region(store, raw_plate):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    draft = partial_draft(plate_raw=raw_plate)

    await assert_unchanged(store, draft)


@pytest.mark.parametrize("vin", [None, "ZZZBB21B2PD37259", OTHER_VIN], ids=["absent", "invalid", "other"])
async def test_photo_requires_an_exact_complete_ocr_vin(store, vin):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    # A caller can update a draft without running Pydantic validators again.
    draft = partial_draft().model_copy(update={"vin": vin})

    await assert_unchanged(store, draft)


async def test_legacy_warning_about_uncertain_vin_prevents_photo_plate_recovery(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    warning = "VIN не прочитан однозначно"
    draft = partial_draft(uncertainties=[PLATE_WARNING, warning])

    corrected = await normalize(store, draft)

    assert corrected.plate is None
    assert corrected.uncertainties == [PLATE_WARNING, warning]


@pytest.mark.parametrize("vins", [
    pytest.param((), id="no-history"),
    pytest.param((None,), id="no-vin"),
    pytest.param((VIN, OTHER_VIN), id="older-vin-matches"),
    pytest.param((OTHER_VIN, VIN), id="latest-vin-matches"),
])
async def test_photo_requires_nonempty_consistent_vin_history_for_the_plate(store, vins):
    await add_cards(store, PLATE)
    if vins:
        await add_history(store, PLATE, *vins)
    draft = partial_draft()

    await assert_unchanged(store, draft)


async def test_photo_rejects_vin_seen_under_another_plate_even_outside_the_mask(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    await add_history(store, "К509ОН197", VIN)
    draft = partial_draft()

    await assert_unchanged(store, draft)


async def test_photo_rejects_conflicted_history_even_with_another_order_that_matches(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN, VIN)
    await add_history(store, PLATE, VIN, OTHER_VIN)
    async with store.sessions() as session:
        row = await session.scalar(select(FleetOrderRow).where(FleetOrderRow.number == "2"))
    assert row.vin is None and row.vin_conflict
    draft = partial_draft()

    await assert_unchanged(store, draft)


@pytest.mark.parametrize(("engine", "photo"), [
    pytest.param("openai:test", False, id="no-photo-attachment"),
    pytest.param("pdf:supplier", False, id="supplier-pdf"),
    pytest.param("pdf:supplier", True, id="pdf-source-with-photo-flag"),
])
async def test_partial_plate_recovery_only_applies_to_photos(store, engine, photo):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    draft = partial_draft(ocr_engine=engine)

    await assert_unchanged(store, draft, photo=photo)


@pytest.mark.parametrize("warning", [
    pytest.param("Сверьте госномер: К509ОН797 или К509ОН197", id="different-region"),
    pytest.param(
        "Госномер не прочитан однозначно. Регион может быть 197, также сверьте цену второй позиции.",
        id="plate-first-mixed-warning",
    ),
    pytest.param(
        "Сверьте цену второй позиции. Госномер может быть К509ОН197.",
        id="price-first-mixed-warning",
    ),
    pytest.param("Сверьте один символ VIN на фото.", id="disputed-ocr-vin"),
    pytest.param(
        "Госномер не прочитан однозначно; сверьте цену второй позиции и регион 197.",
        id="price-and-extra-region",
    ),
    pytest.param(
        "Госномер не прочитан однозначно; сверьте цену второй позиции и VIN.",
        id="price-and-disputed-vin",
    ),
])
async def test_partial_plate_recovery_preserves_conflicting_or_mixed_vehicle_warnings(store, warning):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    draft = partial_draft(uncertainties=[PLATE_WARNING, warning])

    await assert_unchanged(store, draft)


async def test_partial_plate_recovery_does_not_replace_a_complete_selected_plate(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    draft = partial_draft(plate="К509ОВ797")

    await assert_unchanged(store, draft)


async def test_recovered_plate_is_cleared_if_changed_vin_has_no_confirmation(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    corrected = await normalize(store, partial_draft())
    assert corrected.plate == PLATE
    updated = Draft.model_validate_json(corrected.model_dump_json()).model_copy(update={
        "vin": OTHER_VIN,
    })

    unresolved = await normalize(store, updated)

    assert unresolved.plate is None
    assert unresolved.plate_raw == RAW_PLATE
    assert unresolved.vin == OTHER_VIN
    assert MILEAGE_WARNING in unresolved.uncertainties
    await assert_unchanged(store, unresolved)


@pytest.mark.parametrize("test_save", [False, True], ids=["prepare", "test-save"])
def test_unconfirmed_partial_plate_stays_blocked_when_preparing_fill(test_save):
    draft = fillable_draft(plate=PLATE, vehicle_ref="vehicle-1")

    assert {issue.code for issue in validate_draft(draft)} == {"plate_required"}
    plan = prepare_fill(draft, test_save=test_save)
    assert {issue.code for issue in plan.issues} == {"plate_required"}
    assert plan.header.plate is None
    assert plan.header.vehicle_ref is None


async def test_confirmed_partial_plate_can_be_prepared_for_fill(store):
    await add_cards(store, PLATE)
    await add_history(store, PLATE, VIN)
    corrected = await normalize(store, fillable_draft())
    draft = corrected.model_copy(update={"vehicle_ref": "vehicle-1"})

    assert not validate_draft(draft)
    plan = prepare_fill(draft)
    assert not plan.issues
    assert plan.header.plate == PLATE
    assert plan.header.vehicle_ref == "vehicle-1"
