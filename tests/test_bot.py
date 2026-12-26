import io
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.types import Chat, Document, Message, PhotoSize, Update, User
from PIL import Image

from zakaz.bot import (
    DENIED,
    BotController,
    ImageTooLarge,
    LimitedBuffer,
    MaterialEditRequiresWork,
    edit_draft,
    format_draft,
    format_process_summary,
)
from zakaz.config import Settings
from zakaz.domain import Draft, MaterialProposal, WorkLine, validate_draft


def make_record():
    return SimpleNamespace(
        id="draft1",
        version=3,
        state="needs_clarification",
        reviewed_version=None,
        content=Draft(
            plate="A123BC002",
            mileage=123456,
            total=Decimal("100"),
            works=[
                WorkLine(
                    name="Платная работа",
                    quantity=Decimal("1"),
                    price=Decimal("100"),
                    amount=Decimal("100"),
                ),
                WorkLine(
                    name="Замена свечей",
                    quantity=Decimal("1"),
                    price=Decimal("0"),
                    amount=Decimal("0"),
                ),
                WorkLine(name="Неизвестная цена"),
            ],
            materials=[MaterialProposal(name="Масло", source="history")],
        ),
    )


def test_draft_format_distinguishes_zero_and_unknown():
    text = format_draft(make_record())
    assert "Замена свечей — 0\u00a0₽" in text
    assert "Неизвестная цена — ? × ? = ?" in text
    assert "в 1С не отправлен" in text
    assert "draft1" not in text and "/edit" not in text
    assert "источник:" not in text and "версия" not in text and "OCR:" not in text


def test_draft_prints_each_visible_preflight_problem_once():
    record = make_record()
    record.content.works = record.content.works[:1]
    record.content.materials = []
    warning = "Сверьте вариант госномера по фото."
    record.content.uncertainties = [warning]
    material = "Загрузите справочник материалов 1С."
    text = format_draft(record, preflight_problems=[warning, material])
    assert text.count(warning) == text.count(material) == 1
    assert "Перед передачей в 1С:" in text
    assert "Перед передачей в 1С:" not in format_draft(record, preflight_problems=[warning])


@pytest.mark.parametrize("note", ["LAR", "TNT", "7P.M", "5050", "7777"])
def test_photo_card_omits_shop_note_after_engine_service_filters_but_keeps_source(note):
    record = make_record()
    raw = f"ТО ДВС (OF-102M)(FA2416) {note}"
    record.content.works = [WorkLine(name=raw, quantity=1, price=800, amount=800)]
    record.content.total = Decimal(800)
    record.content.materials = []
    assert "ТО ДВС (OF-102M)(FA2416) — 800" in format_draft(record)
    assert note not in format_draft(record)
    assert record.content.works[0].name == raw
    record.content.ocr_engine = "pdf:contractor"
    assert raw in format_draft(record)


def test_edit_protects_internal_references_and_validates_mileage():
    original = make_record().content
    result = edit_draft(original, "plate", "a 777 bc 000")
    assert result.plate == "А777ВС000"
    assert original.plate == "А123ВС002"
    with pytest.raises(ValueError):
        edit_draft(original, "vehicle_ref", "forged-reference")
    with pytest.raises(ValueError):
        edit_draft(original, "mileage", "0")
    with pytest.raises(ValueError):
        edit_draft(original, "work.1.one_c_ref", "forged-reference")


def test_edit_work_and_material_quantities_independently():
    original = make_record().content
    result = edit_draft(original, "material.1.quantity", "4,5")
    assert result.materials[0].quantity == Decimal("4.5")
    assert result.works[0].quantity == 1
    assert edit_draft(result, "material.1.unit", "л").materials[0].unit == "л"
    assert edit_draft(result, "work.2.performed", "нет").works[1].performed is False


@pytest.mark.parametrize("old_quantity", ["2", "1"])
def test_edit_work_quantity_recalculates_stale_row_amount(old_quantity):
    draft = Draft(
        plate="К509ОН000", mileage=251500, total=Decimal("1200"),
        works=[
            WorkLine(name="Замена шаровой", quantity=1, price=600, amount=600),
            WorkLine(name="ТО ДВС", quantity=Decimal(old_quantity), price=600, amount=1200),
        ],
    )
    assert any(issue.code == "total_mismatch" for issue in validate_draft(draft))

    updated = edit_draft(draft, "work.2.quantity", "1")

    assert updated.works[1].quantity == 1
    assert updated.works[1].amount == 600
    assert updated.total == draft.total
    assert updated.works[0] == draft.works[0]
    assert not {"amount_mismatch", "total_mismatch"} & {issue.code for issue in validate_draft(updated)}


def test_edit_work_price_recalculates_only_that_row_and_rounds_to_kopecks():
    draft = make_record().content
    draft.works[0].quantity = Decimal("1.5")
    draft.works[2].performed = False
    updated = edit_draft(draft, "work.1.price", "10,01")
    assert updated.works[0].amount == Decimal("15.02")
    assert updated.total == draft.total
    assert any(issue.code == "total_mismatch" for issue in validate_draft(updated))
    assert edit_draft(draft, "work.3.quantity", "2").works[2].amount is None


def test_work_name_edit_replaces_and_clears_part_codes():
    draft = make_record().content
    draft.works[0].part_codes = ["OLD-123"]
    replaced = edit_draft(draft, "work.1.name", "Замена свечей (LDK7RAIU)")
    assert replaced.works[0].part_codes == ["LDK7RAIU"]
    cleared = edit_draft(replaced, "work.1.name", "Ремонт без материалов")
    assert cleared.works[0].part_codes == []
    assert draft.works[0].part_codes == ["OLD-123"]


def test_explicit_part_codes_edit_is_json_and_linked_material_article_uses_source_work():
    draft = make_record().content
    edited = edit_draft(draft, "work.1.part_codes", '["LDK7RAIU", " CM5807 "]')
    assert edited.works[0].part_codes == ["LDK7RAIU", "CM5807"]
    assert edit_draft(edited, "work.1.part_codes", "[]").works[0].part_codes == []
    with pytest.raises(ValueError):
        edit_draft(draft, "work.1.part_codes", '"LDK7RAIU"')
    with pytest.raises(ValueError):
        edit_draft(draft, "work.1.part_codes", '[""]')
    draft.materials[0].source_work = 0
    with pytest.raises(MaterialEditRequiresWork):
        edit_draft(draft, "material.1.article", "LDK7RAIU")


def test_process_summary_reports_zero_results_and_unavailable_pages():
    summary = format_process_summary(
        SimpleNamespace(id="batch1", state="error"),
        [
            SimpleNamespace(state="error", path="photo.jpg"),
            SimpleNamespace(state="expired", path=None),
        ],
        [],
    )
    assert "Не удалось распознать фото: 1" in summary
    assert "Недоступных фото: 1" in summary
    assert "Черновики не получены" in summary
    assert "batch1" not in summary


def test_draft_header_keeps_no_1c_status_when_message_is_truncated():
    record = make_record()
    record.content.works = [
        WorkLine(
            name="Длинное название работы " * 30,
            quantity=Decimal("1"),
            price=Decimal("1"),
            amount=Decimal("1"),
        )
        for _ in range(40)
    ]
    record.content.review_notes = ["Длинное замечание " * 100 for _ in range(10)]
    text = format_draft(record)
    assert len(text) <= 3900
    assert "в 1С не отправлен" in text
    assert "Ещё 28 работ" in text


def test_stream_limit_cannot_be_bypassed_by_missing_metadata():
    buffer = LimitedBuffer(5)
    buffer.write(b"123")
    with pytest.raises(ImageTooLarge):
        buffer.write(b"456")


class FakeBot(Bot):
    def __init__(self):
        super().__init__("123456:" + "A" * 35)
        self.sent = []
        self.downloads = []
        buffer = io.BytesIO()
        Image.new("RGB", (30, 30), color="white").save(buffer, format="PNG")
        self.image_bytes = buffer.getvalue()

    async def __call__(self, method, request_timeout=None):
        self.sent.append(method)
        return True

    async def download(self, file, destination=None, **kwargs):
        self.downloads.append(file)
        destination.write(self.image_bytes)
        return destination


def update_for(user_id, *, text=None, photo=False, document=False, chat_type="private"):
    return Update(
        update_id=1,
        message=Message(
            message_id=1,
            date=datetime.now(timezone.utc),
            chat=Chat(id=user_id, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="User"),
            text=text,
            photo=[PhotoSize(file_id="file1", file_unique_id="u1", width=100, height=100)]
            if photo
            else None,
            document=(document if isinstance(document, Document) else
                      Document(file_id="doc1", file_unique_id="d1", mime_type="application/pdf"))
            if document
            else None,
        ),
    )


async def dispatch(service, update, *, payload=None):
    controller = BotController(service, Settings())
    dp = Dispatcher()
    dp.include_router(controller.router)
    bot = FakeBot()
    if payload is not None:
        bot.image_bytes = payload
    try:
        await dp.feed_update(bot, update)
    finally:
        await controller.close()
        await bot.session.close()
    return bot


async def test_unauthorized_upload_is_rejected_before_download():
    service = SimpleNamespace(get_role=AsyncMock(return_value=None), add_page=AsyncMock())
    bot = await dispatch(service, update_for(42, photo=True))
    assert not bot.downloads
    service.add_page.assert_not_awaited()
    assert bot.sent[0].text == DENIED


@pytest.mark.parametrize(("provider", "recipient"), [
    ("gemini", "Google"), ("openai", "OpenAI"), ("local", None),
])
async def test_help_discloses_configured_photo_recipient(monkeypatch, provider, recipient):
    service = SimpleNamespace(get_role=AsyncMock(return_value="worker"))
    monkeypatch.setenv("ZAKAZ_OCR_PROVIDER", provider)
    bot = await dispatch(service, update_for(42, text="/help"))
    for name in ("Google", "OpenAI"):
        assert (f"Фотографии передаются в {name}" in bot.sent[0].text) == (name == recipient)


async def test_admin_cannot_read_drafts():
    service = SimpleNamespace(get_role=AsyncMock(return_value="admin"), get_draft=AsyncMock())
    bot = await dispatch(service, update_for(42, text="/draft draft1"))
    service.get_draft.assert_not_awaited()
    assert bot.sent[0].text == DENIED


async def test_group_cannot_trigger_data_read():
    service = SimpleNamespace(get_role=AsyncMock(return_value="worker"), get_draft=AsyncMock())
    bot = await dispatch(service, update_for(42, text="/draft draft1", chat_type="group"))
    service.get_draft.assert_not_awaited()
    service.get_role.assert_not_awaited()
    assert "личной переписке" in bot.sent[0].text


async def test_unauthorized_pdf_rejected_before_download():
    service = SimpleNamespace(get_role=AsyncMock(return_value=None), add_page=AsyncMock())
    bot = await dispatch(service, update_for(42, document=True))
    assert not bot.downloads and bot.sent[0].text == DENIED
    service.add_page.assert_not_awaited()


async def test_unsupported_document_rejected_before_download():
    service = SimpleNamespace(get_role=AsyncMock(return_value="worker"), add_page=AsyncMock())
    doc = Document(file_id="other", file_unique_id="x", mime_type="text/plain")
    bot = await dispatch(service, update_for(42, document=doc))
    assert not bot.downloads
    assert "Поддерживаются фотографии и PDF" in bot.sent[0].text


async def test_pdf_document_received_by_bytes_and_masquerading_image_rejected(tmp_path):
    from pypdf import PdfWriter

    from zakaz.service import DraftService

    settings = Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
                        storage_dir=tmp_path / "files", admin_id=1, initial_worker_ids="42")
    service = DraftService(settings)
    await service.initialize()
    stream = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.write(stream)
    pdf = stream.getvalue()
    try:
        normal = await dispatch(service, update_for(42, document=True), payload=pdf)
        generic = Document(file_id="doc2", file_unique_id="d2", mime_type="application/octet-stream",
                           file_name="ЗН.PDF")
        duplicate = await dispatch(service, update_for(42, document=generic), payload=pdf)
        forged = await dispatch(service, update_for(42, document=True))
        assert "Принято файлов: 1" in normal.sent[-1].text
        assert "Повторный PDF уже учтён" in duplicate.sent[-1].text
        assert "не соответствует формату PDF" in forged.sent[-1].text
        [batch] = await service.list_batches(42)
        [page] = await service.list_pages(42, batch.id)
        assert page.media_type == "application/pdf" and page.path.suffix == ".pdf"
        assert page.path.read_bytes() == pdf
    finally:
        await service.close()


async def test_revocation_prevents_late_export_delivery():
    service = SimpleNamespace(
        get_role=AsyncMock(side_effect=["worker", None]),
        get_draft=AsyncMock(return_value=make_record()),
    )
    bot = await dispatch(service, update_for(42, text="/export draft1"))
    service.get_draft.assert_awaited_once()
    assert not bot.sent


async def test_upload_reuses_persisted_batch_and_detects_duplicate(tmp_path):
    from zakaz.service import DraftService

    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}",
        storage_dir=tmp_path / "files",
        admin_id=1,
        initial_worker_ids="42",
    )
    service = DraftService(settings)
    await service.initialize()
    try:
        first = await dispatch(service, update_for(42, photo=True))
        second = await dispatch(service, update_for(42, photo=True))
        batches = await service.list_batches(42)
        assert len(batches) == 1
        pages = await service.list_pages(42, batches[0].id)
        assert len(pages) == 1
        assert pages[0].path and pages[0].path.is_file()
        assert first.downloads and second.downloads
        assert "Повторное изображение уже учтено" in second.sent[-1].text
    finally:
        await service.close()
