"""One Telegram message per order: its card while it needs the worker, then its result.

The bot answers the worker's own photo, so Telegram shows that photo above each order.
Prompts, answers and notices that only served an open card are deleted once the card
moves on. A finished batch then reads as the worker's photos followed by one result
per order.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from decimal import Decimal, InvalidOperation

from aiogram.exceptions import TelegramAPIError
from aiogram.types import BufferedInputFile, Message, MessageEntity, ReplyParameters

from zakaz.draft_card import _money

logger = logging.getLogger(__name__)

_RUNNING = {"queued", "preparing", "running"}
_REMEMBERED = 2000
PDF_RETRY_LABEL = "Повторить доставку PDF"
PDF_PHASES = {
    "fill_queue": ("жду завершения очереди заполнения", "очередь заполнения"),
    "cached_lookup": ("ищу сохранённый заказ в кэше", "поиск сохранённого заказа в кэше"),
    "browser_wait": ("жду освобождения браузера 1С", "ожидание браузера 1С"),
    "search": ("ищу сохранённый заказ в 1С", "поиск сохранённого заказа в 1С"),
    "print": ("открываю заказ и формирую печатную форму", "формирование печатной формы"),
    "verification": ("сверяю PDF с заказом", "сверка PDF с заказом"),
    "telegram": ("отправляю файл в Telegram", "отправка файла в Telegram"),
}
PDF_MILEAGE_NOTICE = "❗❗ Пробег: автоматически добавили +10\u202f000 км ❗❗"


def reply_to(message_id: int | None) -> ReplyParameters | None:
    if not message_id:
        return None
    return ReplyParameters(message_id=message_id, allow_sending_without_reply=True)


def order_heading(draft) -> str:
    parts = []
    if draft.source_number:
        parts.append(f"№ {draft.source_number}")
    if draft.plate:
        parts.append(draft.plate)
    if draft.mileage is not None:
        parts.append(f"{draft.mileage:,} км".replace(",", " "))
    if draft.total is not None:
        parts.append(_money(draft.total))
    return " · ".join(parts) or "Заказ-наряд"


def saved_text(record) -> str:
    """Result of an order confirmed in the bot while 1C is not connected."""
    return f"✅ {order_heading(record.content)}\nДанные проверены и сохранены в боте. В 1С не отправлялся."


def with_pdf_mileage_notice(text: str, adjusted: bool) -> tuple[str, list[MessageEntity] | None]:
    if not adjusted:
        return text, None
    prefix = text + "\n\n"
    bold = MessageEntity(type="bold", offset=len(prefix.encode("utf-16-le")) // 2,
                         length=len(PDF_MILEAGE_NOTICE.encode("utf-16-le")) // 2)
    return prefix + PDF_MILEAGE_NOTICE, [bold]


def job_pdf_mileage_adjusted(job, record) -> bool:
    if job.state not in {"done", "uncertain", "discrepancy", "failed", "duplicate"}:
        return False
    if job.prepared_plan is not None:
        return bool(job.prepared_plan.get("pdf_mileage_adjustment"))
    return job.mode == "preview" and record.version == job.version and record.content.pdf_mileage_adjustment is not None


def base_line(job) -> str:
    payload = getattr(job, "prepared_plan", None) or {}
    base = payload.get("target_base")
    return f"\nБаза 1С · {base}" if payload.get("route") and base in ("Alpha", "Beta") else ""


def _saved_heading(job, record) -> str:
    if record.version == job.version:
        return order_heading(record.content) + base_line(job)
    # The receipt still refers to the submitted version if the draft has since changed.
    plan = job.prepared_plan or {}
    header = plan.get("header") or {}
    parts = [f"Версия {job.version}"]
    if plate := header.get("plate"):
        parts.append(plate)
    if isinstance(mileage := header.get("mileage"), int):
        parts.append(_km(mileage))
    if (total := plan.get("payable_total")) is not None:
        try:
            parts.append(_money(Decimal(total)))
        except (InvalidOperation, ValueError, TypeError):
            pass
    return " · ".join(parts) + base_line(job)


def _km(value: int) -> str:
    return f"{value:,} км".replace(",", " ")


def save_check_lines(job, record) -> str:
    """Summarize save evidence without treating an operator-provided number as proof."""
    evidence = job.save_evidence
    if job.state == "discrepancy":
        text = f"Заказ 1С № {job.saved_number} записан. Нужна сверка." if job.saved_number else "Нужна сверка заказа в 1С."
        if evidence and evidence.planned_mileage is not None and evidence.actual_mileage is not None:
            text += f"\nПробег: ожидалось {_km(evidence.planned_mileage)}, в 1С — {_km(evidence.actual_mileage)}."
        return text + "\nPDF не выдан. Проверьте уже записанный заказ в 1С."

    text = ("Номер заказа 1С подтверждён: № " + job.saved_number + ". Не удалось завершить сверку."
            if job.saved_number else
            "Не удалось однозначно определить, какой заказ сохранился. Проверьте журнал 1С.")
    header = ((job.prepared_plan or {}).get("header") or {})
    plate = header.get("plate") or (record.content.plate if record.version == job.version else None)
    reason = " ".join((header.get("reason") or "").split())[:250]
    if not job.saved_number and (plate or reason):
        hints = ([f"госномер {plate}"] if plate else []) + ([f"причина обращения «{reason}»"] if reason else [])
        text += "\nДля поиска: " + "; ".join(hints) + "."
    if evidence and evidence.candidate_number and evidence.candidate_number != job.saved_number:
        text += f"\nУказанный номер для сверки: № {evidence.candidate_number}."
    if window := save_window_lines(job):
        text += "\n" + window
    elif job.detail:
        text += "\n" + job.detail[:450]
    return text + "\nPDF не выдан. Бот не будет повторять запись."


def recheck_status(job) -> bool:
    return job.mode == "test_save" and (
        job.rechecking or job.may_recheck or (
            job.state in {"uncertain", "discrepancy"} and job.commit_started and (
                bool(job.saved_number) or bool(job.save_evidence and job.save_evidence.recheck_count)
            )
        )
    )


_RECHECK_REASONS = {
    "response_status_mismatch": "1С показала другой статус после записи. Сверьте статус «Ремонт завершён».",
    "readback_status_mismatch": "Сохранённый статус отличается от «Ремонт завершён».",
    "readback_status_unconfirmed": "Не удалось подтвердить статус «Ремонт завершён».",
    "maintenance_unconfirmed": "В поле «Ремонт» проверьте обе отметки «ТО» и «Техническое Обслуживание».",
    "readback_mileage_unconfirmed": "Не удалось прочитать пробег сохранённого заказа.",
    "readback_unconfirmed": "Не удалось повторно прочитать документ.",
}


def recheck_text(job, record) -> str:
    evidence = job.save_evidence
    source = f"Исходный заказ {_saved_heading(job, record)}"
    saved = (f"Заказ в 1С № {job.saved_number}." if job.saved_number
             else "Номер заказа 1С пока не подтверждён.")
    if not job.saved_number and evidence is not None and evidence.candidate_number:
        saved += f"\nНомер для поиска в 1С № {evidence.candidate_number}."
    if job.rechecking:
        progress = ("Заказ в очереди на повторную сверку." if job.state == "queued"
                    else "Проверяю сохранённый заказ в 1С…")
        return f"⏳ Повторная сверка\n{source}\n{saved}\n{progress}"

    window = save_window_lines(job)
    reason = window
    if not reason and evidence is not None:
        if evidence.recheck_count and job.detail:
            reason = _safe_status_fragment(job.detail, 450)
        if evidence.mileage_discrepancy and job.state == "discrepancy":
            mileage = f"Пробег: ожидалось {_km(evidence.planned_mileage)}, в 1С — {_km(evidence.actual_mileage)}."
            reason = f"{reason}\n{mileage}" if reason else mileage
        elif not reason:
            reason = _RECHECK_REASONS.get(evidence.issue) or (
                "Не удалось повторно прочитать документ."
                if evidence.failure_stage == "readback" else ""
            )
    reason = reason or _safe_status_fragment(job.detail, 450) or "Не удалось подтвердить реквизиты сохранённого заказа."
    if not job.may_recheck and not window:
        reason += "\nВ журнале 1С проверьте документ по исходному заказу, его статус и пробег."
    return f"⚠️ Требуется повторная сверка\n{source}\n{saved}\n{reason}{_older_order_note(job)}"


def _safe_status_fragment(value: str, limit: int) -> str:
    value = " ".join(value.split())[:limit]
    value = re.sub(r"(?i)(?:https?://|www\.)\S+|(?:[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})", "[скрыто]", value)
    return re.sub(r"(?i)(пароль|токен|password|token)\s*[:=]\s*\S+", r"\1: [скрыто]", value)


def save_window_lines(job) -> str:
    evidence = job.save_evidence
    if not evidence or evidence.issue != "additional_window":
        return ""
    step = " ".join((evidence.window_step or "").split())[:150]
    shown = _safe_status_fragment(evidence.window_text or "", 280)
    return (f"1С открыла неизвестное окно. Этап: {step or 'не установлен'}."
            + (f"\nТекст в окне: «{shown}»." if shown else "\nТекст окна не удалось прочитать.")
            + "\nПроверьте окно в 1С.")


def _older_order_note(job) -> str:
    evidence = job.save_evidence
    if not evidence:
        return ""
    if re.fullmatch(r"[0-9]{11}", evidence.closed_order_number or ""):
        if evidence.closed_order_verified_only:
            return f"\nПодтвердил статус «Ремонт завершен» у заказ-наряда {evidence.closed_order_number}."
        return f"\nПоменял статус заказ-наряда {evidence.closed_order_number} чтобы продолжить внесение"
    if re.fullmatch(r"[0-9]{11}", evidence.closing_order_number or ""):
        return f"\nНе подтверждена смена статуса заказ-наряда {evidence.closing_order_number}. Проверьте его в 1С."
    return ""


def receipt_payload(text: str, adjusted: bool):
    text, mileage = with_pdf_mileage_notice(text, adjusted)
    entities = []
    offset = 0
    for line in text.split("\n"):
        length = len(line.encode("utf-16-le")) // 2
        if length and (offset == 0 or line.startswith("Сейчас: ")):
            entities.append(MessageEntity(type="bold", offset=offset, length=length))
        offset += length + 1
    return text, entities + (mileage or [])


def _id(sent) -> int | None:
    if isinstance(sent, Message):
        return sent.message_id
    return sent if isinstance(sent, int) and not isinstance(sent, bool) else None


class OrderChat:
    def __init__(self, controller):
        self.controller = controller
        # (owner, draft id) -> the message that shows this order.
        self.cards: dict[tuple[int, str], int] = {}
        # (owner, draft or batch id) -> messages to delete when that card or batch moves on.
        self.clutter: dict[tuple[int, str], set[int]] = {}
        # owner -> the order whose card the worker is working on now.
        self.open: dict[int, str] = {}

    async def photo(self, owner: int, draft_id: str) -> int | None:
        try:
            return await self.controller.service.draft_photo_message(owner, draft_id)
        except Exception as exc:
            logger.warning("Order photo lookup failed (%s)", type(exc).__name__)
            return None

    async def show_original(self, message, job, record, *, keyboard) -> None:
        owner = job.owner_id
        ctrl = self.controller
        pages = await ctrl.service.draft_source_pages(owner, job.draft_id, job.version)
        files = []
        for index, page in enumerate(pages, start=1):
            if page.path is None:
                continue
            try:
                content = await asyncio.to_thread(page.path.read_bytes)
            except FileNotFoundError:
                continue
            if hashlib.sha256(content).hexdigest() != page.sha256:
                continue
            files.append(BufferedInputFile(content, filename=f"Исходный-заказ-{index}{page.path.suffix}"))

        if await ctrl._role(owner) != "worker":
            return
        caption = f"📋 Исходный заказ {order_heading(record.content)[:300]}"
        if not files:
            await ctrl._send(message, owner, f"{caption}\nИсходный файл недоступен.", reply_markup=keyboard,
                             parse_mode=None)
            return
        if len(files) < len(pages):
            caption += "\nЧасть исходных файлов недоступна."
        for index, file in enumerate(files):
            await message.answer_document(
                file, caption=caption if index == 0 else None, parse_mode=None,
                reply_markup=keyboard if index == len(files) - 1 else None,
            )

    def card(self, owner: int, draft_id: str) -> int | None:
        return self.cards.get((owner, draft_id))

    def is_card(self, owner: int, message_id: int) -> bool:
        return message_id in self._kept(owner)

    def _kept(self, owner: int) -> set[int]:
        return {message_id for (who, _), message_id in self.cards.items() if who == owner}

    def remember(self, owner: int, draft_id: str, sent) -> None:
        message_id = _id(sent)
        if not message_id:
            return
        # A message shows one order at a time.
        for key, value in list(self.cards.items()):
            if key[0] == owner and value == message_id and key[1] != draft_id:
                del self.cards[key]
        self.cards.pop((owner, draft_id), None)
        self.cards[(owner, draft_id)] = message_id
        # Only recent orders are redrawn in place; older ones get a fresh message if reopened.
        while len(self.cards) > _REMEMBERED:
            del self.cards[next(iter(self.cards))]
        for (who, _), ids in self.clutter.items():
            if who == owner:
                ids.discard(message_id)

    def forget(self, owner: int, draft_id: str) -> None:
        self.cards.pop((owner, draft_id), None)

    def note(self, owner: int, scope: str | None, sent) -> None:
        message_id = _id(sent)
        if not scope or not message_id or message_id in self._kept(owner):
            return
        self.clutter.setdefault((owner, scope), set()).add(message_id)

    def scope(self, owner: int) -> str | None:
        return self.open.get(owner)

    async def sweep(self, bot, owner: int, scope: str | None) -> None:
        if not scope:
            return
        ids = sorted(self.clutter.pop((owner, scope), set()) - self._kept(owner))
        if not ids or bot is None:
            return
        for start in range(0, len(ids), 100):
            try:
                await bot.delete_messages(chat_id=owner, message_ids=ids[start:start + 100])
            except TelegramAPIError as exc:
                # Telegram keeps messages older than 48 hours; they stay in the chat.
                logger.info("Chat cleanup skipped (%s)", type(exc).__name__)

    async def finish(self, bot, owner: int, draft_id: str) -> None:
        """The order left the worker's hands: drop its prompts and close its card."""
        if self.open.get(owner) == draft_id:
            del self.open[owner]
        await self.sweep(bot, owner, draft_id)

    def result_text(self, job, record, *, pdf_phase=None, pdf_delayed=False,
                    pdf_pending=False, pdf_attached=False) -> str:
        if recheck_status(job):
            return recheck_text(job, record)
        current = record.version == job.version
        heading = order_heading(record.content) if current else f"Версия {job.version}"
        heading += base_line(job)
        save = job.mode == "test_save"
        if job.state == "queued":
            return f"⏳ {heading}\n" + ("Стоит в очереди на запись в 1С." if save
                                        else "Стоит в очереди на заполнение формы в 1С.")
        if job.state in _RUNNING:
            return f"⏳ {heading}\n" + ("Записываю в 1С…" if save else "Заполняю форму в 1С…")
        note = _older_order_note(job) if save else ""
        if job.state == "duplicate":
            return f"✅ {heading}\n{job.detail}"
        if job.state == "discrepancy":
            return f"⚠️ {_saved_heading(job, record)}\n{save_check_lines(job, record)}{note}"
        if job.state == "uncertain" and save:
            title = ("Сверка заказа в 1С не завершена" if job.saved_number else "Запись заказа в 1С не подтверждена")
            return f"⚠️ {title}\n{_saved_heading(job, record)}\n{save_check_lines(job, record)}{note}"
        if job.state == "failed" and save and job.save_evidence and job.save_evidence.issue == "save_not_sent":
            return (f"⚠️ {heading}\nКоманда записи не была отправлена в 1С.\n"
                    "Бот повторно проверит журнал 1С перед завершением.")
        if job.state == "failed" and save and (window := save_window_lines(job)):
            return f"❌ {heading}\nЗаказ не записан.\n{window}{note}"
        if job.state == "done" and save:
            heading = _saved_heading(job, record)
            saved = f"Записан в 1С без проведения, № {job.saved_number}."
            if pdf_attached:
                return f"✅ {heading}\n{saved} PDF проверен.{note}"
            phase = PDF_PHASES.get(pdf_phase)
            if pdf_delayed:
                last = f" Последний этап: {phase[1]}." if phase else ""
                return (f"⏳ {heading}\nPDF ещё не доставлен.{last}\nЗаказ 1С № {job.saved_number} записан.\n"
                        f"Можно повторить доставку файла: заказ уже записан и не будет записан ещё раз.{note}")
            if pdf_pending:
                now = f"\nСейчас: {phase[0]}." if phase else ""
                return (f"⏳ {heading}\nГотовлю PDF заказа 1С № {job.saved_number}.{now}\n"
                        f"Файл появится в этом сообщении после проверки. Повторно отправлять заказ в 1С не нужно.{note}")
            return f"✅ {heading}\n{saved}{note}"
        if job.state == "done":
            # A rehearsal leaves an unsaved form whose open checks the worker still needs.
            line = (job.detail or "Форма в 1С заполнена, без записи.")[:1600]
            return f"✅ {heading}\n{line}"
        if job.state == "cancelled":
            return f"⏹ {heading}\nСнят с очереди 1С."
        icon = "❌" if job.state == "failed" else "⚠️"
        return f"{icon} {heading}\n{self.controller.menu.format_status(job, record)}{note}"

    def result_keyboard(self, job, record):
        if recheck_status(job) or job.state in {"failed", "uncertain"}:
            return self.controller.menu.status_keyboard(job, record)
        return None
