import asyncio
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pypdf import PdfReader, PdfWriter
from test_intake import intake  # noqa: F401
from test_supplier_pdf import ORDER, supplier_order_bytes

from zakaz.bot import BotController
from zakaz.fill_jobs import FillJobStore
from zakaz.intake import IntakeProcessor
from zakaz.one_c_fill import require_fill_profile
from zakaz.one_c_worker import OneCReadError
from zakaz.service import UnsupportedAttachment
from zakaz.supplier_pdf import _parse_pages, pdf_layout


def _bundle(*pages):
    writer = PdfWriter()
    for data in pages:
        if data is None:
            writer.add_blank_page(900, 1000)
        else:
            writer.add_page(PdfReader(BytesIO(data)).pages[0])
    stream = BytesIO()
    writer.write(stream)
    return stream.getvalue()


@pytest.fixture
def pdf_orders(monkeypatch):
    # Keep the integration fixture small; the native form geometry is tested separately.
    monkeypatch.setattr("zakaz.pdf_batch.is_native_order_page", lambda text: "ЗН-10" in text)

    def parse(data, *, page_id):
        [page] = PdfReader(BytesIO(data)).pages
        draft = _parse_pages([pdf_layout(page)], page_id)
        return draft.model_copy(update={"ocr_engine": "pdf:1c-order", "source_contractor": None})

    monkeypatch.setattr("zakaz.pdf_batch.parse_native_order_pdf", parse)
    return supplier_order_bytes(), supplier_order_bytes(ORDER.replace("ЗН-100-ТЕСТ", "ЗН-101-ТЕСТ"))


async def test_batch_pdf_links_every_order_and_resumes_without_recreating_drafts(intake, pdf_orders):  # noqa: F811
    service, processor = intake
    batch = await service.create_batch(20)
    data = _bundle(*pdf_orders)
    added = await service.add_attachment(20, batch.id, data, "bundle.pdf", telegram_message=(20, 7))
    assert len(added) == 2 and len({page.sha256 for page in added}) == 2
    repeated = await service.add_attachment(20, batch.id, data, "same.pdf", telegram_message=(20, 8))
    assert [page.id for page in repeated] == [page.id for page in added]
    assert all(page.duplicate for page in repeated)
    assert await service.page_messages(20, batch.id) == {page.id: 7 for page in added}

    processor.ocr = Mock(side_effect=AssertionError("no OCR for printed PDF"))

    async def interrupt(record):
        assert record.content.source_number == "ЗН-100-ТЕСТ"
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await processor.process(20, batch.id, on_draft=interrupt)
    [original] = await service.list_drafts(20, batch.id)
    assert (await service.get_batch(20, batch.id)).state == "interrupted"

    received = []

    async def remember(record):
        received.append(record)

    restarted = IntakeProcessor(service, processor.settings)
    restarted.ocr = processor.ocr
    await restarted.process(20, batch.id, on_draft=remember)
    assert [record.content.source_number for record in received] == ["ЗН-100-ТЕСТ", "ЗН-101-ТЕСТ"]
    assert received[0].id == original.id
    assert [record.content.pages for record in received] == [[page.id] for page in added]
    for record in received:
        assert record.content.total == record.content.calculated_total == 235
        assert not record.content.stock_materials
        with pytest.raises(OneCReadError, match="не соответствует профилю"):
            require_fill_profile(record.content)
        assert await FillJobStore(service.sessions).get(20, record.id, record.version, mode="test_save") is None
    processor.ocr.recognize.assert_not_called()


async def test_batch_with_unrecognized_page_is_rejected_without_storing_a_subset(intake, pdf_orders):  # noqa: F811
    service, _ = intake
    batch = await service.create_batch(20)
    unrecognized = supplier_order_bytes(ORDER.replace("ЗН-100-ТЕСТ", "ЗН-200-ТЕСТ"))
    with pytest.raises(UnsupportedAttachment, match="странице 2"):
        await service.add_attachment(20, batch.id, _bundle(pdf_orders[0], unrecognized), "mixed.pdf")
    assert not await service.list_pages(20, batch.id)


async def test_batch_storage_error_rolls_back_new_pages_and_source_files(intake, pdf_orders, monkeypatch):  # noqa: F811
    service, _ = intake
    batch = await service.create_batch(20)
    original_path = service._safe_path
    visited = set()

    def fail_on_second_file(path):
        visited.add(path)
        if len(visited) == 2:
            raise OSError("Controlled storage failure")
        return original_path(path)

    monkeypatch.setattr(service, "_safe_path", fail_on_second_file)
    with pytest.raises(OSError, match="Controlled storage failure"):
        await service.add_attachment(20, batch.id, _bundle(*pdf_orders), "bundle.pdf", telegram_message=(20, 7))
    assert not await service.list_pages(20, batch.id)
    assert not await service.page_messages(20, batch.id)
    assert not list((service.settings.storage_dir / "originals").iterdir())


async def test_review_only_pdf_advances_to_next_order_without_starting_fill_queue(intake, pdf_orders):  # noqa: F811
    service, processor = intake
    batch = await service.create_batch(20)
    await service.add_attachment(20, batch.id, _bundle(*pdf_orders), "bundle.pdf")
    first, _ = await processor.process(20, batch.id)
    settings = processor.settings.model_copy(update={
        "one_c_read_enabled": True, "one_c_fill_preview_enabled": True, "one_c_write_enabled": True,
    })
    controller = BotController(service, settings, one_c_reader=Mock())
    assert controller.fill_preview_available and controller.test_save_available
    controller._send = AsyncMock()
    controller.order_chat.finish = AsyncMock()
    controller.start_fill_queue = AsyncMock(side_effect=AssertionError("no 1C queue for this PDF"))
    controller.batch_delivery.after_submission = AsyncMock()
    message = SimpleNamespace(chat=SimpleNamespace(id=20), bot=Mock())
    query = SimpleNamespace(id="review-1", message=message, from_user=SimpleNamespace(id=20), answer=AsyncMock())
    state = SimpleNamespace(clear=AsyncMock())

    await controller._review_and_fill(query, state, first.id, first.version)

    reviewed = await service.get_draft(20, first.id)
    assert reviewed.state == "reviewed_locally"
    assert await FillJobStore(service.sessions).get(20, reviewed.id, reviewed.version, mode="preview") is None
    controller.start_fill_queue.assert_not_awaited()
    controller.batch_delivery.after_submission.assert_awaited_once_with(message, 20, reviewed)
    await controller.close()
