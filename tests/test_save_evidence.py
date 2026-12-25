"""Prove that SQLite keeps the write guard and verified result after a lost worker."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import update
from test_service import service, stored_draft  # noqa: F401

from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.service import utcnow
from zakaz.storage import FillJobRow

NUMBER = "26112080017"
DATE = "20.11.2026 11:00:00"


@pytest.mark.parametrize("end", ["timeout", "release", "expired"])
@pytest.mark.parametrize("different", [False, True])
async def test_proven_number_survives_timeout_restart_and_manual_confirm(service, end, different):  # noqa: F811
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    store = FillJobStore(service.sessions)
    job = await store.claim("writer")
    assert await store.begin(job, "writer")
    expected = SaveEvidence(7000, 7000)
    assert not await store.authorize_save(job, "writer", evidence=replace(expected, before_click_mileage=7001))
    assert await store.authorize_save(job, "writer", evidence=expected)
    response = replace(expected, response_mileage=7050 if different else 7000, document_date=DATE,
                       issue="response_mileage_mismatch" if different else "readback_unconfirmed")
    assert await store.record_save_evidence(job, "writer", response, NUMBER)
    assert not await store.record_save_evidence(job, "writer", response, "26112080999")
    if end == "timeout":
        assert await store.finish(job, "writer", "uncertain", "browser timed out")
    elif end == "release":
        await store.release("writer")
    else:
        async with service.sessions.begin() as session:
            await session.execute(update(FillJobRow).values(lease_until=utcnow() - timedelta(seconds=1)))
    restarted = FillJobStore(service.sessions)
    assert await restarted.claim("new-worker") is None
    state = "discrepancy" if different else "uncertain"
    existing = await restarted.retry(*key, "do not duplicate", mode="test_save")
    assert (existing.state, existing.saved_number, existing.commit_started) == (state, NUMBER, True)
    assert existing.save_evidence == response and not existing.pdf_receipt
    assert await restarted.pending_notices(saved=True) == []
    assert [row.state for row in await restarted.pending_notices(saved=False)] == [state]
    checked = await restarted.confirm(*key, "manual", saved_number=NUMBER, mode="test_save")
    assert checked.state == state and not checked.saved_order and not checked.pdf_receipt
    assert not await restarted.authorize_save(job, "writer")


@pytest.mark.parametrize(("save_key", "number"), [("legacy:permitted", None), (None, NUMBER)])
async def test_legacy_protected_queued_job_is_not_claimed(service, save_key, number):  # noqa: F811
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    async with service.sessions.begin() as session:
        await session.execute(update(FillJobRow).values(save_key=save_key, saved_number=number))
    store = FillJobStore(service.sessions)
    assert await store.claim("writer") is None
    status = await store.get(*key, mode="test_save")
    assert status.state == "uncertain" and status.saved_number == number and status.save_evidence is None
    assert status.commit_started == (save_key is not None)
    assert not status.pdf_receipt


@pytest.mark.parametrize("interrupt", [False, True])
@pytest.mark.parametrize("issue", ["readback_status_mismatch", "maintenance_unconfirmed"])
async def test_unconfirmed_fields_and_known_number_never_enable_pdf_or_resave(service, interrupt, issue):  # noqa: F811
    _, _, draft = await stored_draft(service)
    key = (200, draft.id, 1)
    await service.review_draft(*key, enqueue_preview=True, test_save=True)
    store = FillJobStore(service.sessions)
    job = await store.claim("writer")
    assert await store.begin(job, "writer")
    permit = SaveEvidence(7000, 7000, before_click_status="Ремонт завершён")
    assert await store.authorize_save(job, "writer", evidence=permit)
    evidence = replace(permit, document_date=DATE, response_mileage=7000, readback_mileage=7050,
                       response_status="Ремонт завершён",
                       readback_status="Открыта" if issue == "readback_status_mismatch" else "Ремонт завершён",
                       failure_stage="readback", issue=issue)
    assert await store.record_save_evidence(job, "writer", evidence, NUMBER)
    if interrupt:
        await store.release("writer")
    else:
        assert await store.finish(job, "writer", "uncertain", "status mismatch", saved_number=NUMBER,
                                  evidence=evidence)
    restarted = FillJobStore(service.sessions)
    result = await restarted.retry(*key, "do not duplicate", mode="test_save")
    assert (result.state, result.saved_number, result.commit_started) == ("uncertain", NUMBER, True)
    assert result.save_evidence == evidence
    assert await restarted.claim("other") is None
    assert await restarted.pending_notices(saved=True) == []
