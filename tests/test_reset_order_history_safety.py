import sqlite3
from contextlib import closing
from datetime import date

import pytest
from test_service import complete_draft, image_bytes, service  # noqa: F401

from tools.reset_order_history import reset_order_history
from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.service import PHOTO_ALREADY_SAVED, ConflictError
from zakaz.storage import FillJobRow, PhotoSaveIdentity


async def queue_photo(draft_service, page, source_number):
    content = complete_draft().model_copy(update={
        "source_number": source_number,
        "source_date": date(2026, 12, 3),
    })
    draft = await draft_service.save_draft(200, page.batch_id, content, [page.id])
    plan = PLAN.dump_python(prepare_fill(draft.content, test_save=True), mode="json")
    await draft_service.review_draft(
        200, draft.id, draft.version, enqueue_preview=True, test_save=True, prepared_plan=plan,
    )
    return draft


async def test_offline_reset_preserves_saved_photo_receipt_and_blocks_another_write(service, tmp_path):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch = await service.create_batch(200)
    original_photo, uncertain_photo, unsaved_photo = (image_bytes(color) for color in ("white", "gray", "black"))
    original_page = await service.add_page(200, batch.id, original_photo, "saved.jpg")
    uncertain_page = await service.add_page(200, batch.id, uncertain_photo, "uncertain.jpg")
    unsaved_page = await service.add_page(200, batch.id, unsaved_photo, "unsaved.jpg")
    number = "26120380059"

    await queue_photo(service, original_page, "806")
    saved = await store.claim("worker")
    assert await store.begin(saved, "worker") and await store.authorize_save(saved, "worker")
    assert await store.finish(saved, "worker", "done", "Записано", saved_number=number)

    await queue_photo(service, uncertain_page, "807")
    uncertain = await store.claim("worker")
    assert await store.begin(uncertain, "worker") and await store.authorize_save(uncertain, "worker")
    assert await store.finish(uncertain, "worker", "uncertain", "Запись не подтверждена")

    await queue_photo(service, unsaved_page, "808")
    unsaved = await store.claim("worker")
    assert await store.begin(unsaved, "worker")
    assert await store.finish(unsaved, "worker", "failed", "Отказ до записи")
    await service.set_batch_state(200, batch.id, "drafts_available")

    async with service.sessions() as session:
        saved_key = (await session.get(FillJobRow, saved.row_id)).save_key
        uncertain_key = (await session.get(FillJobRow, uncertain.row_id)).save_key
    assert saved_key and uncertain_key and saved_key != uncertain_key

    database = (tmp_path / "test.db").as_uri()
    with closing(sqlite3.connect(f"{database}?mode=rw", uri=True)) as connection:
        result = reset_order_history(connection)
        assert result["removed"]["fill_jobs"] == 1
        assert result["removed"]["drafts"] == result["removed"]["pages"] == 1
        assert result["archived_batches"] == 1
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

    assert await store.list_for_owner(200) == []
    assert await service.list_batches(200) == []
    async with service.sessions() as session:
        saved_row = await session.get(FillJobRow, saved.row_id)
        assert (saved_row.save_key, saved_row.saved_number) == (saved_key, number)
        uncertain_row = await session.get(FillJobRow, uncertain.row_id)
        assert (uncertain_row.state, uncertain_row.save_key, uncertain_row.saved_number) == (
            "uncertain", uncertain_key, None,
        )
        assert await session.get(PhotoSaveIdentity, saved.row_id) is not None
        assert await session.get(FillJobRow, unsaved.row_id) is None

    new_batch = await service.create_batch(200)
    repeated = await service.add_page(200, new_batch.id, original_photo, "repeated.jpg")
    retry = await service.add_page(200, new_batch.id, unsaved_photo, "unsaved.jpg")
    receipt = await service.reuse_photo_draft(200, new_batch.id, repeated.id)
    assert receipt is not None and receipt.state == PHOTO_ALREADY_SAVED
    duplicate = await store.get(200, receipt.id, receipt.version, mode="test_save")
    assert duplicate.state == "duplicate" and number in duplicate.detail
    assert not duplicate.commit_started and duplicate.saved_number is None
    with pytest.raises(ConflictError):
        await service.review_draft(200, receipt.id, receipt.version, enqueue_preview=True, test_save=True)
    assert await store.claim("next-worker") is None

    assert await service.reuse_photo_draft(200, new_batch.id, retry.id) is None


@pytest.mark.parametrize("running", [False, True], ids=["queued", "running-after-permit"])
async def test_offline_reset_refuses_an_active_queue_without_changes(service, tmp_path, running):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch = await service.create_batch(200)
    page = await service.add_page(200, batch.id, image_bytes(), "order.jpg")
    draft = await queue_photo(service, page, "806")
    await service.set_batch_state(200, batch.id, "drafts_available")
    if running:
        job = await store.claim("worker")
        assert await store.begin(job, "worker") and await store.authorize_save(job, "worker")

    database = (tmp_path / "test.db").as_uri()
    with closing(sqlite3.connect(f"{database}?mode=rw", uri=True)) as connection:
        before = list(connection.iterdump())
        with pytest.raises(RuntimeError, match="Order history is busy: 1 active jobs"):
            reset_order_history(connection)
        assert not connection.in_transaction
        assert list(connection.iterdump()) == before

    unchanged = await store.get(200, draft.id, draft.version, mode="test_save")
    assert unchanged.state == ("running" if running else "queued")
    assert unchanged.commit_started is running
