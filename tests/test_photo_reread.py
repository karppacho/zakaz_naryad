import io
import json
from datetime import UTC, date, datetime

import pytest
from PIL import Image
from sqlalchemy import delete, update

from zakaz.bot import edit_draft, format_draft
from zakaz.catalog import CatalogItem, CatalogSnapshot, lookup_materials
from zakaz.catalog_store import CatalogStore
from zakaz.config import Settings
from zakaz.domain import Draft, WorkLine, validate_draft
from zakaz.fleet_store import HistoryStore
from zakaz.intake import IntakeProcessor
from zakaz.oil_store import normalize_fleet_vehicle, photo_plate_still_current
from zakaz.one_c_search import FleetVehicle, OrderCandidate
from zakaz.onec_snapshot import OneCSnapshot, SnapshotDocument
from zakaz.openai_ocr import OpenAIOCRError
from zakaz.photo_reading import PhotoTableReading, PhotoWorkReading
from zakaz.photo_table_ocr import TableArticleIndex, reconcile_table
from zakaz.service import DraftService
from zakaz.storage import (
    CurrentFleetVehicleRow,
    DraftRow,
    FleetOrderRow,
    FleetVehicleRow,
    ServiceMeta,
)

PLATE = "А518ОМ797"
OTHER_PLATE = "А518ХМ797"
VIN = "ZZZAB21B9PE000505"
OTHER_VIN = "ZZZAB21B9PE000506"
ORDER_318_PLATE = "Т513УХ797"
ORDER_318_VIN = "ZZZ8722Z2SB000511"
ORDER_318_CROP_VIN = "ZZZ872222SB000511"
ORDER_318_ALPHABET_NOTE = "plate: символы после 513 могут читаться как «ух» или «yx»."
ORDER_318_CERTIFICATE = "1234567890"
ORDER_318_REGISTRATION = f"{ORDER_318_PLATE} - {ORDER_318_CERTIFICATE}"


@pytest.fixture
async def intake(tmp_path):
    settings = Settings(
        _env_file=None, ocr_provider="openai", openai_api_key="offline-key",
        database_url=f"sqlite+aiosqlite:///{tmp_path}/only-test.sqlite", storage_dir=tmp_path / "files",
        catalog_path=tmp_path / "no-catalog.xls", admin_id=10, initial_worker_ids="20",
    )
    service = DraftService(settings)
    await service.initialize()
    try:
        yield service, IntakeProcessor(service, settings)
    finally:
        await service.close()


def whole(**changes):
    return {
        "source_number": "123", "source_date": "2026-12-03", "plate_raw": OTHER_PLATE,
        "vin": VIN, "model": "Автомобиль", "mileage": 1, "total": "800.00",
        "source_customer": "второй парк", "plate_alternatives": [], "uncertainties": [],
        "works": [
            {"name": "замена трубки (N21-131120)", "quantity": "1", "price": "0.00", "amount": "0.00",
             "part_codes": ["N21-131120"], "performed": True},
            {"name": "то двс (BR.F.2.13)(VFA258)7P.M", "quantity": "1", "price": "800.00", "amount": "800.00",
             "part_codes": ["BR.F.2.13", "VFA258"], "performed": True},
        ],
        **changes,
    }


def header(plate=PLATE, vin=VIN, mileage="1 км"):
    return {
        "vehicle_line_as_printed": "Гос. номер, VIN и пробег",
        "plate": plate, "vin": vin, "mileage": mileage,
        "customer": "второй парк", "uncertain_positions": [],
    }


def table():
    return {"rows": [
        {"printed_row_number": "1", "description_as_printed": "замена трубки",
         "dedicated_code_column": None, "literal_between_parentheses": ["N21-1311120"],
         "literal_suffix_after_final_parenthesis": None, "uncertain_positions": []},
        {"printed_row_number": "2", "description_as_printed": "то двс",
         "dedicated_code_column": None, "literal_between_parentheses": ["BR.F.2.13", "FA258"],
         "literal_suffix_after_final_parenthesis": "7P.M", "uncertain_positions": []},
        {"printed_row_number": "2", "description_as_printed": "Итого работ:",
         "dedicated_code_column": None, "literal_between_parentheses": [],
         "literal_suffix_after_final_parenthesis": None, "uncertain_positions": []},
    ], "unreadable_notes": []}


def archive(processor, **responses):
    calls = []

    def request(method, endpoint, payload):
        assert (method, endpoint) == ("POST", "responses")
        name = payload["text"]["format"]["name"]
        calls.append(name)
        assert payload["store"] is False
        document = responses[name]
        if isinstance(document, Exception):
            raise document
        return {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(document)}]},
        ]}

    processor.ocr._request = request
    return calls


async def seed(service):
    async with service.sessions.begin() as session:
        session.add_all([
            FleetVehicleRow(code="1938", plate=PLATE, registration=PLATE, model="EXEED LX"),
            FleetVehicleRow(code="1939", plate=OTHER_PLATE, registration=OTHER_PLATE, model="Kia Rio"),
        ])
    history = HistoryStore(service.sessions)
    await history.save_history(PLATE, (
        OrderCandidate("early", "13.11.2026 10:00:00", PLATE, mileage=165001, vin=VIN),
        OrderCandidate("same-day", "03.12.2026 10:00:00", PLATE, mileage=190000, vin=VIN),
        OrderCandidate("future", "04.12.2026 10:00:00", PLATE, mileage=200000, vin=VIN),
    ))
    await history.save_history(OTHER_PLATE, (
        OrderCandidate("other-car", "15.11.2026", OTHER_PLATE, mileage=280000, vin=OTHER_VIN),
    ))
    return history


async def process(service, processor):
    stream = io.BytesIO()
    Image.new("RGB", (240, 320), "white").save(stream, format="PNG")
    batch = await service.create_batch(20)
    await service.add_page(20, batch.id, stream.getvalue())
    record, = await processor.process(20, batch.id)
    return batch, record


@pytest.fixture
async def order_318(intake):
    service, processor = intake
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="318", plate=ORDER_318_PLATE, registration=ORDER_318_REGISTRATION,
                                    model="BELGEE X70"))
    last_order = OrderCandidate("before-318", "13.11.2026 10:00:00", ORDER_318_PLATE,
                                mileage=165001, vin=ORDER_318_VIN)
    await HistoryStore(service.sessions).save_history(ORDER_318_PLATE, (
        last_order,
        OrderCandidate("unbound-318", "20.11.2026 10:00:00", ORDER_318_PLATE,
                       mileage=500000, vin="ZZZ8722Z2SB000512"),
    ))
    snapshot = OneCSnapshot(document=SnapshotDocument(number=last_order.number, date=last_order.date),
                             plate=last_order.plate, vehicle_display=ORDER_318_REGISTRATION,
                             mileage=last_order.mileage, vin=last_order.vin, source_identity_verified=True)
    async with service.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).where(FleetOrderRow.number == last_order.number).values(
            snapshot=snapshot.model_dump(mode="json"),
        ))
    calls = archive(processor, repair_order=whole(
        source_number="318", plate_raw="т513yx797", vin=ORDER_318_VIN, model="Geely Atlas",
        source_customer="demo fleet", plate_alternatives=["т513ух797"],
        uncertainties=[ORDER_318_ALPHABET_NOTE],
        works=[{"name": "Диагностика", "quantity": "1", "price": "800", "amount": "800",
                "part_codes": [], "performed": True}],
    ), header={**header("т513ух797", ORDER_318_CROP_VIN), "customer": "demo fleet",
               "uncertain_positions": [ORDER_318_ALPHABET_NOTE]})
    _, record = await process(service, processor)
    return service, record, calls


def assert_order_318_only_needs_mileage(record):
    draft = record.content
    assert (draft.source_number, draft.plate, draft.model, draft.mileage) == (
        "318", ORDER_318_PLATE, "BELGEE X70", 1,
    )
    assert (draft.photo_header_first.plate, draft.photo_header_first.vin) == ("т513yx797", ORDER_318_VIN)
    assert (draft.photo_header_crop.plate, draft.photo_header_crop.vin) == ("т513ух797", ORDER_318_CROP_VIN)
    assert draft.vin == ORDER_318_VIN
    assert draft.photo_identity_issue is None
    assert draft.photo_mileage_basis.mileage == 165001
    assert draft.photo_mileage_basis.order_number == "before-318"
    issues = validate_draft(draft)
    assert [(issue.field, issue.code) for issue in issues] == [("mileage", "mileage_decreased")]
    card = format_draft(record)
    assert "BELGEE X70" in card and "165 001 км" in card and "(1 км)" in card


async def test_order_318_matches_unique_complete_plate_and_asks_only_about_mileage(order_318):
    service, record, calls = order_318
    assert calls == ["repair_order", "header"]
    assert_order_318_only_needs_mileage(record)

    corrected = edit_draft(record.content, "mileage", "169700")
    updated = await service.replace_draft(20, record.id, record.version, corrected)
    assert not validate_draft(updated.content)
    assert updated.content.mileage == 169700
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, updated.content)


@pytest.mark.parametrize("catalogue_change", ["duplicate", "new-code", "missing-plate"])
async def test_exact_plate_card_must_remain_current_before_writing(order_318, catalogue_change):
    service, record, _ = order_318
    updated = await service.replace_draft(20, record.id, record.version, edit_draft(record.content, "mileage", "169700"))
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, updated.content)

    async with service.sessions.begin() as session:
        if catalogue_change != "duplicate":
            await session.execute(delete(FleetVehicleRow).where(FleetVehicleRow.plate == ORDER_318_PLATE))
        plate = OTHER_PLATE if catalogue_change == "missing-plate" else ORDER_318_PLATE
        session.add(FleetVehicleRow(code="319", plate=plate, registration=f"{plate} - {ORDER_318_CERTIFICATE}",
                                    model="BELGEE X70"))
    async with service.sessions() as session:
        assert not await photo_plate_still_current(session, updated.content)


async def test_startup_refreshes_legacy_full_plate_draft_with_a_vin_conflict(order_318):
    service, record, _ = order_318
    async with service.sessions.begin() as session:
        row = await session.get(DraftRow, record.id)
        row.content = {**row.content, "model": "Geely Atlas", "photo_mileage_basis": None, "photo_plate_match": None,
                       "uncertainties": [ORDER_318_ALPHABET_NOTE],
                       "photo_identity_issue": "Госномер и VIN расходятся с данными 1С или соответствуют "
                                               "нескольким машинам. Сверьте оба поля с оригиналом."}
        row.state = "needs_clarification"
    legacy = await service.get_draft(20, record.id)
    assert any(issue.code == "photo_vehicle_conflict" for issue in validate_draft(legacy.content))

    restarted = DraftService(service.settings)
    try:
        await restarted.initialize(recover_interrupted=True)
        refreshed = await restarted.get_draft(20, record.id)
        assert_order_318_only_needs_mileage(refreshed)
        assert refreshed.version == legacy.version + 1
        assert refreshed.content.works == legacy.content.works
        assert refreshed.reviewed_version is None
    finally:
        await restarted.close()


async def test_intake_rereads_header_and_table_and_keeps_reviewed_mileage(intake):
    service, processor = intake
    history = await seed(service)
    document = whole(uncertainties=["Сомнение касается артикула VFA258."])
    # The first response's separate article array omits a literal bracketed code.
    document["works"][0]["part_codes"] = []
    calls = archive(processor, repair_order=document, header=header(), work_table=table())
    batch, record = await process(service, processor)
    draft = record.content
    assert calls == ["repair_order", "header", "work_table"]
    assert (draft.plate, draft.vin, draft.mileage) == (PLATE, VIN, 1)
    assert draft.photo_plate_match.basis == "header"
    assert draft.photo_header_first.plate == OTHER_PLATE
    assert draft.photo_mileage_basis.date == date(2026, 11, 13)
    assert draft.photo_mileage_basis.mileage == 165001
    assert (draft.source_customer, draft.source_contractor) == ("второй парк", None)
    assert any("заказчик «второй парк»" in issue.message for issue in validate_draft(draft))
    assert [work.part_codes for work in draft.works] == [["N21-1311120"], ["BR.F.2.13", "FA258"]]
    assert draft.works[0].photo_reading.first_bracket_articles == ["N21-131120"]
    assert [work.amount for work in draft.works] == [0, 800]
    assert draft.total == 800
    assert any(issue.code == "mileage_decreased" for issue in validate_draft(draft))

    updated = edit_draft(draft, "mileage", "1")
    pending = await service.replace_draft(20, record.id, record.version, updated)
    assert any(issue.code == "mileage_decreased" for issue in validate_draft(pending.content))
    confirmed = edit_draft(pending.content, "mileage", "1 Замена одометра")
    accepted = await service.replace_draft(20, record.id, pending.version, confirmed)
    assert not any(issue.code == "mileage_decreased" for issue in validate_draft(accepted.content))
    reread, = await processor.process(20, batch.id)
    assert reread.content.photo_mileage_confirmation.reason == "Замена одометра"
    assert calls == ["repair_order", "header", "work_table"]

    await history.save_history(PLATE, (
        OrderCandidate("new-basis", "01.12.2026", PLATE, mileage=175000, vin=VIN),
    ))
    async with service.sessions() as session:
        assert not await photo_plate_still_current(session, reread.content)


@pytest.mark.parametrize("separate_article", [None, "column", "brackets"])
async def test_photo_322_keeps_whole_filter_articles_and_independent_codes(intake, separate_article):
    service, processor = intake
    await seed(service)
    items = [
        CatalogItem(id="pads", name="Задние тормозные колодки", article="SP2545"),
        CatalogItem(id="oil", name="Масляный фильтр", article="BR.F.2.13"),
        CatalogItem(id="air", name="Воздушный фильтр", article="FA258"),
    ]
    if separate_article:
        items.append(CatalogItem(id="separate", name="Отдельная деталь", article="F.2.13"))
    await CatalogStore(service.sessions).replace(
        "materials", CatalogSnapshot(source_sha256="a" * 64, items=items), expected_count=len(items),
    )
    document = whole(source_number="322")
    document["works"][0].update(name="замена колодок задних (SP2545)", part_codes=["SP2545"])
    third_group = "(F.2.13)" if separate_article == "brackets" else ""
    column_code = "F.2.13" if separate_article == "column" else None
    columns = [column_code] if column_code else []
    document["works"][1].update(
        name=f"то двс (BR,F.2.13)(FA258){third_group}7777", part_codes=["BR", "F.2.13", "FA258"],
        column_part_codes=columns,
    )
    originals = ["BR,F.2.13", "FA258", *(["F.2.13"] if third_group else [])]
    corrected = ["BR.F.2.13", *originals[1:]]
    name = f"то двс (BR.F.2.13)(FA258){third_group}7777"
    crop = table()
    crop["rows"][0].update(description_as_printed="замена колодок задних", literal_between_parentheses=["SP2545"])
    crop["rows"][1].update(
        description_as_printed=name, dedicated_code_column=column_code,
        literal_between_parentheses=corrected, literal_suffix_after_final_parenthesis="7777",
    )
    calls = archive(processor, repair_order=document, header=header(), work_table=crop)
    _, record = await process(service, processor)

    assert calls == ["repair_order", "header", "work_table"]
    work = record.content.works[1]
    assert work.name == name
    assert work.part_codes == [*corrected, *columns]
    assert work.column_part_codes == columns
    assert work.photo_reading.first_articles == ["BR", "F.2.13", "FA258"]
    assert work.photo_reading.first_bracket_articles == originals
    assert work.photo_reading.article_source == "table_crop"
    assert work.photo_reading.article_issue is None
    assert [(item.article, item.catalog_id) for item in record.content.materials if item.article] == [
        (item.article, item.id) for item in items
    ]


@pytest.mark.parametrize("case", [
    "comma_crop", "conflicting_crop", "uncertain_crop", "unrelated_extra", "partial_split", "independent_suffix",
    "independent_inline", "independent_suffix_shared_piece", "manual",
])
def test_dotted_article_recovery_preserves_unconfirmed_and_manual_codes(case):
    raw_name = "замена фильтров (AB,C.12)(DF345)"
    name = "замена фильтров (AB.C.12)(DF345)"
    codes = ["AB", "C.12", "DF345"]
    first_brackets = ["AB,C.12", "DF345"]
    crop_brackets = ["AB.C.12", "DF345"]
    suffix = None
    if case == "unrelated_extra":
        codes.append("AL123")
    elif case == "partial_split":
        codes.remove("C.12")
    elif case == "independent_suffix":
        suffix = "C.12"
        raw_name += " C.12"
        name += " C.12"
    elif case == "independent_inline":
        raw_name = raw_name.replace(")(", ") C.12 (")
        name = name.replace(")(", ") C.12 (")
    elif case == "independent_suffix_shared_piece":
        raw_name = "замена фильтров (AB12,CD.34)(AB12)(FA258) CD.34"
        name = "замена фильтров (AB12.CD.34)(AB12)(FA258) CD.34"
        codes = ["AB12", "CD.34", "FA258"]
        first_brackets = ["AB12,CD.34", "AB12", "FA258"]
        crop_brackets = ["AB12.CD.34", "AB12", "FA258"]
        suffix = "CD.34"
    proof = PhotoWorkReading(
        first_name=raw_name, first_articles=codes, first_bracket_articles=first_brackets,
        first_column_articles=[],
    )
    reviewed = case == "manual"
    work = WorkLine(name=name, part_codes=["MAN123"] if reviewed else codes,
                    part_codes_reviewed=reviewed, photo_reading=proof)
    crop = PhotoTableReading.model_validate({"rows": [{
        "printed_row_number": "1", "description_as_printed": raw_name if case in {"comma_crop", "conflicting_crop"} else name,
        "dedicated_code_column": None,
        "literal_between_parentheses": first_brackets if case == "comma_crop" else crop_brackets,
        "literal_suffix_after_final_parenthesis": suffix,
        "uncertain_positions": ["Сомнение в артикуле AB.C.12."] if case == "uncertain_crop" else [],
    }], "unreadable_notes": []})

    checked, = reconcile_table(Draft(works=[work]), crop, TableArticleIndex(None), {0}).works

    assert checked.part_codes == work.part_codes
    if reviewed:
        assert checked == work
    else:
        assert checked.photo_reading.article_issue


PREFIX_NOTE = ("Госномер на фото читается не до конца уверенно: первая буква похожа на А, "
               "вторая часть после 518 — на ОМ.")
ALPHABET_NOTE = ("Госномер на фото читается не идеально: первая буква может быть "
                 "кириллической «А» или латинской «a».")
SLASH_NOTE = ("Госномер: первый символ читается как a/А, поэтому указан исходный вид в plate_raw. "
              "Комбинация в plate_alternatives требует сверки.")
GENERIC_SYMBOL_NOTE = "Госномер прочитан неуверенно: возможны альтернативы отдельных символов в середине номера."


@pytest.mark.parametrize(("case", "note"), [
    *(pytest.param(case, note, id=f"{case}-{kind}")
      for kind, note in (("prefix", PREFIX_NOTE), ("alphabet", ALPHABET_NOTE), ("slash", SLASH_NOTE),
                         ("generic-symbols", GENERIC_SYMBOL_NOTE))
      for case in ("dismiss", "retype", "already-dismissed", "wrong-vin", "other-plate", "other-vin",
                   "uncertain-crop", "duplicate-plate", "duplicate-vin", "missing-vin", "stale-map", "history-conflict")),
    ("explicit-alternative", f"Сверьте госномер: {PLATE} или {OTHER_PLATE}."),
    ("wrong-prefix", PREFIX_NOTE.replace("на А,", "на К,")),
    ("wrong-suffix", PREFIX_NOTE.replace("на ОМ.", "на ХМ.")),
    ("wrong-digits", PREFIX_NOTE.replace("518", "207")),
    ("different-letters", ALPHABET_NOTE.replace("«a»", "«k»")),
    ("wrong-initial", ALPHABET_NOTE.replace("«А»", "«К»").replace("«a»", "«k»")),
    ("extra-vin-warning", ALPHABET_NOTE + " Также проверьте VIN."),
    ("alternative-region", ALPHABET_NOTE + " Регион 797 или 197."),
    ("different-letters", SLASH_NOTE.replace("a/А", "a/К")),
    ("wrong-initial", SLASH_NOTE.replace("a/А", "x/Х")),
    ("alternative-region", SLASH_NOTE + " Регион 797 или 197."),
    ("extra-vin-warning", SLASH_NOTE + " Также проверьте VIN."),
    ("structured-alternative", SLASH_NOTE),
    ("structured-alternative", GENERIC_SYMBOL_NOTE),
    ("alternative-digits", GENERIC_SYMBOL_NOTE.replace("символов в середине номера", "цифр: 518 или 207")),
    ("alternative-region", GENERIC_SYMBOL_NOTE.replace("символов в середине номера", "цифр региона")),
    ("extra-mileage-warning", GENERIC_SYMBOL_NOTE + " Также проверьте пробег."),
    ("extra-vin-warning", GENERIC_SYMBOL_NOTE + " Также проверьте VIN."),
    ("dismiss", "Госномер на фото читается неуверенно; возможны другие варианты букв в номере."),
    ("dismiss", "Госномер: первая буква читается как «А» / «a»."),
    ("retype", "Госномер на фото: первый символ может быть A или а."),
])
async def test_confirm_matching_photo_plate_against_current_card(intake, case, note):
    service, processor = intake
    vin = OTHER_VIN if case == "wrong-vin" else None if case == "missing-vin" else VIN
    cars = [FleetVehicle("110", PLATE, "EXEED LX", "1234567890", vin)]
    if case in {"duplicate-plate", "duplicate-vin"}:
        cars.append(FleetVehicle("111", PLATE if case == "duplicate-plate" else OTHER_PLATE,
                                 "EXEED LX", "1234567891", OTHER_VIN if case == "duplicate-plate" else VIN))
    store = HistoryStore(service.sessions)
    await store.replace_current_fleet(tuple(cars), started_at=datetime.now(UTC))
    if case == "stale-map":
        async with service.sessions.begin() as session:
            marker = await session.get(ServiceMeta, "fleet.current_catalogue_at.vins")
            marker.value = json.dumps({**json.loads(marker.value), "captured_at": "old"})
    if case == "history-conflict":
        await store.save_history(PLATE, (OrderCandidate("old", "13.11.2026", PLATE, vin=OTHER_VIN),))
    crop = header(OTHER_PLATE if case == "other-plate" else PLATE, OTHER_VIN if case == "other-vin" else VIN)
    if case == "uncertain-crop":
        crop["uncertain_positions"] = [note]
    raw = "a518ом797" if note == SLASH_NOTE else PLATE
    alternatives = [PLATE] if raw != PLATE else []
    if case == "structured-alternative":
        alternatives.append(OTHER_PLATE)
    archive(processor, repair_order=whole(plate_raw=raw, model="EXEED LX", works=[], total="0",
                                          plate_alternatives=alternatives, uncertainties=[note]), header=crop)
    _, record = await process(service, processor)
    original = record.content
    assert original.photo_identity_issue and not original.photo_plate_match
    if case == "already-dismissed":
        # Older versions cleared the list, but left the original warning blocking the order.
        record = await service.replace_draft(20, record.id, record.version,
                                             edit_draft(original, "uncertainties", "[]"))
        assert record.content.photo_identity_issue and not record.content.uncertainties
    edit = ("uncertainties", "[]") if case == "dismiss" else ("plate", PLATE.lower())
    updated = edit_draft(record.content, *edit)
    result = await service.replace_draft(20, record.id, record.version, updated, confirm_plate=True)
    draft = result.content
    assert (draft.photo_header_first, draft.photo_header_crop) == (original.photo_header_first, original.photo_header_crop)
    assert draft.vin == VIN and draft.plate == PLATE
    if case not in {"dismiss", "retype", "already-dismissed"}:
        assert draft.photo_identity_issue and draft.photo_plate_match is None
        return
    assert not draft.photo_identity_issue
    # Typing a plate must not silently approve the separate non-standard customer warning.
    remaining = [n for n in original.uncertainties if n != note] if case == "retype" else []
    assert draft.uncertainties == remaining
    if case == "retype":
        assert any("заказчик" in n for n in remaining)
    assert draft.photo_plate_match.card_code == "110" and draft.photo_plate_match.vin == VIN
    assert draft.photo_plate_match.confirmed_by_editor
    assert draft.photo_plate_match.resolved_warnings == [note]
    edited = edit_draft(draft, "plate", PLATE.lower() if case == "dismiss" else PLATE)
    repeat = await service.replace_draft(20, result.id, result.version, edited, confirm_plate=True)
    assert not repeat.content.photo_identity_issue
    assert repeat.content.photo_plate_match == draft.photo_plate_match.model_copy(update={"plate_raw": edited.plate_raw})
    await service._normalize_open_drafts()
    reopened = await service.get_draft(20, record.id)
    assert reopened.content.photo_plate_match == repeat.content.photo_plate_match
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, reopened.content)
    changed = {
        "dismiss": FleetVehicle("110", PLATE, "EXEED LX", "1234567890", OTHER_VIN),
        "retype": FleetVehicle("110", PLATE, "EXEED LX", "1234567891", VIN),
        "already-dismissed": FleetVehicle("112", PLATE, "EXEED LX", "1234567890", VIN),
    }
    await store.replace_current_fleet((changed[case],), started_at=datetime.now(UTC))
    async with service.sessions() as session:
        assert not await photo_plate_still_current(session, reopened.content)


@pytest.mark.parametrize("alternatives", [[], [OTHER_PLATE]], ids=["no-alternative", "competing-plate"])
async def test_structured_plate_warning_requires_explicit_confirmation(intake, alternatives):
    service, processor = intake
    store = HistoryStore(service.sessions)
    await store.replace_current_fleet(
        (FleetVehicle("110", PLATE, "EXEED LX", "1234567890", VIN),),
        started_at=datetime.now(UTC),
    )
    calls = archive(
        processor,
        repair_order=whole(plate_raw=PLATE, model="EXEED LX", works=[], total="0", uncertainties=[],
                           plate_low_confidence=True, plate_alternatives=alternatives),
        header=header(),
    )
    _, record = await process(service, processor)
    original = record.content
    assert calls == ["repair_order", "header"]
    first_notes = original.photo_header_first.uncertain_positions
    if alternatives:
        assert any(OTHER_PLATE in note for note in first_notes)
    else:
        assert "Госномер прочитан неуверенно." in first_notes
    assert original.photo_identity_issue and not original.photo_plate_match
    typed = edit_draft(original, "plate", PLATE)
    confirmed = await service.replace_draft(20, record.id, record.version, typed, confirm_plate=True)
    draft = confirmed.content
    assert (draft.photo_header_first, draft.photo_header_crop) == (original.photo_header_first, original.photo_header_crop)
    if alternatives:
        assert draft.photo_identity_issue and not draft.photo_plate_match
    else:
        assert not draft.photo_identity_issue and draft.photo_plate_match.confirmed_by_editor
        assert all(issue.field != "plate" for issue in validate_draft(draft))


@pytest.mark.parametrize("case", [
    "blank", "no-crop", "missing-vin", "missing-plate", "two-reads", "already-dismissed", "unknown-wording",
    "other-plate", "other-vin", "broken-vin", "broken-plate", "alternative", "vin-note", "no-history",
    "different-region", "different-letter", "different-digits", "disputed-history", "different-card",
    "single-letter", "oil-in-same-note", "identical-echo", "legacy-extra", "crop-letter", "crop-vehicle",
])
async def test_retyped_plate_uses_independent_evidence_not_warning_count(intake, case):
    service, processor = intake
    store = HistoryStore(service.sessions)
    await store.replace_current_fleet(
        (FleetVehicle("110", PLATE, "EXEED LX", "1234567890", VIN),), started_at=datetime.now(UTC),
    )
    if case not in {"no-history", "two-reads", "unknown-wording"}:
        await store.save_history(PLATE, (OrderCandidate("prior", "13.11.2026", PLATE, vin=VIN),))
    if case == "disputed-history":
        async with service.sessions.begin() as session:
            await session.execute(update(FleetOrderRow).where(FleetOrderRow.plate == PLATE).values(
                vehicle_match_evidence={"status": "revoked"},
            ))
    crop = {**header(None, None, None), "vehicle_line_as_printed": "EXEED ?",
            "uncertain_positions": ['model designation is partially visible as "?"']}
    if case == "crop-letter":
        crop["uncertain_positions"] = ["Начальная буква читается как К. Пробег неразборчив."]
    if case == "crop-vehicle":
        crop["vehicle_line_as_printed"] = f"EXEED {OTHER_PLATE}"
    if case in {"two-reads", "unknown-wording"}:
        crop = header()
    if case in {"missing-vin", "missing-plate"}:
        crop = header(PLATE if case == "missing-vin" else None, VIN if case == "missing-plate" else None)
    if case in {"other-plate", "broken-plate"}:
        crop["plate"] = OTHER_PLATE if case == "other-plate" else PLATE[:-1] + "?"
    if case in {"other-vin", "broken-vin"}:
        crop["vin"] = OTHER_VIN if case == "other-vin" else VIN[:-1] + "?"
    if case == "no-crop":
        crop = OpenAIOCRError("offline")
    notes = ["Госномер прочитан неуверенно: возможны спорные символы в plate_raw."]
    notes.append({
        "different-region": "Госномер: регион 197 вместо 797.",
        "different-letter": "Госномер: в начале может быть К или А.",
        "different-digits": "Госномер: возможно, 207 вместо 518.",
        "vin-note": "VIN требует сверки.",
        "single-letter": "Госномер: первый символ выглядит как к.",
        "oil-in-same-note": "Госномер размыт. Неясно, какое масло залили.",
        "identical-echo": f"С бликами на фото госномер {PLATE} различим плохо.",
        "unknown-wording": "ГРЗ: мешают блики, надо взглянуть на оригинал.",
    }.get(case, "Госномер размыт, сверьте по оригиналу."))
    other = "Проверьте цену материала."
    archive(processor, repair_order=whole(
        plate_raw=PLATE, model="EXEED LX", works=[], total="0", plate_low_confidence=True,
        plate_alternatives=[OTHER_PLATE] if case == "alternative" else [], uncertainties=[*notes, other],
    ), header=crop)
    _, record = await process(service, processor)
    original = record.content
    assert original.photo_identity_issue and not original.photo_plate_match
    if case == "legacy-extra":
        async with service.sessions.begin() as session:
            row = await session.get(DraftRow, record.id)
            content = {**row.content, "uncertainties": [*original.uncertainties, f"Возможна запись {OTHER_PLATE}."]}
            content.pop("photo_plate_reading", None)
            row.content = content
        record = await service.replace_draft(20, record.id, record.version,
                                             edit_draft(original, "uncertainties", "[]"), dismiss_plate_warning=True)
        assert any(OTHER_PLATE in note for note in record.content.uncertainties)
        record = await service.replace_draft(20, record.id, record.version,
                                             edit_draft(record.content, "uncertainties", "[]"))
        assert any(OTHER_PLATE in note for note in record.content.uncertainties)
    if case == "already-dismissed":
        record = await service.replace_draft(20, record.id, record.version,
                                             edit_draft(original, "uncertainties", "[]"), dismiss_plate_warning=True)
        assert record.content.photo_identity_issue and not record.content.photo_plate_match
    # Neither a startup refresh nor editing another field authorizes a match.
    await service._normalize_open_drafts()
    record = await service.get_draft(20, record.id)
    assert record.content.photo_identity_issue and not record.content.photo_plate_match
    edited = edit_draft(record.content, "plate", OTHER_PLATE if case == "different-card" else PLATE.lower())
    confirmed = await service.replace_draft(20, record.id, record.version, edited, confirm_plate=True)
    draft = confirmed.content
    assert draft.photo_header_first == original.photo_header_first and draft.photo_header_crop == original.photo_header_crop
    if case not in {"blank", "no-crop", "missing-vin", "missing-plate", "two-reads", "already-dismissed",
                    "unknown-wording", "identical-echo"}:
        assert draft.photo_identity_issue and not draft.photo_plate_match
        return
    assert draft.has_matching_photo_plate_proof and not draft.photo_identity_issue
    assert draft.photo_plate_match.confirmed_by_editor and draft.photo_plate_match.certificate == "1234567890"
    assert draft.photo_plate_match.resolved_warnings == original.photo_header_first.uncertain_positions
    assert draft.uncertainties == ([] if case == "already-dismissed" else [
        note for note in original.uncertainties if note not in original.photo_header_first.uncertain_positions
    ])
    assert all(issue.field != "plate" for issue in validate_draft(draft))
    await service._normalize_open_drafts()
    reopened = (await service.get_draft(20, record.id)).content
    assert reopened.photo_plate_match == draft.photo_plate_match
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, reopened)
    await store.save_history(PLATE, (OrderCandidate("conflict", "14.11.2026", PLATE, vin=OTHER_VIN),))
    async with service.sessions() as session:
        assert not await photo_plate_still_current(session, reopened)


@pytest.mark.parametrize("case", [
    "first-edit", "previously-edited", "invalid-with-clear-crop", "missing", "no-crop", "without-warning",
    "dismiss", "wrong-plate", "changed-vin", "other-crop", "other-crop-vin", "valid-other-first",
    "no-history", "bad-history", "other-card", "no-certificate", "alternative", "wrong-region",
    "missing-no-confirm", "invalid-no-confirm", "no-original-vin",
])
async def test_manual_plate_replaces_invalid_ocr_only_with_independent_identity(intake, case):
    service, processor = intake
    store = HistoryStore(service.sessions)
    certificate = "1234567890"
    await store.replace_current_fleet((
        FleetVehicle("110", PLATE, "EXEED LX", certificate, OTHER_VIN if case == "other-card" else VIN),
    ), started_at=datetime.now(UTC))
    if case == "no-certificate":
        async with service.sessions.begin() as session:
            await session.execute(update(CurrentFleetVehicleRow).values(registration_certificate=""))
    if case != "no-history":
        await store.save_history(PLATE, (OrderCandidate("prior", "13.11.2026", PLATE,
                                                      vin=OTHER_VIN if case == "bad-history" else VIN),))
    raw = {"missing": None, "missing-no-confirm": None, "valid-other-first": OTHER_PLATE,
           "wrong-region": "051АOM197"}.get(case, "051АOM797")
    crop = {**header(None, None, None), "customer": "demo fleet", "uncertain_positions": ["vehicle line may be incomplete"]}
    if case == "no-crop":
        crop = OpenAIOCRError("offline")
    if case in {"other-crop", "other-crop-vin"}:
        crop["plate" if case == "other-crop" else "vin"] = OTHER_PLATE if case == "other-crop" else OTHER_VIN
    if case == "invalid-with-clear-crop":
        crop = header()
    # Keep the first and second readings immutable, including on an existing, already edited row.
    archive(processor, repair_order=whole(
        plate_raw=raw, vin=None if case == "no-original-vin" else VIN, model="EXEED LX",
        works=[], total="0", source_customer="demo fleet",
        plate_alternatives=[OTHER_PLATE] if case == "alternative" else [],
        plate_low_confidence=case == "valid-other-first",
    ), header=crop)
    _, record = await process(service, processor)
    if case == "invalid-with-clear-crop" and record.content.photo_plate_match:
        assert record.content.has_matching_photo_plate_proof and record.content.plate == PLATE
        return
    if case in {"previously-edited", "dismiss", "without-warning"}:
        async with service.sessions.begin() as session:
            row = await session.get(DraftRow, record.id)
            content = {**row.content, "plate_raw": PLATE, "plate": PLATE,
                       "photo_identity_issue": "Госномер на фото прочитан неоднозначно. Сверьте его с оригиналом."}
            content.pop("photo_plate_reading", None)
            if case != "dismiss":
                content["uncertainties"] = []
            if case == "without-warning":
                content["photo_header_first"] = {**content["photo_header_first"], "uncertain_positions": []}
            row.content = content
        record = await service.get_draft(20, record.id)
    original = record.content
    if case == "dismiss":
        edited = edit_draft(original, "uncertainties", "[]")
    else:
        edited = edit_draft(original, "plate", OTHER_PLATE if case == "wrong-plate" else PLATE.lower())
    if case == "changed-vin":
        edited = edit_draft(edited, "vin", OTHER_VIN)
    result = await service.replace_draft(
        20, record.id, record.version, edited,
        confirm_plate=case != "dismiss" and not case.endswith("-no-confirm"), dismiss_plate_warning=case == "dismiss",
    )
    draft = result.content
    assert (draft.photo_header_first, draft.photo_header_crop) == (original.photo_header_first, original.photo_header_crop)
    if case not in {"first-edit", "previously-edited", "missing", "no-crop", "without-warning", "invalid-with-clear-crop"}:
        assert draft.photo_identity_issue and not draft.photo_plate_match
        async with service.sessions() as session:
            assert not await photo_plate_still_current(session, draft)
        return
    assert draft.has_matching_photo_plate_proof and draft.photo_plate_match.confirmed_by_editor
    assert draft.photo_plate_match.certificate == certificate and not draft.photo_identity_issue
    assert not any(i.field in {"plate", "uncertainties"} for i in validate_draft(draft))
    await service._normalize_open_drafts()
    reopened = await service.get_draft(20, record.id)
    assert reopened.content.photo_plate_match == draft.photo_plate_match
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, reopened.content)
    changed = edit_draft(reopened.content, "plate", OTHER_PLATE)
    wrong = await service.replace_draft(20, record.id, reopened.version, changed, confirm_plate=True)
    assert not wrong.content.photo_plate_match and wrong.content.photo_identity_issue


@pytest.mark.parametrize("alternative", [None, "А518VМ797", OTHER_PLATE])
async def test_strong_history_match_preserves_automatic_and_transliterated_readings(intake, alternative):
    service, processor = intake
    store = HistoryStore(service.sessions)
    plate = "А518ВМ797"
    await store.replace_current_fleet(
        (FleetVehicle("110", plate, "EXEED LX", "1234567890", VIN),), started_at=datetime.now(UTC),
    )
    await store.save_history(plate, (OrderCandidate("prior", "13.11.2026", plate, vin=VIN),))
    archive(processor, repair_order=whole(
        plate_raw=plate, model="EXEED LX", works=[], total="0", plate_low_confidence=True,
        plate_alternatives=[alternative] if alternative else [],
    ), header=header(plate))
    _, record = await process(service, processor)
    draft = record.content
    assert draft.photo_plate_reading.alternatives == ([OTHER_PLATE] if alternative == OTHER_PLATE else [])
    if alternative == OTHER_PLATE:
        assert draft.photo_identity_issue and not draft.photo_plate_match
    else:
        assert draft.has_matching_photo_plate_proof and not draft.photo_identity_issue
        async with service.sessions() as session:
            assert await photo_plate_still_current(session, draft)


async def test_two_independently_bound_header_readings_need_manual_resolution(intake):
    service, processor = intake
    await seed(service)
    archive(processor, repair_order=whole(vin=OTHER_VIN, mileage=300000, works=[], total="0",
                                          plate_alternatives=[PLATE]), header=header(mileage="300000"))
    _, record = await process(service, processor)
    assert record.content.plate == OTHER_PLATE and record.content.vin == OTHER_VIN
    assert record.content.photo_plate_match is None
    assert any(issue.code == "photo_vehicle_conflict" for issue in validate_draft(record.content))


@pytest.mark.parametrize("case", ["different-plates", "duplicate-cards", "missing-region", "unsure-region"])
async def test_exact_plate_shortcut_preserves_unresolved_vehicles(intake, case):
    service, processor = intake
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=PLATE, registration=PLATE, model="EXEED LX"))
        if case == "duplicate-cards":
            session.add(FleetVehicleRow(code="2", plate=PLATE, registration=PLATE, model="Kia Rio"))
    first, crop = PLATE, PLATE
    warnings = ["VIN: неразборчивый символ."]
    if case == "different-plates":
        crop = OTHER_PLATE
    elif case == "missing-region":
        first = crop = PLATE[:6]
    elif case == "unsure-region":
        warnings.append("Госномер: последняя цифра региона неразборчива.")
    calls = archive(processor, repair_order=whole(plate_raw=first, vin=None, mileage=190000,
                                                 source_customer="demo fleet", works=[], total="0",
                                                 uncertainties=warnings),
                    header={**header(crop, vin=None, mileage="190000 км"), "uncertain_positions": warnings})
    _, record = await process(service, processor)
    draft = record.content
    assert draft.model == "Автомобиль"
    assert draft.photo_mileage_basis is None
    assert draft.photo_plate_match is None
    assert any(issue.field == "plate" or "Госномер" in issue.message for issue in validate_draft(draft))
    if case == "different-plates":
        assert calls == ["repair_order", "header"]
        assert (draft.photo_header_first.plate, draft.photo_header_crop.plate) == (PLATE, OTHER_PLATE)


async def test_blank_photo_vin_is_kept_and_failed_reread_protects_missing_articles(intake):
    service, processor = intake
    await seed(service)
    document = whole(plate_raw=PLATE, vin=None, mileage=None, source_customer="второй парк")
    document["works"][0]["part_codes"] = []
    archive(processor, repair_order=document, header=header(mileage=None),
            work_table=OpenAIOCRError("offline test"))
    _, record = await process(service, processor)
    assert record.content.vin is None and record.content.photo_header_crop.vin == VIN
    assert (record.content.plate, record.content.model, record.content.photo_identity_issue) == (PLATE, "EXEED LX", None)
    assert record.content.mileage is None
    assert any(issue.code == "photo_article_conflict" for issue in validate_draft(record.content))
    corrected = edit_draft(record.content, "work.1.part_codes", '["N21-1311120"]')
    updated = await service.replace_draft(20, record.id, record.version, corrected)
    assert not any(issue.code == "photo_article_conflict" for issue in validate_draft(updated.content))


async def test_empty_published_fleet_keeps_a_known_vehicle_pending(intake):
    service, processor = intake
    await seed(service)
    async with service.sessions.begin() as session:
        await session.execute(delete(FleetVehicleRow))
        session.add(ServiceMeta(key="fleet.catalogue_at", value="2026-12-03T00:00:00+00:00"))
    calls = archive(processor, repair_order=whole(plate_raw=PLATE, source_customer="demo fleet", works=[], total="0"))
    _, record = await process(service, processor)
    assert calls == ["repair_order"]
    assert record.content.mileage == 1
    assert record.content.photo_mileage_basis is None
    assert record.content.photo_identity_issue == "Справочник автомобилей 1С пуст. Проверьте карточку машины и пробег до записи."
    assert not any("заказчик" in issue.message for issue in validate_draft(record.content))


async def test_exact_plate_accepts_legacy_v_transliteration_with_a_different_vin(intake):
    service, processor = intake
    plate = "Т503АВ997"
    note = "Сверьте госномер: Т503АВ997 или Т503АV997"
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="EXEED LX"))
    await HistoryStore(service.sessions).save_history(plate, (
        OrderCandidate("known-plate", "13.11.2026", plate, mileage=165001, vin=OTHER_VIN),
    ))
    async with service.sessions.begin() as session:
        await session.execute(update(FleetOrderRow).where(FleetOrderRow.number == "known-plate").values(vehicle_code="1"))
    archive(processor, repair_order=whole(plate_raw=plate, mileage=190000, source_customer="demo fleet",
                                         works=[], total="0", uncertainties=[note]),
            header={**header(plate, mileage="190000 км"), "uncertain_positions": [note]})
    _, record = await process(service, processor)
    draft = record.content
    assert (draft.plate, draft.model, draft.vin) == (plate, "EXEED LX", VIN)
    assert note in draft.photo_header_first.uncertain_positions
    assert note not in draft.uncertainties
    assert draft.photo_identity_issue is None
    assert draft.photo_mileage_basis.mileage == 165001


@pytest.mark.parametrize("case", [
    "ocr", "manual", "wrong-digit", "other-warning", "different-vin", "wrong-card-vin", "duplicate-card",
])
async def test_legacy_alphabet_note_does_not_replace_identity_checks(intake, case):
    service, _ = intake
    plate = "А514ХУ797"
    note = ("Госномер прочитан как a514xy797; буквы a, x, y на фото могут быть "
            "латинскими или кириллическими, нужна сверка.")
    if case == "wrong-digit":
        note = note.replace("514", "987")
    elif case == "other-warning":
        note += " VIN не совпадает с карточкой."

    cards = [FleetVehicle("9071", plate, "BELGEE X50", "1234567890")]
    if case == "duplicate-card":
        cards.append(FleetVehicle("9065", plate, "BELGEE X50", "1234567891"))
    await HistoryStore(service.sessions).replace_current_fleet(tuple(cards), started_at=datetime.now(UTC))
    await HistoryStore(service.sessions).save_history(plate, (
        OrderCandidate("prior", "13.11.2026", plate, mileage=50000,
                       vin=OTHER_VIN if case == "wrong-card-vin" else VIN),
    ))
    draft = Draft(
        source_number="333", source_date=date(2026, 12, 8), plate=plate,
        plate_raw="А514ХУ797" if case == "manual" else "a514xy797", vin=VIN, mileage=59733,
        model="BELGEE X50", ocr_engine="openai:test", uncertainties=[note],
        photo_header_first={**header("a514xy797", VIN, "59733"), "uncertain_positions": [note]},
        photo_header_crop=header(plate, OTHER_VIN if case == "different-vin" else VIN, "59733 км"),
        photo_identity_issue="Госномер на фото прочитан неоднозначно. Сверьте его с оригиналом.",
    )
    async with service.sessions() as session:
        corrected = await normalize_fleet_vehicle(session, draft, photo=True)
    if case in {"ocr", "manual"}:
        assert corrected.photo_identity_issue is None
        assert corrected.photo_plate_match.card_code == "9071"
    else:
        assert corrected.photo_identity_issue
        assert corrected.photo_plate_match is None
    assert (corrected.plate, corrected.plate_raw, corrected.vin) == (plate, draft.plate_raw, VIN)
    assert corrected.photo_header_first.uncertain_positions == [note]
    assert corrected.uncertainties == ([note] if case in {"wrong-digit", "other-warning"} else [])


@pytest.mark.parametrize("case", ["same-letter", "different-letter", "different-vin", "no-history", "duplicate-card"])
async def test_first_letter_alphabet_does_not_make_two_plates(intake, case):
    service, processor = intake
    plate = "Н520УС797"
    warning = "Госномер на фото читается неуверенно; возможны другие варианты букв в номере."
    alternative = "к" if case == "different-letter" else "h"
    async with service.sessions.begin() as session:
        session.add(FleetVehicleRow(code="1", plate=plate, registration=plate, model="BELGEE X70"))
        if case == "duplicate-card":
            session.add(FleetVehicleRow(code="2", plate=plate, registration=plate, model="Kia Rio"))
    if case != "no-history":
        await HistoryStore(service.sessions).save_history(plate, (
            OrderCandidate("prior", "13.11.2026", plate, mileage=129806, vin=VIN),
        ))
    archive(
        processor,
        repair_order=whole(plate_raw="h520yc797", mileage=140150, source_customer="demo fleet", works=[],
                          total="0", uncertainties=[warning]),
        header={**header("?520ус797", OTHER_VIN if case == "different-vin" else VIN, "140150 км"),
                "uncertain_positions": [f"plate: first character may be «н» or «{alternative}»"]},
    )
    _, record = await process(service, processor)
    draft = record.content
    assert draft.plate == plate
    assert draft.photo_header_crop.plate == "?520ус797"
    if case != "same-letter":
        assert draft.photo_identity_issue or any(issue.field == "plate" for issue in validate_draft(draft))
        assert draft.photo_plate_match is None
        return
    assert draft.photo_identity_issue is None
    assert draft.model == "BELGEE X70"
    assert draft.has_matching_photo_plate_proof
    assert warning not in draft.uncertainties
    legacy = draft.model_copy(update={
        "plate_raw": "Н520ус797", "photo_plate_match": None,
        "photo_identity_issue": "Госномер на фото прочитан неоднозначно. Сверьте его с оригиналом.",
    })
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, draft)
        refreshed = await normalize_fleet_vehicle(session, legacy, photo=True)
        assert refreshed.photo_identity_issue is None
        assert refreshed.has_matching_photo_plate_proof
        assert await normalize_fleet_vehicle(session, refreshed, photo=True) == refreshed


@pytest.mark.parametrize("old_evidence_exists", [True, False])
async def test_two_invalid_vin_readings_do_not_block_a_unique_complete_plate(intake, old_evidence_exists):
    service, processor = intake
    await seed(service)
    async with service.sessions.begin() as session:
        if old_evidence_exists:
            await session.execute(update(FleetOrderRow).where(FleetOrderRow.number == "early").values(vehicle_code="1938"))
        else:
            await session.execute(delete(FleetOrderRow).where(FleetOrderRow.number == "early"))
    doubled = VIN + VIN[-1]
    archive(processor, repair_order=whole(plate_raw=PLATE, vin=doubled, mileage=190000, works=[], total="0"),
            header=header(plate=PLATE, vin=doubled, mileage="190000 км"))
    _, record = await process(service, processor)
    d = record.content
    assert d.photo_header_first.vin == d.photo_header_crop.vin == doubled
    assert (d.plate, d.model, d.vin, d.photo_identity_issue) == (PLATE, "EXEED LX", None, None)
    assert not any(issue.field in {"plate", "vin"} for issue in validate_draft(d))
    if old_evidence_exists:
        assert d.photo_mileage_basis.order_number == "early"
    else:
        assert d.photo_mileage_basis is None
    async with service.sessions() as session:
        assert await photo_plate_still_current(session, d)


def test_lookalike_recovery_keeps_raw_article_and_the_digit_question():
    name = "замена грм (CT 1221 K1)"
    draft = Draft(works=[WorkLine(name=name, photo_reading=PhotoWorkReading(
        first_name=name, first_articles=[], first_bracket_articles=["CT 1221 K1"], first_column_articles=[],
    ))])
    index = TableArticleIndex(CatalogSnapshot(source_sha256="check", items=[
        CatalogItem(id="1", article="CT1221K1", name="комплект ГРМ"),
    ]))
    crop = PhotoTableReading.model_validate({"rows": [{
        "printed_row_number": "1", "description_as_printed": "замена грм (СТ 1221 К1)",
        "dedicated_code_column": None, "literal_between_parentheses": ["СТ 1221 К1"],
        "literal_suffix_after_final_parenthesis": None,
        "uncertain_positions": ["Последний символ в скобках неуверенно читается как «1»."],
    }], "unreadable_notes": []})
    checked = reconcile_table(draft, crop, index, {0})
    assert checked.works[0].part_codes == ["CT 1221 K1"]
    assert checked.works[0].photo_reading.crop.literal_between_parentheses == ["СТ 1221 К1"]
    assert any(issue.code == "photo_article_conflict" for issue in validate_draft(checked))
    crop.rows[0].literal_between_parentheses = ["СТ 1221 К7"]
    disagreeing = reconcile_table(draft, crop, index, {0})
    assert disagreeing.works[0].part_codes == [] and disagreeing.works[0].photo_reading.article_issue


def test_photo_stock_keeps_all_exact_candidates_and_does_not_assign_similar_sku():
    snapshot = CatalogSnapshot(source_sha256="check", items=[
        CatalogItem(id="1", article="AB12345678", name="фильтр"),
        CatalogItem(id="2", article="АВ12345678", name="фильтр другой"),
    ])
    assert {card.id for card, _ in lookup_materials(snapshot, "AB12345678", exact_photo=True)} == {"1", "2"}
    assert lookup_materials(snapshot, "AB12345679", exact_photo=True) == []
