"""Run durable 1C jobs independently of Telegram's per-user event lock."""

import asyncio
import logging
import sqlite3
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import Enum, auto
from time import monotonic

from sqlalchemy import exc as sql_errors

from zakaz.fill_jobs import FillJob, FillJobStore
from zakaz.one_c_fill import PLAN, FillPlan
from zakaz.one_c_fill_evidence import (
    HELD_MILEAGE_WAIT_EXPIRED,
    SaveControl,
    SaveEvidence,
    is_completed_status,
)
from zakaz.one_c_fill_form import FillResult
from zakaz.one_c_test_save import SaveClickNotSent, SaveMileageRejected, SaveUnconfirmed
from zakaz.one_c_worker import (
    OneCFillWaiting,
    OneCMileageWaiting,
    OneCReadError,
    OneCUnavailableError,
)
from zakaz.service import ConflictError, PermissionDenied

logger = logging.getLogger(__name__)

_QUEUE_ERRORS = {
    cls: cls.__name__ for cls in (
        TimeoutError, OSError, OneCReadError, OneCUnavailableError, ConflictError, PermissionDenied,
        sqlite3.Error, sqlite3.DatabaseError, sqlite3.OperationalError, sqlite3.IntegrityError,
        sql_errors.DBAPIError, sql_errors.DatabaseError, sql_errors.OperationalError,
        sql_errors.IntegrityError, sql_errors.TimeoutError,
    )
}


def _queue_failure(exc: Exception) -> tuple[str, str]:
    # Never format the exception, SQL parameters, or a dynamic exception class name.
    error = _QUEUE_ERRORS.get(type(exc), "other")
    original = exc.orig if isinstance(exc, sql_errors.DBAPIError) else exc
    code = getattr(original, "sqlite_errorcode", None) if isinstance(original, sqlite3.Error) else None
    if type(code) is not int or not 0 <= code <= 0xFFFF:
        return error, "-"
    # SQLite's extended result codes carry the primary result in the low byte.
    return error, {sqlite3.SQLITE_BUSY: "BUSY", sqlite3.SQLITE_LOCKED: "LOCKED"}.get(code & 255, str(code))


class NoticeOutcome(Enum):
    WAITING_FOR_FILL = auto()


def _fill_result(result: FillResult, *, test_save: bool = False) -> str:
    text = ("Форма не прошла проверку перед записью." if test_save else "В 1С заполнена несохранённая форма.")
    text += f" Заполнено полей и строк: {len(result.filled)}. Требуют проверки: {len(result.pending)}."
    # Only the browser adapter's typed result contains safe field labels for Telegram.
    if isinstance(result, FillResult) and result.pending:
        text += "\n" + "\n".join(f"• {item}" for item in result.pending[:8])
        if len(result.pending) > 8:
            text += f"\nЕщё замечаний: {len(result.pending) - 8}."
        if test_save:
            if result.save_evidence and result.save_evidence.closing_order_number:
                text += "\nПроверьте старый заказ в 1С. При повторе бот только перечитает его статус."
            else:
                text += ("\nБот закрыл форму без сохранения. Исправьте черновик." if result.tab_closed else
                         "\nЕсли форма открыта, закройте её без сохранения и исправьте черновик. Очередь продолжится.")
    return text


@dataclass(frozen=True)
class _ExecutionOutcome:
    state: str
    detail: str
    number: str | None = None
    evidence: SaveEvidence | None = None
    prepared_plan: dict | None = None


class FillQueueRunner:
    POLL_SECONDS = 10
    HEARTBEAT_SECONDS = 8
    PREPARE_WAIT_LIMIT_SECONDS = 300
    PDF_RETRY_SECONDS = 30
    PDF_RETRY_LIMIT_SECONDS = 1800

    def __init__(
        self, store: FillJobStore, prepare: Callable[[FillJob], Awaitable[FillPlan]],
        fill: Callable[[FillPlan], Awaitable[FillResult]],
        notify: Callable[[FillJob], Awaitable[bool | None | NoticeOutcome]],
        *, save_test: Callable[[FillPlan, Callable[[], Awaitable[bool]]], Awaitable[FillResult]] | None = None,
        recheck: Callable[[FillPlan, str | None, SaveControl], Awaitable[FillResult]] | None = None,
        abandon_mileage_form: Callable[[str, str], None] | None = None,
    ):
        self.store = store
        self.prepare = prepare
        self.fill = fill
        self.save_test = save_test
        self.recheck = recheck
        self.abandon_mileage_form = abandon_mileage_form
        self._prepare_wait: dict[int, tuple[int, float]] = {}
        self._recheck_wait: dict[int, float] = {}
        self.notify = notify
        self.worker_id = uuid.uuid4().hex
        self.wake = asyncio.Event()
        self.mileage_resume = asyncio.Event()
        self.notices = asyncio.Event()
        self.pdf_notices = asyncio.Event()
        self.pdf_retries: dict[int, tuple[int, float]] = {}
        self.stopping = asyncio.Event()
        self.browser_operation: asyncio.Task | None = None
        self.pdf_operation: asyncio.Task | None = None
        self.pdf_job_id: int | None = None
        self.pdf_retry_requested = False
        self.tasks: list[asyncio.Task] = []

    def start(self) -> None:
        if self.stopping.is_set():
            return
        if not self.tasks:
            self.tasks = [
                asyncio.create_task(self._work()),
                asyncio.create_task(self._deliver(self.notices, saved=False)),
                asyncio.create_task(self._deliver(self.pdf_notices, saved=True)),
            ]
            logger.info("1C fill queue started (test save %s)", "enabled" if self.save_test else "disabled")
        self.wake.set()

    def receipt_ready(self, job: FillJob) -> None:
        self.notices.set()
        self.retry_pdf_now(job)

    def mileage_reply_ready(self, job: FillJob) -> None:
        self.wake.set()
        if job.held_form_token:
            self.mileage_resume.set()

    def retry_pdf_now(self, job: FillJob) -> None:
        self.pdf_retries.pop(job.row_id, None)
        if self.pdf_job_id == job.row_id:
            self.pdf_retry_requested = True
        self.pdf_notices.set()

    async def close(self) -> None:
        self.stopping.set()
        self.wake.set()
        self.mileage_resume.set()
        self.notices.set()
        self.pdf_notices.set()
        if self.browser_operation is not None:
            self.browser_operation.cancel()
        if self.pdf_operation is not None:
            self.pdf_operation.cancel()
        # Let in-flight SQL and notification acknowledgements finish before releasing the lease.
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        try:
            await self.store.release(self.worker_id)
        except Exception as exc:
            # The persisted lease will expire even if the database is down during shutdown.
            logger.warning("Fill queue lease release deferred (%s)", type(exc).__name__)

    async def _idle(self, event: asyncio.Event) -> None:
        try:
            await asyncio.wait_for(event.wait(), self.POLL_SECONDS)
        except TimeoutError:
            pass

    async def _work(self) -> None:
        reported = {"claim": set(), "execute": set()}
        log_next_check = False
        while not self.stopping.is_set():
            self.wake.clear()
            stage = "claim"
            started = monotonic()
            try:
                if self.recheck is not None and self.save_test is not None:
                    job = await self.store.claim(self.worker_id, allow_recheck=True)
                else:
                    job = await self.store.claim(self.worker_id)
                reported["claim"].clear()
                if log_next_check:
                    # A successful poll (including an empty queue) says nothing about
                    # whether a previously interrupted order was actually completed.
                    logger.info("Fill queue check succeeded: stage=claim elapsed_ms=%d",
                                (monotonic() - started) * 1000)
                    log_next_check = False
                if self.stopping.is_set():
                    return
                if job is None:
                    await self._idle(self.wake)
                    continue
                stage = "execute"
                started = monotonic()
                if job.held_form_token:
                    self.mileage_resume.clear()
                await self._run_claim(job)
                reported["execute"].clear()
                self.notices.set()
                self.pdf_notices.set()
            except Exception as exc:
                failure = _queue_failure(exc)
                if failure not in reported[stage]:
                    reported[stage].add(failure)
                    log_next_check = True
                    # The local launcher hides all warning details. Keep the warning
                    # and emit only this bounded classification at the visible level.
                    logger.warning("Fill queue %s failed", stage)
                    logger.info("Fill queue failure: stage=%s error=%s sqlite=%s elapsed_ms=%d",
                                stage, *failure, (monotonic() - started) * 1000)
                await self._idle(self.stopping)

    async def _heartbeat(self, job: FillJob, finished: asyncio.Event, lost: asyncio.Event) -> None:
        try:
            while not finished.is_set():
                try:
                    await asyncio.wait_for(finished.wait(), self.HEARTBEAT_SECONDS)
                    return
                except TimeoutError:
                    pass
                if not await self.store.renew(job, self.worker_id):
                    break
            if finished.is_set():
                return
        except Exception as exc:
            logger.warning("Fill queue lease renewal failed (%s)", type(exc).__name__)
        lost.set()
        if self.browser_operation is not None:
            self.browser_operation.cancel()

    async def _run_claim(self, job: FillJob) -> None:
        finished, lost = asyncio.Event(), asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(job, finished, lost))
        try:
            outcome = await self._perform(job, lost)
            if outcome is None or lost.is_set():
                return
            state, detail = outcome.state, outcome.detail
            committed = await self.store.finish(job, self.worker_id, state, detail,
                                                saved_number=outcome.number, evidence=outcome.evidence,
                                                prepared_plan=outcome.prepared_plan)
            if (committed and self.abandon_mileage_form and job.held_form_token and outcome.evidence
                    and outcome.evidence.issue == HELD_MILEAGE_WAIT_EXPIRED):
                base = (job.prepared_plan or {}).get("target_base", "Alpha")
                self.abandon_mileage_form(base, job.held_form_token)
            if state != "queued":
                self._prepare_wait.pop(job.row_id, None)
            if job.rechecking and state != "queued":
                self._recheck_wait.pop(job.row_id, None)
                logger.info("1C order recheck finished (job=%d, result=%s, committed=%s)", job.row_id, state, committed)
        except asyncio.CancelledError:
            if self.stopping.is_set() or lost.is_set():
                return
            raise
        finally:
            finished.set()
            await heartbeat
        if committed and state == "queued" and not self.stopping.is_set():
            waiting = await self.store.get(job.owner_id, job.draft_id, job.version, mode=job.mode)
            if waiting is None or waiting.state != "queued" or waiting.attempt != job.attempt:
                return
            if detail != job.detail:
                try:
                    await self.notify(waiting)
                except Exception as exc:
                    logger.warning("Fill waiting notice unavailable (%s)", type(exc).__name__)
            # Only a correction for a held form can interrupt this backoff.
            await self._idle(self.mileage_resume)
            self.mileage_resume.clear()

    def _wait_for_mileage(self, job: FillJob) -> _ExecutionOutcome:
        # Keep FIFO position and the original receipt. Only the editor owner gets a question.
        # _run_claim releases the browser slot and sleeps until the reply or the next DOM check.
        self._prepare_wait.pop(job.row_id, None)
        self._recheck_wait.pop(job.row_id, None)
        return _ExecutionOutcome("queued", job.detail, job.saved_number, job.save_evidence)

    def _wait_for_fill_browser(self, job: FillJob, detail: str) -> _ExecutionOutcome:
        now = monotonic()
        attempt, since = self._prepare_wait.get(job.row_id, (job.attempt, now))
        if attempt != job.attempt:
            since = now
        self._prepare_wait[job.row_id] = (job.attempt, since)
        if job.automatic_mileage_continuation:
            if now - since < self.PREPARE_WAIT_LIMIT_SECONDS:
                # The owner did not need to answer, so retain the quiet submission receipt.
                return _ExecutionOutcome("queued", job.detail, evidence=job.save_evidence)
            evidence = replace(job.save_evidence, issue=HELD_MILEAGE_WAIT_EXPIRED,
                               failure_stage="held_form_resume")
            return _ExecutionOutcome(
                "failed", "Истекло время ожидания свободной 1С. Не удалось продолжить запись в той же форме. "
                "Проверьте заказ в журнале 1С.", evidence=evidence,
            )
        if now - since < self.PREPARE_WAIT_LIMIT_SECONDS:
            return _ExecutionOutcome("queued", detail)
        return _ExecutionOutcome("failed", "Истекло время ожидания свободной 1С при подготовке заказа.")

    async def _recheck(self, job: FillJob, plan: FillPlan, lost: asyncio.Event,
                       prepared_plan: dict | None) -> _ExecutionOutcome:
        evidence = job.save_evidence
        attempted = False

        async def authorize_repair(observed):
            nonlocal attempted
            if attempted or self.stopping.is_set() or lost.is_set() or not job.saved_number:
                return False
            attempted = True
            return await self.store.authorize_repair(job, self.worker_id, observed, prepared_plan=prepared_plan)

        async def no_new_save(*_):
            return False

        if self.recheck is None or self.save_test is None or not evidence or not job.prepared_plan:
            return _ExecutionOutcome("uncertain", "Повторная сверка этой версии недоступна.", job.saved_number, evidence)
        logger.info("1C order recheck started (job=%d, manual=%s)", job.row_id, evidence.recheck_manual)
        control = SaveControl(authorize_repair, no_new_save, evidence)
        try:
            self.browser_operation = asyncio.create_task(self.recheck(plan, job.saved_number, control))
            result = await self.browser_operation
            verified = result.save_evidence
            if (not result.saved_number or job.saved_number not in (None, result.saved_number) or result.pending
                    or not verified or verified.issue or verified.readback_mileage != plan.header.mileage
                    or not is_completed_status(verified.readback_status)):
                raise OneCReadError("Не все реквизиты документа подтверждены. Проверьте заказ в 1С.")
            return _ExecutionOutcome("done", "Документ сверен с заказом в 1С.", result.saved_number, verified)
        except OneCUnavailableError as exc:
            if isinstance(exc, OneCMileageWaiting) and not attempted and not evidence.repair_started:
                return self._wait_for_mileage(job)
            # A fresh service browser may still be waiting for the operator to sign in.
            since = self._recheck_wait.setdefault(job.row_id, monotonic())
            if not attempted and not evidence.repair_started and monotonic() - since < 300:
                return _ExecutionOutcome("queued", str(exc), job.saved_number, evidence)
            detail = str(exc)
        except OneCReadError as exc:
            detail = str(exc)
        except Exception as exc:
            logger.warning("1C reconciliation interrupted (job=%d, reason=%s)", job.row_id, type(exc).__name__)
            detail = "Сверка прервалась. Проверьте доступность 1С и повторите проверку."
        finally:
            self.browser_operation = None
        return _ExecutionOutcome("uncertain", detail, job.saved_number, evidence)

    async def _perform(self, job: FillJob, lost: asyncio.Event) -> _ExecutionOutcome | None:
        try:
            plan = await self.prepare(job)
            if not job.automatic_mileage_continuation:
                self._prepare_wait.pop(job.row_id, None)
            routed_plan = (PLAN.dump_python(plan, mode="json")
                           if plan.route is not None or plan.target_base != "Alpha" else None)
            legacy_plan = (PLAN.dump_python(plan, mode="json")
                           if routed_plan is None and job.mode == "test_save" and job.prepared_plan is None else None)
        except PermissionDenied:
            return _ExecutionOutcome("failed", "Доступ к этому заполнению закрыт.")
        except ConflictError:
            return _ExecutionOutcome("failed", "Черновик уже изменён. Проверьте актуальную версию.")
        except OneCMileageWaiting:
            return self._wait_for_mileage(job)
        except OneCFillWaiting as exc:
            return self._wait_for_fill_browser(job, str(exc))
        except OneCReadError as exc:
            return _ExecutionOutcome("failed", str(exc))
        except Exception as exc:
            logger.warning("Fill preparation failed (%s)", type(exc).__name__)
            return _ExecutionOutcome("failed", "Не удалось подготовить данные для формы 1С.")

        if self.stopping.is_set() or lost.is_set():
            return None
        try:
            if not await self.store.begin(job, self.worker_id, prepared_plan=routed_plan):
                return None
        except OneCReadError as exc:
            return _ExecutionOutcome("failed", str(exc))
        if self.stopping.is_set() or lost.is_set():
            return _ExecutionOutcome("queued", job.detail)
        if job.rechecking:
            return await self._recheck(job, plan, lost, routed_plan)
        if job.commit_started and not job.held_form_token:
            return _ExecutionOutcome("uncertain", "Команда записи уже выдавалась. Нужна сверка в 1С.",
                                     job.saved_number, job.save_evidence)

        async def authorize_save(evidence: SaveEvidence | None) -> bool:
            if self.stopping.is_set() or lost.is_set():
                return False
            return await self.store.authorize_save(job, self.worker_id,
                prepared_plan=routed_plan if routed_plan is not None else legacy_plan, evidence=evidence)

        async def checkpoint(evidence: SaveEvidence, number: str | None) -> bool:
            return await self.store.record_save_evidence(job, self.worker_id, evidence, number, prepared_plan=routed_plan)

        if job.mode == "test_save":
            if self.save_test is None:
                return _ExecutionOutcome("failed", "Тестовая запись в этом запуске выключена.")
            operation = self.save_test(plan, SaveControl(
                authorize_save, checkpoint, job.save_evidence, retain_mileage_form=True,
            ))
        else:
            operation = self.fill(plan)
        self.browser_operation = asyncio.create_task(operation)
        try:
            result = await self.browser_operation
            if job.mode == "test_save":
                if isinstance(result, SaveMileageRejected):
                    held_token = result.save_evidence.held_form_token if result.save_evidence else None
                    if result.tab_closed == bool(held_token):
                        return _ExecutionOutcome("uncertain", "1С отклонила пробег, но закрытие формы не подтверждено. "
                                                 "Проверьте форму и журнал 1С.", evidence=result.save_evidence)
                    return _ExecutionOutcome("mileage_rejected", "1С не записала заказ из-за меньшего пробега.",
                                             result.saved_number, result.save_evidence)
                if isinstance(result, SaveClickNotSent):
                    proof = result.save_evidence
                    if proof and proof.before_click_document_date and not job.held_form_token:
                        proof = replace(proof, issue="save_not_sent")
                    return _ExecutionOutcome("not_sent", _fill_result(result, test_save=True),
                                             evidence=proof)
                if isinstance(result, FillResult) and result.saved_number and not result.pending:
                    state = "discrepancy" if result.save_evidence and result.save_evidence.mileage_discrepancy else "done"
                    detail = "1С подтвердила запись без проведения." if state == "done" else ""
                    return _ExecutionOutcome(state, detail, result.saved_number, result.save_evidence)
                evidence = result.save_evidence if isinstance(result, FillResult) else None
                if (evidence and evidence.mileage_rejected and evidence.held_form_token and not result.tab_closed
                        and not result.saved_number):
                    return _ExecutionOutcome("mileage_held_before_click", _fill_result(result, test_save=True),
                                             evidence=evidence, prepared_plan=legacy_plan)
                return _ExecutionOutcome("failed", _fill_result(result, test_save=True), evidence=evidence,
                                         prepared_plan=legacy_plan if evidence and evidence.mileage_rejected else None)
            return _ExecutionOutcome("done", _fill_result(result))
        except SaveUnconfirmed as exc:
            logger.info("1C save verification stopped (job=%d, stage=%s, issue=%s, verified_number=%s)",
                        job.row_id, exc.evidence.failure_stage, exc.evidence.issue, exc.saved_number is not None)
            return _ExecutionOutcome("uncertain", exc.receipt_detail, exc.saved_number, exc.evidence)
        except OneCMileageWaiting:
            return self._wait_for_mileage(job)
        except OneCFillWaiting as exc:
            if job.automatic_mileage_continuation:
                return self._wait_for_fill_browser(job, str(exc))
            return _ExecutionOutcome("queued", str(exc))
        except OneCReadError as exc:
            return _ExecutionOutcome("uncertain", str(exc))
        except Exception as exc:
            logger.warning("Fill outcome unknown (%s)", type(exc).__name__)
            return _ExecutionOutcome("uncertain", "Связь с формой прервалась во время заполнения.")
        finally:
            self.browser_operation = None

    async def _deliver(self, wake: asyncio.Event, *, saved: bool) -> None:
        retry = self.pdf_retries if saved else {}
        while not self.stopping.is_set():
            wake.clear()
            try:
                after_id = 0
                deferred = set()
                while not self.stopping.is_set():
                    jobs = await self.store.pending_notices(after_id=after_id, saved=saved)
                    if not jobs:
                        break
                    for job in jobs:
                        if self.stopping.is_set():
                            return
                        attempts, retry_at = retry.get(job.row_id, (0, 0))
                        if monotonic() < retry_at:
                            deferred.add(job.row_id)
                            continue
                        retry_requested = False
                        try:
                            if saved:
                                self.pdf_job_id = job.row_id
                                self.pdf_operation = asyncio.create_task(self.notify(job))
                                delivered = await self.pdf_operation
                            else:
                                delivered = await self.notify(job)
                            if delivered is NoticeOutcome.WAITING_FOR_FILL:
                                # This is intentional priority for a filling job, not a failed PDF attempt.
                                # As soon as the worker finishes, its wakeup can resume this receipt.
                                if job.row_id in retry:
                                    deferred.add(job.row_id)
                                continue
                            if delivered is not False:
                                await self.store.notified(job)
                                continue
                        except asyncio.CancelledError:
                            if self.stopping.is_set():
                                return
                            raise
                        except Exception as exc:
                            logger.warning("Fill result delivery deferred (%s)", type(exc).__name__)
                        finally:
                            if saved:
                                self.pdf_operation = None
                                self.pdf_job_id = None
                                retry_requested = self.pdf_retry_requested
                                self.pdf_retry_requested = False
                        if saved and retry_requested:
                            # A callback can land while this attempt is reporting its delay.
                            # Do not let the usual backoff undo the accepted immediate retry.
                            retry.pop(job.row_id, None)
                            wake.set()
                        elif saved:
                            delay = min(self.PDF_RETRY_SECONDS * 2 ** min(attempts, 8), self.PDF_RETRY_LIMIT_SECONDS)
                            logger.info("Saved PDF retry scheduled (job %s, attempt %s, delay_seconds %s)",
                                        job.row_id, job.attempt, delay)
                            retry[job.row_id] = (attempts + 1, monotonic() + delay)
                            deferred.add(job.row_id)
                    after_id = jobs[-1].row_id
                for row_id in retry.keys() - deferred:
                    del retry[row_id]
            except Exception as exc:
                logger.warning("Fill result lookup deferred (%s)", type(exc).__name__)
            await self._idle(wake)
