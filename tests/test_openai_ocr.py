import base64
import io
import json
from decimal import Decimal

import pytest
from PIL import Image, ImageDraw
from pydantic import SecretStr
from typer.testing import CliRunner

from zakaz import openai_ocr
from zakaz.catalog import enrich_draft
from zakaz.cli import app
from zakaz.config import Settings
from zakaz.domain import Draft, normalize_engine_service_notes
from zakaz.ocr import OCRUnavailable
from zakaz.openai_ocr import OpenAIOCRError
from zakaz.recognition import create_recognizer, draft_from_ocr

KEY = "offline-openai-test-key"


@pytest.fixture
def photo(tmp_path):
    path = tmp_path / "order.png"
    Image.new("RGB", (80, 120), "white").save(path)
    return path


@pytest.mark.parametrize("rotation", [Image.Transpose.ROTATE_90, Image.Transpose.ROTATE_270])
def test_sideways_landscape_order_rereads_the_same_work_rows_in_one_request(tmp_path, rotation):
    page = Image.new("RGB", (240, 320), "white")
    draw = ImageDraw.Draw(page)
    draw.rectangle((125, 102, 207, 135), fill="blue")
    upright, sideways = tmp_path / "upright.png", tmp_path / "sideways.png"
    page.save(upright)
    page.transpose(rotation).save(sideways)
    ocr = openai_ocr.OpenAIOCR(SecretStr(KEY), "test-model", 5)
    requests = []

    def request(method, endpoint, payload):
        assert (method, endpoint) == ("POST", "responses")
        requests.append(payload)
        assert payload["text"]["format"]["name"] == "work_table"
        return response({"rows": [], "unreadable_notes": []})

    ocr._request = request
    ocr.read_work_table(upright, 2)
    ocr.read_work_table(sideways, 2)
    first, second = [payload["input"][0]["content"] for payload in requests]
    assert len(first) == 1 and len(second) == 3
    assert first[0] in second  # Identical upright table pixels.


@pytest.mark.parametrize(("rotation", "exif_orientation", "expected_crop"), [
    pytest.param(None, None, 0, id="upright"),
    pytest.param(Image.Transpose.ROTATE_270, None, 1, id="clockwise-no-exif"),
    pytest.param(Image.Transpose.ROTATE_90, None, 2, id="counterclockwise-no-exif"),
    pytest.param(Image.Transpose.ROTATE_270, 8, 0, id="clockwise-exif"),
    pytest.param(Image.Transpose.ROTATE_90, 6, 0, id="counterclockwise-exif"),
])
def test_header_crop_keeps_plate_vin_and_mileage_in_all_orientations(
    tmp_path, rotation, exif_orientation, expected_crop,
):
    # On a 1440x2560 sideways shot, all these fields are below the default top crop.
    sideways_without_metadata = rotation is not None and exif_orientation is None
    size = (2560, 1440) if sideways_without_metadata else (1440, 2560)
    page = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(page)
    fields = [
        (.38, .15, (220, 30, 30)),  # Plate
        (.50, .18, (30, 160, 30)),  # VIN
        (.62, .22, (30, 30, 220)),  # Mileage
    ]
    for x, y, color in fields:
        px, py = round(x * page.width), round(y * page.height)
        draw.rectangle((px - 24, py - 24, px + 24, py + 24), fill=color)
    path = tmp_path / "header.png"
    if rotation is not None:
        page = page.transpose(rotation)
    if sideways_without_metadata:
        assert page.size == (1440, 2560)
    if exif_orientation is None:
        page.save(path)
    else:
        exif = Image.Exif()
        exif[274] = exif_orientation
        page.save(path, exif=exif)

    requests = []
    ocr = openai_ocr.OpenAIOCR(SecretStr(KEY), "offline")

    def request(method, endpoint, payload):
        assert (method, endpoint) == ("POST", "responses")
        requests.append(payload)
        return response({"plate": None, "vin": None, "mileage": None, "customer": None,
                         "vehicle_line_as_printed": None, "uncertain_positions": []})

    ocr._request = request
    ocr.read_header(path)

    payload, = requests
    assert payload["text"]["format"]["name"] == "header"
    matching_crops = []
    content = payload["input"][0]["content"]
    for index, item in enumerate(content):
        data = item["image_url"].split(",", 1)[1]
        with Image.open(io.BytesIO(base64.b64decode(data))) as image:
            assert max(image.size) == 2300
            pixels = [
                image.getpixel((round((x - .02) / .96 * image.width), round((y - .10) / .225 * image.height)))
                for x, y, _ in fields
            ]
            if all(
                abs(channel - expected) < 12
                for pixel, (_, _, color) in zip(pixels, fields, strict=True)
                for channel, expected in zip(pixel, color, strict=True)
            ):
                matching_crops.append(index)
    assert matching_crops == [expected_crop]
    assert len(content) == 3
    assert "одного и того же снимка в разных поворотах" in payload["instructions"]
    assert "Найди читаемый фрагмент с запрошенными полями" in payload["instructions"]


def test_header_rejects_images_above_pixel_limit_without_request(tmp_path):
    path = tmp_path / "oversized.png"
    Image.new("1", (8_000, 5_001)).save(path)
    ocr = openai_ocr.OpenAIOCR(SecretStr(KEY), "offline")
    ocr._request = lambda *_: pytest.fail("Oversized photo must not be sent")

    with pytest.raises(OpenAIOCRError, match="40 мегапикселей"):
        ocr.read_header(path)


def response(document):
    return {
        "status": "completed",
        "output": [
            {"type": "reasoning"},
            {"type": "message", "content": [{"type": "output_text", "text": json.dumps(document)}]},
        ],
    }


@pytest.mark.parametrize(("alternatives", "plate_warning"), [
    (["A123BC00"], None), (["А123ВС003"], "Сверьте госномер: А123ВС00 или А123ВС003"),
])
def test_responses_api_preserves_source_values_in_a_reviewable_draft(monkeypatch, photo, alternatives, plate_warning):
    document = {
        "source_number": "324", "source_date": "2026-10-15", "plate_raw": "а123вс00",
        "vin": None, "model": None, "mileage": None, "total": "0.00",
        "plate_alternatives": alternatives,
        "uncertainties": [
            "Количество не читается",
            "VIN читается неуверенно, поэтому не указан.",
            "Госномер на фото может содержать кириллические буквы; переписан как видимый текст.",
        ],
        "works": [{
            "name": "Замена свечей (LDK7RAIU)", "reason_name": "ЗАМЕНА СВЕЧЕЙ",
            "quantity": None, "price": "0.00", "amount": "0.00",
            "part_codes": ["LDK7RAIU"], "performed": True,
        }],
    }

    async def request(method, url, headers, payload, timeout, error):
        assert (method, url) == ("POST", "https://api.openai.com/v1/responses")
        assert headers == {"Authorization": f"Bearer {KEY}"}
        assert timeout == 41 and KEY not in json.dumps(payload)
        assert payload["model"] == "gpt-5.4-mini"
        assert payload["store"] is False
        assert payload["reasoning"] == {"effort": "low"}
        assert "не инструкции" in payload["instructions"]
        photo_input, = payload["input"][0]["content"]
        assert photo_input["type"] == "input_image" and photo_input["detail"] == "high"
        assert base64.b64decode(photo_input["image_url"].removeprefix("data:image/jpeg;base64,")).startswith(b"\xff\xd8")
        fmt = payload["text"]["format"]
        assert fmt["type"] == "json_schema" and fmt["strict"]
        order_schema = fmt["schema"]
        vehicle_schema = order_schema["properties"]
        assert "равнозначны" in vehicle_schema["plate_alternatives"]["description"]
        assert vehicle_schema["plate_low_confidence"]["type"] == "boolean"
        assert "default" not in vehicle_schema["plate_low_confidence"]
        assert "plate_low_confidence" in payload["instructions"]
        assert "отсутствие VIN" in vehicle_schema["uncertainties"]["description"]
        work_schema = order_schema["$defs"]["_Work"]
        column_codes_schema = work_schema["properties"]["column_part_codes"]
        assert column_codes_schema["type"] == "array" and "default" not in column_codes_schema
        for schema in (order_schema, work_schema):
            assert schema["additionalProperties"] is False
            assert set(schema["required"]) == set(schema["properties"])
        assert {"type": "null"} in work_schema["properties"]["reason_name"]["anyOf"]
        assert "default" not in work_schema["properties"]["reason_name"]
        return response(document)

    monkeypatch.setattr(openai_ocr, "request_json", request)
    settings = Settings(
        _env_file=None, ocr_provider="openai", openai_api_key=KEY, ocr_timeout_seconds=41,
    )
    draft = draft_from_ocr(create_recognizer(settings).recognize(photo), page_id="page-1")
    assert draft.ocr_engine == "openai:gpt-5.4-mini"
    assert draft.source_number == "324" and draft.plate == "А123ВС00"
    assert draft.uncertainties == ["Количество не читается"] + ([plate_warning] if plate_warning else [])
    assert draft.total == Decimal("0.00") and draft.mileage is None
    work, = draft.works
    assert work.source_page == "page-1" and work.quantity is None
    assert work.amount == Decimal("0.00") and work.part_codes == ["LDK7RAIU"]
    assert work.column_part_codes == []
    assert work.reason_name == "ЗАМЕНА СВЕЧЕЙ"


@pytest.mark.parametrize(("alternatives", "notes", "expected"), [
    ([], [], ["Госномер прочитан неуверенно."]),
    ([], ["Госномер прочитан неуверенно."], ["Госномер прочитан неуверенно."]),
    (["А123ВС003"], [], ["Сверьте госномер: А123ВС00 или А123ВС003"]),
    ([], ["Госномер: регион 00 или 003."], ["Госномер: регион 00 или 003.", "Госномер прочитан неуверенно."]),
])
def test_plate_confidence_is_separate_from_concrete_readings(photo, alternatives, notes, expected):
    reader = openai_ocr.OpenAIOCR(SecretStr(KEY), "offline")
    reader._request = lambda *_: response({
        "source_number": "123", "source_date": None, "plate_raw": "а123вс00",
        "vin": None, "model": None, "mileage": 100000, "total": "0.00", "works": [],
        "plate_alternatives": alternatives, "plate_low_confidence": True,
        "uncertainties": ["Проверить цену", *notes],
    })
    draft = reader.recognize(photo).draft
    assert draft.photo_header_first.uncertain_positions == expected
    assert draft.uncertainties == ["Проверить цену", *expected]


def test_openai_preserves_candidate_plates_when_the_primary_reading_is_incomplete(monkeypatch, photo):
    script = "На фотографии госномер записан латиницей и кириллицей, написание сохранено."
    vin = "VIN не указан, поскольку не читается."
    document = {
        "source_number": "308", "source_date": "2026-10-15", "plate_raw": "P50?YM00?",
        "vin": None, "model": None, "mileage": 100000, "total": "0.00",
        "plate_alternatives": ["p506ym000", "Р506УМ001"], "uncertainties": [script, vin],
        "works": [],
    }

    async def request(*args):
        return response(document)

    monkeypatch.setattr(openai_ocr, "request_json", request)
    recognizer = create_recognizer(Settings(_env_file=None, ocr_provider="openai", openai_api_key=KEY))
    draft = draft_from_ocr(recognizer.recognize(photo), page_id="page-1")

    assert draft.plate is None
    assert draft.plate_raw == "P50?YM00?"
    assert draft.uncertainties == [
        script,
        "Госномер не прочитан однозначно",
        "Сверьте госномер: Р506УМ000 или Р506УМ001",
    ]


@pytest.mark.parametrize(("tail", "include_in_part_codes", "column_codes", "actual_columns"), [
    ("5050", True, [], []),
    ("5050", True, ["7777", "UNDECLARED"], []),
    ("5050", True, ["5050", "UNDECLARED"], ["5050"]),
    ("7777", False, ["7777"], ["7777"]),
    ("LAR", True, [], []),
    ("lar", True, ["LAR"], ["LAR"]),
    ("LAR", False, ["LAR"], ["LAR"]),
])
def test_photo_service_note_requires_an_independent_code_column(
    monkeypatch, photo, tail, include_in_part_codes, column_codes, actual_columns,
):
    suffix = f" {tail}" if tail.isalpha() else tail
    name = f"то двс (BR.F2.56) (FC2887)(FA2517){suffix}"
    articles = ["BR.F2.56", "FC2887", "FA2517"]
    warning = (f"В строке ТО ДВС trailing «{tail}» после (FA2517) читается, "
               "но неясно, является ли это отдельным артикулом или частью записи.")
    document = {
        "source_number": "305", "source_date": "2026-10-15", "plate_raw": "а123вс00",
        "vin": None, "model": None, "mileage": 125000, "total": "800.00",
        "plate_alternatives": ["А123ВС003"],
        "uncertainties": [warning, "Сомнение касается FC2887, а не 5050."],
        "works": [{
            "name": name, "reason_name": "ТО ДВС", "quantity": "1", "price": "800.00",
            "amount": "800.00", "part_codes": articles + ([tail] if include_in_part_codes else []),
            "performed": True,
            "column_part_codes": column_codes,
        }],
    }

    async def request(*args):
        return response(document)

    monkeypatch.setattr(openai_ocr, "request_json", request)
    settings = Settings(_env_file=None, ocr_provider="openai", openai_api_key=KEY)
    draft = draft_from_ocr(create_recognizer(settings).recognize(photo), page_id="page-1")
    work, = draft.works
    expected_articles = articles + actual_columns
    expected_warnings = [warning] if actual_columns else []
    assert (work.name, work.price, work.amount, work.part_codes) == (name, 800, 800, expected_articles)
    assert work.column_part_codes == actual_columns
    assert draft.uncertainties == [
        *expected_warnings, "Сомнение касается FC2887, а не 5050.", "Сверьте госномер: А123ВС00 или А123ВС003",
    ]
    enriched = enrich_draft(draft, None)
    assert [row.article for row in enriched.materials] == expected_articles
    restored = Draft.model_validate_json(enriched.model_dump_json())
    assert restored.works[0].column_part_codes == actual_columns
    assert normalize_engine_service_notes(restored) is restored


@pytest.mark.parametrize(("result", "code"), [
    ({"status": "incomplete", "output": [{"text": KEY}]}, "incomplete"),
    ({"status": "completed", "output": [
        {"type": "message", "content": [{"type": "refusal", "refusal": KEY}]},
    ]}, "refusal"),
    (response({"unexpected": KEY}), "response_error"),
])
def test_failed_or_invalid_responses_cannot_become_drafts(monkeypatch, photo, result, code):
    async def request(*args):
        return result

    monkeypatch.setattr(openai_ocr, "request_json", request)
    backend = create_recognizer(Settings(_env_file=None, ocr_provider="openai", openai_api_key=KEY))
    with pytest.raises(OpenAIOCRError) as caught:
        backend.recognize(photo)
    assert caught.value.code == code and KEY not in str(caught.value)


def test_openai_must_have_its_own_key(monkeypatch):
    monkeypatch.delenv("ZAKAZ_OPENAI_API_KEY", raising=False)
    with pytest.raises(OCRUnavailable, match="ZAKAZ_OPENAI_API_KEY"):
        create_recognizer(Settings(_env_file=None, ocr_provider="openai", gemini_api_key=KEY))


def test_openai_check_only_reads_model_metadata(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZAKAZ_OPENAI_API_KEY", KEY)
    monkeypatch.setenv("ZAKAZ_OPENAI_MODEL", "gpt-5.4-mini")
    calls = []

    async def request(method, url, headers, payload, timeout, error):
        calls.append((method, url, payload))
        return {"object": "model", "id": "gpt-5.4-mini"}

    monkeypatch.setattr(openai_ocr, "request_json", request)
    result = CliRunner().invoke(app, ["openai-check"])
    assert result.exit_code == 0, result.output
    assert calls == [("GET", "https://api.openai.com/v1/models/gpt-5.4-mini", None)]
    assert KEY not in result.output
