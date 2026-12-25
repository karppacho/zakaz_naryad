"""Authorized draft operations. Human review does not authorize a live 1C write."""

import asyncio
import calendar
import hashlib
import io
import logging
import uuid
import warnings
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image, UnidentifiedImageError
from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from zakaz.article_match import normalize_article
from zakaz.catalog import confirmed_material_defaults, empty_service_kit
from zakaz.catalog_store import read_material_source
from zakaz.config import Settings
from zakaz.domain import (
    Draft,
    normalize_engine_service_notes,
    normalize_vehicle_ocr_warnings,
    oil_model_conflict_message,
    reconcile_performed_total,
    validate_draft,
)
from zakaz.material_aliases import (
    MaterialAlias,
    draft_articles,
    effective_part_codes,
    resolve_alias,
)
from zakaz.material_quantities import has_automatic_piece_quantities
from zakaz.oil_store import (
    PhotoVehicleRequired,
    apply_pdf_mileage_adjustment,
    confirm_photo_plate,
    normalize_fleet_vehicle,
    photo_plate_still_current,
    photo_vehicle_needs_confirmation,
    preserve_photo_identity_warnings,
    refresh_pdf_mileage,
)
from zakaz.order_preflight_models import DraftWorkChoice, WorkSearchPrompt
from zakaz.photo_documents import PhotoSignature, document_candidates, same_photo_frame
from zakaz.storage import (
    AuditEvent,
    Base,
    Batch,
    BatchDeliveryRow,
    BatchReviewDraft,
    DraftPage,
    DraftPhotoSource,
    DraftRow,
    FillJobRow,
    MaterialAliasRow,
    OilPromptRow,
    Page,
    PageMessage,
    ServiceMeta,
    User,
    WorkDecisionRow,
)
from zakaz.work_decisions import apply_decisions, source_hash, unique_works, work_key
from zakaz.work_suggest import WorkSuggester

ARCHIVED_BATCH_STATE = "archived"
PHOTO_ALREADY_SAVED = "photo_already_saved"
TERMINAL_BATCH_STATES = ("complete", "cancelled", ARCHIVED_BATCH_STATE)
logger = logging.getLogger(__name__)


def _open_draft_query(draft_id: str):
    return select(DraftRow).join(Batch).where(DraftRow.id == draft_id, Batch.state != ARCHIVED_BATCH_STATE)


def _not_saved_in_one_c(owner_id: int):
    # A confirmed save belongs to the order even if its local version later changed.
    saved = select(FillJobRow.id).where(
        FillJobRow.draft_id == DraftRow.id, FillJobRow.owner_id == owner_id,
        FillJobRow.mode == "test_save", FillJobRow.state == "done",
        FillJobRow.save_key.is_not(None), FillJobRow.saved_number.regexp_match(r"^[\w/-]{1,40}$"),
        FillJobRow.saved_number.regexp_match("[1-9]"),
    ).exists()
    return (DraftRow.state != PHOTO_ALREADY_SAVED) & ~saved


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def aware(value: datetime) -> datetime:
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


def six_months_later(value: datetime) -> datetime:
    """Calendar months, clamping the day to the last day of the target month."""
    year, month0 = divmod(value.year * 12 + value.month - 1 + 6, 12)
    month = month0 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)


class PermissionDenied(ValueError):
    pass


class ConflictError(ValueError):
    pass


class ReviewError(ValueError):
    pass


class UnsupportedAttachment(ValueError):
    """A safe explanation for a rejected upload."""


@dataclass(frozen=True)
class BatchRecord:
    id: str
    owner_id: int
    state: str
    created_at: datetime


@dataclass(frozen=True)
class PageRecord:
    id: str
    batch_id: str
    path: Path | None
    sha256: str
    state: str
    duplicate: bool = False
    media_type: str = ""
    error_detail: str | None = None
    repeated: bool = False
    draft_id: str | None = None


@dataclass(frozen=True)
class DraftRecord:
    id: str
    batch_id: str
    content: Draft
    version: int
    state: str
    reviewed_version: int | None
    test_save_eligible: bool = True
    reused: bool = False
    streaming_batch_to_refresh: str | None = field(default=None, compare=False)


def _draft_record(row: DraftRow, content: Draft | None = None, *, reused: bool = False) -> DraftRecord:
    return DraftRecord(
        row.id,
        row.batch_id,
        row.source_draft() if content is None else content,
        row.version,
        row.state,
        row.reviewed_version,
        row.test_save_eligible,
        reused,
    )


def _batch_record(row: Batch) -> BatchRecord:
    return BatchRecord(row.id, row.owner_id, row.state, aware(row.created_at))


def _attachment_type(data: bytes, *, expect_pdf: bool) -> tuple[str, str]:
    if data.startswith(b"%PDF-"):
        if b"%%EOF" not in data[-1024:]:
            raise UnsupportedAttachment("PDF получен не полностью. Отправьте исходный файл заново.")
        return "application/pdf", ".pdf"
    if expect_pdf:
        raise UnsupportedAttachment("Содержимое файла не соответствует формату PDF.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.width * image.height > 25_000_000:
                    raise ValueError("Размер изображения превышает 25 мегапикселей")
                image.verify()
                fmt = image.format
        allowed = {
            "JPEG": ("image/jpeg", ".jpg"),
            "PNG": ("image/png", ".png"),
            "WEBP": ("image/webp", ".webp"),
        }
        if fmt not in allowed:
            raise UnsupportedAttachment("Поддерживаются PDF, JPEG, PNG и WebP.")
        return allowed[fmt]
    except (
        UnidentifiedImageError,
        OSError,
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
    ) as exc:
        raise UnsupportedAttachment("Файл не является корректным изображением или PDF допустимого размера.") from exc


class DraftService:
    def __init__(self, settings: Settings):
        self.order_history_reader = None
        self.settings = settings
        self.root = settings.storage_dir.resolve()
        self.engine = create_async_engine(settings.database_url)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        # The model's hint for a work question; disabled without the OpenAI key or by ZAKAZ_WORK_SUGGEST_ENABLED.
        self.work_suggester = WorkSuggester.from_settings(settings, self.sessions)

    async def initialize(self, *, recover_interrupted: bool = False) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.settings.database_url.startswith("sqlite"):
            database = self.engine.url.database
            if database and database != ":memory:":
                Path(database).parent.mkdir(parents=True, exist_ok=True)
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        if recover_interrupted:
            async with self.sessions.begin() as session:
                await session.execute(
                    update(Batch).where(Batch.state == "processing").values(state="interrupted")
                )
                await session.execute(
                    update(Page).where(
                        Page.state == "processing",
                        Page.batch_id.not_in(select(Batch.id).where(Batch.state == ARCHIVED_BATCH_STATE)),
                    ).values(state="pending")
                )
            await self._normalize_open_drafts()
        async with self.sessions.begin() as session:
            if await session.get(ServiceMeta, "bootstrap_done") is not None:
                return
            # A worker-only bootstrap is an explicit, local test configuration.
            # Ordinary offline initialization must not consume role setup.
            test_workers = self.settings.test_mode and bool(self.settings.worker_ids)
            if self.settings.admin_id is None and not test_workers:
                return
            if self.settings.admin_id is not None:
                session.add(
                    User(
                        telegram_id=self.settings.admin_id,
                        role="admin",
                        active=True,
                        created_at=utcnow(),
                    )
                )
            for worker_id in set(self.settings.worker_ids):
                session.add(
                    User(telegram_id=worker_id, role="worker", active=True, created_at=utcnow())
                )
            session.add(ServiceMeta(key="bootstrap_done", value=utcnow().isoformat()))
            self._audit(session, None, "service_bootstrapped", "service", "bootstrap", {}, "system")

    async def _normalize_open_drafts(self) -> None:
        from zakaz.fill_jobs import lock_sqlite_writer
        from zakaz.material_quantities import (
            apply_work_piece_quantities,
            has_work_piece_quantities,
            material_quantity_problem,
        )
        from zakaz.oil_store import requires_catalog_oil
        from zakaz.order_preflight import carry_work_choices
        from zakaz.service_oils import apply_service_oils

        candidates = (
            select(DraftRow, Batch.owner_id).join(Batch).join(User, User.telegram_id == Batch.owner_id)
            .where(
                Batch.state.not_in((*TERMINAL_BATCH_STATES, "paused_access_revoked")),
                User.active.is_(True), User.role == "worker", DraftRow.reviewed_version.is_(None),
                DraftRow.state.in_(("needs_clarification", "ready_for_review")),
                or_(DraftRow.attachment_media_type.like("image/%"),
                    DraftRow.attachment_media_type == "application/pdf"),
                DraftRow.id.not_in(select(FillJobRow.draft_id)),
            )
        )
        async with self.sessions() as session:
            draft_ids = (await session.scalars(candidates.with_only_columns(DraftRow.id))).all()
        for draft_id in draft_ids:
            try:
                async with self.sessions.begin() as session:
                    await lock_sqlite_writer(session)
                    # Use the same row lock as queue insertion, then recheck for jobs and review.
                    locked = await session.scalar(select(DraftRow.id).where(
                        DraftRow.id == draft_id).with_for_update())
                    if locked is None:
                        continue
                    current = (await session.execute(
                        candidates.where(DraftRow.id == locked).with_for_update(of=Batch)
                    )).one_or_none()
                    if current is None:
                        continue
                    row, owner = current
                    before = row.source_draft()
                    engine_notes = normalize_engine_service_notes(before)
                    corrected = normalize_vehicle_ocr_warnings(engine_notes)
                    photo = row.attachment_media_type.startswith("image/")
                    corrected = await normalize_fleet_vehicle(session, corrected, photo=photo)
                    plate_corrected = corrected.plate != before.plate
                    model_corrected = corrected.model != before.model
                    vehicle_changed = photo and (
                        plate_corrected or model_corrected
                        or corrected.photo_identity_issue != before.photo_identity_issue
                        or corrected.service_oil_card_model != before.service_oil_card_model
                    )
                    applied_norms = []
                    if vehicle_changed:
                        refreshed = corrected.model_copy(deep=True)
                        await apply_service_oils(session, refreshed)
                        corrected = refreshed
                    elif photo and requires_catalog_oil(corrected):
                        # Reconsider only unanswered questions. Do not recalculate a
                        # different unit or replace an explicit reply during recovery.
                        for kind in corrected.service_oil_pending:
                            if kind in corrected.service_oil_answers:
                                continue
                            refreshed = corrected.model_copy(deep=True)
                            await apply_service_oils(session, refreshed, only_kind=kind)
                            if kind in refreshed.service_oil_pending:
                                continue
                            applied_norms.append(kind)
                            corrected = refreshed
                    piece_quantities_corrected = False
                    if has_work_piece_quantities(corrected):
                        stored = await read_material_source(session, self.settings.catalog_path)
                        if stored:
                            aliases = await self._material_aliases(session, draft_articles(corrected))
                            measured = corrected.model_copy(deep=True)
                            await asyncio.to_thread(apply_work_piece_quantities, measured, stored.snapshot, aliases)
                            quantities = zip(corrected.materials, measured.materials, strict=True)
                            if any(
                                old.quantity != new.quantity
                                or (new.quantity is not None and new.source != old.source
                                    and material_quantity_problem(corrected, index, old))
                                for index, (old, new) in enumerate(quantities)
                            ):
                                corrected = measured
                                piece_quantities_corrected = True
                    if corrected is before:
                        continue
                    version = row.version
                    await self._carry_engine_note_work_decisions(session, row.id, owner, before, corrected)
                    corrected.version = version + 1
                    # The same operation stays at each index, including its explicit catalogue choice.
                    await carry_work_choices(session, row.id, version, corrected, corrected)
                    content = corrected.model_dump(mode="json")
                    self._audit(session, None, "draft_changed", "draft", row.id, {
                        "version": corrected.version, "before": row.content, "after": content,
                        "reason": ("fleet_plate_vin" if plate_corrected else
                                   "fleet_vehicle_model" if model_corrected else
                                   "engine_service_notes" if engine_notes is not before else
                                   "engine_oil_order_norm" if applied_norms == ["engine"] else
                                   "model_oil_order_norm" if applied_norms else
                                   "pdf_mileage_history" if corrected.photo_mileage_basis != before.photo_mileage_basis else
                                   "work_piece_quantities" if piece_quantities_corrected else "vehicle_ocr_warnings"),
                    }, "system")
                    row.content = content
                    row.version = corrected.version
                    row.state = "needs_clarification" if validate_draft(corrected) else "ready_for_review"
                    row.updated_at = utcnow()
                    await session.execute(delete(OilPromptRow).where(
                        OilPromptRow.draft_id == row.id, OilPromptRow.version == version))
                    await session.execute(delete(WorkSearchPrompt).where(WorkSearchPrompt.draft_id == row.id))
            except ConflictError:
                logger.warning("Engine service notes left for review in draft %s: conflicting work decisions",
                               draft_id)

    async def _carry_engine_note_work_decisions(self, session, draft_id, owner, before, corrected) -> None:
        changed = [(old, new) for old, new in zip(before.works, corrected.works)
                   if old.work_decision_revision and old.part_codes != new.part_codes]
        if not changed:
            return
        sha = await source_hash(session, draft_id)
        if not sha:
            return
        unique = unique_works(corrected)
        for old, new in changed:
            old_key, new_key = work_key(old), work_key(new)
            if old_key == new_key:
                continue
            new.work_decision_revision = None
            if new_key not in unique:
                continue
            decision = await session.get(WorkDecisionRow, (owner, sha, old_key))
            if decision is None or decision.revision != old.work_decision_revision:
                continue
            insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
            await session.execute(insert(WorkDecisionRow).values(
                owner_id=owner, page_sha256=sha, work_sha256=new_key, canonical_name=decision.canonical_name,
                included=decision.included, revision=decision.revision,
            ).on_conflict_do_nothing())
            current = await session.get(WorkDecisionRow, (owner, sha, new_key))
            if (current.canonical_name, current.included) != (decision.canonical_name, decision.included):
                raise ConflictError("Для работы с пометкой сохранены несовместимые решения")
            new.work_decision_revision = current.revision

    async def close(self) -> None:
        await self.engine.dispose()

    @staticmethod
    def _audit(
        session: AsyncSession,
        actor: int | None,
        action: str,
        kind: str,
        object_id: str,
        details: dict,
        actor_type: str = "human",
    ) -> None:
        session.add(
            AuditEvent(
                id=str(uuid.uuid4()),
                actor_id=actor,
                actor_type=actor_type,
                action=action,
                object_type=kind,
                object_id=object_id,
                details=details,
                created_at=utcnow(),
            )
        )

    async def _require(self, session: AsyncSession, user_id: int, role: str = "worker") -> User:
        user = await session.get(User, user_id, populate_existing=True)
        if user is None or not user.active or user.role != role:
            raise PermissionDenied("Нет доступа")
        return user

    async def _batch(
        self, session: AsyncSession, user_id: int, batch_id: str, *, owner_only: bool = True
    ) -> Batch:
        await self._require(session, user_id)
        row = await session.get(Batch, batch_id, populate_existing=True)
        if row is None or row.state == ARCHIVED_BATCH_STATE or (owner_only and row.owner_id != user_id):
            raise PermissionDenied("Пачка недоступна")
        return row

    async def get_role(self, user_id: int) -> str | None:
        async with self.sessions() as session:
            user = await session.get(User, user_id)
            return user.role if user and user.active else None

    async def finish_test(self, user_id: int) -> None:
        """Promote the configured sole test worker through local maintenance only.

        This method has no Telegram route. Possession of server configuration is
        required, and it is unavailable outside explicit test mode. Startup never
        calls it or changes an already persisted role from environment variables.
        """
        if not self.settings.test_mode or self.settings.worker_ids != [user_id]:
            raise PermissionDenied("Завершить тест можно только для единственного настроенного тестового пользователя")
        async with self.sessions.begin() as session:
            user = await session.scalar(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )
            if user is None or not user.active:
                raise ValueError("Активный тестовый пользователь не найден")
            another_admin = await session.scalar(
                select(User.telegram_id)
                .where(User.role == "admin", User.active.is_(True), User.telegram_id != user_id)
                .limit(1)
            )
            if another_admin is not None:
                raise ConflictError("Администратор уже назначен; автоматическая замена запрещена")
            if user.role == "admin":
                return
            if user.role != "worker":
                raise ValueError("Пользователь не является тестовым рабочим пользователем")
            result = await session.execute(
                update(User)
                .where(User.telegram_id == user_id, User.active.is_(True), User.role == "worker")
                .values(role="admin")
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise ConflictError("Роль пользователя изменилась; проверьте актуальное состояние")
            await session.execute(
                update(Batch)
                .where(Batch.owner_id == user_id, Batch.state.not_in(TERMINAL_BATCH_STATES))
                .values(state="paused_access_revoked")
            )
            self._audit(
                session,
                None,
                "test_worker_promoted_admin",
                "user",
                str(user_id),
                {
                    "before": {"role": "worker", "active": True},
                    "after": {"role": "admin", "active": True},
                    "pending_batches": "paused",
                },
                "system",
            )

    async def add_worker(self, actor_id: int, worker_id: int) -> None:
        if worker_id <= 0:
            raise ValueError("Telegram ID должен быть положительным")
        async with self.sessions.begin() as session:
            await self._require(session, actor_id, "admin")
            user = await session.get(User, worker_id)
            if user and user.role == "admin":
                raise ValueError("Роли администратора и рабочего пользователя не совмещаются")
            if user:
                user.active = True
            else:
                session.add(
                    User(telegram_id=worker_id, role="worker", active=True, created_at=utcnow())
                )
            self._audit(session, actor_id, "worker_added", "user", str(worker_id), {})

    async def remove_worker(self, actor_id: int, worker_id: int) -> None:
        async with self.sessions.begin() as session:
            await self._require(session, actor_id, "admin")
            user = await session.get(User, worker_id)
            if user is None or user.role != "worker":
                raise ValueError("Рабочий пользователь не найден")
            user.active = False
            await session.execute(
                update(Batch)
                .where(
                    Batch.owner_id == worker_id,
                    Batch.state.not_in(TERMINAL_BATCH_STATES),
                )
                .values(state="paused_access_revoked")
            )
            self._audit(
                session,
                actor_id,
                "worker_removed",
                "user",
                str(worker_id),
                {"pending_batches": "paused"},
            )

    async def create_batch(self, user_id: int) -> BatchRecord:
        async with self.sessions.begin() as session:
            await self._require(session, user_id)
            row = Batch(
                id=str(uuid.uuid4()), owner_id=user_id, state="collecting", created_at=utcnow()
            )
            session.add(row)
            self._audit(session, user_id, "batch_created", "batch", row.id, {})
            return _batch_record(row)

    async def get_batch(self, user_id: int, batch_id: str) -> BatchRecord:
        async with self.sessions() as session:
            return _batch_record(await self._batch(session, user_id, batch_id))

    async def set_batch_state(self, user_id: int, batch_id: str, state: str, *, sequential: bool = False,
                              streaming: bool = False) -> BatchRecord:
        if state not in {
            "collecting",
            "processing",
            "interrupted",
            "drafts_available",
            "complete",
            "cancelled",
            "error",
        }:
            raise ValueError("Неизвестное состояние пачки")
        async with self.sessions.begin() as session:
            row = await self._batch(session, user_id, batch_id)
            row.state = state
            if sequential or streaming:
                cursor = await session.get(BatchDeliveryRow, batch_id)
                if cursor is None:
                    session.add(BatchDeliveryRow(batch_id=batch_id, streaming=streaming))
                elif streaming and cursor.shown_draft_id is None:
                    cursor.streaming = True
            self._audit(session, user_id, "batch_state_changed", "batch", row.id, {"state": state})
            return _batch_record(row)

    async def set_page_state(self, user_id: int, page_id: str, state: str, *,
                             pdf_error: str | None = None, preserve_drafted: bool = False) -> PageRecord:
        if state not in {"received", "pending", "processing", "drafted", "error"}:
            raise ValueError("Неизвестное состояние страницы")
        async with self.sessions.begin() as session:
            await self._require(session, user_id)
            row = await session.get(Page, page_id)
            if row is None:
                raise ValueError("Страница не найдена")
            await self._batch(session, user_id, row.batch_id)
            if row.deleted_at is not None or aware(row.expires_at) <= utcnow():
                raise ValueError("Исходная фотография уже удалена по сроку хранения")
            if preserve_drafted:
                # Another intake instance may commit the draft between lookup and update.
                changed = await session.execute(update(Page).where(Page.id == page_id, Page.state != "drafted")
                                                .values(state=state).execution_options(synchronize_session=False))
                await session.refresh(row)
                if changed.rowcount != 1:
                    return self._page_record(row)
            else:
                row.state = state
            if state == "error" and row.media_type == "application/pdf":
                self._audit(session, user_id, "pdf_read_failed", "page", row.id,
                            {"reason": pdf_error or "Не удалось обработать PDF."}, "robot")
            return self._page_record(row, error_detail=pdf_error)

    async def list_batches(self, user_id: int, *, pending_only: bool = False) -> list[BatchRecord]:
        async with self.sessions() as session:
            await self._require(session, user_id)
            query = select(Batch).where(Batch.owner_id == user_id, Batch.state != ARCHIVED_BATCH_STATE)
            if pending_only:
                pending = (select(DraftRow.id, DraftRow.batch_id).join(Batch)
                           .where(Batch.owner_id == user_id, Batch.state != ARCHIVED_BATCH_STATE,
                                  _not_saved_in_one_c(user_id)).cte())
                # Repeated photos can refer to an open order in a different batch.
                visible_batches = select(pending.c.batch_id).union_all(
                    select(Page.batch_id).select_from(Page).join(DraftPhotoSource)
                    .join(pending, pending.c.id == DraftPhotoSource.draft_id)
                )
                unread = select(Page.id).where(Page.batch_id == Batch.id, Page.state != "drafted").exists()
                query = query.where(or_(Batch.id.in_(visible_batches),
                                        Batch.state.in_(("collecting", "processing", "interrupted")),
                                        Batch.state.not_in(TERMINAL_BATCH_STATES) & unread))
            rows = await session.scalars(query.order_by(Batch.created_at.desc(), Batch.id))
            return [_batch_record(row) for row in rows]

    def _safe_path(self, relative_path: str) -> Path:
        path = (self.root / relative_path).resolve()
        if path == self.root or not path.is_relative_to(self.root):
            raise ValueError("Небезопасный путь в файловом хранилище")
        return path

    def _page_record(self, row: Page, *, duplicate: bool = False, error_detail: str | None = None,
                     repeated: bool = False, draft_id: str | None = None) -> PageRecord:
        path = None
        if row.deleted_at is None and aware(row.expires_at) > utcnow():
            path = self._safe_path(row.relative_path)
            if not path.is_file():
                path = None
        return PageRecord(row.id, row.batch_id, path, row.sha256, row.state, duplicate, row.media_type,
                          error_detail, repeated, draft_id)

    async def add_page(
        self, user_id: int, batch_id: str, image_bytes: bytes, filename: str = "image", *, expect_pdf: bool = False,
        telegram_message: tuple[int, int] | None = None,
    ) -> PageRecord:
        records = await self.add_attachment(user_id, batch_id, image_bytes, filename, expect_pdf=expect_pdf,
                                            telegram_message=telegram_message, split_pdf=False)
        return records[0]

    async def add_attachment(
        self, user_id: int, batch_id: str, data: bytes, filename: str, *, expect_pdf: bool = False,
        telegram_message: tuple[int, int] | None = None, split_pdf: bool = True,
    ) -> list[PageRecord]:
        # Verify permission before decoding any untrusted image or writing a file.
        async with self.sessions() as session:
            batch = await self._batch(session, user_id, batch_id)
            if batch.state != "collecting":
                raise ConflictError("Сбор этой пачки завершён. Создайте новую пачку для загрузки")
        if not data or len(data) > self.settings.max_image_bytes:
            raise UnsupportedAttachment("Файл пустой или превышает допустимый размер.")
        media_type, suffix = await asyncio.to_thread(
            _attachment_type, data, expect_pdf=expect_pdf or filename.casefold().endswith(".pdf"),
        )
        documents = (data,)
        if split_pdf and media_type == "application/pdf":
            from zakaz.pdf_batch import split_native_pdf
            from zakaz.supplier_pdf import SupplierPDFError

            try:
                documents = await asyncio.to_thread(split_native_pdf, data)
            except SupplierPDFError as exc:
                raise UnsupportedAttachment(str(exc)) from exc

        # A caller cancellation must not leave the result of the DB commit unknown
        # while a group of new source files is being persisted.
        task = asyncio.create_task(self._store_attachment(user_id, batch_id, documents, media_type, suffix,
                                                          telegram_message=telegram_message))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _store_attachment(self, user_id, batch_id, documents, media_type, suffix, *, telegram_message):
        records = []
        written = []
        sources = [(hashlib.sha256(document).hexdigest(), document) for document in documents]
        try:
            async with self.sessions.begin() as session:
                if len(sources) > 1:
                    await self._lock_work_owner(session, user_id)
                batch = await self._batch(session, user_id, batch_id)
                if batch.state != "collecting":
                    raise ConflictError("Сбор этой пачки завершён. Создайте новую пачку для загрузки")
                existing = {page.sha256: page for page in await session.scalars(select(Page).where(
                    Page.batch_id == batch_id, Page.sha256.in_([digest for digest, _ in sources]),
                ))}
                message_links = []
                now = utcnow()
                for position, (digest, document) in enumerate(sources):
                    if row := existing.get(digest):
                        self._audit(session, user_id, "duplicate_page_received", "page", row.id, {})
                        records.append(self._page_record(row, duplicate=True))
                        continue
                    page_id = str(uuid.uuid4())
                    relative_path = f"originals/{page_id}{suffix}"
                    path = self._safe_path(relative_path)
                    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                    with path.open("xb") as handle:
                        written.append(path)
                        handle.write(document)
                    path.chmod(0o600)
                    row = Page(
                        id=page_id, batch_id=batch_id, sha256=digest, relative_path=relative_path,
                        media_type=media_type, size_bytes=len(document), state="received",
                        created_at=now + timedelta(microseconds=position), expires_at=six_months_later(now),
                        deleted_at=None,
                    )
                    session.add(row)
                    existing[digest] = row
                    self._audit(session, user_id, "page_received", "page", page_id,
                                {"batch_id": batch_id, "sha256": digest})
                    if telegram_message is not None:
                        chat_id, message_id = telegram_message
                        message_links.append(PageMessage(page_id=page_id, chat_id=chat_id, message_id=message_id))
                    records.append(self._page_record(row))
                await session.flush()
                session.add_all(message_links)
                await session.flush()
        except Exception as exc:
            for path in written:
                path.unlink(missing_ok=True)
            if isinstance(exc, IntegrityError):
                raise ConflictError("Такая страница уже добавлена; обновите пачку") from None
            raise
        return records

    async def list_pages(self, user_id: int, batch_id: str) -> list[PageRecord]:
        async with self.sessions() as session:
            await self._batch(session, user_id, batch_id)
            repeated = DraftPhotoSource.page_id.is_not(None) & DraftPhotoSource.document_key.is_(None)
            rows = (await session.execute(
                select(Page, repeated, func.coalesce(DraftPage.draft_id, DraftPhotoSource.draft_id))
                .outerjoin(DraftPage, DraftPage.page_id == Page.id)
                .outerjoin(DraftPhotoSource, DraftPhotoSource.page_id == Page.id)
                .outerjoin(PageMessage, (PageMessage.page_id == Page.id) & (PageMessage.chat_id == user_id))
                .where(Page.batch_id == batch_id)
                .order_by(PageMessage.message_id.asc().nulls_last(), Page.created_at, Page.id)
            )).all()
            errors = [row.id for row, _, _ in rows if row.state == "error" and row.media_type == "application/pdf"]
            details = {}
            if errors:
                events = await session.execute(
                    select(AuditEvent.object_id, AuditEvent.details)
                    .where(AuditEvent.action == "pdf_read_failed", AuditEvent.object_id.in_(errors))
                    .order_by(AuditEvent.created_at, AuditEvent.id)
                )
                details = {page_id: event["reason"] for page_id, event in events}
            return [self._page_record(row, error_detail=details.get(row.id), repeated=is_repeated, draft_id=draft_id)
                    for row, is_repeated, draft_id in rows]


    async def page_messages(self, user_id: int, batch_id: str) -> dict[str, int]:
        """The worker's Telegram message for each page of the batch, when it is known."""
        async with self.sessions() as session:
            await self._batch(session, user_id, batch_id)
            rows = await session.execute(
                select(PageMessage.page_id, PageMessage.message_id)
                .join(Page, Page.id == PageMessage.page_id)
                .where(Page.batch_id == batch_id, PageMessage.chat_id == user_id)
            )
            return {page_id: message_id for page_id, message_id in rows.all()}

    async def draft_photo_message(self, user_id: int, draft_id: str) -> int | None:
        """The worker's message with the first page of an order in their own chat."""
        async with self.sessions() as session:
            await self._require(session, user_id)
            return await session.scalar(
                select(PageMessage.message_id)
                .join(DraftPage, DraftPage.page_id == PageMessage.page_id)
                .join(Page, Page.id == PageMessage.page_id)
                .join(Batch, Batch.id == Page.batch_id)
                .where(DraftPage.draft_id == draft_id, Batch.owner_id == user_id,
                       Batch.state != ARCHIVED_BATCH_STATE, PageMessage.chat_id == user_id)
                .order_by(DraftPage.position, Page.created_at)
                .limit(1)
            )

    async def _exact_photo_draft(self, session, user_id: int, page: Page) -> DraftRow | None:
        original = (select(Page.sha256).join(DraftPage, DraftPage.page_id == Page.id)
                    .where(DraftPage.draft_id == DraftRow.id, Page.media_type.like("image/%"),
                           Page.sha256 == page.sha256).correlate(DraftRow).exists())
        more_pages = (select(DraftPage.page_id).where(DraftPage.draft_id == DraftRow.id, DraftPage.position != 0)
                      .correlate(DraftRow).exists())
        attached = (select(Page.sha256).join(DraftPhotoSource, DraftPhotoSource.page_id == Page.id)
                    .where(DraftPhotoSource.draft_id == DraftRow.id, Page.sha256 == page.sha256)
                    .correlate(DraftRow).exists())
        sent = select(FillJobRow.id).where(FillJobRow.draft_id == DraftRow.id, FillJobRow.save_key.is_not(None)).exists()
        return await session.scalar(select(DraftRow).join(Batch).where(
            Batch.owner_id == user_id, Batch.state.not_in((ARCHIVED_BATCH_STATE, "paused_access_revoked")),
            DraftRow.state != PHOTO_ALREADY_SAVED,
            or_(original & ~more_pages, attached),
        ).order_by(sent.desc(), DraftRow.created_at, DraftRow.id).limit(1))

    def _attach_photo(self, session, user_id: int, batch: Batch, page: Page, row: DraftRow, *, exact: bool) -> DraftRecord:
        # Additional photos never replace the original source or increment the
        # draft version. Existing decisions, prepared plans and receipts remain valid.
        session.add(DraftPhotoSource(page_id=page.id, draft_id=row.id))
        page.state = "drafted"
        if batch.state != "processing":
            batch.state = "drafts_available"
        self._audit(session, user_id, "repeat_photo_attached", "page", page.id,
                    {"draft_id": row.id, "batch_id": batch.id, "exact": exact}, "robot")
        return _draft_record(row, reused=row.batch_id != batch.id)

    async def reuse_photo_draft(self, user_id: int, batch_id: str, page_id: str) -> DraftRecord | None:
        async with self.sessions.begin() as session:
            await self._lock_work_owner(session, user_id)
            batch = await self._batch(session, user_id, batch_id)
            if batch.state == "paused_access_revoked":
                raise PermissionDenied("Пачка приостановлена после изменения доступа")
            page = await session.get(Page, page_id)
            if page is None or page.batch_id != batch_id:
                raise ValueError("Страница не принадлежит пачке")
            if not page.media_type.startswith("image/"):
                return None
            old = await session.get(DraftPhotoSource, page_id)
            original = await session.scalar(select(DraftPage).where(DraftPage.page_id == page_id))
            linked = old or original
            if linked:
                row = await session.scalar(_open_draft_query(linked.draft_id).where(Batch.owner_id == user_id))
                if row is not None:
                    return _draft_record(row, reused=row.batch_id != batch_id)
                raise ConflictError("Исходный черновик архивирован")
            if page.deleted_at is not None or aware(page.expires_at) <= utcnow():
                raise ValueError("Исходная фотография уже удалена по сроку хранения")
            from zakaz.fill_jobs import archived_saved_photo

            if saved := await archived_saved_photo(session, user_id, page.sha256):
                job, original_page_id = saved
                now = utcnow()
                content = Draft(pages=[page.id], ocr_engine="image:duplicate")
                row = DraftRow(
                    id=str(uuid.uuid4()), batch_id=batch.id, content=content.model_dump(mode="json"),
                    version=1, reviewed_version=1, state=PHOTO_ALREADY_SAVED, test_save_eligible=False,
                    created_at=now, updated_at=now,
                )
                session.add(row)
                await session.flush()
                session.add(DraftPage(draft_id=row.id, page_id=page.id, position=0))
                photo_message = await session.get(PageMessage, page.id)
                session.add(FillJobRow(
                    owner_id=user_id, draft_id=row.id, version=1, mode="test_save", attempt=1,
                    state="duplicate", detail=f"Это фото уже использовалось при записи заказа в 1С, № {job.saved_number}.",
                    pending_notice=photo_message is not None and photo_message.chat_id == user_id,
                    queued_at=now, updated_at=now,
                ))
                page.state = "drafted"
                if batch.state != "processing":
                    batch.state = "drafts_available"
                self._audit(session, user_id, "saved_photo_recognized", "draft", row.id, {
                    "page_id": page.id, "original_page_id": original_page_id, "original_job_id": job.id,
                }, "robot")
                return _draft_record(row, content)
            duplicate = await self._exact_photo_draft(session, user_id, page)
            return self._attach_photo(session, user_id, batch, page, duplicate, exact=True) if duplicate else None

    async def save_draft(
        self, user_id: int, batch_id: str, draft: Draft, page_ids: list[str], *, photo_source: Draft | None = None,
    ) -> DraftRecord:
        if not page_ids or len(page_ids) != len(set(page_ids)):
            raise ValueError("Укажите неповторяющиеся страницы документа")
        if self.order_history_reader is not None and draft.is_supplier_pdf:
            # Check ownership before querying 1C. Never hold a SQLite writer across browser operations.
            async with self.sessions() as session:
                await self._batch(session, user_id, batch_id)
            draft = await self.order_history_reader.prepare_supplier_history(draft)
        async with self.sessions.begin() as session:
            await self._lock_work_owner(session, user_id)
            batch = await self._batch(session, user_id, batch_id)
            if batch.state == "paused_access_revoked":
                raise PermissionDenied("Пачка приостановлена после изменения доступа")
            pages = list(
                await session.scalars(
                    select(Page).where(Page.batch_id == batch_id, Page.id.in_(page_ids))
                )
            )
            if len(pages) != len(page_ids):
                raise ValueError("Страница не принадлежит пачке")
            if any(
                page.deleted_at is not None or aware(page.expires_at) <= utcnow() for page in pages
            ):
                raise ValueError("Исходная фотография уже удалена по сроку хранения")
            used = await session.scalar(
                select(DraftPage).where(DraftPage.page_id.in_(page_ids)).limit(1)
            )
            linked = await session.scalar(select(DraftPhotoSource).where(DraftPhotoSource.page_id.in_(page_ids)).limit(1))
            if used or linked:
                if photo_source is not None and len(page_ids) == 1:
                    existing = await session.scalar(_open_draft_query((used or linked).draft_id)
                                                    .where(Batch.owner_id == user_id))
                    if existing is not None:
                        return _draft_record(existing, reused=existing.batch_id != batch_id)
                raise ConflictError(
                    "Страница уже включена в черновик; повторное распознавание не создаёт документ"
                )
            signature = None
            comparison = []
            if photo_source is not None and len(pages) == 1 and pages[0].media_type.startswith("image/"):
                page = pages[0]
                exact = await self._exact_photo_draft(session, user_id, page)
                if exact:
                    return self._attach_photo(session, user_id, batch, page, exact, exact=True)
                signature = PhotoSignature.from_draft(photo_source)
                if signature is not None:
                    async for prior, original, evidence in document_candidates(session, signature.identity, owner_id=user_id):
                        differences = evidence.differences(signature)
                        strict = evidence.strict_match(signature)
                        if strict and not differences:
                            return self._attach_photo(session, user_id, batch, page, prior, exact=False)
                        spelling = not strict and evidence.possible_ocr_spelling_difference(signature)
                        if ((strict or spelling) and original.deleted_at is None and aware(original.expires_at) > utcnow()
                                and await asyncio.to_thread(
                                    same_photo_frame, self._safe_path(original.relative_path),
                                    self._safe_path(page.relative_path), native_pixels=spelling,
                                )):
                            return self._attach_photo(session, user_id, batch, page, prior, exact=False)
                        if evidence.identity.can_share_write(signature.identity) and not comparison:
                            comparison = differences or ["машина или строки требуют сверки"]
            # A header reread is independently rechecked with the current fleet and order index.
            proof = draft.photo_plate_match
            content = draft.model_copy(deep=True, update={
                "pages": list(page_ids), "version": 1, "adjusted_total": None,
                "photo_plate_match": proof if proof and proof.basis == "header" and not proof.confirmed_by_editor else None,
                "photo_mileage_confirmation": None,
                "pdf_mileage_adjustment": None,
            })
            media_type = "application/pdf" if any(page.media_type == "application/pdf" for page in pages) else pages[0].media_type
            content = content.with_attachment_source(media_type)
            if comparison:
                content.uncertainties.append("На фото уже знакомый номер заказа и дата. Сверьте отличия в документе. "
                                             + ", ".join(comparison) + ".")
            for work in content.works:
                work.one_c_name = work.work_decision_revision = None
                work.local_billing_override = False
            if len(pages) == 1 and pages[0].media_type.startswith("image/"):
                await apply_decisions(session, content, batch.owner_id, pages[0].sha256)
            photo = media_type.startswith("image/")
            content = await normalize_fleet_vehicle(session, content, photo=photo)
            if photo:
                from zakaz.service_oils import apply_service_oils

                await apply_service_oils(session, content)
            else:
                content = apply_pdf_mileage_adjustment(content)
            now = utcnow()
            row = DraftRow(
                id=str(uuid.uuid4()),
                batch_id=batch_id,
                content=content.model_dump(mode="json"),
                version=1,
                reviewed_version=None,
                state="needs_clarification" if validate_draft(content) else "ready_for_review",
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.flush()
            for position, page_id in enumerate(page_ids):
                session.add(DraftPage(draft_id=row.id, page_id=page_id, position=position))
            if signature is not None:
                session.add(DraftPhotoSource(page_id=pages[0].id, draft_id=row.id,
                                             document_key=signature.identity.document_key,
                                             signature=signature.model_dump(mode="json")))
            for page in pages:
                page.state = "drafted"
            if batch.state != "processing":
                batch.state = "drafts_available"
            creation = {"version": 1, "after": row.content}
            if content.model != draft.model:
                creation["source_model"] = draft.model
            self._audit(
                session,
                user_id,
                "draft_created",
                "draft",
                row.id,
                creation,
                "robot" if draft.ocr_engine != "manual" else "human",
            )
            return _draft_record(row, content)

    async def list_drafts(self, user_id: int, batch_id: str, *, pending_only: bool = False) -> list[DraftRecord]:
        async with self.sessions() as session:
            batch = await self._batch(session, user_id, batch_id, owner_only=False)
            selected = DraftRow.batch_id == batch_id
            if batch.owner_id == user_id:
                repeated = (select(DraftPhotoSource.page_id).join(Page, Page.id == DraftPhotoSource.page_id)
                            .where(DraftPhotoSource.draft_id == DraftRow.id, Page.batch_id == batch_id).exists())
                selected = or_(selected, (Batch.owner_id == user_id) & (Batch.state != ARCHIVED_BATCH_STATE) & repeated)
            if pending_only:
                selected = selected & _not_saved_in_one_c(batch.owner_id)
            rows = await session.scalars(
                select(DraftRow).join(Batch).where(selected)
                .order_by(DraftRow.created_at, DraftRow.id)
            )
            return [_draft_record(row, reused=row.batch_id != batch_id) for row in rows]

    async def get_draft(self, user_id: int, draft_id: str) -> DraftRecord:
        async with self.sessions() as session:
            await self._require(session, user_id)
            row = await session.scalar(_open_draft_query(draft_id))
            if row is None:
                raise ValueError("Черновик не найден")
            return _draft_record(row, await refresh_pdf_mileage(session, row.source_draft()))

    async def photo_reread_source(self, user_id: int, draft_id: str, version: int) -> tuple[DraftRecord, PageRecord]:
        async with self.sessions() as session:
            await self._require(session, user_id)
            row = await session.scalar(_open_draft_query(draft_id).where(Batch.owner_id == user_id))
            if row is None:
                raise PermissionDenied("Черновик недоступен.")
            if row.version != version:
                raise ConflictError("Черновик изменён. Откройте актуальную карточку.")
            return _draft_record(row), await self._photo_reread_page(session, row)

    async def draft_source_pages(self, user_id: int, draft_id: str, version: int) -> list[PageRecord]:
        """Return the retained original attachments of this order in page order."""
        async with self.sessions() as session:
            await self._require(session, user_id)
            row = await session.scalar(_open_draft_query(draft_id).where(Batch.owner_id == user_id))
            if row is None:
                raise PermissionDenied("Черновик недоступен.")
            if row.version != version:
                raise ConflictError("Черновик изменён. Откройте актуальную карточку.")
            pages = (await session.scalars(
                select(Page).join(DraftPage, DraftPage.page_id == Page.id).join(Batch, Batch.id == Page.batch_id)
                .where(DraftPage.draft_id == row.id, Batch.owner_id == user_id, Batch.state != ARCHIVED_BATCH_STATE)
                .order_by(DraftPage.position, Page.created_at, Page.id)
            )).all()
            return [self._page_record(page) for page in pages]

    async def chosen_work_lines(self, session, draft_id: str, version: int) -> set[int]:
        lines = await session.scalars(select(DraftWorkChoice.line_index).where(
            DraftWorkChoice.draft_id == draft_id, DraftWorkChoice.version == version,
        ))
        return set(lines)

    async def _photo_reread_page(self, session, row: DraftRow) -> PageRecord:
        if row.state not in {"needs_clarification", "ready_for_review"}:
            raise ReviewError("Повторное чтение доступно только до отправки заказа.")
        submitted = await session.scalar(select(FillJobRow.id).where(
            FillJobRow.draft_id == row.id,
            or_(FillJobRow.save_key.is_not(None), FillJobRow.saved_number.is_not(None),
                FillJobRow.state.in_(("queued", "preparing", "running", "uncertain", "discrepancy", "duplicate"))),
        ).limit(1))
        if submitted is not None:
            raise ReviewError("Заказ уже передан на обработку. Повторно читать фото нельзя.")
        pages = (await session.scalars(select(Page).join(DraftPage).where(DraftPage.draft_id == row.id).limit(2))).all()
        if len(pages) != 1 or not pages[0].media_type.startswith("image/"):
            raise ReviewError("Повторное чтение доступно для заказа с одним исходным фото.")
        page = self._page_record(pages[0])
        if page.path is None:
            raise ReviewError("Исходное фото недоступно. Уточните данные через «Исправить».")
        return page

    @staticmethod
    async def _copy_with_work_decisions(session, row: DraftRow, owner: int, sha: str) -> Draft:
        draft = row.source_draft()
        # Protect local billing edits made before this feature, including an
        # operator switching an included item back to separately charged.
        protected = {key for key, work in unique_works(draft).items()
                     if not work.work_decision_revision and work.included_in_other_work}
        if row.version > 1 and any(not work.work_decision_revision for work in draft.works):
            changes = await session.scalars(select(AuditEvent.details).where(
                AuditEvent.object_id == row.id, AuditEvent.action == "draft_changed"))
            works = unique_works(draft)
            for change in changes:
                before = unique_works(Draft.model_validate(change["before"]))
                after = unique_works(Draft.model_validate(change["after"]))
                for key in before.keys() & after.keys() & works.keys():
                    if (not works[key].work_decision_revision
                            and before[key].included_in_other_work != after[key].included_in_other_work):
                        protected.add(key)
        await apply_decisions(session, draft, owner, sha, keep_billing=protected)
        return draft

    async def confirm_work_decisions(self, user_id: int, draft_id: str, version: int,
                                     decisions: dict[int, tuple[str | None, bool]]) -> DraftRecord:
        if not decisions:
            raise ValueError("Нет решений по работам")
        record = await self.get_draft(user_id, draft_id)
        return await self.replace_draft(user_id, draft_id, version, record.content, work_decisions=decisions)

    @staticmethod
    async def _lock_work_owner(session, owner_id: int) -> None:
        # Serialize the scan for previous copies against creation of a new one.
        # A harmless UPDATE takes a write lock on SQLite as well as PostgreSQL.
        await session.execute(update(User).where(User.telegram_id == owner_id)
                              .values(active=User.active).execution_options(synchronize_session=False))

    async def _sync_work_copies(self, session, owner_id, sha, source_id, changed_keys):
        from zakaz.fill_jobs import has_active_held_mileage_form

        copies = await session.scalars(select(DraftRow).join(Batch, Batch.id == DraftRow.batch_id)
            .join(DraftPage, DraftPage.draft_id == DraftRow.id).join(Page, Page.id == DraftPage.page_id)
            .where(Batch.owner_id == owner_id, Batch.state != ARCHIVED_BATCH_STATE,
                   Page.sha256 == sha, DraftRow.id != source_id))
        for row in copies.unique():
            original = row.source_draft()
            if (original.is_supplier_pdf or len(original.pages) != 1
                    or not changed_keys.intersection(unique_works(original))):
                continue
            if await has_active_held_mileage_form(session, row.id):
                continue
            updated = await self._copy_with_work_decisions(session, row, owner_id, sha)
            if updated == original:
                continue
            old_values = [(w.one_c_name, w.included_in_other_work) for w in original.works]
            if old_values == [(w.one_c_name, w.included_in_other_work) for w in updated.works]:
                # Keep the CAS token for a subsequent explicit edit. The order,
                # its version and the operator's prior review are all unchanged.
                await session.execute(update(DraftRow).where(DraftRow.id == row.id, DraftRow.version == row.version)
                                      .values(content=updated.model_dump(mode="json")).execution_options(synchronize_session=False))
                continue
            updated.version = row.version + 1
            state = "needs_clarification" if validate_draft(updated) else "ready_for_review"
            changed = await session.execute(update(DraftRow).where(
                DraftRow.id == row.id, DraftRow.version == row.version).values(
                content=updated.model_dump(mode="json"), version=updated.version,
                state=state, reviewed_version=None, updated_at=utcnow()).execution_options(synchronize_session=False))
            if changed.rowcount != 1:
                raise ConflictError("Одна из копий черновика изменилась. Повторите подтверждение")
            from zakaz.order_preflight import carry_work_choices

            await carry_work_choices(session, row.id, row.version, original, updated)
            self._audit(session, owner_id, "work_decision_applied", "draft", row.id,
                        {"version": updated.version, "source_draft": source_id}, "robot")

    async def _set_work_decision(self, session, owner, sha, key, work, name, included, expected):
        current = await session.get(WorkDecisionRow, (owner, sha, key))
        unchanged = current is not None and (current.canonical_name, current.included) == (name, included)
        if unchanged:
            revision = current.revision
        else:
            revision = str(uuid.uuid4())
            condition = (WorkDecisionRow.owner_id == owner, WorkDecisionRow.page_sha256 == sha,
                         WorkDecisionRow.work_sha256 == key)
            if expected:
                changed = await session.execute(update(WorkDecisionRow).where(*condition, WorkDecisionRow.revision == expected)
                    .values(canonical_name=name, included=included, revision=revision))
            else:
                insert = sqlite_insert if session.bind.dialect.name == "sqlite" else pg_insert
                changed = await session.execute(insert(WorkDecisionRow).values(
                    owner_id=owner, page_sha256=sha, work_sha256=key, canonical_name=name, included=included,
                    revision=revision).on_conflict_do_nothing())
            if changed.rowcount != 1:
                raise ConflictError("Решение по работе изменилось. Откройте актуальный черновик")
        work.one_c_name, work.included_in_other_work, work.work_decision_revision = name, included, revision
        work.local_billing_override = False
        return not unchanged

    async def material_aliases(self, articles: list[str]) -> dict[str, MaterialAlias]:
        async with self.sessions() as session:
            return await self._material_aliases(session, articles)

    @staticmethod
    async def _material_aliases(session: AsyncSession, articles: list[str]) -> dict[str, MaterialAlias]:
        keys = {normalize_article(article) for article in articles if article}
        if not keys:
            return {}
        rows = await session.scalars(select(MaterialAliasRow).where(MaterialAliasRow.source_article.in_(keys)))
        return {row.source_article: MaterialAlias(row.catalog_code, row.catalog_name, row.catalog_article,
                                                  row.revision) for row in rows}

    @staticmethod
    async def _owned_alias_draft(session: AsyncSession, user_id: int, draft_id: str) -> DraftRow:
        # Keep the source version and worker authorization valid through commit.
        # SQLite has no per-row FOR UPDATE; reserve its write transaction up front.
        if session.get_bind().dialect.name == "sqlite":
            await session.execute(text("BEGIN IMMEDIATE"))
        row = await session.scalar(
            _open_draft_query(draft_id).join(User, Batch.owner_id == User.telegram_id)
            .where(User.telegram_id == user_id, User.active.is_(True), User.role == "worker")
            .with_for_update()
        )
        if row is None:
            raise PermissionDenied("Черновик недоступен")
        return row

    @staticmethod
    def _alias_source(row: DraftRow, version: int, index: int) -> str:
        if version != row.version:
            raise ConflictError("Черновик изменён. Откройте актуальную версию")
        draft = row.source_draft()
        if draft.is_supplier_pdf:
            raise ValueError("Материалы из PDF не требуют подбора по складу")
        if not 0 <= index < len(draft.materials):
            raise ValueError("Материал недоступен")
        material = draft.materials[index]
        work = material.source_work
        if work is not None and (not 0 <= work < len(draft.works) or not draft.works[work].performed):
            raise ValueError("Материал не связан с выполненной работой")
        source = normalize_article(material.article or "")
        if not 1 <= len(source) <= 80:
            raise ValueError("Уточните исходный артикул материала")
        return source

    @staticmethod
    async def _confirmed_alias_source(
        session: AsyncSession, user_id: int, draft_id: str, version: int, index: int, revision: str,
    ) -> str | None:
        details = AuditEvent.details
        return await session.scalar(select(details["source"].as_string()).where(
            AuditEvent.object_type == "draft", AuditEvent.object_id == draft_id,
            AuditEvent.actor_id == user_id, AuditEvent.action == "material_alias_confirmed",
            details["revision"].as_string() == revision, details["version"].as_integer() == version,
            details["index"].as_integer() == index,
        ))

    async def remember_material_alias(
        self, user_id: int, draft_id: str, version: int, index: int, target: MaterialAlias,
        expected_revision: str | None = None,
    ) -> MaterialAlias:
        async with self.sessions.begin() as session:
            row = await self._owned_alias_draft(session, user_id, draft_id)
            source = self._alias_source(row, version, index)
            stored = await read_material_source(session, self.settings.catalog_path)
            if stored is None:
                raise ValueError("Справочник материалов недоступен")
            match = resolve_alias(stored.snapshot, target)
            if match is None:
                raise ConflictError("Позиция справочника изменилась. Уточните материал ещё раз")
            card, article = match
            revision = str(uuid.uuid4())
            values = dict(catalog_code=card.code, catalog_name=card.name, catalog_article=article,
                          revision=revision, confirmed_by=user_id, confirmed_at=utcnow())
            if expected_revision is None:
                insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
                statement = insert(MaterialAliasRow).values(source_article=source, **values).on_conflict_do_nothing(
                    index_elements=[MaterialAliasRow.source_article],
                )
            else:
                statement = update(MaterialAliasRow).where(
                    MaterialAliasRow.source_article == source, MaterialAliasRow.revision == expected_revision,
                    or_(MaterialAliasRow.catalog_code != card.code, MaterialAliasRow.catalog_name != card.name,
                        MaterialAliasRow.catalog_article != article),
                ).values(**values)
            # Retry of a delivered confirmation returns its original revision,
            # so its undo button continues to refer to the same decision.
            result = await session.execute(statement)
            if result.rowcount != 1:
                current = await session.get(MaterialAliasRow, source, populate_existing=True, with_for_update=True)
                if current and (current.catalog_code, current.catalog_name, current.catalog_article) == (
                    card.code, card.name, article
                ) and await self._confirmed_alias_source(session, user_id, draft_id, version, index,
                                                         current.revision) == source:
                    return MaterialAlias(card.code, card.name, article, current.revision)
                raise ConflictError("Соответствие изменилось. Откройте материал повторно")
            self._audit(session, user_id, "material_alias_confirmed", "draft", draft_id,
                        {"version": version, "index": index, "source": source, "target": article,
                         "code": card.code, "name": card.name, "revision": revision})
            return MaterialAlias(card.code, card.name, article, revision)

    async def forget_material_alias(
        self, user_id: int, draft_id: str, version: int, index: int, revision: str,
    ) -> None:
        async with self.sessions.begin() as session:
            row = await self._owned_alias_draft(session, user_id, draft_id)
            if Draft.model_validate(row.content).is_supplier_pdf:
                raise ValueError("Материалы из PDF не требуют подбора по складу")
            # A later draft edit can replace or reorder materials. Only the
            # original confirmation identifies which global mapping to undo.
            source = await self._confirmed_alias_source(session, user_id, draft_id, version, index, revision)
            if source is None:
                raise ConflictError("Подтверждение для этого сообщения не найдено")
            result = await session.execute(delete(MaterialAliasRow).where(
                MaterialAliasRow.source_article == source, MaterialAliasRow.revision == revision,
                MaterialAliasRow.confirmed_by == user_id,
            ))
            if result.rowcount != 1:
                raise ConflictError("Соответствие изменилось. Откройте материал повторно")
            self._audit(session, user_id, "material_alias_forgotten", "draft", draft_id,
                        {"version": version, "index": index, "source": source, "revision": revision})

    async def replace_draft(
        self, user_id: int, draft_id: str, expected_version: int, draft: Draft, *,
        work_decisions: dict[int, tuple[str | None, bool]] | None = None,
        oil_reply=None, refresh_oils: bool = False, photo_reread: bool = False,
        confirm_plate: bool = False, dismiss_plate_warning: bool = False,
    ) -> DraftRecord:
        from zakaz.fill_jobs import has_active_held_mileage_form, lock_sqlite_writer

        refreshed = None
        if self.order_history_reader is not None and draft.is_supplier_pdf:
            current = await self.get_draft(user_id, draft_id)
            saved = current.content
            if (current.version == expected_version and saved.is_supplier_pdf
                    and (saved.order_history_base == "unconfirmed"
                         or (saved.plate, saved.plate_raw, saved.vin, saved.source_date)
                         != (draft.plate, draft.plate_raw, draft.vin, draft.source_date))):
                refreshed = await self.order_history_reader.prepare_supplier_history(draft)
        async with self.sessions.begin() as session:
            if photo_reread:
                await lock_sqlite_writer(session)
            await self._require(session, user_id)
            owner = await session.scalar(select(Batch.owner_id).join(DraftRow, DraftRow.batch_id == Batch.id)
                                         .where(DraftRow.id == draft_id, Batch.state != ARCHIVED_BATCH_STATE))
            if owner is not None:
                await self._lock_work_owner(session, owner)
            query = _open_draft_query(draft_id)
            if photo_reread:
                if owner != user_id:
                    raise PermissionDenied("Черновик недоступен.")
                query = query.with_for_update(of=DraftRow)
            row = await session.scalar(query)
            if row is None:
                raise ValueError("Черновик не найден")
            if row.state == PHOTO_ALREADY_SAVED:
                raise ConflictError("У этого фото уже есть квитанция о записи в 1С.")
            if row.version != expected_version:
                raise ConflictError(
                    "Черновик изменён другим сотрудником. Откройте актуальную версию"
                )
            if await has_active_held_mileage_form(session, draft_id):
                raise ConflictError("Заказ открыт в 1С. Сначала ответьте на вопрос бота о пробеге.")
            if photo_reread:
                await self._photo_reread_page(session, row)
            before = row.content
            previous = row.source_draft()
            if photo_reread:
                protected = await self.chosen_work_lines(session, draft_id, expected_version)
                if any(draft.works[index] != previous.works[index] for index in protected
                       if 0 <= index < len(previous.works)):
                    raise ConflictError("Выбор работы изменился при повторном чтении. Откройте актуальный черновик.")
            source_model = draft.model
            if oil_reply is None and not refresh_oils and not previous.is_supplier_pdf:
                from zakaz.service_oils import OilNameInPartCodes, oil_names_in_part_codes

                if oil_names := oil_names_in_part_codes(previous, draft):
                    raise OilNameInPartCodes(oil_names[0])
            if oil_reply is not None or refresh_oils:
                from zakaz.oil_answers import prepare_oil_update

                if owner != user_id:
                    raise PermissionDenied("Масло для машины уточняет владелец пачки")
                draft = await prepare_oil_update(session, row, previous, user_id, oil_reply, self.settings.catalog_path)
                if refresh_oils and draft == previous:
                    return _draft_record(row, previous)
            plate_changed = (draft.plate, draft.plate_raw) != (previous.plate, previous.plate_raw)
            identity_changed = plate_changed or draft.vin != previous.vin
            date_changed = draft.source_date != previous.source_date
            proof = previous.photo_plate_match
            if (proof and proof.confirmed_by_editor and plate_changed and draft.plate == previous.plate
                    and draft.vin == previous.vin and draft.plate_raw):
                # Same registration typed with different casing; recheck the original card, never rebind it.
                proof = proof.model_copy(update={"plate_raw": draft.plate_raw})
            elif proof and ((proof.basis == "header" and identity_changed) or (proof.basis == "exact" and plate_changed)):
                proof = None
            confirmation = draft.photo_mileage_confirmation if previous.photo_header_first else None
            if identity_changed or date_changed:
                confirmation = None
            mileage_edited = draft.mileage != previous.mileage or (
                confirmation and (confirmation.source_date, confirmation.plate, confirmation.vin, confirmation.mileage,
                                  confirmation.basis) == (previous.source_date, previous.plate, previous.vin,
                                                          draft.mileage, previous.photo_mileage_basis)
            )
            if previous.pdf_mileage_adjustment and (identity_changed or date_changed) and not mileage_edited:
                draft = draft.model_copy(update={"mileage": previous.pdf_mileage_adjustment.source_mileage})
            draft = draft.model_copy(deep=True, update={
                "ocr_engine": previous.ocr_engine, "source_contractor": previous.source_contractor,
                "source_customer": previous.source_customer,
                "pdf_mileage_adjustment": (None if mileage_edited or identity_changed or date_changed
                                           else previous.pdf_mileage_adjustment),
                "photo_header_first": previous.photo_header_first, "photo_header_crop": previous.photo_header_crop,
                "photo_plate_reading": previous.photo_plate_reading,
                "photo_identity_issue": None if identity_changed else previous.photo_identity_issue,
                "photo_plate_match": proof,
                "photo_mileage_basis": (None if previous.is_supplier_pdf and (identity_changed or date_changed)
                                        else previous.photo_mileage_basis),
                "order_history_base": ("unconfirmed" if previous.is_supplier_pdf and (identity_changed or date_changed)
                                       and self.order_history_reader is not None else previous.order_history_base),
                "photo_mileage_confirmation": confirmation,
                "photo_mileage_issue": None if mileage_edited else previous.photo_mileage_issue,
            })
            if refreshed is not None:
                draft = draft.model_copy(update={
                    "order_history_base": refreshed.order_history_base,
                    "photo_mileage_basis": refreshed.photo_mileage_basis,
                })
            if not photo_reread and len(draft.works) == len(previous.works):
                for work, original in zip(draft.works, previous.works, strict=True):
                    work.photo_reading = original.photo_reading
            draft = preserve_photo_identity_warnings(previous, draft)
            batch = await session.get(Batch, row.batch_id)
            sha = await source_hash(session, draft_id) if not previous.is_supplier_pdf else None
            if work_decisions:
                if batch.owner_id != user_id:
                    raise PermissionDenied("Операцию по оригиналу подтверждает владелец пачки")
                if not sha or any(type(i) is not int or not 0 <= i < len(draft.works) for i in work_decisions):
                    raise ValueError("Для подтверждения нужна существующая строка одного исходного фото")
            original_works = unique_works(previous)
            new_unique = unique_works(draft)
            changed_keys = set()
            for index, work in enumerate(draft.works):
                key = work_key(work)
                old = original_works.get(key)
                decision = work_decisions.get(index) if work_decisions else None
                if old is None or key not in new_unique:
                    if decision is not None:
                        raise ValueError("Работа изменилась или не определяется однозначно по оригиналу")
                    if work.work_decision_revision:
                        work.included_in_other_work = False
                    work.one_c_name = work.work_decision_revision = None
                    work.local_billing_override = False
                    continue
                if work.work_decision_revision != old.work_decision_revision:
                    raise ConflictError("Решение по работе изменилось. Откройте актуальный черновик")
                if decision is None and work.one_c_name != old.one_c_name:
                    raise ValueError("Подтвердите название через команду confirm-work")
                work.local_billing_override = old.local_billing_override
                if decision is not None:
                    from zakaz.work_choices import is_part_substitution

                    name, included = decision
                    if (type(included) is not bool or (name is not None and
                            (not isinstance(name, str) or not name.strip() or len(name) > 250 or not name.isprintable()))):
                        raise ValueError("Укажите точное название работы из справочника 1С")
                    name = name.strip() if name else None
                    if name and is_part_substitution(work.name, name):
                        raise ConflictError("Выберите работу из справочника в черновике заказа.")
                elif work.included_in_other_work != old.included_in_other_work and sha:
                    if user_id != batch.owner_id:
                        # A collaborator can edit this draft, not the owner's other uploads.
                        work.work_decision_revision = None
                        work.local_billing_override = True
                        continue
                    name, included = old.one_c_name, work.included_in_other_work
                else:
                    continue
                if await self._set_work_decision(session, user_id, sha, key, work, name, included,
                                                 old.work_decision_revision):
                    changed_keys.add(key)
            old_work = [(work.name, effective_part_codes(work), work.performed) for work in previous.works]
            new_work = [(work.name, effective_part_codes(work), work.performed) for work in draft.works]
            if new_work != old_work and not previous.is_supplier_pdf:
                # Material proposals depend on work identity, rather than the
                # price or number of operations. Keep reviewed part quantities
                # through financial corrections, but rebuild on semantic edits.
                from zakaz.catalog import enrich_draft

                stored = await read_material_source(session, self.settings.catalog_path, strict=True)
                catalog = stored.snapshot if stored else None
                unchanged = {i for i, (old, new) in enumerate(zip(old_work, new_work)) if old == new and new[2]}
                retained = [row for row in draft.materials if row.source_work in unchanged
                            or (row.source_work is None and not empty_service_kit(row))]
                source = draft.model_copy(deep=True, update={"materials": retained})
                aliases = await self._material_aliases(session, draft_articles(source))
                draft = await asyncio.to_thread(enrich_draft, source, catalog, aliases=aliases)
                note = "Состав работ изменён: материалы пересобраны, проверьте позиции и количества"
                if note not in draft.review_notes:
                    draft.review_notes.append(note)
            if oil_reply is None and not refresh_oils and row.attachment_media_type:
                photo = row.attachment_media_type.startswith("image/")
                if photo and (confirm_plate or dismiss_plate_warning) and not photo_reread:
                    draft = await confirm_photo_plate(session, previous, draft, retyped=confirm_plate)
                draft = await normalize_fleet_vehicle(session, draft, photo=photo)
                if photo:
                    from zakaz.oil_store import requires_catalog_oil
                    from zakaz.service_oils import apply_service_oils

                    if draft.model != previous.model and photo_vehicle_needs_confirmation(draft):
                        raise PhotoVehicleRequired()
                    stored_oils = (await read_material_source(session, self.settings.catalog_path)
                                   if requires_catalog_oil(draft) and draft.service_oil_vehicle is not None else None)
                    await apply_service_oils(session, draft, catalog=stored_oils.snapshot if stored_oils else None,
                                             previous_draft=previous)
            from zakaz.material_quantities import review_material_quantities

            review_material_quantities(draft)
            reconcile_performed_total(previous, draft)
            content = draft.model_copy(
                deep=True,
                update={
                    "pages": previous.pages,
                    "version": expected_version + 1,
                },
            )
            state = "needs_clarification" if validate_draft(content) else "ready_for_review"
            result = await session.execute(
                update(DraftRow)
                .where(
                    DraftRow.id == draft_id,
                    DraftRow.version == expected_version,
                )
                .values(
                    content=content.model_dump(mode="json"),
                    version=expected_version + 1,
                    state=state,
                    reviewed_version=None,
                    updated_at=utcnow(),
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise ConflictError(
                    "Черновик изменён другим сотрудником. Откройте актуальную версию"
                )
            from zakaz.order_preflight import carry_work_choices

            await carry_work_choices(session, row.id, expected_version, previous, content)
            self._audit(
                session,
                user_id,
                "draft_changed",
                "draft",
                draft_id,
                {
                    "version": content.version,
                    "before": before,
                    "after": content.model_dump(mode="json"),
                    **({"source_model": source_model} if source_model != content.model else {}),
                },
                actor_type="robot" if photo_reread else "human",
            )
            if changed_keys:
                await self._sync_work_copies(session, user_id, sha, draft_id, changed_keys)
            streaming_batch = None
            if oil_reply is not None and oil_reply.litres is not None:
                # The answer and the need to redraw must survive the same interruption.
                active = select(Batch.id).where(Batch.owner_id == user_id,
                    Batch.state.not_in((*TERMINAL_BATCH_STATES, "paused_access_revoked")))
                ready = select(BatchReviewDraft.batch_id).where(
                    BatchReviewDraft.draft_id == draft_id, BatchReviewDraft.message_id.is_not(None))
                reset = await session.execute(update(BatchDeliveryRow).where(
                    BatchDeliveryRow.shown_draft_id == draft_id, BatchDeliveryRow.streaming.is_(True),
                    BatchDeliveryRow.batch_id.in_(active), BatchDeliveryRow.batch_id.in_(ready),
                ).values(shown_draft_id=None).returning(BatchDeliveryRow.batch_id))
                streaming_batch = reset.scalar()
            return DraftRecord(draft_id, row.batch_id, content, content.version, state, None, row.test_save_eligible,
                               streaming_batch_to_refresh=streaming_batch)

    async def review_draft(
        self, user_id: int, draft_id: str, expected_version: int, *, enqueue_preview: bool = False,
        test_save: bool = False, prepared_plan: dict | None = None, resume_cancelled_attempt: int | None = None,
    ) -> DraftRecord:
        from zakaz.fill_jobs import (
            enqueue_reviewed,
            has_active_held_mileage_form,
            lock_sqlite_writer,
        )

        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            await self._require(session, user_id)
            row = await session.scalar(_open_draft_query(draft_id).with_for_update(of=DraftRow, key_share=True))
            if row is None:
                raise ValueError("Черновик не найден")
            if row.state == PHOTO_ALREADY_SAVED:
                raise ConflictError("У этого фото уже есть квитанция о записи в 1С.")
            if row.version != expected_version:
                raise ConflictError("Версия устарела. Откройте черновик заново")
            if await has_active_held_mileage_form(session, draft_id):
                raise ConflictError("Заказ открыт в 1С. Сначала ответьте на вопрос бота о пробеге.")
            content = await refresh_pdf_mileage(session, row.source_draft())
            from zakaz.oil_store import requires_catalog_oil
            from zakaz.service_oils import apply_service_oils, pending_oils, service_oil_kinds

            if (row.reviewed_version != expected_version or enqueue_preview) and not await photo_plate_still_current(session, content):
                if content.photo_header_first:
                    checked = await normalize_fleet_vehicle(session, content, photo=True)
                    photo_issues = [issue.message for issue in validate_draft(checked)
                                    if issue.field in {"plate", "mileage"}]
                    if photo_issues:
                        raise ReviewError(" ".join(photo_issues))
                raise ReviewError("Данные машины изменились после восстановления госномера. "
                                  "Сверьте госномер и VIN в редакторе черновика.")
            if ((row.reviewed_version != expected_version or enqueue_preview)
                    and (row.attachment_media_type or "").startswith("image/")):
                if requires_catalog_oil(content) and service_oil_kinds(content):
                    stored_oils = await read_material_source(session, self.settings.catalog_path)
                    checked = content.model_copy(deep=True)
                    await apply_service_oils(session, checked, catalog=stored_oils.snapshot if stored_oils else None)
                    if checked.materials != content.materials:
                        raise ReviewError("Данные о масле изменились. Откройте черновик и проверьте товар и объём.")
                if pending_oils(content):
                    raise ReviewError(oil_model_conflict_message(content) or "Уточните масло и объём в черновике")
            source_materials = content.materials
            check_piece_quantities = has_automatic_piece_quantities(content)
            if check_piece_quantities:
                articles = draft_articles(content)
            else:
                articles = [m.article for m in content.stock_materials
                            if m.article and (m.quantity is None or m.unit is None)]
            aliases = await self._material_aliases(session, articles) if articles else {}
            if aliases or check_piece_quantities:
                stored = await read_material_source(session, self.settings.catalog_path)
                content = await asyncio.to_thread(confirmed_material_defaults, content,
                                                  stored.snapshot if stored else None, aliases)
            issues = validate_draft(content)
            if issues:
                raise ReviewError("; ".join(issue.message for issue in issues))
            if enqueue_preview:
                await enqueue_reviewed(session, user_id, row, content, test_save=test_save, prepared_plan=prepared_plan,
                                       resume_cancelled_attempt=resume_cancelled_attempt)
            if row.reviewed_version == expected_version:
                return _draft_record(row, content)
            # The worker reopens the reviewed version before using its saved plan.
            reviewed_content = {}
            if check_piece_quantities and content.materials != source_materials:
                reviewed_content["content"] = {
                    **row.content, "materials": [item.model_dump(mode="json") for item in content.materials],
                }
            result = await session.execute(
                update(DraftRow)
                .where(
                    DraftRow.id == draft_id,
                    DraftRow.version == expected_version,
                    DraftRow.reviewed_version.is_(None),
                )
                .values(
                    state="reviewed_locally", reviewed_version=expected_version, updated_at=utcnow(), **reviewed_content
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount != 1:
                raise ConflictError("Черновик изменился; обновите просмотр")
            self._audit(
                session,
                user_id,
                "draft_reviewed_locally",
                "draft",
                draft_id,
                {"version": expected_version, "one_c_written": False},
            )
            return DraftRecord(
                row.id, row.batch_id, content, row.version, "reviewed_locally", expected_version, row.test_save_eligible
            )

    async def audit_events(self, user_id: int, draft_id: str) -> list[dict]:
        async with self.sessions() as session:
            await self._require(session, user_id)
            if await session.scalar(_open_draft_query(draft_id).with_only_columns(DraftRow.id)) is None:
                raise ValueError("Черновик не найден")
            rows = await session.scalars(
                select(AuditEvent)
                .where(
                    AuditEvent.object_type == "draft",
                    AuditEvent.object_id == draft_id,
                )
                .order_by(AuditEvent.created_at, AuditEvent.id)
            )
            return [
                {
                    "id": row.id,
                    "actor_id": row.actor_id,
                    "actor_type": row.actor_type,
                    "action": row.action,
                    "created_at": aware(row.created_at).isoformat(),
                    "details": row.details,
                }
                for row in rows
            ]

    async def cleanup_expired(self, now: datetime | None = None) -> dict[str, int]:
        from zakaz.fleet_store import HistoryStore

        now = aware(now or utcnow())
        deleted = failed = 0
        async with self.sessions.begin() as session:
            rows = await session.scalars(
                select(Page).where(Page.deleted_at.is_(None), Page.expires_at <= now)
            )
            for row in rows:
                try:
                    path = self._safe_path(row.relative_path)
                    path.unlink(missing_ok=True)
                except (OSError, ValueError):
                    failed += 1
                    continue
                row.deleted_at = now
                row.state = "expired"
                deleted += 1
                self._audit(session, None, "file_expired", "page", row.id, {}, "system")
        deleted += await HistoryStore(self.sessions).prune_expired(now)
        return {"deleted": deleted, "failed": failed}
