import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from test_service import service, stored_draft  # noqa: F401

from zakaz.fill_jobs import FillJobStore
from zakaz.service import ConflictError, PermissionDenied
from zakaz.storage import Batch, FillJobRow, FillQueueArchive


async def test_clear_archives_results_cancels_waiting_and_keeps_running(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, result = await stored_draft(service)
    await store.enqueue(200, result.id, 1)
    completed = await store.claim("worker")
    assert await store.begin(completed, "worker")
    assert await store.finish(completed, "worker", "failed", "Проверить форму")
    _, _, active = await stored_draft(service)
    await store.enqueue(200, active.id, 1)
    running = await store.claim("worker")
    assert await store.begin(running, "worker")
    _, _, pending = await stored_draft(service)
    original = await store.enqueue(200, pending.id, 1)
    snap = await store.preview_clear(200)
    assert (snap.finished, snap.queued, snap.active, snap.uncertain) == (1, 1, 1, 0)
    assert await store.clear_queue(200, snap.token) == snap
    assert [j.state for j in await store.list_for_owner(200)] == ["running"]
    assert (await store.get(200, result.id, 1)).detail == "Проверить форму"
    assert (await store.get(200, pending.id, 1)).state == "cancelled"
    async with service.sessions() as session:
        history = (await session.scalars(select(FillQueueArchive))).all()
        assert {(x.job_id, x.attempt, x.prior_state, x.owner_id) for x in history} == {
            (original.row_id, 1, "queued", 200), (completed.row_id, 1, "failed", 200),
        }
    assert (await store.enqueue(200, pending.id, 1)).state == "cancelled"
    assert await store.finish(running, "worker", "done", "Готово")
    assert await store.claim("worker") is None
    retried = await store.retry(200, result.id, 1, "new-confirmed-request")
    assert (retried.attempt, retried.state) == (2, "queued")
    assert {j.draft_id for j in await store.list_for_owner(200)} == {result.id, active.id}
    with pytest.raises(ConflictError):
        await store.clear_queue(200, snap.token)


async def test_stale_clear_is_atomic_and_cannot_touch_another_worker(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    await service.add_worker(100, 201)
    _, _, mine = await stored_draft(service)
    _, _, colleague = await stored_draft(service, owner=201)
    await store.enqueue(200, mine.id, 1)
    await store.enqueue(201, colleague.id, 1)
    snap = await store.preview_clear(200)
    with pytest.raises(ConflictError):
        await store.clear_queue(201, snap.token)
    with pytest.raises(PermissionDenied):
        await store.clear_queue(100, snap.token)
    _, _, late = await stored_draft(service)
    await store.enqueue(200, late.id, 1)
    with pytest.raises(ConflictError):
        await store.clear_queue(200, snap.token)
    assert len(await store.list_for_owner(200)) == 2
    current = await store.preview_clear(200)
    outcomes = await asyncio.gather(store.clear_queue(200, current.token), store.clear_queue(200, current.token),
                                    return_exceptions=True)
    assert outcomes.count(current) == 1 and sum(isinstance(o, ConflictError) for o in outcomes) == 1
    assert not await store.list_for_owner(200)
    assert [j.state for j in await store.list_for_owner(201)] == ["queued"]


async def test_clearing_uncertain_preserves_save_key_number_and_duplicate_protection(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    await service.review_draft(200, draft.id, 1, enqueue_preview=True, test_save=True)
    job = await store.claim("worker")
    assert await store.begin(job, "worker") and await store.authorize_save(job, "worker")
    assert await store.finish(job, "worker", "uncertain", "Нужна сверка")
    async with service.sessions() as session:
        save_key = (await session.get(FillJobRow, job.row_id)).save_key
    snapshot = await store.preview_clear(200)
    assert (snapshot.finished, snapshot.uncertain) == (1, 1)
    await store.clear_queue(200, snapshot.token)
    assert not await store.list_for_owner(200)
    uncertain = await store.get(200, draft.id, 1)
    assert (uncertain.state, uncertain.commit_started) == ("uncertain", True)
    saved = await store.confirm(200, draft.id, 1, "journal", mode="test_save", saved_number="000276")
    assert saved.saved_number is None and saved.save_evidence.candidate_number == "000276"
    assert not await store.list_for_owner(200)
    async with service.sessions() as session:
        stored = await session.get(FillJobRow, job.row_id)
        assert stored.save_key == save_key and stored.saved_number is None
        assert stored.save_evidence["candidate_number"] == "000276"
    _, _, duplicate = await stored_draft(service)
    await service.review_draft(200, duplicate.id, 1, enqueue_preview=True, test_save=True)
    assert (await store.get(200, duplicate.id, 1)).state == "failed"


async def test_batch_archive_hides_receipt_but_preserves_cross_owner_duplicate_protection(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch, _, draft = await stored_draft(service)
    waiting_batch, _, waiting = await stored_draft(service)
    key = (200, draft.id, draft.version)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker") and await store.authorize_save(claimed, "worker")
    assert await store.finish(claimed, "worker", "done", "Записано", saved_number="000276")
    saved = await store.retry(*key, "old-retry", mode="test_save")
    assert saved.saved_number == "000276"
    await store.enqueue(200, waiting.id, waiting.version)
    assert [job.row_id for job in await store.pending_notices()] == [saved.row_id]

    async with service.sessions.begin() as session:
        (await session.get(Batch, batch.id)).state = "archived"
        (await session.get(Batch, waiting_batch.id)).state = "archived"

    assert await store.get(*key, mode="test_save") is None
    assert await store.list_for_owner(200) == []
    assert await store.pending_notices() == []
    assert await store.claim("worker") is None
    snapshot = await store.preview_clear(200)
    assert (snapshot.queued, snapshot.finished, snapshot.active) == (0, 0, 0)
    with pytest.raises(PermissionDenied):
        await store.enqueue(*key)
    with pytest.raises(PermissionDenied):
        await store.retry(*key, "old-retry", mode="test_save")
    with pytest.raises(PermissionDenied):
        await store.confirm(*key, "old-confirm", mode="test_save", saved_number="000277")

    await service.add_worker(100, 201)
    _, _, duplicate = await stored_draft(service, owner=201)
    await service.review_draft(201, duplicate.id, duplicate.version, enqueue_preview=True, test_save=True)
    blocked = await store.get(201, duplicate.id, duplicate.version, mode="test_save")
    assert blocked.state == "failed" and "уже передавался" in blocked.detail
    async with service.sessions() as session:
        original = await session.get(FillJobRow, saved.row_id)
        assert original.save_key and original.saved_number == "000276"


@pytest.mark.parametrize("begun", [False, True])
async def test_archived_batch_refuses_worker_claim_and_write_permit(service, begun):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch, _, draft = await stored_draft(service)
    await service.review_draft(200, draft.id, draft.version, enqueue_preview=True, test_save=True)
    claimed = await store.claim("worker")
    if begun:
        assert await store.begin(claimed, "worker")
    async with service.sessions.begin() as session:
        (await session.get(Batch, batch.id)).state = "archived"
    if begun:
        assert not await store.authorize_save(claimed, "worker")
    else:
        assert not await store.begin(claimed, "worker")
    async with service.sessions() as session:
        assert (await session.get(FillJobRow, claimed.row_id)).save_key is None


async def test_interrupted_clear_rolls_back_every_archive_and_cancellation(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    for _ in range(2):
        _, _, draft = await stored_draft(service)
        await store.enqueue(200, draft.id, 1)
    snapshot = await store.preview_clear(200)
    async with service.sessions.begin() as session:
        await session.execute(text("""
            CREATE TRIGGER interrupt_test_archive BEFORE INSERT ON fill_queue_archive
            WHEN NEW.job_id = (SELECT MAX(id) FROM fill_jobs)
            BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END
        """))
    with pytest.raises(IntegrityError):
        await store.clear_queue(200, snapshot.token)
    assert await store.preview_clear(200) == snapshot
    assert [j.state for j in await store.list_for_owner(200)] == ["queued", "queued"]
    async with service.sessions() as session:
        assert not list(await session.scalars(select(FillQueueArchive)))
