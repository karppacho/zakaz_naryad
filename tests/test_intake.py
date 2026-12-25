import io
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from PIL import Image

from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine
from zakaz.gemini import GeminiError, GeminiOCR
from zakaz.intake import IntakeProcessor
from zakaz.ocr import OCRResult
from zakaz.openai_ocr import OpenAIOCR, OpenAIOCRError
from zakaz.service import DraftService


def image_bytes(color="white"):
    stream = io.BytesIO()
    Image.new("RGB", (60, 60), color).save(stream, format="PNG")
    return stream.getvalue()


@pytest.fixture
async def intake(tmp_path, monkeypatch):
    monkeypatch.setenv("ZAKAZ_GEMINI_FALLBACK_LOCAL", "true")
    settings = Settings(
        _env_file=None, ocr_provider="gemini", gemini_api_key="offline-test-key",
        openai_api_key="offline-openai-test-key",
        database_url=f"sqlite+aiosqlite:///{tmp_path}/test.db",
        storage_dir=tmp_path / "files", catalog_path=tmp_path / "catalog.json",
        admin_id=10, initial_worker_ids="20",
    )
    service = DraftService(settings)
    await service.initialize()
    processor = IntakeProcessor(service, settings)
    yield service, processor
    await service.close()


async def test_processing_is_idempotent_and_persisted(intake):
    service, processor = intake
    batch = await service.create_batch(20)
    await service.add_page(20, batch.id, image_bytes())
    text = (Path(__file__).resolve().parents[1] / "examples/order_102.txt").read_text(encoding="utf-8")

    class OCR:
        calls = 0

        def recognize(self, path):
            self.calls += 1
            return OCRResult(text)

    processor.ocr = OCR()
    first = await processor.process(20, batch.id)
    second = await processor.process(20, batch.id)
    assert len(first) == len(second) == 1
    assert first[0].id == second[0].id
    assert processor.ocr.calls == 1
    assert first[0].content.mileage is None
    assert (await service.get_batch(20, batch.id)).state == "drafts_available"


async def test_first_question_can_be_delivered_before_the_next_photo_finishes(intake):
    service, processor = intake
    batch = await service.create_batch(20)
    for color in ("white", "blue"):
        await service.add_page(20, batch.id, image_bytes(color))
    processor.ocr = Mock()
    text = (Path(__file__).resolve().parents[1] / "examples/order_102.txt").read_text(encoding="utf-8")
    processor.ocr.recognize.side_effect = [OCRResult(text), OCRResult(text.replace("№ 102 от", "№ 302 от"))]
    seen = []

    async def ready(record):
        pages = await service.list_pages(20, batch.id)
        seen.append((record.id, sum(page.state == "drafted" for page in pages)))

    records = await processor.process(20, batch.id, on_draft=ready)
    assert [count for _, count in seen] == [1, 2]
    assert {draft_id for draft_id, _ in seen} == {record.id for record in records}


async def test_resume_delivers_saved_and_repeated_pages_in_chat_order_before_new_ocr(intake):
    service, processor = intake
    earlier = await service.create_batch(20)
    repeat_data = image_bytes("blue")
    await service.add_page(20, earlier.id, repeat_data)
    processor.ocr = Mock()
    processor.ocr.recognize.side_effect = [
        OCRResult("", draft=Draft(source_number=number)) for number in ("101", "103")
    ]
    original, = await processor.process(20, earlier.id)

    batch = await service.create_batch(20)
    await service.add_page(20, batch.id, image_bytes("black"), telegram_message=(20, 33))
    middle = await service.add_page(20, batch.id, image_bytes(), telegram_message=(20, 32))
    first = await service.add_page(20, batch.id, repeat_data, telegram_message=(20, 31))
    await service.reuse_photo_draft(20, batch.id, first.id)
    await service.save_draft(20, batch.id, Draft(source_number="102"), [middle.id])
    seen = []

    async def ready(record):
        seen.append((record.content.source_number, record.reused, processor.ocr.recognize.call_count))

    records = await processor.process(20, batch.id, on_draft=ready)
    assert seen == [("101", True, 1), ("102", False, 1), ("103", False, 2)]
    assert original.id in {record.id for record in records}
    assert len(records) == 3


@pytest.mark.parametrize(("provider", "recognizer", "provider_error"), [
    ("gemini", GeminiOCR, GeminiError), ("openai", OpenAIOCR, OpenAIOCRError),
])
async def test_ocr_outage_retains_original_and_retries_only_failed_page(
    intake, monkeypatch, provider, recognizer, provider_error,
):
    service, processor = intake
    processor.settings = processor.settings.model_copy(update={"ocr_provider": provider})
    batch = await service.create_batch(20)
    good = await service.add_page(20, batch.id, image_bytes("white"))
    original = image_bytes("black")
    retry = await service.add_page(20, batch.id, original)
    calls = []

    def recognize(backend, path):
        calls.append(path)
        if path == retry.path and calls.count(path) == 1:
            raise provider_error("OCR temporarily unavailable", temporary=True, code="unavailable", http_status=503)
        return OCRResult("", engine=f"{provider}:{backend.model}", draft=Draft())

    assert isinstance(processor.ocr, recognizer)
    monkeypatch.setattr(recognizer, "recognize", recognize)
    records = await processor.process(20, batch.id)
    assert len(records) == 1
    first = records[0]
    assert first.content.pages == [good.id]
    assert (await service.get_batch(20, batch.id)).state == "error"
    pages = await service.list_pages(20, batch.id)
    assert {page.id: page.state for page in pages} == {good.id: "drafted", retry.id: "error"}
    assert retry.path.read_bytes() == original
    assert len(calls) == 2 and set(calls) == {good.path, retry.path}

    records = await processor.process(20, batch.id)
    assert calls[2:] == [retry.path]
    assert len(records) == 2 and first.id in {record.id for record in records}
    assert {tuple(record.content.pages) for record in records} == {(good.id,), (retry.id,)}
    assert all(record.content.ocr_engine == f"{provider}:{processor.ocr.model}" for record in records)
    assert (await service.get_batch(20, batch.id)).state == "drafts_available"


@pytest.mark.parametrize(("stage", "expected"), [
    ("recognize", "stage=recognize provider=gemini reason=rate_limit http_status=429"),
    ("build_draft", "stage=build_draft reason=ValueError"),
    ("persist", "stage=persist reason=ValueError"),
])
async def test_page_failure_logs_only_stage_and_category(intake, monkeypatch, caplog, stage, expected):
    service, processor = intake
    batch = await service.create_batch(20)
    page = await service.add_page(20, batch.id, image_bytes())
    sensitive = f"TEST-KEY private document text at {page.path}"
    recognize = Mock(return_value=OCRResult("", draft=Draft()))
    monkeypatch.setattr(processor.ocr, "recognize", recognize)
    if stage == "recognize":
        recognize.side_effect = GeminiError(sensitive, code="rate_limit", http_status=429)
    elif stage == "build_draft":
        monkeypatch.setattr("zakaz.intake.enrich_draft", Mock(side_effect=ValueError(sensitive)))
    else:
        monkeypatch.setattr(service, "save_draft", AsyncMock(side_effect=ValueError(sensitive)))

    assert await processor.process(20, batch.id) == []
    records = [r for r in caplog.records if r.name == "zakaz.intake"]
    assert [r.getMessage() for r in records] == [f"Page processing failed: {expected}"]
    assert records[0].exc_info is None
    assert (await service.list_pages(20, batch.id))[0].state == "error"


async def test_invalid_catalog_does_not_leave_processing_forever(intake):
    service, processor = intake
    batch = await service.create_batch(20)
    await service.add_page(20, batch.id, image_bytes())
    processor.settings.catalog_path.write_text("invalid JSON", encoding="utf-8")
    with pytest.raises(ValueError):
        await processor.process(20, batch.id)
    assert (await service.get_batch(20, batch.id)).state == "error"


async def test_pdf_in_mixed_batch_is_local_and_retry_skips_completed_files(intake, monkeypatch):
    from pypdf import PdfWriter

    from zakaz.bot import format_process_summary
    from zakaz.supplier_pdf import SupplierPDFError

    service, processor = intake
    batch = await service.create_batch(20)

    def blank_pdf(width):
        stream = io.BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width, 100)
        writer.write(stream)
        return stream.getvalue()

    first = await service.add_page(20, batch.id, blank_pdf(110))
    photo = await service.add_page(20, batch.id, image_bytes())
    last = await service.add_page(20, batch.id, blank_pdf(120))
    reason = "В PDF не сходятся строки, скидки или итог заказ-наряда."
    calls = []

    def parse(path, *, page_id):
        calls.append(page_id)
        if page_id == first.id:
            raise SupplierPDFError(reason)
        return Draft(source_number="ЗН-1-КЛ", pages=[page_id], ocr_engine="pdf:demo_service")

    recognize = Mock(return_value=OCRResult("", engine="gemini:test", draft=Draft()))
    processor.ocr = Mock(recognize=recognize)
    monkeypatch.setattr("zakaz.intake.parse_supplier_pdf", parse)
    records = await processor.process(20, batch.id)
    assert calls == [first.id, last.id]
    recognize.assert_called_once_with(photo.path)
    pages = await service.list_pages(20, batch.id)
    assert [p.id for p in pages if p.state == "error"] == [first.id]
    assert f"Файл 1 (PDF): {reason}" in format_process_summary(batch, pages, records)
    assert {r.content.pages[0] for r in records} == {photo.id, last.id}
    assert len(await processor.process(20, batch.id)) == 2
    assert calls == [first.id, last.id, first.id]
    assert recognize.call_count == 1


async def test_pdf_only_does_not_require_configured_ocr(intake, monkeypatch):
    from pypdf import PdfWriter

    service, processor = intake
    processor.settings.ocr_provider = "disabled"
    create = Mock(side_effect=AssertionError("unexpected OCR"))
    monkeypatch.setattr("zakaz.intake.create_recognizer", create)
    batch = await service.create_batch(20)
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    page = await service.add_page(20, batch.id, stream.getvalue())
    assert await processor.process(20, batch.id) == []
    [failed] = await service.list_pages(20, batch.id)
    assert failed.id == page.id and failed.error_detail and failed.state == "error"
    create.assert_not_called()


@pytest.mark.parametrize("include_photo", [False, True])
async def test_supplier_pdf_preserves_parts_without_stock_catalog(intake, monkeypatch, include_photo):
    from pypdf import PdfWriter

    service, processor = intake
    processor.settings.catalog_path.write_text("invalid JSON", encoding="utf-8")
    batch = await service.create_batch(20)
    if include_photo:
        await service.add_page(20, batch.id, image_bytes())
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    page = await service.add_page(20, batch.id, stream.getvalue(), "order")
    document = Draft(ocr_engine="pdf:demo_service", pages=[page.id], total=250,
                     materials=[MaterialProposal(name="Фильтр подрядчика", article="F1", quantity=1,
                                                 unit="шт", price=250, amount=250)])
    monkeypatch.setattr("zakaz.intake.parse_supplier_pdf", Mock(return_value=document))
    aliases = AsyncMock(side_effect=AssertionError("unexpected stock alias lookup"))
    monkeypatch.setattr(service, "material_aliases", aliases)
    [saved] = await processor.process(20, batch.id)
    state = (await service.get_batch(20, batch.id)).state
    assert state == ("error" if include_photo else "drafts_available")
    assert saved.content.pages == [page.id]
    assert saved.content.materials == document.materials
    assert saved.content.calculated_total == document.total
    aliases.assert_not_awaited()


async def test_structured_vision_draft_is_saved_with_page_provenance(intake):
    service, processor = intake
    batch = await service.create_batch(20)
    page = await service.add_page(20, batch.id, image_bytes())

    class Vision:
        def recognize(self, path):
            return OCRResult("", engine="gemini:test-model", draft=Draft(
                plate="А123ВС77", mileage=123456, total=0,
                works=[WorkLine(name="проверка", quantity=1, price=0, amount=0)],
            ), notes=["Распознано Gemini; требуется сверка"])

    processor.ocr = Vision()
    records = await processor.process(20, batch.id)
    assert len(records) == 1
    saved = await service.get_draft(20, records[0].id)
    assert saved.content.ocr_engine == "gemini:test-model"
    assert saved.content.pages == [page.id]
    assert saved.content.works[0].source_page == page.id
    assert saved.content.works[0].amount == 0
    assert saved.content.review_notes == ["Распознано Gemini; требуется сверка"]
