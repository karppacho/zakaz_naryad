"""Telegram clarification of material spellings with explicit, reversible confirmation."""

import asyncio
import base64
import secrets
import struct
from collections import Counter
from dataclasses import asdict, dataclass
from uuid import UUID

from aiogram import F
from aiogram.types import (
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    MessageEntity,
)
from sqlalchemy import delete, select, update

from zakaz.article_match import literal_article_in_name, normalize_article
from zakaz.bot_menu import MENU_LABELS
from zakaz.catalog import lookup_materials, select_material_match
from zakaz.catalog_store import read_material_source
from zakaz.material_aliases import (
    MaterialAlias,
    clarification_choices,
    exact_choices,
    resolve_alias,
)
from zakaz.material_quantities import material_quantity_problem
from zakaz.service import ConflictError, PermissionDenied
from zakaz.storage import MaterialQuestionRow

_PAGE = 5


@dataclass
class _Question:
    owner: int
    draft: str
    version: int
    index: int
    number: str
    source: str
    revision: str | None
    choices: list[MaterialAlias]
    identical: bool = False
    work_context: str = ""


def _button(label, action):
    return [InlineKeyboardButton(text=label, callback_data=action)]


def _choices(matches):
    options = [MaterialAlias(card.code, card.name, article) for card, article in matches]
    keys = [(option.code, " ".join(option.name.casefold().split()), normalize_article(option.article))
            for option in options]
    counts = Counter(keys)
    return [option for key, option in zip(keys, options, strict=True) if counts[key] == 1]


def _next_question(user_id, record, catalog, aliases, *, require_confirmation=False, preferred_work=None):
    seen = set()
    rows = enumerate(record.content.stock_materials)
    if preferred_work is not None:
        rows = sorted(rows, key=lambda pair: pair[1].source_work != preferred_work)
    for index, row in rows:
        source = (row.article or "").strip()
        key = normalize_article(source)
        if not key or len(key) > 80 or key in seen or row.one_c_ref or row.source.startswith("history_required:"):
            continue
        source_name = row.name if not row.catalog_id else ""
        if row.source_work is not None:
            if not 0 <= row.source_work < len(record.content.works):
                continue
            work = record.content.works[row.source_work]
            if not work.performed:
                continue
            if len(work.part_codes) == 1:
                source_name += " " + work.name
        seen.add(key)
        previous = aliases.get(key)
        if previous and resolve_alias(catalog, previous):
            continue
        automatic = lookup_materials(catalog, source, source_name,
                                     exact_photo=record.content.photo_header_first is not None)
        if not require_confirmation and not previous and select_material_match(row, automatic):
            continue
        # A stale saved rule needs an explicit replacement, including when the
        # article now gives a single candidate in the refreshed catalogue.
        if len(automatic) == 1:
            card, spelling = automatic[0]
            matches = [(card, card.article.strip() or spelling)]
        else:
            matches = clarification_choices(catalog, source, source_name)
        choices = _choices(matches)
        context = ""
        if preferred_work is not None and row.source_work == preferred_work:
            work = record.content.works[preferred_work]
            context = f"Строка {preferred_work + 1} — «{work.name[:160]}». После выбора детали бот проверит работу ещё раз."
            if material_quantity_problem(record.content, index, row):
                context += " Расход этой детали также требует подтверждения."
        return _Question(user_id, record.id, record.version, index, record.content.source_number or record.id[:8],
                         source, previous.revision if previous else None, choices,
                         identical=len(matches) > len(choices), work_context=context)
    return None


def _choice_name(card, source, limit):
    name = card.name[:limit]
    if normalize_article(card.article) != normalize_article(source) and not literal_article_in_name(name, card.article):
        return f"{name} ({card.article[:80]})"
    return name


def _question_card(question, token, offset=0):
    heading = ("№" + question.number[:80] + " · ") if question.number else ""
    lines = [heading + "Уточните материал", "В заказе подрядчика: " + question.source]
    if question.work_context:
        lines.append(question.work_context)
    action = "ma:" + token + ":"
    buttons = []
    choices = question.choices
    if question.identical:
        lines.append("В справочнике есть неразличимые карточки с одинаковым названием, кодом и артикулом. "
                     "Для них нужно уточнить справочник 1С.")
    if len(choices) == 1:
        lines.append("В справочнике 1С: " + _choice_name(choices[0], question.source, 400))
        buttons.append(_button("Подтвердить и запомнить", action + "c0"))
    elif choices:
        lines.append("Выберите позицию из справочника 1С, чтобы запомнить соответствие.")
        for i in range(offset, min(offset + _PAGE, len(choices))):
            card = choices[i]
            label = f"{i + 1}. {_choice_name(card, question.source, 270)}"
            if card.code:
                label += f" · код {card.code[:80]}"
            lines.append(label)
            buttons.append(_button(f"{i + 1}. {card.name[:55]}", action + f"c{i}"))
        navigation = []
        if offset:
            navigation.extend(_button("Назад", action + f"p{max(0, offset - _PAGE)}"))
        if offset + _PAGE < len(choices):
            navigation.extend(_button("Ещё", action + f"p{offset + _PAGE}"))
        if navigation:
            buttons.append(navigation)
    else:
        lines.append("Укажите артикул нужной позиции в справочнике 1С.")
    buttons.append(_button("Указать другой артикул", action + "m"))
    buttons.append(_button("Отложить заказ", action + "later"))
    return "\n\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


def _undo_data(question, revision):
    raw = struct.pack("!16sII16s", UUID(question.draft).bytes, question.version, question.index, UUID(revision).bytes)
    return "mu:" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


class MaterialClarification:
    def __init__(self, controller):
        self.controller = controller

    def register(self, router):
        router.callback_query.register(self._click, F.data.startswith("ma:") | F.data.startswith("mu:"))
        router.message.register(self._typed, self._prompt_filter)

    async def _store(self, question):
        target = UUID(question.draft).bytes + struct.pack("!I", question.version) + secrets.token_bytes(5)
        token = base64.urlsafe_b64encode(target).decode().rstrip("=")
        async with self.controller.service.sessions.begin() as session:
            await session.merge(MaterialQuestionRow(
                draft_id=question.draft, owner_id=question.owner, token=token, source_key=normalize_article(question.source),
                payload=asdict(question), prompt_id=None,
            ))
        return token

    async def _load(self, owner, token):
        async with self.controller.service.sessions() as session:
            payload = await session.scalar(select(MaterialQuestionRow.payload).where(
                MaterialQuestionRow.owner_id == owner, MaterialQuestionRow.token == token,
            ))
        if payload is not None:
            return _Question(**{**payload, "choices": [MaterialAlias(**item) for item in payload["choices"]]})

    async def _catalog(self):
        async with self.controller.service.sessions() as session:
            source = await read_material_source(session, self.controller.settings.catalog_path)
            return source.snapshot if source else None

    async def pending_question(self, user_id, record, *, preferred_work=None):
        """The next article question for this order, or None when nothing is left to ask."""
        articles = [row.article for row in record.content.stock_materials if row.article]
        if not articles:
            return None
        catalog = await self._catalog()
        if catalog is None:
            return None
        try:
            await self.controller._one_c_record(user_id, record.id, record.version)
        except (PermissionDenied, ConflictError):
            return None
        aliases = await self.controller.service.material_aliases(articles)
        return await asyncio.to_thread(_next_question, user_id, record, catalog, aliases, preferred_work=preferred_work)

    async def show(self, message, user_id, record):
        question = await self.pending_question(user_id, record)
        if question:
            await self.controller._one_c_record(user_id, record.id, record.version)
            await self._send_card(message, question)

    async def _send_card(self, message, question):
        token = await self._store(question)
        await self._render(message, question, token)

    async def _render(self, message, question, token, offset=0, *, replace=False):
        text, keyboard = _question_card(question, token, offset)
        heading = text.split("\n", 1)[0]
        bold = MessageEntity(type="bold", offset=0, length=len(heading.encode("utf-16-le")) // 2)
        await self.controller._send(message, question.owner, text, entities=[bold], reply_markup=keyboard,
                                    replace=replace, scope=question.draft)

    async def _prompt(self, message, question, token, text):
        sent = await self.controller._send(message, question.owner, text, reply_markup=ForceReply(
            force_reply=True, input_field_placeholder="Артикул из 1С"), scope=question.draft)
        if isinstance(sent, Message):
            await self._set_prompt(token, sent.message_id)

    async def _set_prompt(self, token, message_id):
        async with self.controller.service.sessions.begin() as session:
            await session.execute(update(MaterialQuestionRow).where(MaterialQuestionRow.token == token)
                                  .values(prompt_id=message_id))

    async def _prompt_filter(self, message: Message):
        reply = message.reply_to_message
        if (not message.text or message.text in MENU_LABELS or message.text.lstrip().startswith("/") or not message.from_user
                or message.chat.type != "private" or message.chat.id != message.from_user.id
                or not reply or reply.chat.id != message.chat.id or not reply.from_user
                or reply.from_user.id != message.bot.id or reply.forward_origin):
            return False
        async with self.controller.service.sessions() as session:
            token = await session.scalar(select(MaterialQuestionRow.token).where(
                MaterialQuestionRow.owner_id == message.from_user.id, MaterialQuestionRow.prompt_id == reply.message_id,
            ))
        return {"question_token": token} if token else False

    async def _question_record(self, question):
        record = await self.controller._one_c_record(question.owner, question.draft, question.version)
        if record.content.is_supplier_pdf:
            raise ConflictError("Для материалов PDF складской подбор не требуется.")
        return record

    async def _typed(self, message: Message, question_token: str):
        question = await self._load(message.from_user.id, question_token)
        if question is None:
            return
        # The typed article is part of the question and leaves the chat with it.
        self.controller.order_chat.note(question.owner, question.draft, message)
        try:
            await self._question_record(question)
            catalog = await self._catalog()
            if not catalog:
                await self.controller._send(message, question.owner, "Справочник 1С временно недоступен.",
                                            scope=question.draft)
                return
            article = message.text.strip()
            matches = await asyncio.to_thread(exact_choices, catalog, article) if 0 < len(article) <= 100 else []
            await self.controller._one_c_record(question.owner, question.draft, question.version)
            if not matches:
                await self._prompt(message, question, question_token, "Такой артикул в справочнике 1С не найден. Укажите другой.")
                return
            # Replace the question, so an older confirmation cannot select from a changed list.
            question.choices = _choices(matches)
            question.identical = len(matches) > len(question.choices)
            await self._send_card(message, question)
        except Exception as error:
            await self.controller._error(message, error)

    async def _click(self, query):
        message = query.message
        user_id = query.from_user.id
        if (not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != user_id
                or not message.from_user or message.from_user.id != query.bot.id or message.forward_origin):
            await self.controller._notify_callback(query, "Кнопка доступна в вашем личном чате с ботом.")
            return
        await self.controller._notify_callback(query, "")
        try:
            data = query.data or ""
            if not message.reply_markup or not any(b.callback_data == data for row in message.reply_markup.inline_keyboard for b in row):
                raise ConflictError("Кнопка устарела")
            if data.startswith("mu:"):
                draft, version, index, revision = struct.unpack("!16sII16s", base64.urlsafe_b64decode(data[3:] + "=="))
                draft_id = str(UUID(bytes=draft))
                await self.controller.service.forget_material_alias(user_id, draft_id, version, index, str(UUID(bytes=revision)))
                await self.controller._send(message, user_id, "Соответствие отменено.", replace=True)
                record = await self.controller.service.get_draft(user_id, draft_id)
                await self._continue(message, user_id, record)
                return
            _, token, action = data.split(":", 2)
            question = await self._load(user_id, token)
            if question is None and len(token) == 34:
                target = base64.urlsafe_b64decode(token + "==")
                draft_id = str(UUID(bytes=target[:16]))
                record = await self.controller._one_c_record(user_id, draft_id, struct.unpack("!I", target[16:20])[0])
                if action == "later":
                    await self._defer(message, user_id, record, data)
                else:
                    self.controller.order_chat.note(user_id, draft_id, message)
                    await self.controller._show_draft(message, user_id, draft_id)
                return
            if not question or question.owner != user_id:
                await self.controller._send(message, user_id, "Откройте черновик заново, чтобы уточнить материал.",
                                            scope=self.controller.order_chat.scope(user_id))
                return
            record = await self._question_record(question)
            if action == "later":
                await self._defer(message, user_id, record, data)
                async with self.controller.service.sessions.begin() as session:
                    await session.execute(delete(MaterialQuestionRow).where(MaterialQuestionRow.token == token))
            elif action == "cancel":
                await self._set_prompt(token, None)
                await self._render(message, question, token, replace=True)
            elif action == "m":
                keys = [_button("Отмена", f"ma:{token}:cancel"), _button("Отложить заказ", f"ma:{token}:later")]
                await self.controller._send(message, user_id, "Уточнение артикула " + question.source,
                                            replace=True, reply_markup=InlineKeyboardMarkup(inline_keyboard=keys))
                await self._prompt(message, question, token, f"Какой артикул из 1С соответствует {question.source}?")
            elif action.startswith("p"):
                page = int(action[1:])
                if not (0 <= page < len(question.choices) and page % _PAGE == 0):
                    raise ValueError("Недоступная страница")
                await self._render(message, question, token, page, replace=True)
            elif action.startswith("c"):
                index = int(action[1:])
                if not 0 <= index < len(question.choices):
                    raise ValueError("Недоступная позиция")
                chosen = await self.controller.service.remember_material_alias(
                    user_id, question.draft, question.version, question.index, question.choices[index],
                    expected_revision=question.revision,
                )
                keyboard = InlineKeyboardMarkup(inline_keyboard=[_button("Отменить соответствие",
                                                                         _undo_data(question, chosen.revision))])
                await self.controller._send(message, user_id, f"Запомнил: {question.source} → {chosen.article}",
                                            replace=True, reply_markup=keyboard)
                async with self.controller.service.sessions.begin() as session:
                    await session.execute(delete(MaterialQuestionRow).where(
                        MaterialQuestionRow.source_key == normalize_article(question.source),
                    ))
                await self._continue(message, user_id, record)
        except Exception as error:
            await self.controller._error(message, error)

    async def _defer(self, message, user_id, record, data):
        await self.controller._defer_order(
            message, user_id, record, "Заказ отложен. Его можно открыть в разделе «Черновики».", callback_data=data,
        )

    async def _continue(self, message, user_id, record):
        if self.controller.fill_preview_available:
            await self.controller._show_draft(message, user_id, record.id)
        else:
            await self.show(message, user_id, record)
