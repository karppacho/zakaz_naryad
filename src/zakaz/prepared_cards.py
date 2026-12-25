"""Telegram review and submission of an immutable, versioned fill plan."""

import logging
from hmac import compare_digest

from aiogram import F
from aiogram.exceptions import TelegramAPIError
from aiogram.types import InlineKeyboardButton, Message

from zakaz.bot_menu import SUBMIT_LABEL, button, job_keyboard, keyboard
from zakaz.domain import validate_draft
from zakaz.draft_card import card_entities, quantity_review_lines, review_notes
from zakaz.fill_preflight import (
    PLAN,
    decode_card,
    encode_card,
    prepare_order,
    saved_plan,
    summary_pages,
)
from zakaz.one_c_fill import require_fill_profile
from zakaz.one_c_worker import OneCReadError
from zakaz.order_chat import order_heading, saved_text, with_pdf_mileage_notice
from zakaz.service import PHOTO_ALREADY_SAVED, ConflictError, PermissionDenied, ReviewError
from zakaz.service_oils import pending_oils
from zakaz.work_choices import is_part_substitution

logger = logging.getLogger(__name__)


def _can_reconfirm(record, job):
    return record.content.is_supplier_pdf and job.state in {"queued", "failed"} and not job.commit_started


class PreparedCards:
    def __init__(self, controller):
        self.controller = controller

    def register(self, router):
        router.callback_query.register(self.submit, F.data.startswith("ps:") | F.data.startswith("pp:"))

    async def _pages(self, message, user_id, record, pages, *, replace, reply, keyboard=None, on_card=None):
        """Send a card; its first message is the order's message, any overflow is a prompt."""
        bot = self.controller
        card = None
        for index, page in enumerate(pages):
            sent = await bot._send(message, user_id, page, replace=replace and index == 0,
                                   reply=reply if index == 0 else None,
                                   reply_markup=keyboard if index == len(pages) - 1 else None,
                                   entities=card_entities(page), parse_mode=None,
                                   scope=record.id if index else None)
            if index == 0:
                card = sent
                if on_card is not None and isinstance(card, Message):
                    await on_card(card)
        return card or True

    async def _offer_draft(self, message, user_id, record, page, *, replace, reply, on_card):
        markup = keyboard([button("Открыть черновик", f"done:{record.id}")])
        return await self._pages(message, user_id, record, [page], replace=replace, reply=reply,
                                 keyboard=markup, on_card=on_card)

    async def show(self, message, user_id, record, *, replace, preview_only, reply=None, on_card=None,
                   oil_question_sent=False, offer_ready=False):
        """Draw the 1C card. Returns its message when known, True when drawn, False when not handled."""
        bot = self.controller
        if not bot.fill_preview_available:
            return False
        try:
            await bot._owned_draft(user_id, record.id)
            require_fill_profile(record.content)
        except (PermissionDenied, OneCReadError):
            return False
        save = not preview_only and bot._can_save_draft(record)
        markup = bot._draft_keyboard(record, preview_only=preview_only)
        rows = [[button for button in row if not (button.callback_data or "").startswith(("review:", "review_save:"))]
                for row in markup.inline_keyboard]
        rows = [row for row in rows if row]
        existing = await bot._fill_store().get(user_id, record.id, record.version, mode="test_save" if save else "preview")
        cancelled_attempt = existing.attempt if existing and existing.state == "cancelled" else None
        if existing and cancelled_attempt is None:
            from zakaz.bot import _fill_status_text

            try:
                plan = saved_plan(record, existing)
            except OneCReadError:
                if not _can_reconfirm(record, existing):
                    sent = await bot._send(message, user_id, _fill_status_text(existing, record), replace=replace,
                                           reply=reply, reply_markup=job_keyboard(existing, record, can_retry=False))
                    if on_card is not None and isinstance(sent, Message):
                        await on_card(sent)
                    return sent or True
            else:
                pages = summary_pages(plan, record.content, test_save=save, submitted=True)
                card = await self._pages(message, user_id, record, pages, replace=replace, reply=reply,
                                         on_card=on_card)
                await bot.fill_status_messages.receipt(message, existing, record, actions=True, keep_existing=True)
                return card
        prepared = await prepare_order(bot.service, record, user_id, test_save=save)
        await bot._one_c_record(user_id, record.id, record.version)
        if offer_ready and not (oil_question_sent or prepared.works.pending or prepared.material_question
                                or review_notes(record.content)):
            issues = validate_draft(record.content)
            if (len(issues) == 1 and issues[0].code in {"material_quantity", "material_quantity_review"}
                    and set(prepared.problems) == {issues[0].message}):
                page = "\n".join(quantity_review_lines(record, issues[0]))
                return await self._offer_draft(message, user_id, record, page, replace=replace, reply=reply,
                                               on_card=on_card)
        if oil_question_sent or prepared.works.pending or prepared.material_question or prepared.problems:
            selected = tuple(work for work in prepared.plan.works if work.index in prepared.works.inferred_indices)
            text = await bot._draft_text(record, preview_only=True, preflight_problems=prepared.problems,
                                         selected_works=selected)
            card = await bot._send(message, user_id, text, replace=replace, reply=reply, entities=card_entities(text),
                                   parse_mode=None, reply_markup=markup.model_copy(update={"inline_keyboard": rows}))
            # The question belongs to this card, not to the prompt that led here.
            bot.order_chat.remember(user_id, record.id, card if isinstance(card, Message) else message if replace else None)
            if on_card is not None and isinstance(card, Message):
                await on_card(card)
            if oil_question_sent:
                return card or True
            work_question = prepared.works.pending
            material = prepared.material_question
            if material and (not work_question
                             or record.content.stock_materials[material.index].source_work == work_question.index):
                await bot.material_clarification._send_card(message, prepared.material_question)
            elif work_question:
                await bot.work_clarification.show(message, user_id, record, resolution=prepared.works)
            return card or True
        if offer_ready:
            page = (f"Готово к проверке\n{order_heading(record.content)}\n"
                    "Обязательных уточнений нет. Сверьте черновик с заказом перед отправкой.")
            return await self._offer_draft(message, user_id, record, page, replace=replace, reply=reply,
                                           on_card=on_card)
        token = encode_card(record.id, record.version, prepared.plan, save, resume_cancelled_attempt=cancelled_attempt)
        rows.insert(0, [InlineKeyboardButton(text=SUBMIT_LABEL, callback_data=token)])
        pages = summary_pages(prepared.plan, record.content, test_save=save)
        return await self._pages(message, user_id, record, pages, replace=replace, reply=reply,
                                 keyboard=markup.model_copy(update={"inline_keyboard": rows}), on_card=on_card)

    async def auto_submit(self, message, user_id, record) -> bool:
        """Send an order without open questions on at once and answer its photo with the result.

        Returns False when the worker has to look at the order: it then gets a card later.
        An order already sent keeps its earlier result message.
        """
        bot = self.controller
        if record.state == PHOTO_ALREADY_SAVED:
            return await self.saved_photo_receipt(message, user_id, record, only_once=True)
        if not bot.settings.auto_submit:
            return False
        try:
            record = await bot._owned_draft(user_id, record.id)
            if not bot.fill_preview_available:
                return await self._auto_save(message, user_id, record)
            require_fill_profile(record.content)
            save = bot._can_save_draft(record)
            mode = "test_save" if save else "preview"
            store = bot._fill_store()
            job = await store.get(user_id, record.id, record.version, mode=mode)
            if job is not None:
                return job.state != "cancelled" or await bot.batch_delivery.should_skip_review(
                    record.batch_id, user_id, record)
            record = await self._known_oils(user_id, record)
            if record is None:
                return False
            prepared = await prepare_order(bot.service, record, user_id, test_save=save)
            if prepared.works.pending or prepared.material_question or prepared.problems:
                return False
            if any(is_part_substitution(record.content.works[work.index].name, work.name)
                   for work in prepared.plan.works):
                return False
            await bot.service.review_draft(user_id, record.id, record.version, enqueue_preview=True, test_save=save,
                                           prepared_plan=PLAN.dump_python(prepared.plan, mode="json"))
            async with bot.batch_delivery.lock_for(user_id):
                job = await store.get(user_id, record.id, record.version, mode=mode)
                if job is None:
                    return False
                if job.state == "cancelled":
                    return await bot.batch_delivery.should_skip_review(record.batch_id, user_id, record)
                await bot.start_fill_queue(message.bot)
                photo = await bot.order_chat.photo(user_id, record.id)
                sent = await bot.fill_status_messages.receipt(message, job, record, reply=photo)
                bot.order_chat.remember(user_id, record.id, sent)
            return True
        except (ConflictError, PermissionDenied, OneCReadError, ReviewError) as exc:
            logger.info("Order left for review (%s)", type(exc).__name__)
            return False

    async def saved_photo_receipt(self, message, user_id, record, *, replace=False, only_once=False):
        bot = self.controller
        record = await bot._owned_draft(user_id, record.id)
        job = await bot._fill_store().get(user_id, record.id, record.version, mode="test_save")
        if job is None or job.state != "duplicate":
            raise ConflictError("Квитанция о записи фотографии недоступна.")
        if only_once:
            try:
                await bot.fill_status_messages.deliver_saved_photo(message.bot, job)
            except (TelegramAPIError, TimeoutError) as exc:
                logger.warning("Saved photo receipt delivery deferred (%s)", type(exc).__name__)
            return True
        photo = await bot.order_chat.photo(user_id, record.id)
        sent = await bot._send(message, user_id, bot.order_chat.result_text(job, record), replace=replace,
                               reply=photo, parse_mode=None)
        bot.order_chat.remember(user_id, record.id, sent)
        return True

    async def _known_oils(self, user_id, record):
        """Fill service oils known for the vehicle; None when the worker still has to name one."""
        if record.content.is_supplier_pdf or not pending_oils(record.content):
            return record
        record = await self.controller.service.replace_draft(
            user_id, record.id, record.version, record.content, refresh_oils=True)
        return None if pending_oils(record.content) else record

    async def _auto_save(self, message, user_id, record) -> bool:
        """Without 1C an order is complete once its checked data is saved in the bot."""
        bot = self.controller
        if record.reviewed_version == record.version:
            return True
        record = await self._known_oils(user_id, record)
        if record is None or validate_draft(record.content):
            return False
        if await bot.material_clarification.pending_question(user_id, record):
            return False
        record = await bot.service.review_draft(user_id, record.id, record.version)
        photo = await bot.order_chat.photo(user_id, record.id)
        text, entities = with_pdf_mileage_notice(saved_text(record), record.content.pdf_mileage_adjustment is not None)
        sent = await bot._send(message, user_id, text, reply=photo, parse_mode=None, entities=entities)
        bot.order_chat.remember(user_id, record.id, sent)
        return True

    async def submit(self, query):
        bot = self.controller
        message, user = query.message, query.from_user.id
        if (not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != user
                or not message.from_user or message.from_user.id != query.bot.id or message.forward_origin):
            await bot._notify_callback(query, "Откройте карточку в личном чате с ботом.")
            return
        try:
            data = query.data or ""
            if not message.reply_markup or not any(b.callback_data == data for row in message.reply_markup.inline_keyboard
                                                    for b in row):
                raise ConflictError("Откройте актуальную карточку заказа.")
            draft_id, version = decode_card(data)
            record = await bot._one_c_record(user, draft_id, version)
            save = data.startswith("ps:")
            if not bot.fill_preview_available or (save and not bot._can_save_draft(record)):
                raise ConflictError("Указанный в карточке режим заполнения недоступен.")
            require_fill_profile(record.content)
            await bot._notify_callback(query, "Проверяю версию заказа")
            store = bot._fill_store()
            mode = "test_save" if save else "preview"
            existing = await store.get(user, draft_id, version, mode=mode)
            cancelled_attempt = existing.attempt if existing and existing.state == "cancelled" else None
            if existing and cancelled_attempt is None:
                try:
                    plan = saved_plan(record, existing)
                except OneCReadError:
                    if not _can_reconfirm(record, existing):
                        await bot._show_draft(message, user, draft_id, replace=True, preview_only=not save)
                        return
                    existing = None
                else:
                    if existing.attempt > 1 and plan:
                        previous = await store.last_cancelled_attempt(existing)
                        if previous is not None and not compare_digest(
                            data, encode_card(draft_id, version, plan, save, resume_cancelled_attempt=previous),
                        ):
                            raise ConflictError("Откройте актуальную карточку заказа.")
            if existing is None or cancelled_attempt is not None:
                prepared = await prepare_order(bot.service, record, user, test_save=save)
                expected = encode_card(draft_id, version, prepared.plan, save, resume_cancelled_attempt=cancelled_attempt)
                if (prepared.works.pending or prepared.material_question or prepared.problems
                        or not compare_digest(data, expected)):
                    if cancelled_attempt is not None:
                        raise ConflictError("Откройте актуальную карточку заказа.")
                    await bot._send(message, user, "Данные для 1С изменились. Проверьте обновлённую карточку.",
                                    scope=draft_id)
                    await bot._show_draft(message, user, draft_id, replace=True, preview_only=not save)
                    return
                await bot.service.review_draft(user, draft_id, version, enqueue_preview=True, test_save=save,
                                               prepared_plan=PLAN.dump_python(prepared.plan, mode="json"),
                                               resume_cancelled_attempt=cancelled_attempt)
            job = await store.get(user, draft_id, version, mode=mode)
            if job is not None and job.state == "cancelled":
                raise ConflictError("Откройте актуальную карточку заказа.")
            if job is not None:
                await bot.start_fill_queue(message.bot)
                try:
                    await bot.fill_status_messages.receipt(message, job, record, replace=True)
                    await bot.order_chat.finish(message.bot, user, draft_id)
                finally:
                    if save or not bot._can_save_draft(record):
                        await bot.batch_delivery.after_submission(message, user, record)
        except Exception as exc:
            await bot._notify_callback(query, "Откройте актуальную карточку.")
            await bot._error(message, exc)
