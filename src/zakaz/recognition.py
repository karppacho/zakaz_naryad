"""Select the configured OCR provider and attach source pages to the draft."""

from zakaz.config import Settings
from zakaz.domain import Draft
from zakaz.gemini import GeminiOCR
from zakaz.ocr import OCRResult, OCRUnavailable
from zakaz.openai_ocr import OpenAIOCR
from zakaz.parser import parse_order


def create_recognizer(settings: Settings) -> OpenAIOCR | GeminiOCR:
    if settings.ocr_provider == "openai":
        return OpenAIOCR(settings.openai_api_key, settings.openai_model, settings.ocr_timeout_seconds)
    if settings.ocr_provider == "gemini":
        return GeminiOCR(settings.gemini_api_key, settings.gemini_model, settings.ocr_timeout_seconds)
    raise OCRUnavailable("Распознавание выключено. Для обработки фото укажите ZAKAZ_OCR_PROVIDER=openai.")


def draft_from_ocr(result: OCRResult, *, page_id: str | None = None) -> Draft:
    draft = (result.draft.model_copy(deep=True) if result.draft is not None
             else parse_order(result.text, page_id=page_id))
    draft.ocr_engine = result.engine
    draft.review_notes.extend(result.notes)
    draft.pages = [page_id] if page_id else []
    for work in draft.works:
        work.source_page = page_id
    return draft
