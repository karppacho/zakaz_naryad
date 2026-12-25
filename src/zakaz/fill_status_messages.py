"""Update the submitted order's Telegram receipt without interrupting the next order."""
import asyncio
import logging
import re
from time import monotonic
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import BufferedInputFile, InputMediaDocument, Message
from aiogram.utils.formatting import Bold, Text
from pydantic import ValidationError
from sqlalchemy import delete

from zakaz.bot_menu import button, keyboard, original_button
from zakaz.domain import split_mileage_input
from zakaz.engine_due import SERVICE_LABELS
from zakaz.fill_dispatch import NoticeOutcome
from zakaz.fill_jobs import lock_sqlite_writer, mileage_receipt_job
from zakaz.mileage_question_sources import mileage_question_values, source_document_mileage
from zakaz.one_c_fill import PLAN
from zakaz.one_c_worker import OneCReadError, OneCSavedPdfWaiting
from zakaz.order_chat import (
    PDF_PHASES,
    PDF_RETRY_LABEL,
    job_pdf_mileage_adjusted,
    receipt_payload,
    recheck_status,
    reply_to,
)
from zakaz.service import PHOTO_ALREADY_SAVED, ConflictError, PermissionDenied
from zakaz.storage import FillStatusMessage

logger = logging.getLogger(__name__)
MILEAGE_QUESTION_TITLE = "Какой пробег указать?"
_MILEAGE_REPLY_PREFIXES = (MILEAGE_QUESTION_TITLE + "\n", "Нужно уточнить пробег\n")


def _km(value: int | None) -> str:
    return f"{value:,} км".replace(",", "\u202f") if value is not None else "не подтверждён"


class FillStatusMessages:
    PHASE_DELAY = 0.6

    def __init__(self, controller):
        self.controller = controller
        self.locks = WeakValueDictionary()
        # Coalesce observations for one receipt; the authoritative binding remains in SQLite.
        self.waiting_receipts: dict[tuple[int, int], tuple[int, int, str | None, bool]] = {}

    def register(self, router):
        router.callback_query.register(self.retry_click, F.data.regexp(r"^pdf:[0-9]{1,19}:[0-9]{1,19}:[0-9]{1,19}$"))
        router.message.register(self.answer_mileage, self._is_mileage_reply)

    @staticmethod
    def _is_mileage_reply(message: Message) -> bool:
        reply, user = message.reply_to_message, message.from_user
        return bool(user and reply and message.chat.type == "private" and message.chat.id == user.id
                    and reply.chat.id == user.id and not reply.forward_origin and reply.from_user
                    and reply.from_user.id == message.bot.id
                    and (reply.text or "").startswith(_MILEAGE_REPLY_PREFIXES))

    async def answer_mileage(self, message: Message) -> None:
        ctrl, owner, bot = self.controller, message.from_user.id, message.bot
        if await ctrl._role(owner) != "worker" or not ctrl.test_save_available:
            return
        try:
            digits, explanation = split_mileage_input(message.text or "")
            if explanation or not re.fullmatch(r"[0-9]{1,9}", digits) or int(digits) == 0:
                raise ValueError
        except ValueError:
            await bot.send_message(owner, "Ответьте на вопрос целым положительным числом — пробегом в км.")
            return
        mileage, target = int(digits), message.reply_to_message.message_id
        store = ctrl._fill_store()
        async with self.locks.setdefault(owner, asyncio.Lock()):
            try:
                job = await store.resume_with_mileage(owner, target, mileage)
            except ValidationError:
                await bot.send_message(owner, "Не удалось проверить актуальный черновик. Откройте очередь 1С.")
                return
            except (ConflictError, OneCReadError, ValueError) as error:
                await bot.send_message(owner, str(error), parse_mode=None)
                return
            if job is None:
                await bot.send_message(owner, "Этот вопрос уже закрыт или устарел. Откройте очередь 1С.")
                return
            # The database already holds the resumed job. Never tie saving to the alert reaching Telegram.
            await ctrl.start_fill_queue(bot)
            ctrl.fill_runner.mileage_reply_ready(job)
            text = (f"Пробег {_km(mileage)} принят. Продолжаю запись в той же форме 1С."
                    if job.held_form_token else f"Пробег {_km(mileage)} принят. Заказ снова в очереди на запись в 1С.")
            if not await self._edit(bot, store, job, target, text):
                sent = await bot.send_message(owner, text, parse_mode=None)
                await self._bind(store, job, sent.message_id)
            ctrl.fill_runner.receipt_ready(job)

    async def _mileage_question(self, store, job, record):
        draft = record.content
        evidence = job.save_evidence
        last, original = None, source_document_mileage(draft)
        try:
            async with store.sessions() as session:
                last, original = await mileage_question_values(
                    session, draft, PLAN.validate_python(job.prepared_plan),
                    form_date=evidence.before_click_document_date, rejected_at=job.updated_at,
                )
        except Exception as error:
            logger.info("Mileage question sources incomplete (%s)", type(error).__name__)
        maintenance = "Последнее ТО: нет данных"
        if last:
            unit = SERVICE_LABELS[last.kind] if last.kind else "ДВС и КПП"
            maintenance = f"Последнее ТО {unit}: {_km(last.mileage)}\n{last.date:%d.%m.%Y}"
            if last.number:
                maintenance += f" · Заказ-наряд №{last.number}"
        if evidence.original_document_mileage is not None:
            original = evidence.original_document_mileage
        heading = "Заказ"
        if draft.source_number:
            heading += f" №{draft.source_number}"
        if draft.plate:
            heading += f" · {draft.plate}"
        source = "В PDF" if draft.is_supplier_pdf else "На фото"
        native_refusal = evidence.issue == "native_mileage_rejected"
        field_line = ""
        if native_refusal and evidence.response_mileage is not None and evidence.response_mileage != original:
            field_line = f"В поле 1С: {_km(evidence.response_mileage)}\n"
        label = "Минимум в 1С" if native_refusal else "В поле 1С"
        next_step = (" Форму в 1С не закрывайте — я исправлю пробег и запишу заказ." if job.held_form_token else "")
        return Text(
            Bold(MILEAGE_QUESTION_TITLE), f"\n{heading}\n\n{source}: ", Bold(_km(original)),
            f"\n{field_line}{label}: ", Bold(_km(evidence.one_c_mileage)),
            f"\n\n{maintenance}\n\n",
            Bold("Ответьте на это сообщение фактическим пробегом в км."), next_step,
        ).render()

    @staticmethod
    def _retry_keyboard(job):
        return keyboard([button(PDF_RETRY_LABEL, f"pdf:{job.row_id}:{job.version}:{job.attempt}")])

    async def retry_click(self, query):
        if not original_button(query):
            await query.answer()
            return
        owner = query.from_user.id
        if await self.controller._role(owner) != "worker":
            await query.answer()
            return
        row_id, version, attempt = map(int, query.data.split(":")[1:])
        if max(row_id, version, attempt) >= 2**63:
            await query.answer()
            return
        job = await self.controller._fill_store().pdf_callback_job(owner, row_id, version, attempt)
        accepted = job is not None and await self.retry_pdf(owner, query.message.message_id, job.draft_id, version, attempt)
        await query.answer("Повторяю доставку PDF." if accepted else "Повтор доставки недоступен.")

    async def _forget(self, session, owner, message_id):
        self.waiting_receipts.pop((owner, message_id), None)
        await session.execute(delete(FillStatusMessage).where(
            FillStatusMessage.owner_id == owner, FillStatusMessage.message_id == message_id,
        ))

    async def release(self, owner, message_id):
        # The user is changing this status message back into an editable draft card.
        async with self.locks.setdefault(owner, asyncio.Lock()):
            async with self.controller._fill_store().sessions.begin() as session:
                await self._forget(session, owner, message_id)

    async def _bind(self, store, job, message_id):
        async with store.sessions.begin() as session:
            await lock_sqlite_writer(session)
            job = await mileage_receipt_job(session, job, lock=True)
            if job is None:
                return
            previous = await session.get(FillStatusMessage, job.row_id)
            if previous is not None and previous.owner_id == job.owner_id:
                self.waiting_receipts.pop((job.owner_id, previous.message_id), None)
            await self._forget(session, job.owner_id, message_id)
            await session.merge(FillStatusMessage(job_id=job.row_id, owner_id=job.owner_id, message_id=message_id))
        runner = self.controller.fill_runner
        if runner is not None:
            runner.receipt_ready(job)

    async def reconciled(self, message, job, record, *, replace=False):
        ctrl = self.controller
        await ctrl.start_fill_queue(message.bot)
        await self.receipt(message, job, record, replace=replace, actions=True, keep_existing=True)
        if ctrl.fill_runner is not None:
            ctrl.fill_runner.receipt_ready(job)

    async def receipt(self, message, job, record, *, replace=False, actions=False, keep_existing=False, reply=None):
        """Show an order's 1C status; later results of this attempt update the same message."""
        ctrl, owner = self.controller, job.owner_id
        store = ctrl._fill_store()
        async with self.locks.setdefault(owner, asyncio.Lock()):
            # Completion can race the callback even before the receipt is bound.
            async with store.sessions() as session:
                latest = await mileage_receipt_job(session, job)
            if latest is None:
                return None
            if latest.version != record.version:
                record = await ctrl._owned_draft(owner, latest.draft_id)
            target = None
            if keep_existing or latest.saved_order or latest.awaiting_mileage:
                target = await self._target(store, latest)
            if latest.awaiting_mileage and target is not None:
                return None  # The question is bound to the existing order receipt.
            if latest.saved_order and target is not None and message.message_id == target:
                # The durable delivery owns this receipt, including an edit Telegram may
                # already have applied before our process could acknowledge it.
                return None
            bind = target is None
            keyboard = (ctrl.menu.status_keyboard(latest, record) if actions
                        else ctrl.order_chat.result_keyboard(latest, record))
            if replace and bind:
                # A callback already identifies its receipt even if the edit times out
                # after reaching Telegram or the process restarts before the reply.
                await self._bind(store, latest, message.message_id)
            waiting = bind and latest.pdf_receipt and await store.pdf_notice_pending(latest)
            text, entities = receipt_payload(
                ctrl.order_chat.result_text(latest, record, pdf_pending=waiting), job_pdf_mileage_adjusted(latest, record),
            )
            ack = await ctrl._send(message, owner, text, replace=replace, reply=reply, parse_mode=None,
                                   entities=entities, reply_markup=keyboard)
            if bind and isinstance(ack, Message) and (not replace or ack.message_id != message.message_id):
                await self._bind(store, latest, ack.message_id)
            return ack

    async def _target(self, store, job):
        async with store.sessions() as session:
            target = await session.get(FillStatusMessage, job.row_id)
            return target.message_id if target is not None and target.owner_id == job.owner_id else None

    async def retry_pdf(self, owner, message_id, draft_id, version, attempt) -> bool:
        """Wake only pending delivery for this owner's bound receipt, never the save queue."""
        ctrl = self.controller
        store = ctrl._fill_store()
        async with self.locks.setdefault(owner, asyncio.Lock()):
            if await ctrl._role(owner) != "worker" or ctrl.fill_runner is None:
                return False
            job = await store.get(owner, draft_id, version, mode="test_save")
            if job is None or job.attempt != attempt or not job.pdf_receipt:
                return False
            if await self._target(store, job) != message_id or not await store.pdf_notice_pending(job):
                return False
            marker = (owner, message_id)
            if (display := self.waiting_receipts.get(marker)) is not None and display[:2] == (job.row_id, job.attempt):
                self.waiting_receipts.pop(marker)
            ctrl.fill_runner.retry_pdf_now(job)
            return True

    async def deliver_saved_photo(self, bot, job) -> None:
        """Answer the new upload and keep its acknowledgement separate from 1C work."""
        ctrl, owner = self.controller, job.owner_id
        store = ctrl._fill_store()
        async with self.locks.setdefault(owner, asyncio.Lock()):
            if await self._target(store, job) is None:
                record = await ctrl._owned_draft(owner, job.draft_id)
                latest = await store.get(owner, job.draft_id, job.version, mode=job.mode)
                if latest is None or latest.state != "duplicate" or record.state != PHOTO_ALREADY_SAVED:
                    return
                photo = await ctrl.order_chat.photo(owner, job.draft_id)
                if photo is None:
                    return
                async with asyncio.timeout(12):
                    sent = await bot.send_message(owner, ctrl.order_chat.result_text(latest, record),
                                                  parse_mode=None, reply_parameters=reply_to(photo))
                await self._bind(store, latest, sent.message_id)
            await store.notified(job)

    async def deliver_pending_saved_photos(self, bot) -> None:
        store, after_id = self.controller._fill_store(), 0
        while jobs := await store.pending_notices(after_id=after_id, photo_receipts=True):
            for job in jobs:
                try:
                    await self.deliver_saved_photo(bot, job)
                except PermissionDenied:
                    continue
                except TelegramForbiddenError:
                    await store.notified(job)
                except Exception as exc:
                    logger.warning("Saved photo receipt delivery deferred (%s)", type(exc).__name__)
            after_id = jobs[-1].row_id

    async def saved_photo_delivery_loop(self, bot) -> None:
        while True:
            try:
                await self.deliver_pending_saved_photos(bot)
            except Exception as exc:
                logger.warning("Saved photo receipt lookup deferred (%s)", type(exc).__name__)
            await asyncio.sleep(5)

    async def _edit(self, bot, store, job, message_id, text, *, keyboard=None, file=None, entities=None, text_timeout=12):
        try:
            if file is not None:
                async with asyncio.timeout(45):
                    await bot.edit_message_media(
                        chat_id=job.owner_id, message_id=message_id,
                        media=InputMediaDocument(media=file, caption=text, parse_mode=None, caption_entities=entities),
                    )
            else:
                async with asyncio.timeout(text_timeout):
                    await bot.edit_message_text(text, chat_id=job.owner_id, message_id=message_id,
                                                parse_mode=None, entities=entities, reply_markup=keyboard)
        except TelegramBadRequest as exc:
            error = exc.message.lower()
            if "message is not modified" in error:
                return True
            if job.saved_order and file is None and "there is no text in the message to edit" in error:
                # An earlier media edit may have succeeded before its response was lost.
                return True
            if not any(reason in error for reason in (
                "message to edit not found", "message can't be edited", "message_id_invalid",
            )):
                raise
            async with store.sessions.begin() as session:
                await self._forget(session, job.owner_id, message_id)
            return False
        return True

    async def _file(self, job, on_phase):
        read_pdf = getattr(self.controller.one_c_reader, "saved_order_pdf", None)
        if read_pdf is None or job.prepared_plan is None:
            return None
        try:
            plan = PLAN.validate_python(job.prepared_plan)
            from zakaz.order_route import validate_route

            validate_route(plan)
            if not plan.header.plate:
                return None
            options = {"base": plan.target_base} if plan.target_base == "Beta" else {}
            if plan.route:
                options["route"] = plan.route
            result = await read_pdf(plan.header.plate, job.saved_number, day=plan.header.date,
                                    mileage=plan.header.mileage, total=plan.payable_total, on_phase=on_phase, **options)
        except OneCSavedPdfWaiting:
            raise
        except (ValidationError, OneCReadError) as error:
            logger.info("Saved PDF source unavailable (job %s, attempt %s, reason %s)",
                        job.row_id, job.attempt, type(error).__name__)
            return None
        if result is None:
            return None
        order, data = result
        number = order.number.replace("/", "-")
        return BufferedInputFile(data, filename=f"Заказ-наряд_{number}_{order.plate}.pdf")

    async def deliver(self, bot, job) -> bool | NoticeOutcome:
        ctrl, owner = self.controller, job.owner_id
        store = ctrl._fill_store()
        lock = self.locks.setdefault(owner, asyncio.Lock())
        last_phase, phase_started = None, monotonic()

        def log_phase(name: str) -> None:
            nonlocal last_phase, phase_started
            now = monotonic()
            if last_phase is not None:
                logger.info("Saved PDF phase (job %s, attempt %s, phase %s, elapsed_ms %s)",
                            job.row_id, job.attempt, last_phase, round(1000 * (now - phase_started)))
            last_phase, phase_started = name, now

        try:
            async with lock:
                message_id = await self._target(store, job)
                if message_id is None and not job.awaiting_mileage:
                    # Completion may happen before the callback binds its receipt.
                    return not job.pdf_receipt
                record = await ctrl._owned_draft(owner, job.draft_id)
                latest = await store.get(owner, job.draft_id, job.version, mode=job.mode)
                if (latest is None or (latest.attempt, latest.state) != (job.attempt, job.state)
                        or getattr(latest.save_evidence, "recheck_count", 0)
                        != getattr(job.save_evidence, "recheck_count", 0)):
                    return True
                if await ctrl._role(owner) != "worker":
                    return True
                if latest.awaiting_mileage and record.version == latest.version:
                    if not await store.notice_pending(latest):
                        return True
                    question, entities = await self._mileage_question(store, latest, record)
                    if (message_id is None or latest.save_evidence.mileage_corrected
                            or not await self._edit(bot, store, latest, message_id, question, entities=entities)):
                        sent = await bot.send_message(owner, question, parse_mode=None, entities=entities)
                        message_id = sent.message_id
                    await store.bind_mileage_question(latest, message_id)
                    return True
                if message_id is None:
                    return True
                if not latest.pdf_receipt:
                    if latest.state != "queued" and not await store.notice_pending(latest):
                        return True
                    save_outcome = recheck_status(latest) or (
                        latest.mode == "test_save" and latest.state in {"done", "discrepancy", "uncertain"}
                    )
                    text = (ctrl.order_chat.result_text(latest, record) if save_outcome or record.version == job.version else
                            f"Черновик уже изменён. Откройте «Очередь 1С» для статуса версии {job.version}.")
                    text, entities = receipt_payload(text, job_pdf_mileage_adjusted(latest, record))
                    # An uneditable old message is detached; opening the status can show the result again.
                    await self._edit(bot, store, latest, message_id, text,
                                     keyboard=ctrl.order_chat.result_keyboard(latest, record), entities=entities)
                    return True

            target = (owner, message_id)
            attempt = (latest.row_id, latest.attempt)
            adjusted = job_pdf_mileage_adjusted(latest, record)
            started = self.waiting_receipts.get(target)
            observe = not (started and started[:2] == attempt and started[3])

            async def current():
                return (await self._target(store, latest) == message_id and await ctrl._role(owner) == "worker"
                        and await store.pdf_notice_pending(latest))

            async def show(name, *, delayed=False):
                display = (*attempt, name, delayed)
                async with lock:
                    if self.waiting_receipts.get(target) == display or not await current():
                        return
                    text, entities = receipt_payload(ctrl.order_chat.result_text(
                        latest, record, pdf_phase=name, pdf_pending=not delayed, pdf_delayed=delayed,
                    ), adjusted)
                    markup = self._retry_keyboard(latest) if delayed else None
                    if await self._edit(bot, store, latest, message_id, text, keyboard=markup,
                                        entities=entities, text_timeout=3):
                        self.waiting_receipts[target] = display

            changed = asyncio.Event()
            finished = False

            async def progress():
                # Telegram is not part of the browser lease. Debounce fast transitions and
                # serialize all intermediate edits, then join before installing the attachment.
                while not finished:
                    await changed.wait()
                    changed.clear()
                    if finished:
                        return
                    try:
                        await asyncio.wait_for(changed.wait(), self.PHASE_DELAY)
                        continue
                    except TimeoutError:
                        pass
                    try:
                        await show(last_phase)
                    except Exception as exc:
                        logger.info("Saved PDF progress notice deferred (%s)", type(exc).__name__)

            async def phase(name: str) -> None:
                log_phase(name)
                changed.set()

            async def show_delayed():
                try:
                    await show(last_phase if last_phase in PDF_PHASES else None, delayed=True)
                except Exception as exc:
                    logger.info("Saved PDF delay notice deferred (%s)", type(exc).__name__)

            if not await current():
                return False
            progress_task = asyncio.create_task(progress()) if observe else None
            try:
                try:
                    file = await self._file(latest, phase)
                finally:
                    finished = True
                    changed.set()
                    if progress_task is not None:
                        await progress_task
            except OneCSavedPdfWaiting as error:
                # Check the browser again on the next poll; a blocked queue is not an error.
                logger.info("Saved PDF waiting for shared form (job %s, attempt %s, reason %s)",
                            job.row_id, job.attempt, error)
                if observe:
                    try:
                        await show("browser_wait")
                    except Exception as exc:
                        logger.info("Saved PDF browser notice deferred (%s)", type(exc).__name__)
                return NoticeOutcome.WAITING_FOR_FILL
            except Exception:
                await show_delayed()
                raise
            if file is None:
                await show_delayed()
                return False

            # For long uploads, expose the real Telegram stage before the attachment,
            # outside the browser lease. An intermediate edit is never required for success.
            log_phase("telegram")
            if observe:
                try:
                    await show("telegram")
                except Exception as exc:
                    logger.info("Saved PDF Telegram progress notice deferred (%s)", type(exc).__name__)
            try:
                async with lock:
                    if not await current():
                        return False
                    text, entities = receipt_payload(ctrl.order_chat.result_text(latest, record, pdf_attached=True), adjusted)
                    attached = await self._edit(bot, store, latest, message_id, text, file=file, entities=entities)
                    if attached:
                        self.waiting_receipts.pop(target, None)
                        logger.info("Telegram confirmed saved order PDF (job %s, attempt %s)", job.row_id, job.attempt)
            except TelegramForbiddenError:
                raise
            except Exception:
                await show_delayed()
                raise
            return attached
        except (PermissionDenied, TelegramForbiddenError):
            return True
        finally:
            log_phase("complete")
