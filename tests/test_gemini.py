import base64
import io
import json
import ssl
from decimal import Decimal
from types import SimpleNamespace

import pytest
from PIL import Image
from pydantic import SecretStr
from typer.testing import CliRunner

from zakaz import gemini, vision_http
from zakaz.cli import app
from zakaz.config import Settings
from zakaz.domain import validate_draft
from zakaz.gemini import GeminiError, GeminiOCR
from zakaz.ocr import OCRUnavailable
from zakaz.recognition import create_recognizer, draft_from_ocr

KEY = "offline-private-test-key"
MODEL = "gemini-test-flash"


def document():
    return {
        "source_number": "324", "source_date": "2026-10-15",
        "plate_raw": "а123вс00", "vin": "ZZZAB21B0PE000501", "model": "Exeed LX",
        "mileage": None, "total": "1250.00", "uncertainties": [],
        "works": [
            {"name": "ремонт", "quantity": "1.00", "price": "1250.00", "amount": "1250.00",
             "part_codes": [], "performed": True},
            {"name": "замена свечей (LDK7RAIU)", "quantity": "2.00", "price": "0.00",
             "amount": "0.00", "part_codes": ["LDK7RAIU"], "performed": True},
            {"name": "проверка", "quantity": None, "price": None, "amount": None,
             "part_codes": [], "performed": True},
        ],
    }


def response(value=None):
    return {"candidates": [{"finishReason": "STOP", "content": {
        "parts": [{"text": json.dumps(document() if value is None else value)}],
    }}]}


@pytest.fixture
def image_path(tmp_path):
    path = tmp_path / "private.png"
    Image.new("RGB", (600, 700), "white").save(path)
    return path


def test_vision_request_and_structured_result_preserve_unknowns(monkeypatch, image_path):
    calls = []

    async def fake_request(method, url, api_key, payload, timeout):
        calls.append((method, url, payload))
        assert api_key == KEY
        assert url == f"{gemini.API_ROOT}/models/{MODEL}:generateContent"
        assert KEY not in url and KEY not in json.dumps(payload)
        config = payload["generationConfig"]
        assert config["responseMimeType"] == "application/json"
        schema = config["responseSchema"]
        assert schema["type"] == "OBJECT"
        assert "$ref" not in json.dumps(schema) and "$defs" not in json.dumps(schema)
        assert "propertyOrdering" not in json.dumps(schema) and "maxItems" not in json.dumps(schema)
        work_schema = schema["properties"]["works"]["items"]
        assert work_schema["type"] == "OBJECT"
        reason_field = work_schema["properties"]["reason_name"]
        assert reason_field == {"type": "STRING", "nullable": True}
        assert work_schema["properties"]["column_part_codes"] == {"type": "ARRAY", "items": {"type": "STRING"}}
        assert "column_part_codes" not in work_schema["required"]
        assert schema["properties"]["total"] == {"type": "STRING", "nullable": True}
        assert set(schema["required"]) == set(document())
        assert "tools" not in payload
        part = payload["contents"][0]["parts"][0]["inlineData"]
        assert part["mimeType"] == "image/jpeg"
        image = Image.open(io.BytesIO(base64.b64decode(part["data"])))
        assert max(image.size) <= 2400 and not image.getexif()
        return response()

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    before = image_path.read_bytes()
    result = GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path)
    draft = draft_from_ocr(result, page_id="photo-a")
    assert len(calls) == 1 and calls[0][0] == "POST"
    assert draft.ocr_engine == f"gemini:{MODEL}"
    assert draft.plate == "А123ВС00"
    assert draft.vin == "ZZZAB21B0PE000501"
    assert draft.mileage is None
    assert draft.works[1].quantity == Decimal("2")
    assert draft.works[1].price == draft.works[1].amount == 0
    assert draft.works[2].price is None and draft.works[2].amount is None
    assert draft.works[1].part_codes == ["LDK7RAIU"]
    assert all(work.source_page == "photo-a" for work in draft.works)
    assert all(work.one_c_ref is None for work in draft.works)
    assert draft.vehicle_ref is None and draft.pages == ["photo-a"]
    assert image_path.read_bytes() == before
    assert result.draft.pages == []  # Attaching provenance does not mutate a shared result.


def test_reason_wording_is_separate_from_the_recognized_work_and_price(monkeypatch, image_path):
    value = document()
    value["works"][0].update(name="диогностика", reason_name="ДИАГНОСТИКА")

    async def fake_request(*args):
        return response(value)

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    draft = draft_from_ocr(GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path))
    assert draft.works[0].name == "диогностика"
    assert draft.works[0].price == Decimal("1250.00")
    assert "ДИАГНОСТИКА" in draft.reason


def test_business_checks_still_reject_wrong_arithmetic_and_negative_prices(monkeypatch, image_path):
    value = document()
    value["works"][0].update(quantity="2.00", amount="1500.00")
    value["works"][1].update(price="-10.00", amount="-20.00")

    async def fake_request(*args):
        return response(value)

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    draft = draft_from_ocr(GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path))
    assert draft.works[0].amount == Decimal("1500")  # No correction to quantity × price.
    assert draft.works[1].price == Decimal("-10")
    assert {issue.code for issue in validate_draft(draft)} >= {"amount_mismatch", "negative_price"}


@pytest.mark.parametrize("change", [
    {"vehicle_ref": "forged"}, {"reviewed_version": 99},
    {"mileage": True}, {"total": "NaN"}, {"total": 1250.0},
    {"works": [document()["works"][0]] * 101},
])
def test_untrusted_model_fields_are_rejected_without_echo(monkeypatch, image_path, change):
    value = {**document(), **change}
    value["source_number"] = KEY

    async def fake_request(*args):
        return response(value)

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    with pytest.raises(GeminiError) as error:
        GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path)
    assert KEY not in str(error.value)


def test_ambiguous_identifiers_and_date_are_flagged_not_repaired(monkeypatch, image_path):
    value = document()
    value.update(plate_raw="а12?вс00", vin="ZZZAB?1B0PE000501", mileage=0,
                 source_date="2026-02-31", uncertainties=["Уточните артикул"])

    async def fake_request(*args):
        return response(value)

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    draft = GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path).draft
    assert draft.plate_raw == "а12?вс00"
    assert draft.plate is draft.vin is draft.mileage is draft.source_date is None
    assert set(draft.uncertainties) == {
        "Уточните артикул", "Не удалось прочитать исходную дату документа",
        "Госномер не прочитан однозначно", "Пробег не прочитан однозначно",
    }


def test_zero_on_a_letter_place_is_read_as_the_letter_o_but_the_raw_reading_stays(monkeypatch, image_path):
    value = document()
    value.update(plate_raw="А1230С00")

    async def fake_request(*args):
        return response(value)

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    draft = GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path).draft
    assert draft.plate_raw == "А1230С00"
    assert draft.plate == "А123ОС00"
    assert "Госномер не прочитан однозначно" not in draft.uncertainties


@pytest.mark.parametrize("reply", [
    {}, {"candidates": []},
    {"candidates": [None]},
    {"candidates": [{"finishReason": "MAX_TOKENS", "content": {"parts": []}}]},
    {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": KEY}]}}]},
])
def test_incomplete_or_blocked_response_never_becomes_a_draft(monkeypatch, image_path, reply):
    async def fake_request(*args):
        return reply

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    with pytest.raises(GeminiError) as error:
        GeminiOCR(SecretStr(KEY), MODEL).recognize(image_path)
    assert KEY not in str(error.value)


def test_no_key_or_unsafe_model_cannot_make_network_request():
    with pytest.raises(OCRUnavailable, match="ZAKAZ_GEMINI_API_KEY"):
        GeminiOCR(None, MODEL)
    with pytest.raises(OCRUnavailable):
        GeminiOCR(SecretStr(KEY), "../different-host?key=bad")


def test_connection_check_only_reads_model_metadata(monkeypatch):
    calls = []

    async def fake_request(method, url, key, payload, timeout):
        calls.append((method, url, payload))
        return {"supportedGenerationMethods": ["generateContent"]}

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    GeminiOCR(SecretStr(KEY), MODEL).check_connection()
    assert calls == [("GET", f"{gemini.API_ROOT}/models/{MODEL}", None)]


@pytest.mark.parametrize("provider", [None, "local", "disabled"])
def test_disabled_recognition_never_uses_configured_gemini_key(monkeypatch, provider):
    monkeypatch.delenv("ZAKAZ_OCR_PROVIDER", raising=False)
    if provider is not None:
        monkeypatch.setenv("ZAKAZ_OCR_PROVIDER", provider)
    settings = Settings(gemini_api_key=KEY, _env_file=None)
    assert settings.ocr_provider == "disabled"
    with pytest.raises(OCRUnavailable, match="Распознавание выключено"):
        create_recognizer(settings)


@pytest.mark.parametrize("temporary", [True, False])
def test_gemini_propagates_errors_with_legacy_fallback_enabled(monkeypatch, temporary, image_path):
    monkeypatch.setenv("ZAKAZ_GEMINI_FALLBACK_LOCAL", "true")
    error = GeminiError("Ошибка Gemini", temporary=temporary)

    async def fail(*args):
        raise error

    monkeypatch.setattr(gemini, "_request_json", fail)
    recognizer = create_recognizer(Settings(ocr_provider="gemini", gemini_api_key=KEY, _env_file=None))
    with pytest.raises(GeminiError) as caught:
        recognizer.recognize(image_path)
    assert caught.value is error


class _Content:
    def __init__(self, body):
        self.body = body
        self.read = False

    async def iter_chunked(self, size):
        self.read = True
        yield self.body


def fake_http(monkeypatch, *, status=200, body=b'{}'):
    capture = {}
    content = _Content(body)

    class Response:
        async def __aenter__(self):
            return SimpleNamespace(status=status, content=content)

        async def __aexit__(self, *args):
            return False

    class Session:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is True

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            capture.update(method=method, url=url, **kwargs)
            return Response()

    def connector(**kwargs):
        context = kwargs["ssl"]
        assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
        return object()

    monkeypatch.setattr(vision_http.aiohttp, "ClientSession", Session)
    monkeypatch.setattr(vision_http.aiohttp, "TCPConnector", connector)
    return capture, content


async def test_http_preserves_tls_proxy_and_keeps_key_out_of_url(monkeypatch):
    capture, _ = fake_http(monkeypatch, body=b'{"ok":true}')
    result = await gemini._request_json("GET", f"{gemini.API_ROOT}/models/{MODEL}", KEY, None, 20)
    assert result == {"ok": True}
    assert capture["headers"] == {"x-goog-api-key": KEY}
    assert capture["allow_redirects"] is False
    assert KEY not in capture["url"]


@pytest.mark.parametrize("status,temporary", [(302, False), (401, False), (403, False),
                                            (404, False), (429, True), (503, True)])
async def test_http_errors_are_sanitized_and_no_error_body_is_logged(monkeypatch, status, temporary):
    _, content = fake_http(monkeypatch, status=status, body=KEY.encode())
    with pytest.raises(GeminiError) as error:
        await gemini._request_json("POST", gemini.API_ROOT, KEY, {}, 20)
    assert error.value.temporary is temporary
    assert error.value.http_status == status
    assert KEY not in str(error.value)
    assert not content.read


@pytest.mark.parametrize(("failure", "code"), [(TimeoutError, "timeout"), (OSError, "connection")])
async def test_transport_error_reports_safe_category(monkeypatch, failure, code):
    def fail_connection(**kwargs):
        raise failure(KEY)

    monkeypatch.setattr(vision_http.aiohttp, "TCPConnector", fail_connection)
    with pytest.raises(GeminiError) as error:
        await gemini._request_json("POST", gemini.API_ROOT, KEY, {}, 60)
    assert error.value.code == code
    assert error.value.temporary and error.value.http_status is None
    assert KEY not in str(error.value)


async def test_oversized_response_is_rejected(monkeypatch):
    fake_http(monkeypatch, body=b'x' * (vision_http.MAX_RESPONSE_BYTES + 1))
    with pytest.raises(GeminiError, match="Слишком большой"):
        await gemini._request_json("POST", gemini.API_ROOT, KEY, {}, 20)


def test_cli_uses_selected_gemini_backend(monkeypatch, image_path, tmp_path):
    monkeypatch.setenv("ZAKAZ_OCR_PROVIDER", "gemini")
    monkeypatch.setenv("ZAKAZ_GEMINI_API_KEY", KEY)
    monkeypatch.setenv("ZAKAZ_GEMINI_MODEL", MODEL)
    monkeypatch.setenv("ZAKAZ_CATALOG_PATH", str(tmp_path / "absent.json"))

    async def fake_request(*args):
        return response()

    monkeypatch.setattr(gemini, "_request_json", fake_request)
    output = tmp_path / "result.json"
    result = CliRunner().invoke(app, ["ocr", str(image_path), "--output", str(output)])
    assert result.exit_code == 0, result.output
    raw = output.read_text(encoding="utf-8")
    data = json.loads(raw)
    assert data["draft"]["ocr_engine"] == f"gemini:{MODEL}"
    assert data["draft"]["works"][1]["amount"] == "0.00"
    assert data["draft"]["works"][2]["amount"] is None
    assert "mileage_required" in {issue["code"] for issue in data["issues"]}
    assert KEY not in raw + result.output


def test_cli_missing_key_explains_required_variable(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ZAKAZ_GEMINI_API_KEY", raising=False)
    result = CliRunner().invoke(app, ["gemini-check"])
    assert result.exit_code == 1
    assert "ZAKAZ_GEMINI_API_KEY" in result.output
