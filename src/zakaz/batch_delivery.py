"""Deliver orders sequentially as they become ready for the worker."""
import asyncio
import logging
from datetime import UTC, datetime
from weakref import WeakValueDictionary

from aiogram.exceptions import (
    TelegramAPIError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import Chat, Message
from sqlalchemy import case, or_, select, update

from zakaz.service import (
    ARCHIVED_BATCH_STATE,
    PHOTO_ALREADY_SAVED,
    TERMINAL_BATCH_STATES,
    ConflictError,
)
from zakaz.storage import (
    Batch,
    BatchDeferredDraft,
    BatchDeliveryRow,
    BatchReviewDraft,
    DraftPage,
    DraftPhotoSource,
    DraftRow,
    FillJobRow,
    FillQueueArchive,
    Page,
    PageMessage,
    User,
)

logger = logging.getLogger(__name__)
_STREAM_RETRY = (TelegramNetworkError, TelegramRetryAfter, TelegramServerError, TimeoutError)
_RETRY_DELAY = 1


def _skip_automatic_review(batch_id, owner, draft_id, version):
    deferred = select(BatchDeferredDraft.draft_id).where(
        BatchDeferredDraft.batch_id == batch_id, BatchDeferredDraft.draft_id == draft_id,
    ).exists()
    # Clearing records the worker's decision for this attempt; other cancellations remain reviewable.
    cleared = select(FillJobRow.id).join(FillQueueArchive, FillQueueArchive.job_id == FillJobRow.id).where(
        FillJobRow.draft_id == draft_id, FillJobRow.version == version, FillJobRow.owner_id == owner,
        FillJobRow.state == "cancelled", FillQueueArchive.attempt == FillJobRow.attempt,
        FillQueueArchive.owner_id == owner, FillQueueArchive.prior_state == "queued",
    ).exists()
    return or_(deferred, cleared)


class BatchDelivery:
    def __init__(self, controller):
        self.controller = controller
        self.locks = WeakValueDictionary()
        self.retries: dict[int, asyncio.Task] = {}

    def lock_for(self, owner):
        return self.locks.setdefault(owner, asyncio.Lock())

    def _next(self, batch_id, owner, shown_id, *, streaming=False, ready_only=False, manual=False):
        bot = self.controller
        protected_job = FillJobRow.save_key.is_not(None)
        if manual:
            protected_job = or_(protected_job, (FillJobRow.version == DraftRow.version)
                                & FillJobRow.state.in_(("failed", "uncertain", "duplicate")))
        if bot.fill_preview_available:
            mode = (case((DraftRow.test_save_eligible.is_(True), "test_save"), else_="preview")
                    if bot.test_save_available else "preview")
            protected_job = or_(protected_job, (FillJobRow.version == DraftRow.version)
                                 & (FillJobRow.mode == mode) & (FillJobRow.state != "cancelled"))
        submitted = select(FillJobRow.id).where(
            FillJobRow.draft_id == DraftRow.id, FillJobRow.owner_id == owner, protected_job,
        ).exists()
        if not bot.fill_preview_available:
            submitted = or_(submitted, DraftRow.reviewed_version.is_not(None)
                            & (DraftRow.reviewed_version == DraftRow.version))
        def photos(source):
            return (select(source.draft_id, Page.id, Page.created_at, PageMessage.message_id)
                    .select_from(source).join(Page, Page.id == source.page_id)
                    .outerjoin(PageMessage, PageMessage.page_id == Page.id)
                    .where(Page.batch_id == batch_id))

        uploaded, repeated = photos(DraftPage), photos(DraftPhotoSource)
        sources = uploaded.union_all(repeated).subquery()
        query = (select(DraftRow.id).join(sources, sources.c.draft_id == DraftRow.id)
                 .join(Batch, Batch.id == DraftRow.batch_id)
                 .where(Batch.owner_id == owner, Batch.state != ARCHIVED_BATCH_STATE,
                        DraftRow.state != PHOTO_ALREADY_SAVED, ~submitted,
                        ~_skip_automatic_review(batch_id, owner, DraftRow.id, DraftRow.version))
                 .order_by(case((DraftRow.id == shown_id, 0), else_=1)))
        if streaming:
            query = query.order_by(sources.c.message_id.asc().nulls_last())
        if ready_only:
            query = query.join(BatchReviewDraft, (BatchReviewDraft.batch_id == batch_id)
                               & (BatchReviewDraft.draft_id == DraftRow.id))
        return query.order_by(sources.c.created_at, sources.c.id).limit(1)

    async def review_ready(self, owner, batch_id, draft_id):
        async with self.lock_for(owner), self.controller.service.sessions.begin() as session:
            cursor = await session.get(BatchDeliveryRow, batch_id)
            if cursor is None or not cursor.streaming:
                return False
            if await session.get(BatchReviewDraft, (batch_id, draft_id)) is None:
                session.add(BatchReviewDraft(batch_id=batch_id, draft_id=draft_id))
            return True

    async def is_review_ready(self, batch_id, draft_id):
        async with self.controller.service.sessions() as session:
            ready = await session.get(BatchReviewDraft, (batch_id, draft_id))
            if ready is not None:
                return True
            cursor = await session.get(BatchDeliveryRow, batch_id)
            return cursor is not None and cursor.shown_draft_id == draft_id

    async def should_skip_review(self, batch_id, owner, record):
        async with self.controller.service.sessions() as session:
            return await session.scalar(select(_skip_automatic_review(batch_id, owner, record.id, record.version)))

    async def resume(self, query, owner, batch_id, pages):
        """Reopen work from an already recognized batch."""
        bot, message = self.controller, query.message
        async with self.lock_for(owner):
            async with bot.service.sessions() as session:
                cursor = await session.get(BatchDeliveryRow, batch_id)
                draft_id = await session.scalar(self._next(
                    batch_id, owner, cursor.shown_draft_id if cursor else None, streaming=True, manual=True,
                ))
                if draft_id is not None:
                    ready = await session.get(BatchReviewDraft, (batch_id, draft_id))
                else:
                    draft_ids = set(await session.scalars(select(DraftRow.id).where(
                        DraftRow.id.in_({page.draft_id for page in pages}),
                        DraftRow.state != PHOTO_ALREADY_SAVED,
                        ~_skip_automatic_review(batch_id, owner, DraftRow.id, DraftRow.version),
                    )))
            if draft_id is not None:
                await bot._notify_callback(query, "")

                async def remember_card(sent):
                    async with bot.service.sessions.begin() as session:
                        cursor = await session.get(BatchDeliveryRow, batch_id)
                        if cursor is not None:
                            cursor.shown_draft_id = draft_id
                        elif len(pages) > 1:
                            session.add(BatchDeliveryRow(batch_id=batch_id, shown_draft_id=draft_id))
                        ready = await session.get(BatchReviewDraft, (batch_id, draft_id))
                        if ready is not None:
                            ready.message_id = sent.message_id

                await bot._show_draft(message, owner, draft_id, replace=True, on_card=remember_card,
                                      offer_ready=ready is not None)
                return

            job = await bot._fill_store().next_requiring_attention(owner, draft_ids)
            if job is not None:
                record = await bot._owned_draft(owner, job.draft_id)
                if record.version == job.version or job.commit_started:
                    await bot._notify_callback(query, "")
                    await bot._send(
                        message, owner, bot.order_chat.result_text(job, record), replace=True,
                        parse_mode=None, reply_markup=bot.menu.status_keyboard(job, record),
                    )
                    return

            await bot._notify_callback(query, "Пачка обработана. Сейчас действий по ней нет.")

    async def defer(self, owner, record, message_id, callback_data) -> list[str] | None:
        """Commit the skip and return affected cursors, or None for a completed retry."""
        bot = self.controller
        async with self.lock_for(owner), bot.service.sessions.begin() as session:
            draft = await bot.service._owned_alias_draft(session, owner, record.id)
            if draft.version != record.version:
                raise ConflictError("Черновик изменён")
            batches = list(await session.scalars(
                select(BatchDeliveryRow.batch_id).join(Batch)
                .where(Batch.owner_id == owner, BatchDeliveryRow.shown_draft_id == draft.id,
                       Batch.state.not_in((*TERMINAL_BATCH_STATES, "paused_access_revoked")))
                .order_by(Batch.created_at, Batch.id)
            ))
            previous = set(await session.scalars(select(BatchDeferredDraft.batch_id).where(
                BatchDeferredDraft.draft_id == draft.id, BatchDeferredDraft.message_id == message_id,
                BatchDeferredDraft.callback_data == callback_data,
            )))
            if previous:
                # Retry only batches affected by this click, even when a new batch shows the same draft.
                remaining = [batch_id for batch_id in batches if batch_id in previous]
                return remaining or None
            session.add_all(BatchDeferredDraft(batch_id=batch_id, draft_id=draft.id, message_id=message_id,
                                               callback_data=callback_data) for batch_id in batches)
            return batches

    async def show(self, message, owner, batch_id, *, refresh=False, replace=False, advance_from=None,
                   finished=False):
        bot = self.controller
        async with self.lock_for(owner):
            async with bot.service.sessions() as session:
                batch = await session.get(Batch, batch_id)
                cursor = await session.get(BatchDeliveryRow, batch_id)
                if not batch or batch.owner_id != owner or cursor is None:
                    return False
                if advance_from is not None and cursor.shown_draft_id != advance_from:
                    return False
                if batch.state == "paused_access_revoked":
                    return False
                if batch.state in TERMINAL_BATCH_STATES:
                    await session.delete(cursor)
                    await session.commit()
                    return False
                streaming = cursor.streaming
            if streaming:
                return await self._try_show_stream(message, owner, finishing=batch_id if finished else None)
            async with bot.service.sessions() as session:
                draft_id = await session.scalar(self._next(batch_id, owner, cursor.shown_draft_id))
                finished_legacy = not draft_id and batch.state in {"drafts_available", "error"}
                if finished_legacy:
                    await session.delete(await session.get(BatchDeliveryRow, batch_id))
                    await session.commit()
            if finished_legacy:
                return await self._try_show_stream(message, owner)
            if not draft_id or (not refresh and draft_id == cursor.shown_draft_id):
                return False
            # Record delivery only after Telegram accepts the card. A failed send is retryable.
            await bot._show_draft(message, owner, draft_id, replace=replace)
            async with bot.service.sessions.begin() as session:
                cursor = await session.get(BatchDeliveryRow, batch_id)
                if cursor is not None:
                    cursor.shown_draft_id = draft_id
            return True

    async def _try_show_stream(self, message, owner, *, finishing=None):
        try:
            return await self._show_stream(message, owner, finishing=finishing)
        except _STREAM_RETRY as exc:
            self._retry_stream(message, owner, exc)
        except TelegramAPIError as exc:
            logger.warning("Batch card delivery failed (%s)", type(exc).__name__)
        return False

    async def _show_stream(self, message, owner, *, finishing=None):
        bot = self.controller
        if await bot._role(owner) != "worker":
            return False
        candidate = None
        blocked = False
        async with bot.service.sessions.begin() as session:
            rows = (await session.execute(
                select(BatchDeliveryRow, Batch.state).join(Batch)
                .where(Batch.owner_id == owner,
                       Batch.state.not_in((*TERMINAL_BATCH_STATES, "paused_access_revoked")))
                .order_by(Batch.created_at, Batch.id)
            )).all()
            for cursor, state in rows:
                if not cursor.streaming and cursor.shown_draft_id is None:
                    blocked = blocked or (bot.settings.auto_submit and state == "interrupted")
                    continue
                batch_id = cursor.batch_id
                draft_id = await session.scalar(self._next(batch_id, owner, cursor.shown_draft_id,
                                                           streaming=cursor.streaming))
                ready = await session.get(BatchReviewDraft, (batch_id, draft_id)) if draft_id and cursor.streaming else None
                if draft_id and draft_id == cursor.shown_draft_id:
                    if ready is not None and not bot.order_chat.card(owner, draft_id):
                        bot.order_chat.remember(owner, draft_id, ready.message_id)
                        bot.order_chat.open.setdefault(owner, draft_id)
                    return False
                if not cursor.streaming:
                    continue
                processing = (state in {"processing", "interrupted"}
                              or (batch_id in bot.tasks and batch_id != finishing))
                unresolved = draft_id is not None and ready is None
                if unresolved and not processing and state in {"drafts_available", "error"}:
                    # A draft whose preparation failed can still be retried manually.
                    next_ready = await session.scalar(self._next(batch_id, owner, cursor.shown_draft_id,
                                                                 streaming=True, ready_only=True))
                    if next_ready is not None:
                        ready = await session.get(BatchReviewDraft, (batch_id, next_ready))
                if ready is not None and candidate is None and not blocked:
                    candidate = ready
                elif not draft_id and not processing and state in {"drafts_available", "error"}:
                    await session.delete(cursor)
                # Until the earlier batch settles its next photo, the later one can prepare
                # its drafts and queue clean orders, but its questions have to wait.
                blocked = blocked or processing
            if candidate is None:
                return False
        batch_id, draft_id = candidate.batch_id, candidate.draft_id
        if candidate.message_id:
            bot.order_chat.remember(owner, draft_id, candidate.message_id)

        async def remember_card(sent):
            async with bot.service.sessions.begin() as session:
                row = await session.get(BatchReviewDraft, (batch_id, draft_id))
                if row is not None:
                    row.message_id = sent.message_id

        await bot._show_draft(message, owner, draft_id, on_card=remember_card, offer_ready=True)
        if await bot._role(owner) != "worker":
            return False
        async with bot.service.sessions.begin() as session:
            cursor = await session.get(BatchDeliveryRow, batch_id)
            ready = await session.get(BatchReviewDraft, (batch_id, draft_id))
            if cursor is None or ready is None or ready.message_id is None:
                return False
            cursor.shown_draft_id = draft_id
            return True

    def _retry_stream(self, message, owner, error):
        if owner in self.retries or self.controller._closing:
            return

        async def retry():
            delay = _RETRY_DELAY
            failure = error
            try:
                while True:
                    await asyncio.sleep(max(delay, getattr(failure, "retry_after", 0)))
                    try:
                        async with self.lock_for(owner):
                            await self._show_stream(message, owner)
                        return
                    except _STREAM_RETRY as exc:
                        failure = exc
                        delay = min(delay * 2, 30)
            except Exception as exc:
                logger.warning("Batch card retry failed (%s)", type(exc).__name__)
            finally:
                self.retries.pop(owner, None)

        self.retries[owner] = asyncio.create_task(retry())

    async def after_submission(self, message, owner, record):
        bot = self.controller
        async with self.lock_for(owner), bot.service.sessions() as session:
            repeated = (await session.execute(
                select(BatchDeliveryRow.batch_id, BatchDeliveryRow.streaming).join(Batch)
                .where(Batch.owner_id == owner, BatchDeliveryRow.shown_draft_id == record.id,
                       Batch.state.not_in((*TERMINAL_BATCH_STATES, "paused_access_revoked")))
            )).all()
        for batch_id, streaming in repeated:
            if streaming or batch_id != record.batch_id:
                await self.show(message, owner, batch_id)
        if any(streaming for _, streaming in repeated):
            return
        # Old batches may already have cards in Telegram from before this feature.
        batch_id = record.batch_id
        async with self.lock_for(owner):
            async with bot.service.sessions.begin() as session:
                another_page = select(Page.id).join(Batch).where(
                    Batch.id == batch_id, Batch.owner_id == owner, Batch.state != ARCHIVED_BATCH_STATE,
                ).limit(1).offset(1)
                if await session.scalar(another_page) is None:
                    return
                if await session.get(BatchDeliveryRow, batch_id) is None:
                    session.add(BatchDeliveryRow(batch_id=batch_id))
        await self.show(message, owner, batch_id)

    async def restore(self, telegram):
        bot = self.controller
        async with bot.service.sessions.begin() as session:
            if bot.settings.auto_submit:
                interrupted = (select(Batch.id).join(User, User.telegram_id == Batch.owner_id)
                               .where(Batch.state == "interrupted", User.role == "worker", User.active.is_(True)))
                await session.execute(update(BatchDeliveryRow).where(
                    BatchDeliveryRow.batch_id.in_(interrupted), BatchDeliveryRow.shown_draft_id.is_(None),
                    BatchDeliveryRow.streaming.is_(False),
                ).values(streaming=True))
            rows = (await session.execute(
                select(Batch.id, Batch.owner_id, Batch.state).join(BatchDeliveryRow)
                .join(User, User.telegram_id == Batch.owner_id)
                .where(User.role == "worker", User.active.is_(True),
                       Batch.state.not_in(("paused_access_revoked", ARCHIVED_BATCH_STATE)))
                .order_by(Batch.created_at, Batch.id)
            )).all()
        for batch_id, owner, state in rows:
            message = Message(message_id=0, date=datetime.now(UTC),
                              chat=Chat(id=owner, type="private")).as_(telegram)
            try:
                if state == "interrupted":
                    if batch_id not in bot.tasks:
                        task = asyncio.create_task(bot._process(message, owner, batch_id, resume=True))
                        bot.tasks[batch_id] = task
                        task.add_done_callback(lambda done, key=batch_id: bot._finish_task(key, done))
                else:
                    await self.show(message, owner, batch_id)
            except Exception as exc:
                logger.warning("Batch card recovery failed (%s)", type(exc).__name__)
