"""SQLite persistence and fencing for the selected 1C order base."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from test_one_c_worker import Backend, worker
from test_service import complete_draft, service, stored_draft  # noqa: F401
from test_supplier_pdf import supplier_order_bytes

from zakaz.fill_dispatch import FillQueueRunner
from zakaz.fill_jobs import FillJobStore
from zakaz.one_c_fill import PLAN, OrderRoute, prepare_fill
from zakaz.one_c_fill_evidence import SaveEvidence
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_worker import OneCFillWaiting
from zakaz.storage import FillJobRow

DATE = "15.12.2026 10:34:56"
NUMBER = "26121580014"
VIN = "XTA219010N1234567"


def _routed(plan):
    if plan.supplier_pdf:
        plan = replace(plan, header=replace(plan.header, warehouse="", station=""))
    return replace(plan, target_base="Beta",
                   route=OrderRoute("Филиал Б", plan.header.plate, "1234567890", "2345678901", VIN))


def _payload(plan):
    return PLAN.dump_python(plan, mode="json")


@pytest.mark.parametrize("old_base", ["Alpha", "Beta"])
async def test_old_order_close_is_scoped_even_if_the_number_matches(service, old_base):  # noqa: F811
    store, _, plan = await _enqueue(service)
    first = await store.claim("first")
    old = _payload(_routed(plan)) if old_base == "Beta" else None
    assert await store.begin(first, "first", prepared_plan=old)
    mark = SaveEvidence(plan.header.mileage, closing_order_number=NUMBER)
    assert await store.record_save_evidence(first, "first", mark, None, prepared_plan=old)
    assert await store.finish(first, "first", "failed", "Прервано.", evidence=mark, prepared_plan=old)
    _, _, plan = await _enqueue(service)
    second = await store.claim("second")
    new = _payload(_routed(plan))
    assert await store.begin(second, "second", prepared_plan=new)
    allowed = await store.record_save_evidence(second, "second", mark, None, prepared_plan=new)
    assert allowed is (old_base == "Alpha")


async def _enqueue(draft_service, *, test_save=True, supplier=False):
    store = FillJobStore(draft_service.sessions)
    if supplier:
        batch = await draft_service.create_batch(200)
        page = await draft_service.add_page(200, batch.id, supplier_order_bytes(), "order.pdf")
        draft = complete_draft()
        draft.ocr_engine, draft.source_contractor = "pdf:demo_service", 'ООО "УК ДЕМОСЕРВИС"'
        record = await draft_service.save_draft(200, batch.id, draft, [page.id])
    else:
        _, _, record = await stored_draft(draft_service)
    key = (200, record.id, record.version)
    plan = prepare_fill(record.content, test_save=test_save)
    await draft_service.review_draft(*key, enqueue_preview=True, test_save=test_save, prepared_plan=_payload(plan))
    return store, key, plan


@pytest.mark.parametrize("test_save", [False, True])
async def test_route_is_persisted_before_form_and_survives_prepare_backoff(service, test_save):  # noqa: F811
    store, key, plan = await _enqueue(service, test_save=test_save)
    routed = _routed(plan)
    prepare = AsyncMock(side_effect=[OneCFillWaiting("1С занята"), routed])
    notify = AsyncMock()
    calls = []

    async def form(plan, control=None):
        stored = await FillJobStore(service.sessions).get(*key)
        assert stored.state == "running" and stored.prepared_plan == _payload(routed)
        calls.append(plan)
        if control is not None:
            assert await control()
        return FillResult((), (), saved_number=NUMBER if control is not None else None)

    runner = FillQueueRunner(store, prepare, form, notify, save_test=form if test_save else None)
    runner.POLL_SECONDS = 0.001
    await runner._run_claim(await store.claim(runner.worker_id))
    waiting = await store.get(*key)
    assert waiting.state == "queued" and waiting.prepared_plan == _payload(plan)
    assert not calls and not waiting.commit_started
    notify.assert_awaited_once()

    await runner._run_claim(await store.claim(runner.worker_id))
    stored = await store.get(*key)
    assert stored.state == "done" and stored.prepared_plan == _payload(routed)
    assert stored.attempt == waiting.attempt and calls == [routed]


@pytest.mark.parametrize("lookup", [False, True])
async def test_held_alpha_form_pauses_queue_until_reply_without_failing_the_batch(service, monkeypatch, lookup):  # noqa: F811
    store, original, plan = await _enqueue(service)
    held = await store.claim("first")
    assert await store.begin(held, "first")
    minimum = plan.header.mileage + 1
    proof = SaveEvidence(plan.header.mileage, mileage_rejected=True, one_c_mileage=minimum, held_form_token="editor")
    assert await store.finish(held, "first", "mileage_held_before_click", "Введите пробег", evidence=proof)
    await store.bind_mileage_question(held, 1000)
    _, head, _ = await _enqueue(service, supplier=True)
    _, tail, _ = await _enqueue(service, test_save=False)
    before = [await store.get(*key) for key in (head, tail)]
    assert all(job.state == "queued" for job in before)

    backend = Backend()
    occupied = True
    monkeypatch.setattr("zakaz.one_c_test_save.held_mileage_form_open", lambda candidate: occupied)
    reads = []
    backend.order_vehicle = lambda plate, cancelled: reads.append(plate)
    reader = worker(backend)

    async def prepare(job):
        approved = PLAN.validate_python(job.prepared_plan)
        if lookup and not job.has_form_history:
            await reader.order_vehicle(approved.header.plate, base="Alpha")
        return approved

    notify = AsyncMock()
    backend.save_test_order = lambda *_: reads.append("save")
    runner = FillQueueRunner(store, prepare, AsyncMock(), notify, save_test=reader.save_test_order)
    runner.POLL_SECONDS = 0.001
    runner.PREPARE_WAIT_LIMIT_SECONDS = 0
    try:
        for _ in range(2):
            job = await store.claim(runner.worker_id)
            assert job.row_id == before[0].row_id
            await runner._run_claim(job)
            assert [await store.get(*key) for key in (head, tail)] == before
        assert not reads
        notify.assert_not_awaited()
        reply = await store.resume_with_mileage(original[0], 1000, minimum)
        runner.mileage_reply_ready(reply)
        continued = await store.claim(runner.worker_id)
        assert continued.row_id == reply.row_id and continued.held_form_token == "editor"
        assert await store.begin(continued, runner.worker_id)
        assert await store.authorize_save(continued, runner.worker_id, evidence=SaveEvidence(minimum, before_click_mileage=minimum))
        assert await store.finish(continued, runner.worker_id, "done", "Записано", saved_number=NUMBER)
        occupied = False
        restarted = FillJobStore(service.sessions)
        next_job = await restarted.claim("restarted")
        assert next_job.row_id == before[0].row_id and next_job.attempt == before[0].attempt
        assert await prepare(next_job)
        assert len(reads) == int(lookup)
        assert (await restarted.get(*tail)) == before[1]
    finally:
        await runner.close()
        await reader.close()


async def test_route_prepare_wait_is_bounded(service):  # noqa: F811
    store, key, plan = await _enqueue(service)
    unavailable = AsyncMock(side_effect=OneCFillWaiting("1С занята"))
    form, notify = AsyncMock(), AsyncMock()
    runner = FillQueueRunner(store, unavailable, form, notify, save_test=form)
    runner.POLL_SECONDS = 0.001
    await runner._run_claim(await store.claim(runner.worker_id))
    assert (await store.get(*key)).state == "queued"
    runner.PREPARE_WAIT_LIMIT_SECONDS = 0
    await runner._run_claim(await store.claim(runner.worker_id))
    expired = await store.get(*key)
    assert expired.state == "failed" and expired.prepared_plan == _payload(plan) and not expired.commit_started
    form.assert_not_called()


async def test_pinned_plan_fences_a_stale_claim_and_tampered_permits(service):  # noqa: F811
    store, key, plan = await _enqueue(service)
    routed = _payload(_routed(plan))
    job = await store.claim("writer")
    assert await store.begin(job, "writer", prepared_plan=routed)
    altered = {**routed, "header": {**routed["header"], "mileage": 1}}
    altered_route = {**routed, "route": {**routed["route"], "target_certificate": "9999999999"}}
    for other in (None, _payload(plan), altered, altered_route):
        assert not await store.authorize_save(job, "writer", prepared_plan=other)
    assert await store.authorize_save(job, "writer", prepared_plan=routed)
    evidence = SaveEvidence(plan.header.mileage, document_date=DATE)
    assert not await store.record_save_evidence(job, "writer", evidence, NUMBER, prepared_plan=altered_route)
    assert not await store.finish(job, "writer", "failed", "Не тот план", prepared_plan=altered)
    assert await store.finish(job, "writer", "not_sent", "Команда не отправлена")
    rejected = await store.get(*key)
    assert rejected.prepared_plan == routed and not rejected.commit_started
    await store.retry(*key, "new-attempt")
    new = await store.claim("writer")
    assert new.attempt == job.attempt + 1 and not await store.authorize_save(job, "writer", prepared_plan=routed)
    assert not await store.begin(new, "writer", prepared_plan=_payload(plan))
    assert (await store.get(*key)).prepared_plan == routed


async def test_cancelled_and_interrupted_jobs_keep_route_and_shared_duplicate_key(service):  # noqa: F811
    store, key, plan = await _enqueue(service)
    routed = _payload(_routed(plan))
    first = await store.claim("before_restart")
    assert await store.begin(first, "before_restart", prepared_plan=routed)
    await store.release("before_restart")

    restarted = FillJobStore(service.sessions)
    assert (await restarted.get(*key)).prepared_plan == routed
    snapshot = await restarted.preview_clear(key[0])
    await restarted.clear_queue(key[0], snapshot.token)
    assert (await restarted.get(*key)).state == "cancelled"
    await service.review_draft(*key, enqueue_preview=True, test_save=True, prepared_plan=_payload(plan),
                               resume_cancelled_attempt=first.attempt)
    resumed = await restarted.claim("after_restart")
    assert resumed.attempt == first.attempt + 1 and resumed.prepared_plan == routed
    assert await restarted.begin(resumed, "after_restart", prepared_plan=routed)
    assert await restarted.authorize_save(resumed, "after_restart", prepared_plan=routed)
    evidence = SaveEvidence(plan.header.mileage, document_date=DATE)
    assert await restarted.record_save_evidence(resumed, "after_restart", evidence, NUMBER, prepared_plan=routed)
    await restarted.release("after_restart")
    protected = await restarted.get(*key)
    assert protected.saved_number == NUMBER and protected.prepared_plan == routed and protected.commit_started

    _, _, duplicate = await stored_draft(service, owner=300)
    await service.review_draft(300, duplicate.id, duplicate.version, enqueue_preview=True, test_save=True)
    duplicate_job = await restarted.get(300, duplicate.id, duplicate.version)
    assert duplicate_job.state in ("failed", "duplicate")
    assert not duplicate_job.commit_started


async def test_legacy_old_order_checkpoint_keeps_alpha_on_restart(service):  # noqa: F811
    store, key, plan = await _enqueue(service)
    original = await store.claim("writer")
    assert await store.begin(original, "writer")
    closing = SaveEvidence(plan.header.mileage, closing_order_number=NUMBER)
    assert await store.record_save_evidence(original, "writer", closing, None)
    closed = replace(closing, closing_order_number=None, closed_order_number=NUMBER)
    assert await store.record_save_evidence(original, "writer", closed, None)
    await store.release("writer")

    restarted = FillJobStore(service.sessions)
    job = await restarted.claim("reader")
    assert job.has_form_history and not job.commit_started
    assert not await restarted.begin(job, "reader", prepared_plan=_payload(_routed(plan)))
    assert (await restarted.get(*key)).prepared_plan == _payload(plan)


@pytest.mark.parametrize("held", [True, False])
async def test_mileage_continuation_inherits_pinned_route(service, held):  # noqa: F811
    store, key, plan = await _enqueue(service, supplier=not held)
    routed = _routed(plan)
    original = await store.claim("original")
    assert await store.begin(original, "original", prepared_plan=_payload(routed))
    mileage = plan.header.mileage
    minimum = mileage + 1
    evidence = SaveEvidence(mileage, before_click_mileage=mileage, before_click_document_date=DATE)
    if not held:
        assert await store.authorize_save(original, "original", prepared_plan=_payload(routed), evidence=evidence)
    proof = replace(evidence, mileage_rejected=True, one_c_mileage=minimum, held_form_token="held" if held else None,
                    issue="native_mileage_rejected", failure_stage="native_response", window_text="Пробег меньше")
    assert await store.finish(original, "original", "mileage_held_before_click" if held else "mileage_rejected",
                              "Уточните пробег", evidence=proof)
    async with service.sessions() as session:
        key_before = (await session.get(FillJobRow, original.row_id)).save_key
    assert bool(key_before) == held
    assert await store.bind_mileage_question(original, 1000)
    successor = await store.resume_with_mileage(key[0], 1000, minimum)
    continued = PLAN.validate_python(successor.prepared_plan)
    assert (continued.target_base, continued.route, continued.header.mileage) == ("Beta", routed.route, minimum)
    if continued.supplier_pdf:
        assert continued.header.warehouse == continued.header.station == ""
        assert (plan.header.warehouse, plan.header.station) == ("ЦЕНТРАЛЬНЫЙ СКЛАД", "ДЕМОСЕРВИС")
    job = await store.claim("continued")
    assert await store.begin(job, "continued", prepared_plan=successor.prepared_plan)
    corrected = SaveEvidence(minimum, before_click_mileage=minimum, before_click_document_date=DATE)
    assert not await store.authorize_save(job, "continued", prepared_plan=_payload(plan), evidence=corrected)
    assert await store.authorize_save(job, "continued", prepared_plan=successor.prepared_plan, evidence=corrected)
    async with service.sessions() as session:
        assert (await session.get(FillJobRow, original.row_id)).save_key is None
        if held:
            assert (await session.get(FillJobRow, successor.row_id)).save_key == key_before


@pytest.mark.parametrize("legacy", [False, True])
async def test_recheck_refuses_to_change_original_base(service, legacy):  # noqa: F811
    store, key, plan = await _enqueue(service)
    payload = None if legacy else _payload(_routed(plan))
    if not legacy:
        payload["route"].pop("vehicle_status", None)  # Actual 0.16.0 JSON.
    job = await store.claim("writer")
    assert await store.begin(job, "writer", prepared_plan=payload)
    mileage = plan.header.mileage
    evidence = SaveEvidence(mileage, before_click_mileage=mileage, before_click_document_date=DATE)
    assert await store.authorize_save(job, "writer", prepared_plan=payload, evidence=evidence)
    readback = replace(evidence, document_date=DATE)
    assert await store.record_save_evidence(job, "writer", readback, NUMBER, prepared_plan=payload)
    await store.release("writer")
    protected = await store.get(*key)
    assert (await store.request_recheck(protected, expected_count=0)).rechecking

    wrong = _routed(plan) if legacy else plan
    never = AsyncMock()
    runner = FillQueueRunner(store, AsyncMock(return_value=wrong), never, never, save_test=never, recheck=never)
    recheck = await store.claim(runner.worker_id, allow_recheck=True)
    assert recheck.rechecking
    await runner._run_claim(recheck)
    never.assert_not_called()
    still_protected = await store.get(*key)
    assert still_protected.prepared_plan == protected.prepared_plan
    assert still_protected.saved_number == NUMBER and still_protected.commit_started

    assert (await store.request_recheck(still_protected, expected_count=1)).rechecking
    matching = await store.claim("reader", allow_recheck=True)
    supplied = None if legacy else _payload(PLAN.validate_python(matching.prepared_plan))
    assert await store.begin(matching, "reader", prepared_plan=supplied)
    assert supplied == payload
    candidate = replace(readback, candidate_number=NUMBER)
    assert not await store.authorize_repair(matching, "reader", candidate, prepared_plan=_payload(wrong))
    assert await store.authorize_repair(matching, "reader", candidate, prepared_plan=payload)
