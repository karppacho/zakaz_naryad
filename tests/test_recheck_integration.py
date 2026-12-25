"""Run a saved-order check through the production queue and browser worker on isolated data."""
import asyncio
import threading
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import pytest
from test_recheck_store import COMPLETED, NUMBER, _protected_job
from test_service import service  # noqa: F401

from zakaz.fill_dispatch import FillQueueRunner
from zakaz.one_c_fill import PLAN
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_worker import OneCReadWorker, OneCUnavailableError, _BrowserSession
from zakaz.storage import FillStatusMessage


@pytest.mark.parametrize("scenario", ["auto", "manual", "readonly", "delayed_login", "held", "other_number", "mileage", "stop"])
async def test_protected_job_cannot_take_creation_path(service, tmp_path, scenario, monkeypatch):  # noqa: F811
    store, _, old = await _protected_job(service)
    async with service.sessions.begin() as session:
        session.add(FillStatusMessage(job_id=old.row_id, owner_id=old.owner_id, message_id=10001))
    await store.notified(old)  # Existing error receipt is bound and delivered.
    if scenario == "manual":
        await store.request_recheck(old, expected_count=0)
    if scenario == "readonly":
        prior = await store.claim("previous", allow_recheck=True)
        assert await store.begin(prior, "previous")
        await store.finish(prior, "previous", "uncertain", "Чтение прервано.")
        old = await store.get(old.owner_id, old.draft_id, old.version)
        await store.request_recheck(old, expected_count=1, read_only=True)
    browser = _BrowserSession(tmp_path, tmp_path, "")
    browser.start, browser.close = Mock(), Mock()
    browser.pump = lambda: threading.Event().wait(0.002)
    worker = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: browser)
    create = AsyncMock(side_effect=AssertionError("creation path reached"))
    prepare = AsyncMock(return_value=PLAN.validate_python(old.prepared_plan))
    seen = []
    stopping = threading.Event()

    def inspect(plan, number, control, cancelled):
        seen.append(number)
        assert threading.get_ident() == worker._thread.ident and number == NUMBER
        assert plan == prepare.return_value
        evidence = control.prior_evidence
        if scenario == "readonly":
            assert not evidence.recheck_manual
            assert not control.permit(replace(evidence, candidate_number=number))
        if scenario == "stop":
            stopping.set()
            assert cancelled.wait(4)
            return
        if scenario == "delayed_login" and len(seen) == 1:
            raise OneCUnavailableError("Войдите в 1С.")
        if scenario == "manual":
            proof = replace(evidence, candidate_number=number)
            assert control.permit(proof)
            assert not control.permit(proof)
        result = replace(evidence, readback_mileage=plan.header.mileage + int(scenario == "mileage"),
                         readback_status=COMPLETED, issue=None)
        return FillResult((), (), "26121580011" if scenario == "other_number" else number, save_evidence=result)

    browser.recheck_order = inspect
    notify = AsyncMock(return_value=True)
    runner = FillQueueRunner(store, prepare, create, notify, save_test=create, recheck=worker.recheck_order)
    runner.POLL_SECONDS = 0.02
    try:
        if scenario == "held":
            with monkeypatch.context() as patch:
                patch.setattr("zakaz.one_c_test_save.held_mileage_form_open", lambda candidate: candidate is browser)
                job = await store.claim(runner.worker_id, allow_recheck=True)
                runner._recheck_wait[job.row_id] = float("-inf")
                await runner._run_claim(job)
                waiting = await store.get(old.owner_id, old.draft_id, old.version)
                assert waiting.rechecking and waiting.state == "queued" and waiting.saved_number == NUMBER
                assert not seen and not notify.await_count
        runner.start()
        async with asyncio.timeout(15):
            while True:
                result = await store.get(old.owner_id, old.draft_id, old.version)
                if scenario == "stop":
                    if stopping.is_set():
                        break
                elif (result.save_evidence.recheck_count and not result.rechecking and notify.await_count
                      and not await store.notice_pending(result)):
                    break
                await asyncio.sleep(.025)
    finally:
        await runner.close()
        await worker.close()
    result = await store.get(old.owner_id, old.draft_id, old.version)
    create.assert_not_awaited()
    assert result.attempt == old.attempt and result.saved_number == NUMBER and result.commit_started
    assert result.save_evidence.recheck_count == (2 if scenario == "readonly" else 1) and not result.rechecking
    assert result.save_evidence.repair_started == (scenario == "manual")
    assert result.state == ("done" if scenario in {"auto", "manual", "readonly", "delayed_login", "held"} else "uncertain")
    assert result.pdf_receipt == (result.state == "done")
    assert seen == [NUMBER] * (1 + int(scenario == "delayed_login"))
    assert not await store.claim("restart", allow_recheck=True)
    if result.pdf_receipt:
        assert sum(call.args[0].pdf_receipt for call in notify.await_args_list) == 1
