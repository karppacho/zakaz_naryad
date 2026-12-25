import asyncio
import io
from datetime import date
from decimal import Decimal
from unittest.mock import AsyncMock, Mock, patch

import pytest
from PIL import Image, ImageDraw
from sqlalchemy import delete
from test_bot_editing import editing, preview  # noqa: F401
from test_order_chat import deleted, order, photo_bytes, processed, replies_to
from test_service import complete_draft, service  # noqa: F401

from zakaz.domain import MaterialProposal
from zakaz.fill_jobs import FillJobStore
from zakaz.intake import IntakeProcessor
from zakaz.ocr import OCRResult
from zakaz.openai_ocr import check_photo_customer
from zakaz.photo_documents import PhotoSignature, same_photo_frame
from zakaz.photo_reading import PhotoHeaderReading
from zakaz.service import ConflictError, DraftService, PermissionDenied, ReviewError
from zakaz.storage import DraftPhotoSource, PhotoSaveIdentity
from zakaz.work_decisions import source_hash


def photo(number="101", *, article="N21-1311120", amount="5000.00", quality=94,
          work_name="Replacement", optimize=False, customer=""):
    image = Image.new("RGB", (850, 1100), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((30, 30, 820, 700), outline="black", width=2)
    draw.text((40, 48), f"Order {number}", fill="black", font_size=32)
    if customer:
        draw.text((40, 108), f"Customer: {customer}", fill="black", font_size=26)
    draw.line((30, 180, 820, 180), fill="black", width=2)
    draw.text((40, 200), f"{work_name} ({article})", fill="black", font_size=22)
    draw.text((650, 200), amount, fill="black", font_size=22)
    stream = io.BytesIO()
    image.save(stream, "JPEG", quality=quality, optimize=optimize)
    return stream.getvalue()


def document(number="101", *, article=None):
    draft = complete_draft().model_copy(update={"source_number": number, "source_date": date(2026, 11, 4)})
    if article is not None:
        draft.works[0].name += f" ({article})"
        draft.works[0].part_codes = [article]
    return draft


async def upload(client, blob, owner=200, batch_id=None):
    if batch_id is None:
        batch_id = (await client.create_batch(owner)).id
    page = await client.add_page(owner, batch_id, blob)
    return batch_id, page


def processor(client, *drafts):
    intake = IntakeProcessor(client, client.settings)
    intake.ocr = Mock()
    intake.ocr.recognize.side_effect = [OCRResult("", engine="openai:offline", draft=draft) for draft in drafts]
    return intake


async def test_recompressed_photo_keeps_paid_rows_decisions_and_original_on_restart(service):  # noqa: F811
    first_batch, first_page = await upload(service, photo())
    first = (await processor(service, document()).process(200, first_batch))[0]
    decided = await service.confirm_work_decisions(200, first.id, first.version, {0: ("Работа 1С", False)})
    await service.review_draft(200, decided.id, decided.version)
    original = await service.get_draft(200, first.id)

    restarted = DraftService(service.settings)
    await restarted.initialize(recover_interrupted=True)
    try:
        repeat_batch, repeat_page = await upload(restarted, photo(quality=60))
        repeat = (await processor(restarted, document()).process(200, repeat_batch))[0]
        assert repeat.id == original.id and repeat.reused
        assert repeat.content == original.content
        assert repeat.version == repeat.reviewed_version == decided.version
        assert repeat.content.works[0].one_c_name == "Работа 1С"
        assert repeat.content.works[0].is_paid
        assert first_page.path.is_file() and repeat_page.path.is_file() and first_page.sha256 != repeat_page.sha256
        async with restarted.sessions() as session:
            assert await source_hash(session, first.id) == first_page.sha256
            assert (await session.get(DraftPhotoSource, repeat_page.id)).draft_id == first.id
        assert await restarted.list_drafts(300, repeat_batch) == []
        with pytest.raises(PermissionDenied):
            await restarted.reuse_photo_draft(300, repeat_batch, repeat_page.id)
        exact_batch, _ = await upload(restarted, photo(quality=60))
        offline = processor(restarted)
        assert (await offline.process(200, exact_batch))[0].id == first.id
        offline.ocr.recognize.assert_not_called()
        assert (await offline.process(200, repeat_batch))[0].id == first.id
    finally:
        await restarted.close()


async def test_competing_intakes_create_one_order_for_one_frame_and_they_keep_both_files(service):  # noqa: F811
    first_batch, first_page = await upload(service, photo())
    second_batch, second_page = await upload(service, photo(quality=60))
    first, second = await asyncio.gather(
        processor(service, document(article="N21-1311120")).process(200, first_batch),
        processor(service, document(article="N21-131120")).process(200, second_batch),
    )
    assert first[0].id == second[0].id
    assert sum(record.reused for record in (first[0], second[0])) == 1
    assert both_photos_remain(first_page, second_page)


def both_photos_remain(first, second):
    return all(page.path.is_file() for page in (first, second)) and first.sha256 != second.sha256


async def test_changed_article_on_page_is_kept_for_review_and_same_car_does_not_merge(service):  # noqa: F811
    first_batch, first_page = await upload(service, photo())
    first = (await processor(service, document(article="N21-1311120")).process(200, first_batch))[0]
    updated_batch, updated_page = await upload(service, photo(article="N21-1311128"))
    updated = (await processor(service, document(article="N21-1311128")).process(200, updated_batch))[0]
    other_batch, _ = await upload(service, photo("320"))
    other = (await processor(service, document("320", article="N21-1311120")).process(200, other_batch))[0]
    assert len({first.id, updated.id, other.id}) == 3
    assert both_photos_remain(first_page, updated_page)
    assert not same_photo_frame(first_page.path, updated_page.path)
    assert any("работа в строке 1" in note for note in updated.content.uncertainties)
    assert not any("уже знакомый номер" in note for note in other.content.uncertainties)
    with pytest.raises(ReviewError, match="Сверьте отличия"):
        await service.review_draft(200, updated.id, updated.version, enqueue_preview=True, test_save=True)


@pytest.mark.parametrize("printed_work_changed", [False, True])
async def test_missing_ocr_letter_requires_matching_original_pixels(service, printed_work_changed):  # noqa: F811
    before_name, after_name = "Replace radiator", "Replace raiator"
    first_source, second_source = document("813"), document("813")
    first_source.works[0].name, second_source.works[0].name = before_name, after_name
    assert PhotoSignature.from_draft(first_source).possible_ocr_spelling_difference(PhotoSignature.from_draft(second_source))

    before, first_photo = await upload(service, photo("813", work_name=before_name))
    after, second_photo = await upload(service, photo(
        "813", work_name=after_name if printed_work_changed else before_name, optimize=True,
    ))
    first = (await processor(service, first_source).process(200, before))[0]
    second = (await processor(service, second_source).process(200, after))[0]

    assert both_photos_remain(first_photo, second_photo)
    assert same_photo_frame(first_photo.path, second_photo.path, native_pixels=True) is not printed_work_changed
    if printed_work_changed:
        assert first.id != second.id
        assert any("работа в строке 1 (название" in note for note in second.content.uncertainties)
    else:
        assert first.id == second.id and second.content.works[0].name == before_name


async def test_changed_total_shows_both_values_and_preserves_prior_amount(service):  # noqa: F811
    batch, _ = await upload(service, photo())
    first = (await processor(service, document()).process(200, batch))[0]
    total = Decimal("5500")
    changed = document().model_copy(update={"total": total})
    changed.works[0] = changed.works[0].model_copy(update={"price": total, "amount": total})
    later, _ = await upload(service, photo(amount="5500.00"))
    second = (await processor(service, changed).process(200, later))[0]
    assert first.id != second.id
    assert any("сумма 5000 → 5500" in note for note in second.content.uncertainties)
    assert (await service.get_draft(200, first.id)).content.total == 5000


async def test_changed_customer_keeps_its_own_draft_and_requires_review(service):  # noqa: F811
    standard = document().model_copy(update={"source_customer": "DEMO   FLEET"})
    first_batch, _ = await upload(service, photo(customer="Demo Fleet"))
    first = (await processor(service, standard).process(200, first_batch))[0]
    same = standard.model_copy(update={"source_customer": " demo fleet "})
    repeat_batch, _ = await upload(service, photo(customer="Demo Fleet", quality=60))
    assert (await processor(service, same).process(200, repeat_batch))[0].id == first.id

    changed = standard.model_copy(deep=True, update={"source_customer": "второй парк"})
    check_photo_customer(changed)
    changed_batch, _ = await upload(service, photo(customer="Second Fleet"))
    second = (await processor(service, changed).process(200, changed_batch))[0]
    assert second.id != first.id and second.content.source_customer == "второй парк"
    assert any("заказчик «DEMO FLEET» → «второй парк»" in note for note in second.content.uncertainties)
    with pytest.raises(ReviewError, match="подтвердите решение"):
        await service.review_draft(200, second.id, second.version, enqueue_preview=True, test_save=True)


@pytest.mark.parametrize("old_customer", [None, "второй парк"])
async def test_legacy_signature_without_customer_uses_the_retained_photo_reading(service, old_customer):  # noqa: F811
    old = document().model_copy(update={"source_customer": old_customer})
    first_batch, original = await upload(service, photo())
    first = (await processor(service, old).process(200, first_batch))[0]
    async with service.sessions.begin() as session:
        source = await session.get(DraftPhotoSource, original.id)
        source.signature = {key: value for key, value in source.signature.items()
                            if key not in {"source_customer", "alternate_customer"}}

    incoming = document().model_copy(update={"source_customer": "demo fleet"})
    second_batch, _ = await upload(service, photo(customer="Demo Fleet"))
    second = (await processor(service, incoming).process(200, second_batch))[0]
    if old_customer:
        assert second.id != first.id
        assert any("заказчик «второй парк» → «demo fleet»" in note for note in second.content.uncertainties)
    else:
        assert second.id == first.id


async def test_customer_read_only_in_the_crop_retains_its_warning(service):  # noqa: F811
    first_batch, _ = await upload(service, photo())
    first = (await processor(service, document()).process(200, first_batch))[0]
    crop = PhotoHeaderReading(vehicle_line_as_printed=None, plate=None, vin=None, mileage=None, customer="второй парк",
                              uncertain_positions=[])
    cropped = document().model_copy(update={"photo_header_crop": crop})
    check_photo_customer(cropped)
    assert cropped.source_customer is None and any("указан заказчик «второй парк»" in note for note in cropped.uncertainties)
    second_batch, _ = await upload(service, photo(customer="Second Fleet"))
    second = (await processor(service, cropped).process(200, second_batch))[0]
    assert second.id != first.id
    assert any("заказчик не прочитан → «второй парк»" in note for note in second.content.uncertainties)
    assert any("указан заказчик «второй парк»" in note for note in second.content.uncertainties)


@pytest.mark.parametrize("historical", [False, True])
async def test_changes_to_printed_oil_are_visible_on_the_photo_version(service, historical):  # noqa: F811
    printed = MaterialProposal(name="Масло 5W-40", quantity=5, unit="л", source="photo_oil", photo_oil_kind="engine")
    original = document()
    original.works[0].name = "ТО ДВС"
    original.materials = [printed]
    batch, page = await upload(service, photo(article="5W-40 5L"))
    if historical:
        first = await service.save_draft(200, batch, original, [page.id])
        assert first.content.materials[0].source_work == 0
    else:
        first = (await processor(service, original).process(200, batch))[0]
    repeat_batch, _ = await upload(service, photo(article="5W-40 5L", quality=60))
    assert (await processor(service, original).process(200, repeat_batch))[0].id == first.id

    changed = original.model_copy(deep=True)
    changed.materials[0].quantity = Decimal("6")
    changed_batch, _ = await upload(service, photo(article="5W-40 6L"))
    second = (await processor(service, changed).process(200, changed_batch))[0]
    assert second.id != first.id
    assert any("материал 1 (количество 5 → 6)" in note for note in second.content.uncertainties)
    assert (await service.get_draft(200, first.id)).content.materials[0].quantity == 5

    archived = original.model_copy(update={
        "materials": [printed.model_copy(update={"source": "service_oil:engine", "quantity": Decimal("4")})],
        "service_oil_originals": {"engine": [printed.model_copy(update={"source_work": 0})]},
    })
    assert PhotoSignature.from_draft(archived) == PhotoSignature.from_draft(original)


async def test_failed_attachment_rolls_back_state_and_relation(service):  # noqa: F811
    batch, _ = await upload(service, photo())
    first = (await processor(service, document()).process(200, batch))[0]
    another, incoming = await upload(service, photo())
    with patch.object(service, "_audit", side_effect=RuntimeError("transaction aborted")):
        with pytest.raises(RuntimeError, match="aborted"):
            await service.reuse_photo_draft(200, another, incoming.id)
    async with service.sessions() as session:
        assert await session.get(DraftPhotoSource, incoming.id) is None
    assert (await service.list_pages(200, another))[0].state == "received"
    assert incoming.path.is_file()
    assert (await service.reuse_photo_draft(200, another, incoming.id)).id == first.id


@pytest.mark.parametrize("historical", [False, True])
async def test_lost_save_permit_guards_reviewed_identity_across_owners_and_edits(service, historical):  # noqa: F811
    first_batch, first_page = await upload(service, photo())
    if historical:
        first = await service.save_draft(200, first_batch, document("301"), [first_page.id])
    else:
        first = (await processor(service, document("301")).process(200, first_batch))[0]
    corrected = await service.replace_draft(200, first.id, first.version, document())
    other_batch, _ = await upload(service, photo(quality=60), owner=300)
    other = (await processor(service, document()).process(300, other_batch))[0]
    assert other.id != first.id and not other.reused
    assert not other.content.uncertainties
    await service.review_draft(200, first.id, corrected.version, enqueue_preview=True, test_save=True)
    await service.review_draft(300, other.id, other.version, enqueue_preview=True, test_save=True)
    store = FillJobStore(service.sessions)
    running = await store.claim("first-worker")
    assert running.draft_id == first.id and await store.begin(running, "first-worker")
    assert await store.authorize_save(running, "first-worker")
    await store.release("first-worker")
    # A later edit cannot remove the identity of the already attempted write.
    await service.replace_draft(200, first.id, corrected.version, document("102"))
    if historical:
        async with service.sessions.begin() as session:
            await session.execute(delete(PhotoSaveIdentity))
    restarted = FillJobStore(service.sessions)
    assert (await restarted.reserved_for_draft(200, first.id)).state == "uncertain"
    assert await restarted.reserved_for_draft(300, first.id) is None
    next_job = await restarted.claim("other-worker")
    assert next_job.draft_id == other.id and not await restarted.begin(next_job, "other-worker")
    blocked = await restarted.get(300, other.id, other.version, mode="test_save")
    assert blocked.state == "failed" and "Сверьте результат прежнего задания" in blocked.detail
    assert first.id not in blocked.detail and "200" not in blocked.detail
    assert (await restarted.retry(300, other.id, other.version, "after-restart", mode="test_save")).state == "failed"


async def test_attachment_edit_and_enqueue_use_one_draft_and_fence_the_old_version(service):  # noqa: F811
    first_batch, _ = await upload(service, photo())
    first = (await processor(service, document()).process(200, first_batch))[0]
    repeat_batch, _ = await upload(service, photo(quality=60))
    revised = first.content.model_copy(update={"mileage": first.content.mileage + 1})
    edited, queued, reused = await asyncio.gather(
        service.replace_draft(200, first.id, first.version, revised),
        service.review_draft(200, first.id, first.version, enqueue_preview=True, test_save=True),
        processor(service, document()).process(200, repeat_batch),
        return_exceptions=True,
    )
    assert edited.id == reused[0].id == first.id
    assert edited.version == first.version + 1
    current = await service.get_draft(200, first.id)
    assert current.version == edited.version and current.reviewed_version is None
    store = FillJobStore(service.sessions)
    if isinstance(queued, ConflictError):
        assert await store.claim("worker") is None
    else:
        assert queued.id == first.id and queued.version == first.version
        job = await store.claim("worker")
        assert not await store.begin(job, "worker")
        assert not await store.authorize_save(job, "worker")


async def test_photo_write_permit_rolls_back_if_its_identity_cannot_be_saved(service):  # noqa: F811
    batch, _ = await upload(service, photo())
    source = (await processor(service, document()).process(200, batch))[0]
    key = 200, source.id, source.version
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    store = FillJobStore(service.sessions)
    job = await store.claim("worker")
    assert await store.begin(job, "worker")
    with patch("zakaz.fill_jobs._insert", side_effect=RuntimeError("identity not persisted")):
        with pytest.raises(RuntimeError, match="identity not persisted"):
            await store.authorize_save(job, "worker")
    assert not (await store.get(*key, mode="test_save")).commit_started
    assert await store.authorize_save(job, "worker")
    assert await store.finish(job, "worker", "not_sent", "Команда записи не выдавалась")
    assert await store.reserved_for_draft(200, source.id) is None

    next_batch, _ = await upload(service, photo(quality=60), owner=300)
    next_source = (await processor(service, document()).process(300, next_batch))[0]
    await service.review_draft(300, next_source.id, next_source.version, enqueue_preview=True, test_save=True)
    next_job = await store.claim("worker")
    assert next_job.draft_id == next_source.id and await store.begin(next_job, "worker")
    assert await store.authorize_save(next_job, "worker")


async def test_bot_repeated_photo_preserves_existing_1c_receipt_and_does_not_auto_enqueue(
    editing, preview, monkeypatch,  # noqa: F811
):
    controller = editing.controller
    controller.settings.one_c_write_enabled = True
    monkeypatch.setattr(controller, "start_fill_queue", AsyncMock())
    recognized = order("307")
    recognized.draft.source_date = date(2026, 11, 4)
    original_batch = await processed(editing, {901: (photo_bytes(30), "first.jpg")}, [recognized])
    original, = await editing.service.list_drafts(42, original_batch.id)
    (_, receipt), = replies_to(editing, 901)
    store = controller._fill_store()
    initial_job = await store.claim("worker")
    assert await store.begin(initial_job, "worker")
    assert await store.authorize_save(initial_job, "worker")
    await store.release("worker")
    batch = await processed(editing, {902: (photo_bytes(40), "second.jpg")}, [recognized])
    repeat, = await editing.service.list_drafts(42, batch.id)
    assert repeat.id == original.id and repeat.reused
    assert receipt.message_id not in deleted(editing) and not replies_to(editing, 902)
    assert await store.claim("worker") is None
    assert (await store.get(42, original.id, original.version, mode="test_save")).state == "uncertain"
