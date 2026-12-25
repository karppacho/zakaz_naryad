"""Bounded JSON requests to the configured vision provider."""
import json
import ssl

import aiohttp

from zakaz.ocr import OCRFailed

MAX_RESPONSE_BYTES = 1024 * 1024


class VisionAPIError(OCRFailed):
    provider: str
    label: str

    def __init__(
        self, message: str, *, code: str = "response_error",
        http_status: int | None = None, temporary: bool = False,
    ):
        super().__init__(message)
        self.code = code
        self.http_status = http_status
        self.temporary = temporary


def _http_error(error: type[VisionAPIError], status: int) -> VisionAPIError:
    label = error.label
    if status == 429:
        return error(f"{label}: исчерпана квота или превышен лимит запросов",
                     code="rate_limit", http_status=status, temporary=True)
    if status >= 500 or status in (408, 425):
        return error(f"{label}: сервис временно недоступен",
                     code="unavailable", http_status=status, temporary=True)
    if status in (401, 403):
        return error(f"{label}: проверьте API-ключ, ограничения проекта и доступность API в регионе",
                     code="access_denied", http_status=status)
    if status == 404:
        return error(f"{label}: модель недоступна. Проверьте ZAKAZ_{error.provider.upper()}_MODEL",
                     code="model_not_found", http_status=status)
    return error(f"{label}: запрос отклонён (HTTP {status}). Проверьте ключ и настройки модели",
                 code="http_error", http_status=status)


async def request_json(
    method: str, url: str, headers: dict[str, str], payload: dict | None, timeout: int,
    error: type[VisionAPIError],
) -> dict:
    label = error.label
    try:
        async with aiohttp.ClientSession(
            trust_env=True,
            connector=aiohttp.TCPConnector(ssl=ssl.create_default_context()),
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as session:
            async with session.request(
                method, url, headers=headers, json=payload, allow_redirects=False,
            ) as response:
                if response.status != 200:
                    # The error body can echo the request or credentials.
                    raise _http_error(error, response.status)
                body = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise error(f"Слишком большой ответ {label}")
                result = json.loads(body)
                if not isinstance(result, dict):
                    raise error(f"Некорректный ответ {label}")
                return result
    except TimeoutError:
        raise error(f"Истекло время ожидания запроса к {label}",
                    code="timeout", temporary=True) from None
    except (aiohttp.ClientError, OSError):
        raise error(f"Не удалось подключиться к {label}", code="connection", temporary=True) from None
    except (ValueError, UnicodeError):
        raise error(f"{label} вернул некорректный JSON") from None
