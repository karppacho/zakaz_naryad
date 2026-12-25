"""Ask for an oil and a measured volume in a reply to a specific photo order."""

import asyncio
import re
from dataclasses import dataclass
from decimal import Decimal
from weakref import WeakValueDictionary

from aiogram import F
from aiogram.exceptions import TelegramAPIError
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from sqlalchemy import delete, select

from zakaz.bot_menu import MENU_LABELS
from zakaz.catalog_store import read_material_source
from zakaz.domain import oil_model_conflict_message
from zakaz.oil_answers import (
    OilConfirmationError,
    OilReply,
    OilVehicleRequired,
    oil_prompt_for_reply,
    oil_signature,
)
from zakaz.oil_stock import OIL_CHOICE_PENDING, OIL_CHOICES, resolve_oil_product
from zakaz.oil_store import (
    OilKind,
    OilSpec,
    PhotoVehicleRequired,
    lookup_oil,
    model_key,
    normalize_fleet_vehicle,
    oil_confirmation_context,
    oil_confirmation_scope,
    order_oil_options,
    photo_vehicle_needs_confirmation,
    requires_catalog_oil,
    unambiguous_plate,
)
from zakaz.one_c_search import validated_plate
from zakaz.service import ConflictError, PermissionDenied
from zakaz.service_oils import (
    documented_oils,
    multiple_service_operations,
    pending_oils,
    service_oil_kinds,
)
from zakaz.storage import DraftRow, FillJobRow, OilPromptRow

_TITLE = "Уточните масло для ТО "
_HELP = "Ответьте на этот вопрос названием масла и количеством литров. Например: Название масла; 4,5 л."
_UNITS = r"(?:л\.?|литр(?:а|ов)?|l)"
_VOLUME = r"([0-9]+(?:[.,][0-9]+)?)"
_QUESTIONS = {
    "engine": ("Уточните масло ДВС", "Какое моторное масло залили?"),
    "gearbox": ("Уточните масло КПП", "Какое трансмиссионное масло залили?"),
}
_VOLUME_QUESTION = "Сколько литров масла залили? Например, 5,5 л."
_VOLUME_HELP = "Введите объём в литрах, например 5,5 л."
_CANCELLED = {"engine": "Уточнение масла ДВС отменено.", "gearbox": "Уточнение масла КПП отменено."}
_CLOSED = "Вопрос уже закрыт. Актуальный заказ доступен в «Черновиках»."


def parse_oil_reply(text: str) -> OilSpec:
    match = re.fullmatch(r"\s*(.+?)\s*(?:[;,\n]|\s[—–-]\s)\s*" + _VOLUME + r"\s*" + _UNITS + r"?\s*",
                         text, re.I)
    if not match:
        match = re.fullmatch(r"\s*(.+?)\s+" + _VOLUME + r"\s*" + _UNITS + r"\s*", text, re.I)
    if not match or not re.search(r"[A-Za-zА-Яа-яЁё]", match[1]) or len(match[1]) > 500:
        raise ValueError(_HELP)
    return OilSpec(" ".join(match[1].split()), Decimal(match[2].replace(",", ".")))


def _parse_oil_volume(text: str) -> Decimal:
    match = re.fullmatch(r"\s*([0-9]{1,13}(?:[.,][0-9]{1,12})?)\s*" + _UNITS + r"?\s*", text, re.I)
    if not match or (litres := Decimal(match[1].replace(",", "."))) <= 0:
        raise ValueError(_VOLUME_HELP)
    return litres


@dataclass(frozen=True)
class OilMenu:
    kind: OilKind
    expected: str
    keys: tuple[str, ...]


def _gearbox_choices(draft, gearbox, catalog) -> tuple[str, ...]:
    # Keep the detailed question for conflicts, oil printed on the photo and total consumption.
    if multiple_service_operations(draft, "gearbox") or documented_oils(draft, "gearbox"):
        return ()
    descriptions = [draft.photo_service_reason, draft.source_reason, *(w.name for w in draft.works if w.performed)]
    if any(re.search(r"\bМКПП\b", text or "", re.I) for text in descriptions):
        return ()
    oils = OIL_CHOICES["gearbox"]
    if gearbox == "АКПП":
        keys = tuple(oils)
    elif gearbox in {"ВАРИАТОР", "CVT"}:
        keys = ("cvt",)
    elif gearbox in {"РОБОТ", "РКПП", "DSG", "DCT"}:
        keys = ("dct",)
    else:
        return ()
    return tuple(key for key in keys if resolve_oil_product(catalog, "gearbox", OilSpec(oils[key].name, Decimal(1))))


def _choice_markup(menu: OilMenu | None = None):
    rows = []
    if menu:
        for key in menu.keys:
            rows.append([InlineKeyboardButton(text=OIL_CHOICES[menu.kind][key].label, callback_data=f"oil:{key}")])
        if menu.kind == "gearbox":
            rows.append([InlineKeyboardButton(text="Другое масло", callback_data="oil:other")])
    rows.append([InlineKeyboardButton(text="Отмена", callback_data="oil:cancel")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _bold(text: str):
    return [MessageEntity(type="bold", offset=0, length=len(text))]


class OilClarification:
    def __init__(self, controller):
        self.bot = controller
        self.service = controller.service
        self.locks = WeakValueDictionary()

    def register(self, router):
        router.message.register(self.answer, self.is_reply)
        router.callback_query.register(self._click, F.data.startswith("oil:"))

    @staticmethod
    def is_reply(message):
        reply = message.reply_to_message
        return bool(message.text and not message.text.startswith("/") and message.text not in MENU_LABELS
                    and message.from_user and message.chat.type == "private" and message.chat.id == message.from_user.id
                    and reply and reply.chat.id == message.chat.id and reply.from_user
                    and reply.from_user.id == message.bot.id and not reply.forward_origin
                    and ((reply.text or "").startswith(_TITLE) or reply.text == _VOLUME_QUESTION))

    async def show(self, message, owner, record):
        """Return the refreshed draft and either send the old prompt or reserve the new one."""
        if record.reviewed_version is not None or not service_oil_kinds(record.content):
            return record, False, None
        # The standard draft editor already asks for missing vehicle details. An oil reply
        # cannot be reused for any vehicle until at least one trustworthy identifier exists.
        if not validated_plate(record.content.plate) and not record.content.vin:
            return record, False, None
        if message.chat.type != "private" or message.chat.id != owner:
            return record, False, None
        try:
            batch = await self.service.get_batch(owner, record.batch_id)
        except PermissionDenied:
            return record, False, None
        if batch.owner_id != owner:
            return record, False, None
        async with self.service.sessions() as session:
            media_type = await session.scalar(select(DraftRow.attachment_media_type).where(DraftRow.id == record.id))
            if not (media_type or "").startswith("image/"):
                return record, False, None
            submitted = await session.scalar(select(FillJobRow.id).where(
                FillJobRow.draft_id == record.id, FillJobRow.version == record.version).limit(1))
        if submitted:
            return record, False, None
        record = await self.service.replace_draft(owner, record.id, record.version, record.content, refresh_oils=True)
        pending = pending_oils(record.content)
        if (not pending or photo_vehicle_needs_confirmation(record.content) or oil_model_conflict_message(record.content)
                or (not unambiguous_plate(record.content) and not record.content.vin)):
            return record, False, None
        kind = pending[0]
        strict_product = requires_catalog_oil(record.content)
        async with self.service.sessions() as session:
            catalog = None
            if strict_product:
                stored = await read_material_source(session, self.service.settings.catalog_path)
                catalog = stored.snapshot if stored else None
            scope, gearbox = await oil_confirmation_context(session, record.content, kind)
            _, known = await order_oil_options(session, record.content, kind, catalog)
        expected = oil_signature(known, scope)
        if strict_product and known is None:
            if kind == "engine":
                if scope is None:
                    return record, False, None
                return record, True, OilMenu(kind, expected, tuple(OIL_CHOICES[kind]))
            keys = _gearbox_choices(record.content, gearbox, catalog)
            if keys:
                return record, True, OilMenu(kind, expected, keys)
        opened = await self._ask_manual(message, owner, record, kind, known, expected)
        return record, opened, None

    async def _ask_manual(self, message, owner, record, kind, known, expected):
        strict_product = requires_catalog_oil(record.content)
        label = "ДВС" if kind == "engine" else "КПП"
        vehicle = ", ".join(s for s in (record.content.model, record.content.plate) if s)
        lines = [_TITLE + label, f"Заказ № {record.content.source_number or record.id[:8]}"]
        if vehicle:
            lines.append(vehicle)
        if multiple_service_operations(record.content, kind):
            lines.append("В заказе несколько операций ТО. Укажите общий расход масла по этому заказу.")
        elif strict_product and known and known.catalog_id:
            basis = (f"Предыдущий заказ от {known.evidence_date:%d.%m.%Y}"
                     if known.evidence_date else "Проверьте складской товар и объём")
            if known.undated_vehicle_answer:
                lines.append("Сохранённый ответ по машине без даты ремонта. Сверьте расход по этому заказу.")
            lines.append(f"{basis}: {known.name} — {known.litres:f} л. "
                         "Если оба значения верны, ответьте «да».")
        elif strict_product and known:
            lines.append(f"Есть прежняя подсказка: {known.name} — {known.litres:f} л. Уточните складской товар.")
        elif known:
            lines.append(f"В справочнике: {known.name} — {known.litres:f} л.")
        for material in documented_oils(record.content, kind):
            volume = f" — {material.quantity:f} {material.unit}" if material.quantity and material.unit else ""
            lines.append(f"На фото: {material.name[:250]}{volume}.")
        lines.append(_HELP)
        sent = await self.bot._send(message, owner, "\n".join(lines), parse_mode=None,
                                    reply_markup=ForceReply(force_reply=True, input_field_placeholder="Название; литры"),
                                    scope=record.id)
        return await self._register_prompt(owner, record, kind, sent, expected)

    async def show_choices(self, message, owner, record, menu: OilMenu):
        title, question = _QUESTIONS[menu.kind]
        sent = await self.bot._send(message, owner, title + "\n" + question,
                                    parse_mode=None, entities=_bold(title),
                                    reply_markup=_choice_markup(menu), scope=record.id)
        await self._register_prompt(owner, record, menu.kind, sent, menu.expected, selection=OIL_CHOICE_PENDING)

    async def _register_prompt(self, owner, record, kind, sent, expected, *, selection=None):
        if not isinstance(sent, Message):
            return False
        async with self.service.sessions.begin() as session:
            row = await self.service._owned_alias_draft(session, owner, record.id)
            if row.version != record.version or row.reviewed_version is not None:
                return False
            # Reopening an unchanged draft must invalidate both the old buttons and manual reply.
            await session.execute(delete(OilPromptRow).where(
                OilPromptRow.owner_id == owner, OilPromptRow.draft_id == row.id,
                OilPromptRow.version == row.version, OilPromptRow.kind == kind,
            ))
            session.add(OilPromptRow(owner_id=owner, message_id=sent.message_id, draft_id=row.id, version=row.version,
                                     kind=kind, expected_oil=expected, oil_selection=selection))
        return True

    async def _click(self, query):
        message, owner, data = query.message, query.from_user.id, query.data
        if (not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != owner
                or not message.from_user or message.from_user.id != query.bot.id or message.forward_origin
                or not message.reply_markup or not any(button.callback_data == data
                    for row in message.reply_markup.inline_keyboard for button in row)):
            await self.bot._notify_callback(query, "Откройте вопрос в личном чате с ботом.")
            return
        await self.bot._notify_callback(query, "")
        try:
            async with self.locks.setdefault((owner, message.message_id), asyncio.Lock()):
                async with self.service.sessions() as session:
                    prompt = await session.get(OilPromptRow, (owner, message.message_id))
                if prompt is None or prompt.oil_selection is None:
                    return
                record = await self.bot._owned_draft(owner, prompt.draft_id)
                if record.reviewed_version is not None or record.version != prompt.version:
                    raise ConflictError(_CLOSED)
                choice = data.removeprefix("oil:")
                if choice == "cancel":
                    await self._defer_prompt(message, owner, record, prompt, _CANCELLED[prompt.kind])
                elif choice in OIL_CHOICES[prompt.kind] or (prompt.kind == "gearbox" and choice == "other"):
                    await self._choose_oil(message, owner, record, prompt, choice)
        except (OilConfirmationError, PhotoVehicleRequired) as exc:
            await self.bot._send(message, owner, str(exc), parse_mode=None, scope=self.bot.order_chat.scope(owner))
        except (ValueError, ConflictError, PermissionDenied) as exc:
            await self.bot._error(message, exc)

    async def _choose_oil(self, message, owner, record, prompt, choice):
        kind = prompt.kind
        async with self.service.sessions.begin() as session:
            row = await self.service._owned_alias_draft(session, owner, record.id)
            current = await session.get(OilPromptRow, (owner, prompt.message_id))
            if (current is None or row.version != record.version or row.reviewed_version is not None
                    or current.kind != kind or current.oil_selection not in (OIL_CHOICE_PENDING, choice)):
                raise ConflictError(_CLOSED)
            content = await normalize_fleet_vehicle(session, row.source_draft(), photo=True)
            if photo_vehicle_needs_confirmation(content):
                raise PhotoVehicleRequired()
            stored = await read_material_source(session, self.service.settings.catalog_path)
            catalog = stored.snapshot if stored else None
            scope = await oil_confirmation_scope(session, content, kind)
            _, known = await order_oil_options(session, content, kind, catalog)
            if not scope or known is not None or current.expected_oil != oil_signature(None, scope):
                raise ConflictError(_CLOSED)
            if choice != "other":
                selected = OIL_CHOICES[kind][choice].name
                if not resolve_oil_product(catalog, kind, OilSpec(selected, Decimal(1))):
                    raise OilConfirmationError("Складская позиция не найдена однозначно. Выберите другое масло или «Отмена».")
                current.oil_selection = choice
            volume_message_id = current.volume_message_id
        if choice == "other":
            if await self._ask_manual(message, owner, record, kind, known, prompt.expected_oil):
                try:
                    await message.delete()
                except TelegramAPIError:
                    pass  # The old keyboard is already invalidated in the prompt store.
            return
        if volume_message_id is None:
            sent = await self.bot._send(message, owner, _VOLUME_QUESTION, parse_mode=None,
                                        reply_markup=ForceReply(force_reply=True, input_field_placeholder="Например, 5,5 л"),
                                        scope=record.id)
            if not isinstance(sent, Message):
                return
            async with self.service.sessions.begin() as session:
                current = await session.get(OilPromptRow, (owner, prompt.message_id), with_for_update=True)
                if current is None or current.oil_selection != choice:
                    return
                current.volume_message_id = sent.message_id
        await self.bot._send(message, owner, selected, replace=True, parse_mode=None, entities=_bold(selected),
                             reply_markup=_choice_markup())

    async def _defer_prompt(self, message, owner, record, prompt, notice):
        if record.version != prompt.version:
            raise ConflictError(_CLOSED)
        await self.bot._defer_order(message, owner, record, notice,
                                   callback_data=f"oil:cancel:{prompt.draft_id}:{prompt.version}")
        await self.cancel(owner, prompt.message_id)
        if prompt.volume_message_id:
            try:
                await message.bot.delete_message(chat_id=owner, message_id=prompt.volume_message_id)
            except TelegramAPIError:
                pass

    async def cancel(self, owner, message_id=None):
        async with self.service.sessions.begin() as session:
            stmt = delete(OilPromptRow).where(OilPromptRow.owner_id == owner)
            if message_id is not None:
                prompt = await session.get(OilPromptRow, (owner, message_id))
                if prompt is None:
                    return
                stmt = stmt.where(OilPromptRow.draft_id == prompt.draft_id, OilPromptRow.version == prompt.version)
            await session.execute(stmt)

    async def answer(self, message):
        owner = await self.bot._guard(message)
        if owner is None:
            return
        msg_id = message.reply_to_message.message_id
        try:
            async with self.service.sessions() as session:
                prompt = await oil_prompt_for_reply(session, owner, msg_id)
            if prompt is None:
                await self.bot._send(message, owner, _CLOSED,
                                     scope=self.bot.order_chat.scope(owner))
                return
            async with self.locks.setdefault((owner, prompt.message_id), asyncio.Lock()):
                async with self.service.sessions() as session:
                    current = await oil_prompt_for_reply(session, owner, msg_id)
                if current is None:
                    raise ConflictError(_CLOSED)
                await self._answer_prompt(message, owner, current)
        except (OilVehicleRequired, OilConfirmationError, PhotoVehicleRequired) as exc:
            await self.bot._send(message, owner, str(exc), scope=self.bot.order_chat.scope(owner))
        except (ValueError, ConflictError, PermissionDenied) as exc:
            await self.bot._error(message, exc)

    async def _answer_prompt(self, message, owner, prompt):
        # The answer belongs to the question and leaves the chat with it.
        self.bot.order_chat.note(owner, prompt.draft_id, message)
        self.bot.order_chat.note(owner, prompt.draft_id, prompt.message_id)
        self.bot.order_chat.note(owner, prompt.draft_id, prompt.volume_message_id)
        record = await self.bot._owned_draft(owner, prompt.draft_id)
        if record.version != prompt.version:
            raise ConflictError(_CLOSED)
        volume_only = prompt.oil_selection is not None
        response = message.text.strip()
        if response.casefold() == "отмена":
            original = message.reply_to_message.model_copy(update={"message_id": prompt.message_id}).as_(message.bot)
            notice = _CANCELLED[prompt.kind] if volume_only else "Заказ отложен. Он доступен в «Черновиках»."
            await self._defer_prompt(original, owner, record, prompt, notice)
            return
        spec = litres = None
        try:
            if volume_only:
                litres = _parse_oil_volume(response)
            elif response.casefold() != "да":
                spec = parse_oil_reply(response)
        except ValueError:
            help_text = _VOLUME_HELP if volume_only else _HELP + " Используйте исходный вопрос бота."
            await self.bot._send(message, owner, help_text, scope=prompt.draft_id)
            return
        prompted_model = model_key(record.content.model)
        record = await self.service.replace_draft(owner, record.id, prompt.version, record.content,
                                                  oil_reply=OilReply(message.reply_to_message.message_id, spec, litres))
        status, entities = await self._answer_status(record, prompt, prompted_model, spec, litres)
        # The card is redrawn first so the note stays under it.
        if record.streaming_batch_to_refresh is None:
            await self.bot._show_draft(message, owner, record.id)
        elif not await self.bot.batch_delivery.show(message, owner, record.streaming_batch_to_refresh):
            return
        await self.bot._send(message, owner, status, parse_mode=None, entities=entities, scope=record.id)

    async def _answer_status(self, record, prompt, prompted_model, spec, litres):
        if model_key(record.content.model) != prompted_model:
            return "Модель обновлена по карточке 1С. Проверьте актуальные данные о масле в заказе.", None
        if requires_catalog_oil(record.content):
            answer = record.content.service_oil_answers.get(prompt.kind)
            if not answer:
                return "Проверьте актуальные данные о масле в заказе.", None
            if litres is not None:
                volume = format(answer.litres.normalize(), "f").replace(".", ",")
                return f"Принято\n{answer.name}\nОбъём — {volume} л.", _bold("Принято")
            return "Товар и объём подтверждены для этого заказа.", None
        async with self.service.sessions() as session:
            saved = await lookup_oil(session, record.content, prompt.kind)
            scope = await oil_confirmation_scope(session, record.content, prompt.kind)
        if saved is not None and saved == spec:
            return "Масло и объём сохранены для этой машины.", None
        if saved is None:
            return "Ответ сохранён в заказе. Для привязки к конкретной машине уточните госномер или VIN.", None
        if prompt.expected_oil == oil_signature(saved, scope):
            return "Ответ сохранён для этого заказа. Для машины в справочнике остаётся прежняя норма.", None
        return "За время уточнения появились данные по машине. Проверьте актуальный заказ.", None
