"""Telegram work choices tied to an owner, draft version, line and catalogue."""

import asyncio
import base64
import secrets
import struct
from uuid import UUID

from aiogram import F
from aiogram.types import (
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from sqlalchemy import delete, select

from zakaz.bot_menu import MENU_LABELS
from zakaz.one_c_fill import require_fill_profile
from zakaz.one_c_worker import OneCReadError
from zakaz.order_preflight import (
    WorkQuestion,
    catalog_tag,
    confirm_work,
    resolve_works,
    search_works,
)
from zakaz.order_preflight_models import WorkSearchPrompt
from zakaz.service import ConflictError, PermissionDenied
from zakaz.work_choices import is_part_substitution

_ADDRESS = struct.Struct("!16sII8s8s")
_SEARCH_PROMPT = "Какая работа нужна из справочника 1С?"
_MAX_CHOICES = 6


def _button(label, action, record, question, card=None):
    if action == "d":
        tag = secrets.token_bytes(8)
    else:
        tag = catalog_tag(card) if card else bytes(8)
    binary = _ADDRESS.pack(UUID(record.id).bytes, record.version, question.index, question.stamp, tag)
    token = base64.urlsafe_b64encode(binary).decode().rstrip("=")
    return InlineKeyboardButton(text=label, callback_data=f"wc:{action}:{token}")


def _address(token):
    draft, version, index, stamp, tag = _ADDRESS.unpack(base64.urlsafe_b64decode(token + "=="))
    return str(UUID(bytes=draft)), version, index, stamp, tag


def _markup(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _label(record):
    return "Заказ № " + (record.content.source_number or record.id[:8])[:80]


class WorkClarification:
    def __init__(self, controller):
        self.controller = controller
        self.service = controller.service

    def register(self, router):
        router.callback_query.register(self._click, F.data.startswith("wc:"))
        router.message.register(self._typed, self._is_search_reply)

    async def _resolve(self, record, *, ask_model=True):
        async with self.service.sessions() as session:
            return await resolve_works(session, record.content, record.id, record.version,
                                       material_path=self.service.settings.catalog_path,
                                       work_rules_path=self.service.settings.work_rules_path,
                                       suggester=self.service.work_suggester, ask_model=ask_model)

    async def show(self, message, user_id, record, *, resolution=None):
        if not self.controller.fill_preview_available or record.content.is_supplier_pdf:
            return False
        try:
            await self.controller._one_c_record(user_id, record.id, record.version)
            require_fill_profile(record.content)
        except (PermissionDenied, OneCReadError):
            return False
        result = resolution if resolution is not None else await self._resolve(record)
        if result.pending is None:
            return False
        await self._render(message, user_id, record, result.pending)
        return True

    async def _render(self, message, user_id, record, question: WorkQuestion, *, results=None, replace=False):
        caption = _label(record) + " · уточнение работы"
        title = "Какая работа указана на фото?"
        lines = [caption, title, f"На фото «{question.source[:320]}»."]
        cards = question.choices if results is None else results
        rows = []
        if not question.catalog:
            lines.append("Справочник авторабот пока не загружен. Заказ сохранён в черновиках.")
        else:
            if question.reason:
                lines.append(question.reason)
            if question.from_history:
                lines.append("Варианты из ранее оформленных заказов 1С. Полный справочник пока не загружен.")
            elif not question.complete:
                lines.append("Доступна часть справочника. Подтвердите нужную позицию.")
            if question.strong == 2 and question.complete and results is None:
                lines[-1] += " В 1С есть две подходящие работы."
            if not cards:
                lines.append("Подходящих позиций не найдено. Попробуйте другое название или код.")
            visible = cards[:_MAX_CHOICES]
            for card in visible:
                label = card.name if len(card.name) <= 64 else card.name[:61] + "…"
                if any(other.id != card.id and other.name[:61] == card.name[:61] for other in visible):
                    label += " · " + card.code[:24] if card.code else ""
                if card.id == question.model_id:
                    label += " · предлагает бот"
                elif card.id in question.suggested_ids:
                    label += " · ранее выбирали"
                if len(card.name) > 64:
                    lines.append(card.name[:250] + (" · " + card.code[:24] if card.code else ""))
                rows.append([_button(label, "p", record, question, card)])
            if len(cards) > _MAX_CHOICES:
                lines.append(f"Показано {_MAX_CHOICES} из {len(cards)}. Для остальных уточните поиск.")
            rows.append([_button("Найти другую работу", "s", record, question)])
        rows.append([_button("Отложить заказ", "d", record, question)])
        title_entity = MessageEntity(type="bold", offset=len((caption + "\n").encode("utf-16-le")) // 2,
                                     length=len(title))
        await self.controller._send(message, user_id, "\n".join(lines), replace=replace,
                                    reply_markup=_markup(rows), entities=[title_entity], scope=record.id)

    async def _current(self, owner, token):
        draft_id, version, index, stamp, tag = _address(token)
        record = await self.controller._one_c_record(owner, draft_id, version)
        if not self.controller.fill_preview_available:
            raise ConflictError("Подбор авторабот для этой карточки недоступен")
        require_fill_profile(record.content)
        if record.content.is_supplier_pdf:
            raise ConflictError("Для этого PDF подбор авторабот не требуется. Откройте заказ через «Черновики».")
        # A button answers a question that was shown: the model's hint is read from what was kept, never asked again.
        question = (await self._resolve(record, ask_model=False)).pending
        if question is None or question.index != index or question.stamp != stamp:
            raise ConflictError("Вопрос уже изменился")
        return record, question, tag

    async def _end_search(self, user_id, draft_id, *, message_id=None):
        async with self.service.sessions.begin() as session:
            condition = delete(WorkSearchPrompt).where(
                WorkSearchPrompt.draft_id == draft_id, WorkSearchPrompt.owner_id == user_id)
            if message_id is not None:
                condition = condition.where(WorkSearchPrompt.message_id == message_id)
            await session.execute(condition)

    async def _begin_search(self, message, owner, token, record, question):
        cancel = _button("Отмена", "b", record, question)
        await self.controller._send(message, owner, _label(record) + " · поиск автоработы",
                                    replace=True, reply_markup=_markup([[cancel]]))
        sent = await self.controller._send(message, owner, _SEARCH_PROMPT + "\n" + _label(record),
                                          reply_markup=ForceReply(force_reply=True, input_field_placeholder="Название или код"),
                                          scope=record.id)
        if isinstance(sent, Message):
            async with self.service.sessions.begin() as session:
                row = await self.service._owned_alias_draft(session, owner, record.id)
                if row.version == record.version:
                    await session.merge(WorkSearchPrompt(draft_id=record.id, owner_id=owner,
                                                         message_id=sent.message_id, token=token))

    @staticmethod
    def _is_search_reply(message):
        reply = message.reply_to_message
        return bool(message.text and not message.text.startswith("/") and message.text not in MENU_LABELS and message.from_user
                    and message.chat.type == "private" and message.chat.id == message.from_user.id
                    and reply and reply.chat.id == message.chat.id and reply.from_user
                    and reply.from_user.id == message.bot.id and not reply.forward_origin
                    and (reply.text or "").startswith(_SEARCH_PROMPT))

    async def _typed(self, message: Message):
        user_id = message.from_user.id
        try:
            async with self.service.sessions() as session:
                prompt = await session.scalar(select(WorkSearchPrompt).where(
                    WorkSearchPrompt.owner_id == user_id, WorkSearchPrompt.message_id == message.reply_to_message.message_id))
            if prompt is None:
                await self.controller._send(message, user_id, "Поиск завершён. Откройте заказ через «Черновики».",
                                            scope=self.controller.order_chat.scope(user_id))
                return
            # The typed search leaves the chat together with the question it answered.
            self.controller.order_chat.note(user_id, prompt.draft_id, message)
            record, question, _ = await self._current(user_id, prompt.token)
            text = message.text.strip()
            results = await asyncio.to_thread(search_works, question.catalog.items, text) if 0 < len(text) <= 180 else []
            await self._render(message, user_id, record, question, results=results)
            await self._end_search(user_id, record.id, message_id=prompt.message_id)
        except (ValueError, ConflictError, PermissionDenied, OneCReadError) as exc:
            await self.controller._error(message, exc)

    async def _click(self, query: CallbackQuery):
        message = query.message
        user_id = query.from_user.id
        data = query.data or ""
        if (not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != user_id
                or not message.from_user or message.from_user.id != query.bot.id or message.forward_origin
                or not message.reply_markup or not any(button.callback_data == data
                    for row in message.reply_markup.inline_keyboard for button in row)):
            await self.controller._notify_callback(query, "Откройте заказ в личном чате с ботом.")
            return
        await self.controller._notify_callback(query, "")
        try:
            _, action, token = data.split(":", 2)
            record, question, tag = await self._current(user_id, token)
            if action == "d":
                deferred = await self.controller._defer_order(
                    message, user_id, record, _label(record) + " отложен. Он доступен в «Черновиках».",
                    callback_data=data,
                )
                if deferred:
                    await self._end_search(user_id, record.id)
            elif action == "b":
                await self._end_search(user_id, record.id)
                await self._render(message, user_id, record, question, replace=True)
            elif action == "s" and question.catalog:
                await self._begin_search(message, user_id, token, record, question)
            elif action == "p":
                try:
                    selected = await asyncio.to_thread(question.select, tag)
                except ValueError as exc:
                    await self.controller._send(message, user_id, str(exc) + " Найдите различимую позицию.",
                                                scope=record.id)
                    return
                if not is_part_substitution(record.content.works[question.index].name, selected.name):
                    rows = [[_button("Только для этого заказа", "o", record, question, selected)],
                            [_button("Предлагать в похожих заказах", "r", record, question, selected)],
                            [_button("Назад", "b", record, question)]]
                    await self.controller._send(message, user_id, _label(record) + "\nВыбрана работа «" +
                                                selected.name[:300] + "». Как применить выбор?",
                                                replace=True, reply_markup=_markup(rows))
                    return
                # A different part is an explicit choice for this order, never a suggestion.
                action = "o"
            if action in {"o", "r"}:
                await confirm_work(self.service, user_id, record.id, record.version, question.index,
                                   question.stamp, tag, remember=action == "r")
                await self._end_search(user_id, record.id)
                await self.controller._show_draft(message, user_id, record.id, replace=True)
        except Exception as error:
            await self.controller._error(message, error)
