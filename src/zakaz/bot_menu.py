"""Telegram navigation and actions bound to a particular draft or fill attempt."""
from __future__ import annotations

from aiogram import F
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
)

from zakaz.one_c_fill import require_fill_profile
from zakaz.one_c_search import validated_plate_query
from zakaz.one_c_worker import OneCReadError
from zakaz.order_chat import recheck_status
from zakaz.service import ConflictError, PermissionDenied

WORKER_KEYS = (("Новая пачка", "Черновики"), ("История по авто", "Очередь 1С"), ("Помощь",))
ADMIN_KEYS = (("Выдать доступ", "Отозвать доступ"), ("Помощь",))
MENU_LABELS = {label for row in (*WORKER_KEYS, *ADMIN_KEYS) for label in row}


def main_keyboard(role):
    if role not in {"worker", "admin"}:
        return ReplyKeyboardRemove(remove_keyboard=True)
    layout = WORKER_KEYS if role == "worker" else ADMIN_KEYS
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in layout],
        resize_keyboard=True, is_persistent=True,
    )


def button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def keyboard(*rows):
    return InlineKeyboardMarkup(inline_keyboard=list(rows))


# A card offers at most two steps: send the order on, or correct it. Technical actions
# (journal, JSON, 1C comparison) stay available as commands, not as buttons.
CONFIRM_LABEL = "✅ Данные верны"
SUBMIT_LABEL = "✅ Передать в 1С"
EDIT_LABEL = "✏️ Исправить"
OPEN_ORDER_LABEL = "Открыть заказ"
RECHECK_LABEL = "🔄 Проверить и завершить в 1С"
ORIGINAL_ORDER_LABEL = "📋 Посмотреть исходный заказ"
RECHECK_BACK_LABEL = "Назад к действиям"


def draft_actions_button(record):
    # Cards sent before this change still carry this button; its menu keeps working.
    return button("Действия с черновиком", f"dv:m:{record.id}:{record.version}")


def job_button(text, action, job):
    mode = "s" if job.mode == "test_save" else "p"
    return button(text, f"j{action}{mode}:{job.draft_id}:{job.version}:{job.attempt}")


def recheck_button(text, action, job):
    count = job.save_evidence.recheck_count if job.save_evidence is not None else 0
    return button(text, f"j{action}:{job.draft_id}:{job.version}:{job.attempt}:{count}")


def job_keyboard(job, record, *, can_retry=True, can_recheck=False):
    if job.saved_order:
        return None
    if recheck_status(job):
        if record.version != job.version:
            return None
        rows = []
        if can_recheck and job.may_recheck:
            rows.append([recheck_button(RECHECK_LABEL, "x", job)])
        if job.state == "uncertain" and not job.saved_number:
            rows.append([job_button("Указать номер из 1С", "n", job)])
        rows.append([recheck_button(ORIGINAL_ORDER_LABEL, "o", job)])
        return keyboard(*rows)

    rows = []
    if job.state == "uncertain":
        if job.mode == "test_save":
            if not job.saved_number:
                rows.append([job_button("Указать номер из 1С", "n", job)])
        else:
            rows.append([job_button("Форма проверена и заполнена", "c", job)])
    if (can_retry and record.version == job.version and job.mode == "preview"
            and job.state in {"failed", "uncertain"}):
        rows.append([job_button("Повторить предпросмотр", "r", job)])
    if can_retry and record.version == job.version and job.may_retry_save:
        label = (RECHECK_LABEL if job.save_evidence and job.save_evidence.issue == "save_not_sent"
                 else "Повторить тестовую запись")
        rows.append([job_button(label, "r", job)])
    rows.append([button(OPEN_ORDER_LABEL, f"done:{record.id}")])
    return keyboard(*rows)


def original_button(query: CallbackQuery) -> bool:
    message = query.message
    return bool(isinstance(message, Message) and message.chat.type == "private"
                and message.chat.id == query.from_user.id and not message.forward_origin
                and message.from_user and message.from_user.id == query.bot.id and message.reply_markup
                and any(b.callback_data == query.data for row in message.reply_markup.inline_keyboard for b in row))


class MenuInput(StatesGroup):
    value = State()
    confirm = State()
    queue_clear = State()


class TelegramMenu:
    def __init__(self, controller, format_status):
        self.ctrl = controller
        self.format_status = format_status

    def register(self, router):
        router.message.register(self.open_input, F.text.in_({"Выдать доступ", "Отозвать доступ", "История по авто"}))
        router.message.register(self.queue, F.text == "Очередь 1С")
        router.message.register(self.input_value, MenuInput.value, F.text & ~F.text.startswith("/")
                                & ~F.text.in_(MENU_LABELS), self._prompt_reply)
        router.callback_query.register(self.input_click, F.data.in_({"mi:cancel", "mi:confirm"}))
        router.callback_query.register(self.draft_click, F.data.startswith("dv:"))
        router.callback_query.register(self.job_click, F.data.regexp(r"^j[icnr][ps]:"))
        router.callback_query.register(self.recheck_click, F.data.regexp(r"^j[xob]:"))
        router.callback_query.register(self.clear_click, F.data.startswith("qc:"))

    def status_keyboard(self, job, record):
        enabled = self.ctrl._can_save_draft(record) if job.mode == "test_save" else self.ctrl.fill_preview_available
        return job_keyboard(job, record, can_retry=enabled, can_recheck=self.ctrl.test_save_available)

    async def _authorized(self, query, role):
        if not original_button(query) or await self.ctrl._role(query.from_user.id) != role:
            await query.answer("Кнопка недоступна.", show_alert=True)
            return False
        return True

    @staticmethod
    async def _prompt_reply(message: Message, state: FSMContext):
        if not message.reply_to_message:
            return True
        return message.reply_to_message.message_id == (await state.get_data()).get("prompt_id")

    async def _prompt(self, message, state, data, text, *, confirming=False):
        rows = [[button("Отмена", "mi:cancel")]]
        if confirming:
            rows.insert(0, [button("Подтвердить", "mi:confirm")])
        prompt = await message.answer(text, reply_markup=keyboard(*rows))
        if isinstance(prompt, Message):
            await state.set_data(dict(data, prompt_id=prompt.message_id))
            await state.set_state(MenuInput.confirm if confirming else MenuInput.value)

    async def open_input(self, message: Message, state: FSMContext):
        role = "worker" if message.text == "История по авто" else "admin"
        owner = await self.ctrl._guard(message, admin=role == "admin")
        if owner is None or owner != message.chat.id:
            return
        if role == "worker" and not self.ctrl.one_c_available:
            await message.answer("История 1С в этом запуске недоступна.")
            return
        text = ("Введите госномер или его часть, например М501 или 501." if role == "worker"
                else f"{message.text}. Введите числовой Telegram ID сотрудника.")
        await self._prompt(message, state, {"action": message.text, "role": role}, text)

    async def input_value(self, message: Message, state: FSMContext):
        data = await state.get_data()
        role, action = data["role"], data["action"]
        owner = await self.ctrl._guard(message, admin=role == "admin")
        if owner is None or owner != message.chat.id:
            await state.clear()
            return
        value = (message.text or "").strip()
        if action == "История по авто":
            if not validated_plate_query(value):
                await self._prompt(message, state, data, "Введите госномер или его часть, например 501.")
                return
            await state.clear()
            await self.ctrl._start_history(message)
            return
        if role == "admin":
            if not value.isascii() or not value.isdigit() or len(value) > 19 or not 0 < int(value) < 2**63:
                await self._prompt(message, state, data, "Введите положительный числовой Telegram ID сотрудника.")
                return
            text = f"{action} сотруднику с Telegram ID {int(value)}?"
        else:
            if not value or len(value) > 40 or any(ch.isspace() for ch in value):
                await self._prompt(message, state, data, "Введите номер записанного заказ-наряда из 1С.")
                return
            text = f"Сохранить номер {value} для сверки? Запись и PDF это не подтвердит."
        await self._prompt(message, state, dict(data, value=value), text, confirming=True)

    async def input_click(self, query: CallbackQuery, state: FSMContext):
        data = await state.get_data()
        if (not original_button(query) or data.get("prompt_id") != query.message.message_id
                or await state.get_state() not in {MenuInput.value.state, MenuInput.confirm.state}):
            await query.answer("Этот вопрос уже закрыт.", show_alert=True)
            return
        if not await self._authorized(query, data["role"]):
            return
        if query.data == "mi:cancel":
            await state.clear()
            await query.answer()
            await query.message.edit_text("Отменено.")
            return
        if await state.get_state() != MenuInput.confirm.state:
            await query.answer("Подтверждение недоступно.", show_alert=True)
            return
        await query.answer()
        try:
            if data["role"] == "admin":
                target = int(data["value"])
                if data["action"] == "Выдать доступ":
                    await self.ctrl.service.add_worker(query.from_user.id, target)
                    text = "Рабочий пользователь добавлен."
                else:
                    await self.ctrl.service.remove_worker(query.from_user.id, target)
                    text = "Доступ удалён. Ещё не начатые задания остановлены."
                await state.clear()
                await query.message.edit_text(text)
            else:
                user_id = query.from_user.id
                record = await self.ctrl._owned_draft(user_id, data["draft"])
                store = self.ctrl._fill_store()
                job = await store.get(user_id, record.id, data["version"], mode="test_save")
                if job is None or job.attempt != data["attempt"] or job.state != "uncertain":
                    raise ConflictError("Статус уже изменён")
                job = await store.confirm(user_id, job.draft_id, job.version,
                                          f"menu:{query.message.message_id}", mode=job.mode,
                                          saved_number=data["value"])
                await state.clear()
                await self.ctrl.fill_status_messages.reconciled(query.message, job, record, replace=True)
        except ValueError as exc:
            if data["role"] == "worker":
                await self._prompt(query.message, state, data, str(exc))
            else:
                await self.ctrl._error(query.message, exc)
        except Exception as exc:
            await self.ctrl._error(query.message, exc)

    async def queue(self, message: Message, state: FSMContext):
        user_id = await self.ctrl._guard(message)
        if user_id is None or user_id != message.chat.id:
            return
        await state.clear()
        try:
            await self.show_queue(message, user_id)
        except Exception as exc:
            await self.ctrl._error(message, exc)

    async def show_queue(self, message, user_id, *, replace=False):
        jobs = await self.ctrl._fill_store().list_for_owner(user_id)
        lines, buttons = [], []
        for job in jobs:
            record = await self.ctrl._owned_draft(user_id, job.draft_id)
            lines.append(self.format_status(job, record, compact=True))
            number = record.content.source_number if job.version == record.version else None
            mode = "тестовая запись" if job.mode == "test_save" else "предпросмотр"
            label = f"№ {number[:40]}" if number else f"Задание № {job.row_id}"
            buttons.append([job_button(f"{label} · в. {job.version} · {mode}", "i", job)])
        if any(job.state in {"done", "failed", "uncertain", "discrepancy", "duplicate"} or
               (job.state == "queued" and not job.commit_started and not job.saved_number) for job in jobs):
            buttons.append([button("Очистить очередь", "qc:open")])
        await self.ctrl._send(message, user_id, "\n".join(lines) or "У вас пока нет заданий на заполнение 1С.",
                              replace=replace, reply_markup=keyboard(*buttons) if buttons else None, parse_mode=None)

    async def clear_click(self, query: CallbackQuery, state: FSMContext):
        if not await self._authorized(query, "worker"):
            return
        message, owner = query.message, query.from_user.id
        store = self.ctrl._fill_store()
        try:
            if query.data == "qc:open":
                snapshot = await store.preview_clear(owner)
                await query.answer()
                if not (snapshot.finished or snapshot.queued):
                    await self.show_queue(message, owner, replace=True)
                    return
                prompt = await self.ctrl._send(
                    message, owner, "Очистить вашу очередь 1С? Ожидающие задания будут сняты. История заказов сохранится.",
                    replace=True, parse_mode=None, reply_markup=keyboard([
                        button("Очистить", f"qc:yes:{snapshot.token}"), button("Назад", "qc:back"),
                    ]),
                )
                await state.set_state(MenuInput.queue_clear)
                await state.set_data({"message_id": prompt.message_id if isinstance(prompt, Message) else message.message_id,
                                      "token": snapshot.token})
                return

            data = await state.get_data()
            if (await state.get_state() != MenuInput.queue_clear.state or data.get("message_id") != message.message_id
                    or query.data not in {"qc:back", f"qc:yes:{data.get('token')}"}):
                await query.answer("Откройте очередь заново.", show_alert=True)
                return
            if query.data != "qc:back":
                async with self.ctrl.batch_delivery.lock_for(owner):
                    await store.clear_queue(owner, data["token"])
            await state.clear()
            await query.answer()
            await self.show_queue(message, owner, replace=True)
        except ConflictError as exc:
            await state.clear()
            await query.answer(str(exc), show_alert=True)
            await self.show_queue(message, owner, replace=True)
        except Exception as exc:
            await self.ctrl._error(message, exc)

    async def audit(self, message, user_id, draft_id):
        events = await self.ctrl.service.audit_events(user_id, draft_id)
        lines = ["Журнал черновика:"]
        for event in events[-15:]:
            def get(key, default=""):
                return event.get(key, default) if isinstance(event, dict) else getattr(event, key, default)
            lines.append(f"{get('created_at')} · {get('actor_type')} {get('actor_id')} · "
                         f"{get('action', get('event_type'))}")
        await self.ctrl._send(message, user_id, "\n".join(lines)[:3900], scope=draft_id)

    async def draft_click(self, query: CallbackQuery, state: FSMContext):
        if not await self._authorized(query, "worker"):
            return
        await query.answer()
        message, user_id = query.message, query.from_user.id
        try:
            _, action, draft_id, version = query.data.split(":")
            record = await self.ctrl.service.get_draft(user_id, draft_id)
            if record.version != int(version):
                raise ConflictError("Черновик изменён")
            if action == "m":
                base = f"{record.id}:{record.version}"
                rows = [[button("Журнал", f"dv:a:{base}"), button("Выгрузить JSON", f"dv:e:{base}")],
                        [button("Только отметить проверку", f"dv:c:{base}")]]
                batch = await self.ctrl.service.get_batch(user_id, record.batch_id)
                if self.ctrl.fill_preview_available and batch.owner_id == user_id:
                    rows.append([button("Предпросмотр в 1С", f"dv:p:{base}")])
                rows.append([button("Назад к заказу", f"done:{record.id}")])
                await self.ctrl._send(message, user_id, "Действия с черновиком", replace=True,
                                      reply_markup=keyboard(*rows))
            elif action == "a":
                await self.audit(message, user_id, draft_id)
            elif action == "e":
                await self.ctrl._export(message, user_id, draft_id)
            elif action == "c":
                await self.ctrl.service.review_draft(user_id, draft_id, record.version)
                await self.ctrl._show_draft(message, user_id, draft_id, replace=True)
            elif action == "p" and self.ctrl.fill_preview_available:
                record = await self.ctrl._one_c_record(user_id, draft_id, record.version)
                require_fill_profile(record.content)
                if await self.ctrl._show_preview_work_question(message, user_id, record):
                    return
                job = await self.ctrl._fill_store().enqueue(user_id, draft_id, record.version)
                await self.ctrl.start_fill_queue(message.bot)
                await self.ctrl._send(message, user_id, self.format_status(job, record),
                                      reply_markup=self.status_keyboard(job, record), parse_mode=None)
        except OneCReadError as exc:
            await self.ctrl._send(message, user_id, str(exc))
        except Exception as exc:
            await self.ctrl._error(message, exc)

    async def job_click(self, query: CallbackQuery, state: FSMContext):
        if not await self._authorized(query, "worker"):
            return
        await query.answer()
        message, user_id = query.message, query.from_user.id
        try:
            tag, draft_id, raw_version, raw_attempt = query.data.split(":")
            action = tag[1]
            mode = "preview" if tag[2] == "p" else "test_save"
            record = await self.ctrl._owned_draft(user_id, draft_id)
            store = self.ctrl._fill_store()
            job = await store.get(user_id, draft_id, int(raw_version), mode=mode)
            if job is None:
                raise ConflictError("Задание недоступно")
            if action == "i":
                await self.ctrl.fill_status_messages.receipt(
                    message, job, record, replace=True, actions=True, keep_existing=True,
                )
                return
            if job.attempt == int(raw_attempt):
                receipt = f"menu:{job.mode}:{job.attempt}"
                retry_preview = mode == "preview" and self.ctrl.fill_preview_available and job.state in {"failed", "uncertain"}
                retry_save = job.may_retry_save and self.ctrl._can_save_draft(record)
                if action == "r" and record.version == job.version and (retry_preview or retry_save):
                    if retry_preview and await self.ctrl._show_preview_work_question(message, user_id, record, job=job):
                        return
                    job = await store.retry(user_id, draft_id, job.version, receipt, mode=mode)
                    await self.ctrl.start_fill_queue(message.bot)
                    await self.ctrl.fill_status_messages.receipt(message, job, record, replace=True, actions=True)
                    return
                elif action == "c" and mode == "preview" and job.state == "uncertain":
                    job = await store.confirm(user_id, draft_id, job.version, receipt, mode=mode)
                elif action == "n" and mode == "test_save" and job.state == "uncertain" and not job.saved_number:
                    title = self.format_status(job, record, compact=True)
                    await self._prompt(message, state, {"role": "worker", "action": "number", "draft": draft_id,
                        "version": job.version, "attempt": job.attempt, "title": title},
                        f"{title}\nВведите номер сохранённого заказа из журнала 1С.")
                    return
            await self.ctrl._send(message, user_id, self.format_status(job, record), replace=True,
                                  reply_markup=self.status_keyboard(job, record), parse_mode=None)
        except Exception as exc:
            await self.ctrl._error(message, exc)

    async def reopen_recheck(self, message, user_id, draft_id) -> bool:
        """Recover the current status from an older receipt with «Открыть заказ»."""
        if (message.chat.id != user_id or message.forward_origin
                or not message.from_user or message.from_user.id != message.bot.id or not message.reply_markup):
            return False
        if not any(
            item.text == OPEN_ORDER_LABEL and item.callback_data == f"done:{draft_id}"
            for row in message.reply_markup.inline_keyboard for item in row
        ):
            return False
        record = await self.ctrl._owned_draft(user_id, draft_id)
        store = self.ctrl._fill_store()
        job = await store.reserved_for_draft(user_id, draft_id)
        if job is None:
            job = await store.get(user_id, draft_id, record.version, mode="test_save")
        if job is None or not (recheck_status(job) or job.saved_order):
            return False
        await self.ctrl.fill_status_messages.receipt(
            message, job, record, replace=True, actions=True, keep_existing=True,
        )
        return True

    async def recheck_click(self, query: CallbackQuery):
        if not await self._authorized(query, "worker"):
            return
        message, owner = query.message, query.from_user.id
        try:
            action, draft_id, version, attempt, count = query.data.split(":")
            version, attempt, count = int(version), int(attempt), int(count)
            record = await self.ctrl._owned_draft(owner, draft_id)
            store = self.ctrl._fill_store()
            job = await store.get(owner, draft_id, version, mode="test_save")
            if (job is None or job.owner_id != owner or job.version != record.version
                    or job.version != version or job.attempt != attempt):
                raise ConflictError("Кнопка устарела")
            current_count = job.save_evidence.recheck_count if job.save_evidence is not None else 0
            if action != "jb" and (current_count != count or not recheck_status(job)):
                raise ConflictError("Кнопка устарела")
            if action == "jx":
                if not self.ctrl.test_save_available or not job.may_recheck:
                    await query.answer("Повторная сверка сейчас недоступна.", show_alert=True)
                    return
                job = await store.request_recheck(job, expected_count=current_count)
        except PermissionDenied:
            await query.answer("Кнопка недоступна.", show_alert=True)
            return
        except ValueError:
            await query.answer("Откройте актуальный статус в «Очередь 1С».", show_alert=True)
            return
        except Exception as exc:
            await query.answer()
            await self.ctrl._error(message, exc)
            return
        await query.answer()
        try:
            if action == "jo":
                await self.ctrl.order_chat.show_original(
                    message, job, record, keyboard=keyboard([recheck_button(RECHECK_BACK_LABEL, "b", job)]),
                )
                return
            if action == "jx":
                await self.ctrl.start_fill_queue(message.bot)
            await self.ctrl.fill_status_messages.receipt(
                message, job, record, replace=action == "jx", actions=True, keep_existing=action == "jb",
            )
        except Exception as exc:
            await self.ctrl._error(message, exc)
