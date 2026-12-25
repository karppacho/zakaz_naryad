"""Durability, fencing and owner isolation for the 1C preview queue."""

import asyncio
from dataclasses import replace
from datetime import date, timedelta
from unittest.mock import patch

import pytest
from sqlalchemy import update
from test_service import add_plate_cards, complete_draft, image_bytes, service, stored_draft  # noqa: F401
from test_supplier_pdf import supplier_order_bytes

from zakaz.fill_jobs import INTERRUPTED, FillJobStore
from zakaz.fleet_store import HistoryStore
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError
from zakaz.service import ConflictError, PermissionDenied, ReviewError, utcnow
from zakaz.storage import Batch, DraftRow, FillJobRow, PhotoSaveIdentity


@pytest.mark.parametrize("stage", ["retry", "begin", "permit"])
async def test_old_grouped_mileage_cannot_reach_write_with_a_frozen_plan(service, stage):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, record = await stored_draft(service, content=complete_draft().model_copy(update={
        "mileage": 78, "source_date": date(2026, 12, 12),
    }))
    key = (200, record.id, record.version)
    plan = PLAN.dump_python(prepare_fill(record.content, test_save=True), mode="json")
    await service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=plan)
    job = await store.claim("worker")
    if stage != "begin":
        assert await store.begin(job, "worker")
        if stage == "retry":
            assert await store.finish(job, "worker", "failed", "До записи")
    async with service.sessions.begin() as session:
        row = await session.get(DraftRow, record.id)
        basis = {"date": "2026-12-09", "mileage": 76469, "order_number": "old"}
        row.content = {**row.content, "photo_mileage_basis": basis, "photo_mileage_confirmation": {
            "plate": record.content.plate, "vin": record.content.vin, "source_date": "2026-12-12",
            "mileage": 78, "reason": "469", "basis": basis,
        }}
    if stage == "retry":
        with pytest.raises(OneCReadError, match="пробег"):
            await store.retry(*key, "old-card", mode="test_save")
    elif stage == "begin":
        assert not await store.begin(job, "worker")
    else:
        assert not await store.authorize_save(job, "worker")
    current = await store.get(*key)
    assert not current.commit_started and current.state != "queued"


@pytest.mark.parametrize(("state", "reserved", "can_replace"), [
    ("queued", False, True), ("failed", False, True), ("running", False, False),
    ("uncertain", True, False), ("done", True, False), ("failed", True, False),
])
async def test_old_pdf_plan_requires_fresh_approval_and_never_duplicates_a_save(
        service, state, reserved, can_replace):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch = await service.create_batch(200)
    page = await service.add_page(200, batch.id, supplier_order_bytes(), "заказ.pdf")
    draft = complete_draft()
    draft.ocr_engine, draft.source_contractor = "pdf:demo_service", 'ООО "УК ДЕМОСЕРВИС"'
    record = await service.save_draft(200, batch.id, draft, [page.id])
    key = (200, record.id, record.version)
    plan = PLAN.dump_python(prepare_fill(record.content, test_save=True), mode="json")
    old = {**plan, "payable_total": "5000"}
    with pytest.raises(OneCReadError):
        await service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=old)
    assert await store.get(*key) is None
    await service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=plan)
    original = await store.get(*key)
    async with service.sessions.begin() as session:
        await session.execute(update(FillJobRow).where(FillJobRow.id == original.row_id).values(
            state=state, prepared_plan=old, save_key="photo:historical-save" if reserved else None))
    if state == "failed" and not reserved:
        with pytest.raises(OneCReadError):
            await store.retry(*key, "old-button", mode="test_save")
    await asyncio.gather(*(service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=plan)
                           for _ in range(2)))
    job = await store.get(*key)
    assert (job.row_id, job.commit_started) == (original.row_id, reserved)
    assert (job.state, job.prepared_plan) == (("queued", plan) if can_replace else (state, old))
    assert job.attempt == (2 if can_replace and state == "failed" else 1)
    assert await store.list_for_owner(200) == [job]


async def test_review_and_enqueue_are_one_idempotent_transaction(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, record = await stored_draft(service)
    key = (200, record.id, record.version)
    with patch.object(service, "_audit", side_effect=RuntimeError("interrupted")):
        with pytest.raises(RuntimeError, match="interrupted"):
            await service.review_draft(*key, enqueue_preview=True)
    assert await store.get(*key) is None
    assert (await service.get_draft(200, record.id)).reviewed_version is None

    await asyncio.gather(*(service.review_draft(*key, enqueue_preview=True) for _ in range(4)))
    jobs = await asyncio.gather(*(store.enqueue(*key) for _ in range(4)))
    assert len(set(jobs)) == 1
    assert await store.list_for_owner(200) == [jobs[0]]
    events = await service.audit_events(200, record.id)
    assert sum(event["action"] == "draft_reviewed_locally" for event in events) == 1


async def test_review_outside_fill_profile_keeps_mark_without_queueing(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, own = await stored_draft(service)
    reviewed = await service.review_draft(300, own.id, 1, enqueue_preview=True)
    assert reviewed.reviewed_version == 1
    assert not await store.list_for_owner(200)
    assert not await store.list_for_owner(300)
    with pytest.raises(PermissionDenied):
        await store.enqueue(300, own.id, 1)
    with pytest.raises(ConflictError):
        await store.enqueue(200, own.id, 2)
    supplier = complete_draft()
    supplier.source_contractor = "Внешний подрядчик"
    _, _, external = await stored_draft(service, content=supplier)
    reviewed = await service.review_draft(200, external.id, 1, enqueue_preview=True)
    assert reviewed.reviewed_version == 1
    assert await store.get(200, external.id, 1) is None
    with pytest.raises(OneCReadError):
        await store.enqueue(200, external.id, 1)
    # The owner's later review still queues a version already marked by a colleague.
    await service.review_draft(200, own.id, 1, enqueue_preview=True)
    assert (await store.get(200, own.id, 1)).state == "queued"
    assert await store.get(300, own.id, 1) is None


async def test_fifo_single_active_browser_and_safe_wait(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, first = await stored_draft(service)
    _, _, second = await stored_draft(service, owner=300)
    orig = await store.enqueue(200, first.id, 1)
    await store.enqueue(300, second.id, 1)
    claims = await asyncio.gather(*(store.claim(str(n)) for n in range(6)))
    (worker, job), = [(str(n), job) for n, job in enumerate(claims) if job]
    assert job.draft_id == orig.draft_id
    assert await store.renew(job, worker)
    assert not await store.renew(job, "stranger")
    assert await store.begin(job, worker)
    assert await store.claim("stranger") is None
    assert await store.finish(job, worker, "queued", "Закройте предыдущую форму")
    new = await store.claim(worker)
    assert (new.draft_id, new.detail) == (first.id, "Закройте предыдущую форму")
    assert new.claim_token != job.claim_token
    assert not await store.begin(job, worker)
    assert await store.begin(new, worker)
    assert await store.finish(new, worker, "done", "Форма готова")
    assert (await store.claim("second")).draft_id == second.id
    assert (await store.enqueue(200, first.id, 1)).state == "done"
    assert [j.detail for j in await store.pending_notices()] == ["Форма готова"]


@pytest.mark.parametrize("graceful", [True, False])
@pytest.mark.parametrize("begun", [True, False])
async def test_restart_before_and_after_the_browser_boundary(service, begun, graceful):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await store.enqueue(*key)
    job = await store.claim("old")
    if begun:
        assert await store.begin(job, "old")
    if graceful:
        await store.release("old")
    else:
        async with service.sessions.begin() as session:
            await session.execute(update(FillJobRow).values(lease_until=utcnow() - timedelta(seconds=1)))
        assert not await store.renew(job, "old")
        assert not await store.finish(job, "old", "done", "late completion")
    rebooted = FillJobStore(service.sessions)
    next_job = await rebooted.claim("new")
    if begun:
        assert next_job is None
        current = await rebooted.get(*key)
        assert (current.state, current.detail) == ("uncertain", INTERRUPTED)
        assert await rebooted.pending_notices() == [current]
    else:
        assert next_job.draft_id == draft.id
        assert next_job.claim_token != job.claim_token
        assert not await store.begin(job, "old")
        assert not await rebooted.pending_notices()


async def test_recovery_commands_are_durable_and_attempt_scoped(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await store.enqueue(*key)
    with pytest.raises(ConflictError):
        await store.confirm(*key, "premature")
    job = await store.claim("worker")
    assert await store.begin(job, "worker")
    assert await store.finish(job, "worker", "uncertain", "Сверьте форму")
    old_notice, = await store.pending_notices()
    with pytest.raises(ConflictError):
        await store.confirm(*key, "premature")
    assert (await store.confirm(*key, "check-1")).state == "done"
    assert not await store.pending_notices()
    attempts = await asyncio.gather(*(store.retry(*key, "retry-1") for _ in range(4)))
    assert all((job.state, job.attempt) == ("queued", 2) for job in attempts)
    # A command received in the queue cannot trigger a new attempt on later replay.
    assert (await store.retry(*key, "duplicate-in-queue")).state == "queued"
    job = await store.claim("worker")
    assert await store.begin(job, "worker")
    assert await store.finish(job, "worker", "uncertain", "Повторная сверка")
    restarted = FillJobStore(service.sessions)
    assert (await restarted.retry(*key, "retry-1")).state == "uncertain"
    assert (await restarted.retry(*key, "duplicate-in-queue")).state == "uncertain"
    assert (await restarted.confirm(*key, "check-1")).state == "uncertain"
    assert not await restarted.notified(old_notice)
    current, = await restarted.pending_notices()
    assert current.attempt == 2 and await restarted.notified(current)
    assert not await restarted.pending_notices()
    with pytest.raises(PermissionDenied):
        await restarted.confirm(300, draft.id, 1, "other")
    assert (await restarted.confirm(*key, "check-2")).state == "done"


@pytest.mark.parametrize("action", ["retry", "confirm"])
async def test_command_before_job_cannot_act_after_it_is_created(service, action):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    with pytest.raises(ValueError, match="не найдена"):
        await getattr(store, action)(*key, "earlier")
    await store.enqueue(*key)
    job = await store.claim("worker")
    assert await store.begin(job, "worker")
    assert await store.finish(job, "worker", "uncertain", "Сверьте форму")
    restarted = FillJobStore(service.sessions)
    with pytest.raises(ValueError, match="не найдена"):
        await getattr(restarted, action)(*key, "earlier")
    result = await restarted.get(*key)
    assert (result.attempt, result.state) == (1, "uncertain")


async def test_historical_confirmation_and_notice_pagination(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    for version in (1, 2, 3):
        if version > 1:
            draft.content.mileage += 1
            draft = await service.replace_draft(200, draft.id, version - 1, draft.content)
        await store.enqueue(200, draft.id, version)
        job = await store.claim("worker")
        assert await store.begin(job, "worker")
        assert await store.finish(job, "worker", "uncertain", "Сверьте форму")
    one, two = await store.pending_notices(2)
    three, = await store.pending_notices(2, after_id=two.row_id)
    assert [one.version, two.version, three.version] == [1, 2, 3]
    assert one.row_id < two.row_id < three.row_id
    assert not await store.pending_notices(after_id=three.row_id)
    with pytest.raises(ConflictError):
        await store.retry(200, draft.id, 1, "stale")
    with pytest.raises(PermissionDenied):
        await store.confirm(300, draft.id, 1, "not owner")
    assert (await store.confirm(200, draft.id, 1, "verified in browser")).state == "done"
    assert await store.pending_notices() == [two, three]


@pytest.mark.parametrize("change", ["revoked", "edited"])
async def test_begin_rejects_changed_access_or_version_and_releases_slot(service, change):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await store.enqueue(*key)
    job = await store.claim("worker")
    if change == "revoked":
        await service.remove_worker(100, 200)
    else:
        draft.content.mileage += 1
        await service.replace_draft(*key, draft.content)
    assert not await store.begin(job, "worker")
    notice, = await store.pending_notices()
    assert notice.state == "failed"
    assert await store.claim("another") is None
    if change == "revoked":
        assert await store.get(*key) is None
        assert not await store.list_for_owner(200)
    with pytest.raises((PermissionDenied, ConflictError)):
        await store.retry(*key, "late request")


async def test_explicit_review_preserves_preview_and_receipt_mode(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, draft.version)
    await store.enqueue(*key)
    assert (await store.retry(*key, "historical")).mode == "preview"
    await service.review_draft(300, draft.id, draft.version, enqueue_preview=True, test_save=True)
    assert await store.get(*key, mode="test_save") is None
    await asyncio.gather(*(service.review_draft(*key, enqueue_preview=True, test_save=True) for _ in range(3)))
    assert (await store.get(*key)).mode == "test_save"
    assert (await store.retry(*key, "historical")).mode == "preview"
    assert len(await store.list_for_owner(200)) == 2
    preview = await store.claim("w")
    assert preview.mode == "preview" and await store.begin(preview, "w")
    assert not await store.authorize_save(preview, "w")
    assert await store.finish(preview, "w", "done", "preview complete")
    saving = await store.claim("w")
    assert saving.mode == "test_save" and await store.begin(saving, "w")
    assert await store.authorize_save(saving, "w")
    assert await store.finish(saving, "w", "done", "written", saved_number="T-001")
    preview_notice, saving_notice = await store.pending_notices()
    assert await store.notified(preview_notice)
    assert await store.pending_notices() == [saving_notice]
    saved = await store.retry(*key, "again")
    assert (saved.state, saved.saved_number, saved.attempt) == ("done", "T-001", 1)
    assert (await store.enqueue(*key)).mode == "preview"


async def test_held_correction_takes_claim_priority_without_blocking_other_drafts_while_waiting(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    _, _, duplicate = await stored_draft(service, owner=300)
    queue_batch = await service.create_batch(300)
    queue_page = await service.add_page(300, queue_batch.id, image_bytes("blue"), "other.jpg")
    unrelated = await service.save_draft(300, queue_batch.id, complete_draft(), [queue_page.id])
    plan = prepare_fill(draft.content, test_save=True)
    payload = PLAN.dump_python(plan, mode="json")
    await service.review_draft(200, draft.id, draft.version, enqueue_preview=True, test_save=True, prepared_plan=payload)
    original = await store.claim("original")
    assert await store.begin(original, "original")
    evidence = SaveEvidence(plan.header.mileage, mileage_rejected=True, one_c_mileage=plan.header.mileage + 1,
                            held_form_token="test-held-form")
    assert await store.finish(original, "original", "mileage_held_before_click", "Введите пробег", evidence=evidence)
    await store.bind_mileage_question(original, 2001)
    assert await FillJobStore(service.sessions).blocks_fleet_sync()
    await service.review_draft(300, duplicate.id, duplicate.version, enqueue_preview=True, test_save=True)
    blocked = await store.get(300, duplicate.id, duplicate.version, mode="test_save")
    assert blocked.state == "failed" and not blocked.may_retry_save
    await store.enqueue(300, unrelated.id, unrelated.version)

    unrelated_claim = await store.claim("before_reply")
    assert unrelated_claim.draft_id == unrelated.id
    assert await store.finish(unrelated_claim, "before_reply", "queued", "Ожидает браузер")
    resumed = await store.resume_with_mileage(200, 2001, plan.header.mileage + 1)
    assert resumed.draft_id == draft.id and resumed.held_form_token == evidence.held_form_token
    resumed_claim = await store.claim("after_restart")
    assert resumed_claim.row_id == resumed.row_id
    assert await store.begin(resumed_claim, "after_restart")
    assert await store.finish(resumed_claim, "after_restart", "uncertain", "Форма больше не доступна")
    assert (await store.retry(300, duplicate.id, duplicate.version, "duplicate-while-lost")).state == "failed"
    assert (await store.claim("next")).draft_id == unrelated.id


@pytest.mark.parametrize("resolution", ["cleared", "edited", "answered"])
async def test_only_current_unanswered_mileage_questions_hold_fleet_sync(service, resolution):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    plan = prepare_fill(draft.content, test_save=True)
    payload = PLAN.dump_python(plan, mode="json")
    await service.review_draft(200, draft.id, draft.version, enqueue_preview=True, test_save=True, prepared_plan=payload)
    assert await store.blocks_fleet_sync()
    job = await store.claim("worker")
    assert await store.blocks_fleet_sync()
    assert await store.begin(job, "worker")
    assert await store.blocks_fleet_sync()
    evidence = SaveEvidence(plan.header.mileage, mileage_rejected=True, one_c_mileage=plan.header.mileage + 1)
    assert await store.finish(job, "worker", "failed", "Введите пробег", evidence=evidence)
    assert await store.blocks_fleet_sync()  # Active before the question is delivered, too.
    assert not await store.blocks_fleet_sync(include_mileage_wait=False)
    assert await store.bind_mileage_question(job, 2001)

    if resolution == "cleared":
        await store.clear_queue(200, (await store.preview_clear(200)).token)
    elif resolution == "edited":
        await service.replace_draft(200, draft.id, draft.version, draft.content.model_copy(
            update={"mileage": evidence.one_c_mileage},
        ))
    else:
        resumed = await store.resume_with_mileage(200, 2001, evidence.one_c_mileage)
        assert await store.blocks_fleet_sync()
        next_job = await store.claim("worker")
        assert next_job.row_id == resumed.row_id and await store.begin(next_job, "worker")
        assert await store.authorize_save(next_job, "worker")
        assert await store.finish(next_job, "worker", "done", "Записано", saved_number="T-001")

    assert not await FillJobStore(service.sessions).blocks_fleet_sync()


@pytest.mark.parametrize("graceful", [False, True])
@pytest.mark.parametrize("permit", [False, True])
async def test_save_crash_recovery_depends_on_committed_permission(service, graceful, permit):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await store.claim("w")
    assert not await store.authorize_save(job, "w")
    assert await store.begin(job, "w")
    if permit:
        granted = await asyncio.gather(*(store.authorize_save(job, "w") for _ in range(4)))
        assert granted.count(True) == 1
    if graceful:
        await store.release("w")
    else:
        async with service.sessions.begin() as session:
            await session.execute(update(FillJobRow).values(lease_until=utcnow() - timedelta(seconds=1)))
    restarted = FillJobStore(service.sessions)
    assert not await restarted.authorize_save(job, "w")
    next_job = await restarted.claim("next")
    if not permit:
        assert next_job.claim_token != job.claim_token
        assert await restarted.begin(next_job, "next") and await restarted.authorize_save(next_job, "next")
        return
    assert next_job is None
    status = await restarted.retry(*key, "late")
    assert (status.state, status.commit_started, status.saved_number) == ("uncertain", True, None)
    for number in [None, "00000", "файл", "1\n2"]:
        with pytest.raises(ValueError, match="номер"):
            await restarted.confirm(*key, str(number), saved_number=number)
    with pytest.raises(PermissionDenied):
        await restarted.confirm(300, draft.id, 1, "another owner", saved_number="T-001")
    resolved = await restarted.confirm(*key, "checked", saved_number="T-001")
    assert (resolved.state, resolved.saved_number, resolved.commit_started) == ("uncertain", None, True)
    assert resolved.save_evidence.candidate_number == "T-001"
    corrected = await restarted.confirm(*key, "different", saved_number="T-002")
    assert corrected.save_evidence.candidate_number == "T-002" and not corrected.saved_order
    assert await restarted.claim("any") is None


@pytest.mark.parametrize("confirmed", [False, True])
async def test_older_order_checkpoint_survives_restart_without_consuming_new_save_permit(service, confirmed):  # noqa: F811
    from zakaz.one_c_fill_evidence import SaveEvidence

    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await store.claim("before-restart")
    assert await store.begin(job, "before-restart")
    number = "26120380053"
    pending = SaveEvidence(7000, closing_order_number=number)
    closed = SaveEvidence(7000, closed_order_number=number)
    assert not await store.record_save_evidence(job, "before-restart", closed, None)
    assert await store.record_save_evidence(job, "before-restart", pending, None)
    assert not await store.record_save_evidence(job, "before-restart", pending, None)
    if confirmed:
        assert await store.record_save_evidence(job, "before-restart", closed, None)
    await store.release("before-restart")
    restarted = FillJobStore(service.sessions)
    if not confirmed:
        status = await restarted.get(*key)
        assert status.state == "failed" and status.save_evidence == pending and await restarted.notice_pending(status)
        assert await restarted.claim("no-click") is None
        _, _, another = await stored_draft(service)
        await service.review_draft(200, another.id, 1, enqueue_preview=True, test_save=True)
        other_job = await restarted.claim("another-draft")
        assert other_job.draft_id == another.id and await restarted.begin(other_job, "another-draft")
        assert not await restarted.record_save_evidence(other_job, "another-draft", pending, None)
        assert await restarted.finish(other_job, "another-draft", "failed", "duplicate old order")
        await restarted.retry(*key, "check-old-again")
    next_job = await restarted.claim("after-restart")
    assert next_job.save_evidence == (closed if confirmed else pending)
    assert next_job.saved_number is None and not next_job.commit_started
    assert await restarted.begin(next_job, "after-restart")
    assert not await restarted.record_save_evidence(job, "before-restart", closed, None)
    assert not await restarted.record_save_evidence(next_job, "after-restart", pending, None)


async def test_only_owning_worker_can_release_proven_unsent_save(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await store.claim("worker")
    assert await store.begin(job, "worker") and await store.authorize_save(job, "worker")
    assert not await store.finish(job, "other-worker", "not_sent", "not dispatched")
    assert (await store.get(*key)).commit_started
    assert await store.finish(job, "worker", "not_sent", "not dispatched")
    result = await store.get(*key)
    assert result.state == "failed" and not result.commit_started and result.saved_number is None
    assert (await store.retry(*key, "try-again")).state == "queued"
    next_job = await store.claim("worker")
    assert await store.begin(next_job, "worker") and await store.authorize_save(next_job, "worker")
    reason = "Браузер не подтвердил доставку события на кнопку записи."
    assert await store.finish(next_job, "worker", "uncertain", reason)
    result = await store.get(*key)
    assert result.state == "uncertain" and result.commit_started and result.detail == reason
    assert (await store.retry(*key, "again")).state == "uncertain"


@pytest.mark.parametrize("conflict", ["smaller_reported_value", "record_identity", "reported_number", "expired_lease"])
async def test_conflicting_native_rejection_does_not_release_the_save_key(service, conflict):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    plan = prepare_fill(draft.content, test_save=True)
    mileage = plan.header.mileage
    await service.review_draft(*key, enqueue_preview=True, test_save=True,
                               prepared_plan=PLAN.dump_python(plan, mode="json"))
    job = await store.claim("worker")
    assert await store.begin(job, "worker")
    before = SaveEvidence(mileage, before_click_mileage=mileage, before_click_document_date="10.12.2026 12:00:00",
                          before_click_status="Ремонт завершён")
    assert await store.authorize_save(job, "worker", evidence=before)
    minimum = mileage - 1 if conflict == "smaller_reported_value" else mileage + 1
    rejected = replace(before, mileage_rejected=True, one_c_mileage=minimum, failure_stage="native_response",
                       issue="native_mileage_rejected", window_text="1С отклонила пробег")
    number = "26120380053" if conflict == "record_identity" else None
    if number is not None:
        assert await store.record_save_evidence(job, "worker", replace(before, document_date="10.12.2026"), number)
    if conflict == "expired_lease":
        async with service.sessions.begin() as session:
            await session.execute(update(FillJobRow).where(FillJobRow.id == job.row_id)
                                  .values(lease_until=utcnow() - timedelta(seconds=1)))
    committed = await store.finish(job, "worker", "mileage_rejected", "1С отклонила пробег", evidence=rejected,
                                   saved_number="26121080053" if conflict == "reported_number" else None)
    assert committed == (conflict != "expired_lease")
    assert await store.claim("restarted-worker") is None
    current = await store.get(*key, mode="test_save")
    assert current.state == "uncertain" and current.commit_started and not current.awaiting_mileage
    assert current.saved_number == number
    assert current.save_evidence.one_c_mileage is None


async def test_save_blocks_later_versions_and_duplicate_source_even_if_enqueued_before_permit(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    _, _, duplicate = await stored_draft(service, owner=300)
    await service.review_draft(200, draft.id, 1, enqueue_preview=True, test_save=True)
    await service.review_draft(300, duplicate.id, 1, enqueue_preview=True, test_save=True)
    first = await store.claim("w")
    assert await store.begin(first, "w") and await store.authorize_save(first, "w")
    # A transient exception after the permit cannot turn a possible write into a retry.
    assert await store.finish(first, "w", "failed", "connection lost")
    assert (await store.get(200, draft.id, 1)).state == "uncertain"
    other = await store.claim("w")
    assert other.owner_id == 300 and not await store.begin(other, "w")
    assert (await store.retry(300, duplicate.id, 1, "duplicate")).state == "failed"
    draft.content.mileage += 1
    await service.replace_draft(200, draft.id, 1, draft.content)
    await service.review_draft(200, draft.id, 2, enqueue_preview=True, test_save=True)
    assert (await store.get(200, draft.id, 2)).state == "failed"
    _, _, reupload = await stored_draft(service)
    await service.review_draft(200, reupload.id, 1, enqueue_preview=True, test_save=True)
    assert (await store.retry(200, reupload.id, 1, "again")).state == "failed"
    assert await store.claim("next") is None
    checked = await store.confirm(200, draft.id, 1, "checked", saved_number="26110580026")
    assert checked.saved_number is None and checked.save_evidence.candidate_number == "26110580026"


@pytest.mark.parametrize("submitted_before_original_completed", [False, True])
async def test_exact_photo_repeat_reports_verified_number_after_original_is_archived(
        service, submitted_before_original_completed):  # noqa: F811
    store = FillJobStore(service.sessions)
    content = complete_draft().model_copy(update={"source_number": "323", "source_date": date(2026, 12, 3)})
    batch, _, original = await stored_draft(service, content=content)
    original_key = (200, original.id, 1)
    await service.review_draft(*original_key, enqueue_preview=True, test_save=True)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker")
    _, _, repeat = await stored_draft(service, content=content)
    repeat_key = (200, repeat.id, 1)
    if submitted_before_original_completed:
        await service.review_draft(*repeat_key, enqueue_preview=True, test_save=True)
    assert await store.authorize_save(claimed, "worker")
    assert await store.finish(claimed, "worker", "done", "Записано", saved_number="26120380059")
    if not submitted_before_original_completed:
        await store.clear_queue(200, (await store.preview_clear(200)).token)
        edited = content.model_copy(update={"plate": "Х518ОА797"})
        await service.replace_draft(*original_key, edited)
    async with service.sessions.begin() as session:
        (await session.get(Batch, batch.id)).state = "archived"
        if not submitted_before_original_completed:
            await session.delete(await session.get(PhotoSaveIdentity, claimed.row_id))
    assert await store.get(*original_key) is None

    if submitted_before_original_completed:
        repeat_claim = await store.claim("worker")
        assert repeat_claim.draft_id == repeat.id and not await store.begin(repeat_claim, "worker")
        assert not await store.authorize_save(repeat_claim, "worker")
    else:
        await service.review_draft(*repeat_key, enqueue_preview=True, test_save=True)
    result = await store.get(*repeat_key)
    assert (result.state, result.detail) == ("duplicate", "Заказ уже записан в 1С без проведения, № 26120380059.")
    assert not result.commit_started and not result.saved_order and not result.pdf_receipt
    assert result.saved_number is None
    assert await FillJobStore(service.sessions).retry(*repeat_key, "old-repeat-button") == result
    assert await store.claim("next-worker") is None
    assert await store.pending_notices() == [result]
    snapshot = await store.preview_clear(200)
    assert (snapshot.queued, snapshot.finished, snapshot.active) == (0, 1, 0)
    await store.clear_queue(200, snapshot.token)
    assert await store.list_for_owner(200) == []


@pytest.mark.parametrize("difference", ["owner", "uncertain", "different_document", "different_vehicle"])
async def test_exact_photo_guard_does_not_disclose_a_number_without_matching_verified_identity(
        service, difference):  # noqa: F811
    store = FillJobStore(service.sessions)
    content = complete_draft().model_copy(update={"source_number": "314", "source_date": date(2026, 12, 2)})
    _, _, original = await stored_draft(service, content=content)
    await service.review_draft(200, original.id, 1, enqueue_preview=True, test_save=True)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker") and await store.authorize_save(claimed, "worker")
    if difference == "uncertain":
        assert await store.finish(claimed, "worker", "uncertain", "Нет ответа")
    else:
        assert await store.finish(claimed, "worker", "done", "Записано", saved_number="26120480005")
    changes = {"different_document": {"source_number": "323"}, "different_vehicle": {"plate": "Х517УЕ797"}}
    repeat_content = content.model_copy(update=changes.get(difference, {}))
    owner = 300 if difference == "owner" else 200
    _, _, repeat = await stored_draft(service, owner=owner, content=repeat_content)
    repeat_key = (owner, repeat.id, 1)
    await service.review_draft(*repeat_key, enqueue_preview=True, test_save=True)
    result = await store.get(*repeat_key)
    assert result.state == "failed" and "Сверьте результат прежнего задания" in result.detail
    assert result.saved_number is None and "26120480005" not in result.detail
    assert await store.claim("next-worker") is None


@pytest.mark.parametrize("difference", ["owner", "uncertain", "other_bytes", "other_saved_vehicle", "no_plan", "two_pages"])
async def test_first_upload_uses_ordinary_intake_without_proof_of_archived_save(service, difference):  # noqa: F811
    store = FillJobStore(service.sessions)
    content = complete_draft().model_copy(update={"source_number": "314", "source_date": date(2026, 12, 2)})
    batch = await service.create_batch(200)
    original_page = await service.add_page(200, batch.id, image_bytes(), "original.jpg")
    page_ids = [original_page.id]
    if difference == "two_pages":
        extra_page = await service.add_page(200, batch.id, image_bytes("blue"), "other-page.jpg")
        page_ids.append(extra_page.id)
    original = await service.save_draft(200, batch.id, content, page_ids)
    plan = PLAN.dump_python(prepare_fill(original.content, test_save=True), mode="json")
    await service.review_draft(200, original.id, 1, enqueue_preview=True, test_save=True, prepared_plan=plan)
    claimed = await store.claim("worker")
    assert await store.begin(claimed, "worker") and await store.authorize_save(claimed, "worker")
    if difference == "uncertain":
        assert await store.finish(claimed, "worker", "uncertain", "Нет ответа")
    else:
        assert await store.finish(claimed, "worker", "done", "Записано", saved_number="26120480005")
    async with service.sessions.begin() as session:
        (await session.get(Batch, batch.id)).state = "archived"
        job = await session.get(FillJobRow, claimed.row_id)
        if difference == "no_plan":
            job.prepared_plan = None
        elif difference == "other_saved_vehicle":
            job.prepared_plan = {**plan, "header": {**plan["header"], "plate": "Х517УЕ797"}}
    owner = 300 if difference == "owner" else 200
    other_batch = await service.create_batch(owner)
    data = image_bytes("black") if difference == "other_bytes" else image_bytes()
    photo = await service.add_page(owner, other_batch.id, data, "uploaded.jpg")
    assert await service.reuse_photo_draft(owner, other_batch.id, photo.id) is None
    assert await service.list_drafts(owner, other_batch.id) == []


@pytest.mark.parametrize("change", ["revocation", "edit", "unreview", "wrong_worker"])
async def test_preclick_guard_rechecks_current_draft_and_lease(service, change):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await store.claim("w")
    assert await store.begin(job, "w")
    if change == "revocation":
        await service.remove_worker(100, 200)
    elif change == "edit":
        draft.content.mileage += 1
        await service.replace_draft(*key, draft.content)
    elif change == "unreview":
        async with service.sessions.begin() as session:
            await session.execute(update(DraftRow).where(DraftRow.id == draft.id).values(reviewed_version=None))
    assert not await store.authorize_save(job, "rogue" if change == "wrong_worker" else "w")


@pytest.mark.parametrize(("stage", "change"), [
    pytest.param(None, None, id="unchanged"),
    pytest.param("review", "catalogue", id="review-new-card"),
    pytest.param("review", "history", id="review-new-vin-link"),
    pytest.param("begin", "catalogue", id="begin-new-card"),
    pytest.param("begin", "history", id="begin-new-vin-link"),
    pytest.param("save", "catalogue", id="save-new-card"),
    pytest.param("save", "history", id="save-new-vin-link"),
])
async def test_photo_plate_evidence_is_rechecked_before_review_begin_and_save(service, stage, change):  # noqa: F811
    plate, vin, model = "А123ВС797", "XTA219010B0001234", "Lada Granta"
    await add_plate_cards(service, fleet=[("1", plate, model)])
    history = HistoryStore(service.sessions)
    await history.save_history(plate, (OrderCandidate("1", "12.11.2026", plate, vin=vin),))
    source = complete_draft().model_copy(update={
        "plate": None, "plate_raw": "А123В?797", "vin": vin, "ocr_engine": "openai:test",
        "uncertainties": ["Госномер не прочитан однозначно"],
    })
    _, _, record = await stored_draft(service, content=source)
    persisted = await service.get_draft(200, record.id)
    assert persisted.content.plate == plate and persisted.content.has_matching_photo_plate_proof
    store = FillJobStore(service.sessions)
    key = (200, record.id, record.version)

    async def invalidate_match():
        if change == "catalogue":
            await add_plate_cards(service, fleet=[("2", "А123ВТ797", model)])
        else:
            other_plate = "А123ВС197"
            await history.save_history(other_plate, (OrderCandidate("2", "13.11.2026", other_plate, vin=vin),))

    if stage == "review":
        await invalidate_match()
        with pytest.raises(ReviewError, match="после восстановления госномера"):
            await service.review_draft(*key, enqueue_preview=True, test_save=True)
        assert await store.get(*key) is None
        assert (await service.get_draft(200, record.id)).reviewed_version is None
        return

    reviewed = await service.review_draft(*key, enqueue_preview=True, test_save=True)
    assert reviewed.reviewed_version == record.version
    job = await store.claim("worker")
    assert job is not None and job.mode == "test_save"
    if stage == "begin":
        await invalidate_match()
        assert not await store.begin(job, "worker")
        current = await store.get(*key)
        assert current.state == "failed" and not current.commit_started
        assert "после восстановления госномера" in current.detail
        return

    assert await store.begin(job, "worker")
    if stage == "save":
        await invalidate_match()
    granted = stage is None
    assert await store.authorize_save(job, "worker") is granted
    assert (await store.get(*key)).commit_started is granted


async def test_only_a_verified_write_completes_job_and_preclick_failure_can_retry(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    job = await store.claim("w")
    assert await store.begin(job, "w")
    assert await store.finish(job, "w", "done", "untrusted success", saved_number="T-001")
    assert (await store.get(*key)).state == "failed"
    retried = await store.retry(*key, "corrected")
    assert (retried.state, retried.attempt, retried.saved_number) == ("queued", 2, None)
    job = await store.claim("w")
    assert await store.begin(job, "w") and await store.authorize_save(job, "w")
    assert await store.finish(job, "w", "done", "unknown number", saved_number="00000")
    assert (await store.get(*key)).state == "uncertain"


async def test_legacy_draft_stays_preview_but_reuploaded_photos_can_be_confirmed_for_save(service):  # noqa: F811
    store = FillJobStore(service.sessions)
    _, _, old = await stored_draft(service)
    assert old.test_save_eligible
    async with service.sessions.begin() as session:
        await session.execute(update(DraftRow).where(DraftRow.id == old.id).values(test_save_eligible=False))
    key = (200, old.id, 1)
    assert not (await service.review_draft(*key, enqueue_preview=True, test_save=True)).test_save_eligible
    job = await store.claim("w")
    assert job.mode == "preview" and await store.begin(job, "w")
    assert not await store.authorize_save(job, "w")
    assert await store.finish(job, "w", "done", "manual preview")
    old.content.mileage += 1
    assert not (await service.replace_draft(*key, old.content)).test_save_eligible
    _, _, duplicate = await stored_draft(service)
    assert duplicate.test_save_eligible
    key = (200, duplicate.id, 1)
    assert await store.get(*key) is None
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    saving = await store.claim("w")
    assert saving.mode == "test_save" and saving.draft_id == duplicate.id
    assert await store.begin(saving, "w") and await store.authorize_save(saving, "w")
    assert (await store.get(200, old.id, 1)).mode == "preview"
