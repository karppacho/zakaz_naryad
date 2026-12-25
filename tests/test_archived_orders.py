from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import update
from test_service import complete_draft, image_bytes, service  # noqa: F401

from zakaz.batch_delivery import BatchDelivery
from zakaz.service import PermissionDenied
from zakaz.storage import Batch, BatchDeliveryRow, DraftRow


async def test_archived_batch_closes_old_actions_and_accepts_same_photo_in_new_batch(service):  # noqa: F811
    old_batch = await service.create_batch(200)
    page = await service.add_page(200, old_batch.id, image_bytes(), telegram_message=(200, 1))
    old = await service.save_draft(200, old_batch.id, complete_draft(), [page.id])
    old = await service.confirm_work_decisions(200, old.id, old.version, {0: ("Ремонт рейки", True)})
    other_batch = await service.create_batch(300)
    async with service.sessions.begin() as session:
        await session.execute(update(Batch).where(Batch.id == old_batch.id).values(state="archived"))

    assert not await service.list_batches(200)
    assert await service.list_batches(300) == [other_batch]
    for action, args in (
        (service.get_batch, (old_batch.id,)),
        (service.set_batch_state, (old_batch.id, "processing")),
        (service.list_pages, (old_batch.id,)),
        (service.list_drafts, (old_batch.id,)),
        (service.set_page_state, (page.id, "processing")),
        (service.page_messages, (old_batch.id,)),
        (service.add_page, (old_batch.id, image_bytes())),
        (service.save_draft, (old_batch.id, complete_draft(), [page.id])),
    ):
        with pytest.raises(PermissionDenied):
            await action(200, *args)
    for action, args in (
        (service.get_draft, (old.id,)),
        (service.audit_events, (old.id,)),
        (service.replace_draft, (old.id, old.version, old.content)),
        (service.review_draft, (old.id, old.version)),
    ):
        with pytest.raises(ValueError, match="Черновик не найден"):
            await action(200, *args)
    assert await service.draft_photo_message(200, old.id) is None

    await service.remove_worker(100, 200)
    await service.add_worker(100, 200)
    new_batch = await service.create_batch(200)
    new_page = await service.add_page(200, new_batch.id, image_bytes())
    assert new_page.id != page.id and new_page.sha256 == page.sha256 and not new_page.duplicate
    new = await service.save_draft(200, new_batch.id, complete_draft(), [new_page.id])
    assert (await service.get_draft(200, new.id)).id == new.id
    assert new.content.works[0].one_c_name == "Ремонт рейки"
    await service.confirm_work_decisions(200, new.id, new.version, {0: ("Замена рулевой рейки", False)})

    async with service.sessions() as session:
        assert (await session.get(Batch, old_batch.id)).state == "archived"
        preserved = await session.get(DraftRow, old.id)
        assert preserved.version == old.version
        assert preserved.content == old.content.model_dump(mode="json")


async def test_archived_batch_delivery_does_not_restore_show_or_recreate_cursor(service):  # noqa: F811
    batch = await service.create_batch(200)
    page = await service.add_page(200, batch.id, image_bytes())
    await service.add_page(200, batch.id, image_bytes("blue"))
    record = await service.save_draft(200, batch.id, complete_draft(), [page.id])
    await service.set_batch_state(200, batch.id, "drafts_available", sequential=True)
    async with service.sessions.begin() as session:
        await session.execute(update(Batch).where(Batch.id == batch.id).values(state="archived"))
    controller = SimpleNamespace(service=service, settings=SimpleNamespace(auto_submit=False), tasks={},
                                 fill_preview_available=False, test_save_available=False, _show_draft=AsyncMock())
    delivery = BatchDelivery(controller)
    await delivery.restore(None)
    controller._show_draft.assert_not_awaited()
    assert not await delivery.show(None, 200, batch.id)
    await delivery.after_submission(None, 200, record)
    controller._show_draft.assert_not_awaited()
    async with service.sessions() as session:
        assert await session.get(BatchDeliveryRow, batch.id) is None
