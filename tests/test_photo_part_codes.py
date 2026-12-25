"""Part codes read from a photo: punctuation inside a code, bracketed codes the model left out, shop notes."""

from decimal import Decimal

import pytest
from test_order_preflight import install, resolve, source
from test_photo_reread import archive, header, intake, process, seed, whole  # noqa: F401
from test_service import service, stored_draft  # noqa: F401

from zakaz.catalog import CatalogItem, CatalogSnapshot, enrich_draft
from zakaz.catalog_store import CatalogStore
from zakaz.domain import Draft, WorkLine, validate_draft
from zakaz.openai_ocr import OpenAIOCRError
from zakaz.parser import (
    extract_part_codes,
    normalize_bracket_codes,
    normalize_code_punctuation,
    parse_order,
)
from zakaz.repair_reason import (
    engine_service_note,
    format_1c_reason,
    without_engine_service_note,
    without_lar_engine_service_note,
)
from zakaz.vision_document import VisionDocument, as_draft
from zakaz.work_match import work_lookup_queries, work_names_match


def document(*works):
    return VisionDocument.model_validate({
        "source_number": "1", "source_date": "2026-12-03", "plate_raw": None, "vin": None, "model": None,
        "mileage": None, "total": None, "uncertainties": [],
        "works": [{
            "name": name, "quantity": "1", "price": "100.00", "amount": "100.00",
            "part_codes": codes, "column_part_codes": columns, "performed": True,
        } for name, codes, columns in works],
    })


def read(name, codes=(), columns=()):
    work, = as_draft(document((name, list(codes), list(columns)))).works
    return work


# --- punctuation inside a code ------------------------------------------------------------

@pytest.mark.parametrize(("raw", "expected"), [
    ("BR,F.2.13", "BR.F.2.13"),
    ("BR,AF.1.87", "BR.AF.1.87"),
    ("BR,F2.56", "BR.F2.56"),
    ("BR.F.2.13", "BR.F.2.13"),
    ("FA258", "FA258"),
    # Commas in quantities, volumes and lists are not codes.
    ("1,5", "1,5"),
    ("1,5 л", "1,5 л"),
    ("9,7,38", "9,7,38"),
    ("SP2545,SP2546", "SP2545,SP2546"),
    ("SP2545, SP2546", "SP2545, SP2546"),
    ("4,5", "4,5"),
])
def test_comma_is_replaced_only_inside_a_dotted_code(raw, expected):
    assert normalize_code_punctuation(raw) == expected


def test_only_bracketed_codes_are_changed_in_a_name():
    assert normalize_bracket_codes("то двс (BR,F.2.13)(FA258)7777") == "то двс (BR.F.2.13)(FA258)7777"
    name = "замена масла 1,5 л, цена 1,5 (4,5) (SP2545,SP2546) шланг, патрубок"
    assert normalize_bracket_codes(name) == name


def test_photo_reading_normalises_the_code_in_name_part_codes_and_column():
    work = read("то двс (BR,F.2.13)(FA258)7777", ["BR,F.2.13", "FA258"], ["BR,F.2.13"])
    assert work.name == "то двс (BR.F.2.13)(FA258)7777"
    assert work.part_codes == ["BR.F.2.13", "FA258"]
    assert work.column_part_codes == ["BR.F.2.13"]
    assert engine_service_note(work.name) == "7777"


def test_photo_reading_does_not_touch_other_commas():
    work = read("замена масла, 1,5 л (SP2545,SP2546)", ["SP2545,SP2546"])
    assert work.name == "замена масла, 1,5 л (SP2545,SP2546)"
    assert work.part_codes == ["SP2545,SP2546"]


def test_text_parser_also_reads_a_comma_code():
    assert extract_part_codes("то двс (BR,F.2.13)(FA258)") == ["BR.F.2.13", "FA258"]
    draft = parse_order("Наименования работ\n1 то двс (BR,F.2.13)(FA258)7777 1.00 600,00 600,00\nИтого работ")
    assert draft.works[0].name == "то двс (BR.F.2.13)(FA258)7777"
    assert draft.works[0].part_codes == ["BR.F.2.13", "FA258"]


def test_normalised_code_finds_the_filter_by_its_catalogue_article():
    snapshot = CatalogSnapshot(source_sha256="d" * 64, items=[
        CatalogItem(id="oil", name="Фильтр масляный Chery/Exeed", article="BR.F.2.13"),
    ])
    work = read("то двс (BR,F.2.13)(FA258)7777", ["BR,F.2.13", "FA258"])
    draft = enrich_draft(Draft(works=[work]), snapshot)
    assert [(row.article, row.catalog_id) for row in draft.materials] == [("BR.F.2.13", "oil"), ("FA258", None)]


# --- a bracketed code the model left out (order 701) ----------------------------------------
# The first reading keeps the code out of part_codes. The table reread restores it from the
# printed brackets. If the reread cannot confirm it, the row is flagged for the employee
# instead of silently taking the first reading.

STAND = "замена стойки стабилизатора зад (GL4302S)"


def stand_document():
    document = whole(works=[{
        "name": STAND, "quantity": "1", "price": "2000.00", "amount": "2000.00",
        "part_codes": [], "performed": True,
    }], total="2000.00")
    rows = [{
        "printed_row_number": "1", "description_as_printed": "замена стойки стабилизатора зад",
        "dedicated_code_column": None, "literal_between_parentheses": ["GL4302S"],
        "literal_suffix_after_final_parenthesis": None, "uncertain_positions": [],
    }]
    return document, {"rows": rows, "unreadable_notes": []}


async def test_code_in_brackets_missing_from_part_codes_is_restored_by_the_table_reread(intake):  # noqa: F811
    svc, processor = intake
    await seed(svc)
    document, rows = stand_document()
    archive(processor, repair_order=document, header=header(), work_table=rows)
    _, record = await process(svc, processor)
    work, = record.content.works
    assert work.name == STAND
    assert work.part_codes == ["GL4302S"]
    assert work.column_part_codes == []
    assert not any(issue.code == "photo_article_conflict" for issue in validate_draft(record.content))


async def test_missing_code_stays_flagged_when_the_reread_is_unavailable(intake):  # noqa: F811
    svc, processor = intake
    await seed(svc)
    document, _ = stand_document()
    archive(processor, repair_order=document, header=header(), work_table=OpenAIOCRError("offline test"))
    _, record = await process(svc, processor)
    assert record.content.works[0].part_codes == []
    assert any(issue.code == "photo_article_conflict" for issue in validate_draft(record.content))


# --- shop marks on an engine service line ----------------------------------------------

@pytest.mark.parametrize(("name", "note"), [
    ("то двс (BR.F.2.13)(FA258)7777", "7777"),
    ("то двс (BR.F2.56) (FC2887)(FA2517)5050", "5050"),
    ("то двс (OF-102M)(FA2416) LAR", "LAR"),
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT", "TNT"),
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA) tnt", "TNT"),
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", "7P.M"),
    ("ТО ДВС (9.7.38.) 7p.m", "7P.M"),
    ("то двс (BR,F.2.13)(FA258)7777", "7777"),
])
def test_engine_service_notes(name, note):
    assert engine_service_note(name) == note


@pytest.mark.parametrize("name", [
    "то двс (FA258)TNT отменено", "то двс (FA258)\nTNT", "то двс TNT (FA258)", "то двс+ (FA258)TNT",
    "то кпп (FA258)7P.M", "то двс (FA258)7PxM", "то двс (FA258)TNTT", "то двс TNT", "то двс (FA258)",
])
def test_other_text_after_the_parts_is_not_a_service_note(name):
    assert engine_service_note(name) is None
    assert without_lar_engine_service_note(name) == name


@pytest.mark.parametrize(("name", "shown"), [
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT", "то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)"),
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", "то двс (BR.F.2.13)(9.7.38.)(FA258)"),
    ("то двс (OF-102M)(FA2416) LAR", "то двс (OF-102M)(FA2416)"),
    ("то двс (BR.F.2.13)(FA258)7777", "то двс (BR.F.2.13)(FA258)"),
    ("то двс (BR.F2.56) (FC2887)(FA2517)5050", "то двс (BR.F2.56) (FC2887)(FA2517)"),
])
def test_card_name_omits_shop_marks(name, shown):
    assert without_lar_engine_service_note(name) == shown


@pytest.mark.parametrize("name", [
    "то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT",
    "то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M",
    "то двс (BR.F.2.13)(FA258)7777",
    "то двс (BR.F2.56) (FC2887)(FA2517)5050",
])
def test_marks_do_not_get_into_the_reason_or_the_part_codes(name):
    codes = extract_part_codes(name)
    assert not {"TNT", "7P.M", "5050", "7777"} & {code.upper() for code in codes}
    assert format_1c_reason([WorkLine(name=name, part_codes=codes)]) == "ТО ДВС"
    work = read(name, [*codes, engine_service_note(name)])
    assert work.part_codes == codes


@pytest.mark.parametrize(("name", "codes"), [
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT", ("BR.F.2.13", "BR.AF.1.87", "301001157AA")),
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", ("BR.F.2.13", "9.7.38.", "FA258")),
])
def test_line_with_new_marks_is_the_engine_service(name, codes):
    assert work_names_match(name, "ТО ДВС", codes)
    assert not work_names_match(name, "ТО ДВС+", codes)
    assert work_lookup_queries(name, codes)[0] == "то двс"


# --- the engine service of order 707 and a legacy line with a comma ------------------------

FILTERS = CatalogSnapshot(source_sha256="e" * 64, items=[
    CatalogItem(id="oil", name="Фильтр масляный Chery/Exeed - BRAVE BRF213"),
    CatalogItem(id="air", name="Фильтр воздушный Chery/Exeed/Tenet - ASIN.FA258"),
])


@pytest.mark.parametrize("name", ["то двс (BR,F.2.13)(FA258)7777", "то двс (BR.F.2.13)(FA258)7777"])
async def test_engine_service_with_a_comma_code_finds_filters_and_the_work(service, name):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+"])
    await CatalogStore(service.sessions).replace("materials", FILTERS, expected_count=2)
    raw = source(name, 600)
    work, = as_draft(document((raw.works[0].name, [], []))).works
    raw.works[0] = work.model_copy(update={"price": Decimal(600), "quantity": Decimal(1), "amount": Decimal(600)})
    draft = enrich_draft(raw, FILTERS)
    assert [row.catalog_id for row in draft.materials] == ["oil", "air"]
    _, _, record = await stored_draft(service, content=draft)
    result = await resolve(service, record)
    assert result.pending is None
    assert result.draft.works[0].one_c_name == "ТО ДВС"
    assert result.draft.works[0].name == "то двс (BR.F.2.13)(FA258)7777"


async def test_legacy_line_saved_with_a_comma_still_resolves(service):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+"])
    await CatalogStore(service.sessions).replace("materials", FILTERS, expected_count=2)
    raw = source("то двс (BR,F.2.13)(FA258)7777", 600)
    raw.works[0].part_codes = ["BR,F.2.13", "FA258"]
    _, _, record = await stored_draft(service, content=enrich_draft(raw, FILTERS))
    result = await resolve(service, record)
    assert result.pending is None
    assert result.draft.works[0].one_c_name == "ТО ДВС"


@pytest.mark.parametrize("note", ["5050", "7777", "LAR", "TNT", "7P.M"])
def test_any_note_can_be_removed_for_a_memory_key(note):
    name = f"то двс (BR.F.2.13)(FA258){note}"
    assert without_engine_service_note(name) == "то двс (BR.F.2.13)(FA258)"
    assert without_engine_service_note("то двс (BR.F.2.13)(FA258)") == "то двс (BR.F.2.13)(FA258)"


# --- the engine service line does not depend on the warehouse knowing every code ---------------

@pytest.mark.parametrize(("name", "annotated"), [
    ("то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M", ("BR.F.2.13", "FA258")),
    ("то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT", ("BR.F.2.13", "BR.AF.1.87")),
    ("то двс (BR,F.2.13)(FA258)7777", ("FA258",)),
    ("ТО ДВС (OF-102M)(FA2416) LAR", ("OF-102M",)),
    ("то двс (FA2966) (FC2853) (BR.F.2.56)", ("FA2966",)),
])
def test_engine_service_line_is_the_work_even_when_some_codes_are_not_confirmed(name, annotated):
    assert work_names_match(name, "ТО ДВС", annotated)
    assert work_lookup_queries(name, annotated)[0] == "то двс"


@pytest.mark.parametrize("name", [
    "ТО ДВС+ (FA258)7777", "ТО ДВС+ (BR.F.2.13)(FA258)", "то двс и замена свечей (FA258)",
    "то двс (FA258) и замена свечей", "ТО ДВС (FA258)7777 км", "ТО ДВС (FA258)7777 отменено",
    "ТО ДВС (FA258)\n7777", "ТО ДВС (FA258)\nTNT", "ТО ДВС (FA258) LAR-2", "ТО ДВС (FA258)TNT отменено",
    "ТО ДВС (без замены) (FA258)", "ТО КПП (FA258)7P.M", "ТО ДВС TNT (FA258)", "ТО ДВС (FA258)(LAR)",
    "Рекомендовано ТО ДВС (FA258)7777", "ТО ДВС (FA258)9021",
])
def test_service_lines_with_other_text_still_need_their_own_work(name):
    assert not work_names_match(name, "ТО ДВС", ("FA258",))
    assert work_lookup_queries(name, ("FA258",))[0].upper() != "ТО ДВС"


UNCONFIRMED = CatalogSnapshot(source_sha256="f" * 64, items=[
    CatalogItem(id="oil", name="Фильтр масляный Chery/Exeed - BRAVE BRF213"),
    CatalogItem(id="air", name="Фильтр воздушный Chery/Exeed/Tenet - ASIN.FA258"),
    CatalogItem(id="cabin", name="Фильтр салонный Chery/Exeed/Tenet - TSN 9738"),
    CatalogItem(id="air2", name="Фильтр воздушный Chery Arizzo 8 - BRAVE BRAF187"),
])


@pytest.mark.parametrize("name", [
    "то двс (BR.F.2.13)(9.7.38.)(FA258)7P.M",
    "то двс (BR.F.2.13)(BR.AF.1.87)(301001157AA)TNT",
])
async def test_orders_303_and_315_choose_the_engine_service_by_themselves(service, name):  # noqa: F811
    await install(service, ["ТО ДВС", "ТО ДВС+", "Работы по замене масла АКПП"])
    await CatalogStore(service.sessions).replace("materials", UNCONFIRMED, expected_count=4)
    work, = as_draft(document((name, [], []))).works
    raw = source(name, 800)
    raw.works[0] = work.model_copy(update={"price": Decimal(800), "quantity": Decimal(1), "amount": Decimal(800)})
    draft = enrich_draft(raw, UNCONFIRMED)
    assert "TNT" not in work.part_codes and "7P.M" not in work.part_codes
    _, _, record = await stored_draft(service, content=draft)
    result = await resolve(service, record)
    assert result.pending is None
    assert result.draft.works[0].one_c_name == "ТО ДВС"


@pytest.mark.parametrize(("stock_article", "asked_about"), [("", None), ("FA3000", "FA-9598")])
async def test_choosing_the_engine_service_does_not_hide_the_question_about_a_material(
    service, stock_article, asked_about,  # noqa: F811
):
    # The work is ТО ДВС either way. A filter whose stock article disagrees with the printed
    # code is still asked about, where material questions are asked (material_clarification).
    from zakaz.material_clarification import _next_question

    await install(service, ["ТО ДВС", "ТО ДВС+"])
    filters = CatalogSnapshot(source_sha256="c" * 64, items=[
        CatalogItem(id="oil-filter", name="Фильтр масляный Lada Granta - OF102M"),
        CatalogItem(id="air-filter", name="Фильтр воздушный Lada Granta - FA9598", article=stock_article),
    ])
    await CatalogStore(service.sessions).replace("materials", filters, expected_count=2)
    raw = source("ТО ДВС (OF-102M)(FA-9598)")
    raw.works[0].part_codes = ["OF-102M", "FA-9598"]
    _, _, record = await stored_draft(service, content=enrich_draft(raw, filters))
    assert (await resolve(service, record)).draft.works[0].one_c_name == "ТО ДВС"
    question = _next_question(200, record, filters, {})
    assert (question.source if question else None) == asked_about
