"""Explicitly enabled Gemini vision; credentials travel only in an HTTPS header.

Images are sent inline to one fixed Google host. There are no background uploads,
automatic retries, model switches, tools, or 1C operations in this module.
"""
import asyncio
import re
from pathlib import Path

from pydantic import SecretStr, ValidationError

from zakaz.ocr import OCRResult, OCRUnavailable
from zakaz.vision_document import PROMPT, VisionDocument, as_draft, image_as_base64
from zakaz.vision_http import VisionAPIError, request_json

API_ROOT = "https://generativelanguage.googleapis.com/v1beta"


class GeminiError(VisionAPIError):
    provider = "gemini"
    label = "Gemini"


def _wire_schema(value):
    """Use Gemini's responseSchema subset without JSON Schema references.

    Some available models reject responseJsonSchema with Pydantic's $defs/anyOf.
    Resolve object references and encode nullable scalars explicitly. Avoid optional
    ordering/bounded-array hints that some models reject. The complete, strict
    Pydantic validation, including all size limits, still applies locally.
    """
    definitions = value.get("$defs", {})

    def convert(node):
        if "$ref" in node:
            return convert(definitions[node["$ref"].removeprefix("#/$defs/")])
        if "anyOf" in node:
            members = [item for item in node["anyOf"] if item.get("type") != "null"]
            if len(members) != 1:
                raise ValueError("Unsupported recognition schema union")
            result = convert(members[0])
            result["nullable"] = True
            return result
        result = {"type": node["type"].upper()}
        if "properties" in node:
            result["properties"] = {name: convert(field) for name, field in node["properties"].items()}
            result["required"] = list(node.get("required", []))
        if "items" in node:
            result["items"] = convert(node["items"])
        return result

    return convert(value)


async def _request_json(method: str, url: str, api_key: str, payload: dict | None, timeout: int) -> dict:
    return await request_json(method, url, {"x-goog-api-key": api_key}, payload, timeout, GeminiError)


class GeminiOCR:
    def __init__(self, api_key: SecretStr | None, model: str, timeout_seconds: int = 60):
        if api_key is None or not api_key.get_secret_value().strip():
            raise OCRUnavailable("Задайте ZAKAZ_GEMINI_API_KEY в настройках среды")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", model):
            raise OCRUnavailable("Некорректное имя модели Gemini")
        self._api_key = api_key
        self.model = model
        self.timeout_seconds = timeout_seconds

    def check_connection(self) -> None:
        """Read model metadata only: no image upload and no generation request."""
        response = asyncio.run(_request_json(
            "GET", f"{API_ROOT}/models/{self.model}", self._api_key.get_secret_value(),
            None, self.timeout_seconds,
        ))
        methods = response.get("supportedGenerationMethods")
        if not isinstance(methods, list) or "generateContent" not in methods:
            raise GeminiError("Выбранная модель не поддерживает generateContent")

    def recognize(self, path: Path) -> OCRResult:
        payload = {
            "systemInstruction": {"parts": [{"text": PROMPT}]},
            "contents": [{"role": "user", "parts": [{
                "inlineData": {"mimeType": "image/jpeg", "data": image_as_base64(path)},
            }]}],
            "generationConfig": {
                "temperature": 0, "maxOutputTokens": 8192,
                "responseMimeType": "application/json",
                "responseSchema": _wire_schema(VisionDocument.model_json_schema()),
            },
        }
        response = asyncio.run(_request_json(
            "POST", f"{API_ROOT}/models/{self.model}:generateContent",
            self._api_key.get_secret_value(), payload, self.timeout_seconds,
        ))
        try:
            candidate = response["candidates"][0]
            if candidate.get("finishReason") != "STOP":
                raise GeminiError("Gemini не завершил распознавание; полный черновик не получен")
            text = "".join(part["text"] for part in candidate["content"]["parts"]
                           if "text" in part and not part.get("thought"))
            document = VisionDocument.model_validate_json(text)
        except (KeyError, IndexError, TypeError, AttributeError, ValidationError):
            raise GeminiError("Gemini не вернул корректные данные черновика") from None
        return OCRResult(
            text="", engine=f"gemini:{self.model}", draft=as_draft(document),
            notes=["Распознано Gemini; сверьте данные и артикулы с исходной фотографией"],
        )
