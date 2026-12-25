"""Recovery of protected 1C orders without another creation attempt."""

import asyncio
from dataclasses import asdict, replace
from datetime import timedelta

import pytest
from sqlalchemy import update
from test_service import service, stored_draft  # noqa: F401

from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_fill import PLAN, prepare_fill
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.service import ConflictError, PermissionDenied, utcnow
from zakaz.storage import Batch, DraftRow, FillJobRow, User

NUMBER = "26121580014"
DATE = "15.12.2026 10:34:56"
COMPLETED = "Ремонт завершен"


async def _protected_job(service, *, saved_number=NUMBER, baseline=True, candidate=None, date=DATE):  # noqa: F811
    store = FillJobStore(service.sessions)
    batch, _, draft = await stored_draft(service)
    plan = prepare_fill(draft.content, test_save=True)
    await service.review_draft(200, draft.id, draft.version, enqueue_preview=True, test_save=True,
                               prepared_plan=PLAN.dump_python(plan, mode="json"))
    job = await store.claim("write")
    assert await store.begin(job, "write")
    evidence = SaveEvidence(plan.header.mileage, before_click_mileage=plan.header.mileage,
                            before_click_status=COMPLETED, before_click_document_date=date,
                            register_before_complete=baseline)
    assert await store.authorize_save(job, "write", evidence=evidence)
    evidence = replace(evidence, document_date=DATE if saved_number else None, candidate_number=candidate,
                       issue="readback_unconfirmed")
    assert await store.finish(job, "write", "uncertain", "Сбой чтения 1С.",
                              saved_number=saved_number, evidence=evidence)
    return store, batch, await store.get(200, draft.id, draft.version)


async def test_auto_recheck_runs_once_and_yields_to_ordinary_queue(service):  # noqa: F811
    store, _, original = await _protected_job(service)
    legacy_evidence = asdict(original.save_evidence)
    for field in ("recheck_count", "recheck_pending", "recheck_manual", "repair_started"):
        legacy_evidence.pop(field)
    async with service.sessions.begin() as session:
        row = await session.get(FillJobRow, original.row_id)
        row.save_evidence = legacy_evidence
        save_key = row.save_key
    assert original.may_recheck and not original.rechecking
    assert await store.claim("reader") is None
    _, _, other = await stored_draft(service, owner=300)
    normal = await store.enqueue(300, other.id, other.version)
    claimed = await store.claim("reader", allow_recheck=True)
    assert claimed.row_id == normal.row_id and not claimed.rechecking
    assert await store.begin(claimed, "reader")
    assert await store.finish(claimed, "reader", "done", "Готово.")
    checked = await store.claim("reader", allow_recheck=True)
    assert checked.row_id == original.row_id and checked.rechecking
    assert (checked.attempt, checked.saved_number, checked.prepared_plan) == (
        original.attempt, original.saved_number, original.prepared_plan)
    assert checked.save_evidence.recheck_count == 1 and not checked.save_evidence.recheck_manual
    assert await store.renew(checked, "reader")
    assert await store.begin(checked, "reader")
    assert not await store.authorize_save(checked, "reader")
    assert not await store.authorize_repair(checked, "reader", replace(checked.save_evidence, candidate_number=NUMBER))
    assert await store.finish(checked, "reader", "failed", "Журнал не открылся.")
    latest = await store.get(original.owner_id, original.draft_id, original.version)
    assert latest.state == "uncertain" and latest.detail == "Журнал не открылся."
    assert latest.saved_number == NUMBER and latest.commit_started and latest.may_recheck
    assert await store.claim("reader", allow_recheck=True) is None
    retried = await store.retry(original.owner_id, original.draft_id, original.version, "create-again")
    assert retried.state == "uncertain" and not retried.may_retry_save
    async with service.sessions() as session:
        row = await session.get(FillJobRow, original.row_id)
        assert row.save_key == save_key


async def test_concurrent_manual_requests_and_old_notice_are_fenced(service):  # noqa: F811
    store, _, old = await _protected_job(service)
    accepted = await asyncio.gather(*(store.request_recheck(old, expected_count=0) for _ in range(3)))
    assert all(item.rechecking and item.save_evidence.recheck_manual for item in accepted)
    assert {item.save_evidence.recheck_count for item in accepted} == {1}
    assert await store.claim("old-version") is None
    job = await store.claim("reader", allow_recheck=True)
    assert await store.begin(job, "reader")
    assert await store.finish(job, "reader", "uncertain", "Номер есть, форма недоступна.")
    assert not await store.notified(old)
    new = await store.get(old.owner_id, old.draft_id, old.version)
    assert await store.notice_pending(new)
    with pytest.raises(ConflictError):
        await store.request_recheck(old, expected_count=0)
    queued_again = await store.request_recheck(new, expected_count=1)
    assert queued_again.save_evidence.recheck_count == 2 and queued_again.attempt == old.attempt


@pytest.mark.parametrize("expired", [False, True])
async def test_repair_permission_survives_worker_loss(service, expired):  # noqa: F811
    store, _, original = await _protected_job(service)
    await store.request_recheck(original, expected_count=0)
    claimed = await store.claim("repair", allow_recheck=True)
    assert await store.begin(claimed, "repair")
    evidence = replace(claimed.save_evidence, candidate_number=NUMBER)
    assert not await store.authorize_repair(claimed, "repair", replace(evidence, candidate_number="T-999"))
    assert not await store.authorize_repair(claimed, "repair", replace(evidence, document_date="14.12.2026"))
    grants = await asyncio.gather(*(store.authorize_repair(claimed, "repair", evidence) for _ in range(3)))
    assert grants.count(True) == 1
    if expired:
        async with service.sessions.begin() as session:
            await session.execute(update(FillJobRow).where(FillJobRow.id == claimed.row_id).values(
                lease_until=utcnow() - timedelta(seconds=1)))
    else:
        await store.release("repair")
    restarted = FillJobStore(service.sessions)
    assert await restarted.claim("reader", allow_recheck=True) is None
    interrupted = await restarted.get(original.owner_id, original.draft_id, original.version)
    assert interrupted.saved_number == NUMBER and interrupted.commit_started and interrupted.may_recheck
    assert interrupted.save_evidence.repair_started and interrupted.save_evidence.recheck_count == 1
    await restarted.request_recheck(interrupted, expected_count=1)
    resumed = await restarted.claim("reader", allow_recheck=True)
    assert await restarted.begin(resumed, "reader")
    assert not await restarted.authorize_repair(resumed, "reader", evidence)
    assert not await restarted.authorize_save(resumed, "reader")
    observed = replace(evidence, readback_mileage=evidence.planned_mileage, readback_status=COMPLETED, issue=None)
    assert await restarted.finish(resumed, "reader", "done", "Проверено в 1С.", saved_number=NUMBER, evidence=observed)
    done = await restarted.get(original.owner_id, original.draft_id, original.version)
    assert done.pdf_receipt and await restarted.pdf_notice_pending(done)
    assert done.attempt == original.attempt and done.save_evidence.recheck_count == 2
    assert done.save_evidence.repair_started


async def test_login_backoff_keeps_one_recheck_and_cannot_requeue_a_repair(service):  # noqa: F811
    store, _, original = await _protected_job(service)
    await store.request_recheck(original, expected_count=0)
    waiting = await store.claim("reader", allow_recheck=True)
    assert await store.begin(waiting, "reader")
    assert await store.finish(waiting, "reader", "queued", "Ожидается вход в 1С.")
    assert await store.claim("regular") is None
    again = await store.claim("reader", allow_recheck=True)
    assert again.rechecking and again.claim_token != waiting.claim_token
    assert again.save_evidence == waiting.save_evidence and again.attempt == original.attempt
    assert not await store.begin(waiting, "reader")
    assert await store.begin(again, "reader")
    assert await store.authorize_repair(again, "reader", replace(again.save_evidence, candidate_number=NUMBER))
    assert await store.finish(again, "reader", "queued", "Потерян ответ 1С.")
    assert await store.claim("reader", allow_recheck=True) is None
    status = await store.get(original.owner_id, original.draft_id, original.version)
    assert status.may_recheck and status.save_evidence.repair_started and not status.rechecking


async def test_access_revoked_after_claim_prevents_begin_and_preserves_reservation(service):  # noqa: F811
    store, _, original = await _protected_job(service)
    await store.request_recheck(original, expected_count=0)
    job = await store.claim("reader", allow_recheck=True)
    await service.remove_worker(100, original.owner_id)
    assert not await store.renew(job, "reader")
    assert not await store.begin(job, "reader")
    assert await store.claim("reader", allow_recheck=True) is None
    assert not await store.pending_notices()
    async with service.sessions() as session:
        row = await session.get(FillJobRow, original.row_id)
        assert row.saved_number == NUMBER and row.save_key is not None and row.browser_slot is None


@pytest.mark.parametrize(("baseline", "candidate", "date", "eligible"), [
    (True, None, DATE, True), (False, NUMBER, DATE, True),
    (False, None, DATE, False), (True, NUMBER, "15.12.2026", False),
])
async def test_numberless_recheck_requires_evidence_for_register_search(
        service, baseline, candidate, date, eligible):  # noqa: F811
    store, _, job = await _protected_job(service, saved_number=None, baseline=baseline, candidate=candidate, date=date)
    assert job.may_recheck is eligible
    claimed = await store.claim("reader", allow_recheck=True)
    assert bool(claimed) is eligible
    if eligible:
        assert await store.begin(claimed, "reader")
        assert not await store.authorize_repair(claimed, "reader", replace(job.save_evidence, document_date=DATE))
        observed = replace(claimed.save_evidence, document_date=DATE, readback_status=COMPLETED,
                           readback_mileage=job.save_evidence.planned_mileage, issue=None)
        assert await store.finish(claimed, "reader", "done", "Номер подтверждён.",
                                  saved_number=NUMBER, evidence=observed)
        status = await store.get(job.owner_id, job.draft_id, job.version)
        assert status.pdf_receipt and status.saved_number == NUMBER


@pytest.mark.parametrize("restriction", [
    "owner", "attempt", "version", "unreviewed", "role", "access", "batch", "paused", "attempt_archive",
])
async def test_manual_recheck_requires_current_owned_visible_attempt(service, restriction):  # noqa: F811
    store, batch, original = await _protected_job(service)
    job = original
    async with service.sessions.begin() as session:
        if restriction == "owner":
            job = replace(job, owner_id=300)
        elif restriction == "attempt":
            job = replace(job, attempt=job.attempt + 1)
        elif restriction == "version":
            await session.execute(update(DraftRow).where(DraftRow.id == job.draft_id).values(version=job.version + 1))
        elif restriction == "unreviewed":
            await session.execute(update(DraftRow).where(DraftRow.id == job.draft_id).values(reviewed_version=None))
        elif restriction == "role":
            await session.execute(update(User).where(User.telegram_id == job.owner_id).values(role="admin"))
        elif restriction == "access":
            await session.execute(update(User).where(User.telegram_id == job.owner_id).values(active=False))
        elif restriction == "batch":
            await session.execute(update(Batch).where(Batch.id == batch.id).values(state="archived"))
        elif restriction == "paused":
            await session.execute(update(Batch).where(Batch.id == batch.id).values(state="paused_access_revoked"))
    if restriction == "attempt_archive":
        archive = await store.preview_clear(job.owner_id)
        await store.clear_queue(job.owner_id, archive.token)
    with pytest.raises((ConflictError, PermissionDenied)):
        await store.request_recheck(job, expected_count=0)
    if restriction not in ("owner", "attempt"):
        assert await store.claim("reader", allow_recheck=True) is None
