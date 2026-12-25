"""Durable preview and test-save jobs for the single 1C browser."""

import hashlib
import re
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased, load_only

from zakaz.domain import Draft, oil_model_conflict_message, validate_draft
from zakaz.oil_store import photo_plate_still_current, refresh_pdf_mileage
from zakaz.one_c_fill import (
    PLAN,
    destination_plan,
    prepare_fill,
    require_fill_profile,
    validate_pdf_payload,
)
from zakaz.one_c_fill_evidence import (
    HELD_MILEAGE_WAIT_EXPIRED,
    UNCONFIRMED_FIELDS,
    SaveEvidence,
    is_completed_status,
)
from zakaz.one_c_worker import OneCReadError
from zakaz.photo_documents import PhotoIdentity, document_candidates
from zakaz.photo_reading import PhotoMileageConfirmation
from zakaz.service import (
    ARCHIVED_BATCH_STATE,
    PHOTO_ALREADY_SAVED,
    ConflictError,
    DraftService,
    PermissionDenied,
    aware,
    utcnow,
)
from zakaz.storage import (
    AuditEvent,
    Batch,
    DraftPage,
    DraftPhotoSource,
    DraftRow,
    FillJobRow,
    FillQueueArchive,
    FillRequestRow,
    FillStatusMessage,
    Page,
    PhotoSaveIdentity,
    User,
)

LEASE_SECONDS = 30
INTERRUPTED = "Заполнение прервалось. Проверьте на рабочем ПК, какие данные попали в форму 1С."
_ACTIVE = ("preparing", "running")
_TERMINAL = ("done", "failed", "uncertain", "discrepancy", "duplicate")
_UNCLAIM = dict(browser_slot=None, worker_id=None, claim_token=None, lease_until=None)
_CHECK_SAVE = "Команда записи могла дойти до 1С. Сверьте номер заказ-наряда в журнале."
_SAVE_DISCREPANCY = "В сохранённом заказ-наряде 1С зафиксировано расхождение пробега."
_DUPLICATE = "Этот документ уже передавался в 1С. Сверьте результат прежнего задания по журналу 1С."
_NATIVE_MILEAGE_REJECTED = "native_mileage_rejected"
_HELD_FORM_LOST = "Не удалось продолжить запись в той же форме 1С. Проверьте заказ в журнале 1С."
_RECHECK_STATES = ("uncertain", "discrepancy")
_RECHECK_INTERRUPTED = "Повторная сверка прервалась. Проверьте сохранённый заказ-наряд ещё раз."
_ROUTE_CHANGED = "Не удалось подтвердить закреплённый план и базу 1С."
_LEGACY_ROUTE = ("Alpha", None)


def _valid_number(value: str | None) -> bool:
    return bool(value and re.fullmatch(r"[\w/-]{1,40}", value) and re.search(r"[1-9]", value))


def _exact_recheck_date(value: str | None) -> datetime | None:
    if not value or not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}:[0-9]{2}:[0-9]{2}", value):
        return None
    try:
        return datetime.strptime(value, "%d.%m.%Y %H:%M:%S")
    except ValueError:
        return None


def _confirmed_mileage_rejection(evidence: SaveEvidence, permitted: SaveEvidence, planned: int | None) -> bool:
    minimum = evidence.one_c_mileage
    return bool(
        evidence.mileage_rejected and evidence.issue == _NATIVE_MILEAGE_REJECTED
        and evidence.failure_stage == "native_response" and evidence.window_text
        and not evidence.closing_order_number and not evidence.document_date and not evidence.candidate_number
        and not permitted.document_date and not permitted.candidate_number
        and isinstance(planned, int) and isinstance(minimum, int) and 0 < planned < minimum
        and evidence.before_click_mileage == evidence.planned_mileage == planned
        and permitted.before_click_mileage == permitted.planned_mileage == planned
        and evidence.before_click_document_date
        and evidence.before_click_document_date == permitted.before_click_document_date
        and evidence.before_click_status == permitted.before_click_status
    )


def _preserve_mileage_correction(evidence: SaveEvidence, prior: SaveEvidence | None) -> SaveEvidence:
    if prior and prior.mileage_corrected:
        return replace(evidence, mileage_corrected=True, original_document_mileage=prior.original_document_mileage,
                       automatic_mileage_minimum=prior.automatic_mileage_minimum)
    return evidence


@dataclass(frozen=True)
class FillJob:
    owner_id: int
    draft_id: str
    version: int
    state: str
    attempt: int
    detail: str = ""
    claim_token: str | None = None
    row_id: int = 0
    mode: str = "preview"
    commit_started: bool = False
    saved_number: str | None = None
    prepared_plan: dict | None = None
    save_evidence: SaveEvidence | None = None
    updated_at: datetime | None = field(default=None, compare=False)

    @property
    def may_retry_save(self) -> bool:
        return (self.mode == "test_save" and self.state == "failed"
                and not self.commit_started and not self.awaiting_mileage
                and not self.held_form_token and self.detail != _DUPLICATE)

    @property
    def may_recheck(self) -> bool:
        evidence = self.save_evidence
        if (self.state not in _RECHECK_STATES or self.mode != "test_save" or not self.commit_started
                or not self.prepared_plan or evidence is None or evidence.recheck_pending
                or evidence.held_form_token or evidence.closing_order_number or evidence.mileage_rejected
                or evidence.issue == "save_not_sent"):
            return False
        if self.saved_number is not None:
            return _valid_number(self.saved_number) and bool((evidence.document_date or "").strip())
        return bool(_exact_recheck_date(evidence.before_click_document_date)
                    and evidence.planned_mileage is not None
                    and evidence.planned_mileage == evidence.before_click_mileage
                    and (evidence.register_before_complete or _valid_number(evidence.candidate_number)))

    @property
    def rechecking(self) -> bool:
        return bool(self.mode == "test_save" and self.commit_started
                    and self.state in ("queued", *_ACTIVE) and self.save_evidence
                    and self.save_evidence.recheck_pending and not self.held_form_token)

    @property
    def held_form_token(self) -> str | None:
        return self.save_evidence.held_form_token if self.save_evidence else None

    @property
    def automatic_mileage_continuation(self) -> bool:
        evidence = self.save_evidence
        return bool(evidence and evidence.held_form_token and evidence.automatic_mileage_minimum is not None
                    and evidence.automatic_mileage_minimum == evidence.planned_mileage)

    @property
    def has_form_history(self) -> bool:
        evidence = self.save_evidence
        return bool(self.commit_started or self.saved_number or evidence and (
            evidence.held_form_token or evidence.mileage_corrected
            or evidence.before_click_document_date
            or evidence.closing_order_number or evidence.closed_order_number
        ))

    @property
    def awaiting_mileage(self) -> bool:
        evidence = self.save_evidence
        return bool(self.mode == "test_save" and self.state == "failed"
                    and self.commit_started == bool(self.held_form_token)
                    and not self.saved_number and self.prepared_plan and evidence and evidence.mileage_rejected
                    and evidence.one_c_mileage and evidence.one_c_mileage > 0
                    and evidence.one_c_mileage != evidence.planned_mileage and not evidence.closing_order_number)

    @property
    def saved_order(self) -> bool:
        return (self.mode == "test_save" and self.state == "done" and self.commit_started
                and _valid_number(self.saved_number))

    @property
    def pdf_receipt(self) -> bool:
        return self.saved_order and self.prepared_plan is not None


@dataclass(frozen=True)
class QueueClearPreview:
    token: str
    queued: int
    finished: int
    active: int
    uncertain: int


def _job(row: FillJobRow) -> FillJob:
    return FillJob(row.owner_id, row.draft_id, row.version, row.state, row.attempt, row.detail,
                   row.claim_token, row.id, row.mode, row.save_key is not None, row.saved_number,
                   row.prepared_plan, SaveEvidence(**row.save_evidence) if row.save_evidence is not None else None,
                   updated_at=aware(row.updated_at))


def _insert(session: AsyncSession, model):
    if session.get_bind().dialect.name == "postgresql":
        return pg_insert(model)
    return sqlite_insert(model)


async def lock_sqlite_writer(session: AsyncSession) -> None:
    # Reserve the writer before reading a snapshot that will be used for a mutation.
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(text("BEGIN IMMEDIATE"))


async def _owned(session: AsyncSession, owner_id: int, row: DraftRow) -> bool:
    batch_owner = await session.scalar(select(Batch.owner_id).where(
        Batch.id == row.batch_id, Batch.state != ARCHIVED_BATCH_STATE,
    ).with_for_update())
    if owner_id != batch_owner:
        return False
    return bool(await session.scalar(select(User.telegram_id).where(
        User.telegram_id == owner_id, User.active.is_(True), User.role == "worker",
    ).with_for_update()))


async def _target(session: AsyncSession, owner_id: int, draft_id: str, version: int | None) -> DraftRow:
    row = await session.get(DraftRow, draft_id, with_for_update={"key_share": True})
    if row is None or not await _owned(session, owner_id, row):
        raise PermissionDenied("Пачка недоступна")
    if version is not None and row.version != version:
        raise ConflictError("Черновик изменён")
    return row


def _identity(owner_id: int, draft_id: str, version: int, mode: str):
    return (FillJobRow.owner_id == owner_id, FillJobRow.draft_id == draft_id,
            FillJobRow.version == version, FillJobRow.mode == mode)


async def _require_current_mileage(session: AsyncSession, draft: Draft) -> None:
    # A frozen plan can predate validation of grouped numbers in the editor.
    # Never authorize it on the strength of a numeric "reason" for a decrease.
    if not draft.is_supplier_pdf and not draft.photo_mileage_basis:
        return
    checked = await refresh_pdf_mileage(session, draft) if draft.is_supplier_pdf else draft
    if issues := [issue.message for issue in validate_draft(checked) if issue.field == "mileage"]:
        raise OneCReadError(" ".join(issues))


async def _require_work_substitutions(session: AsyncSession, source: Draft, job: FillJob,
                                     payload: dict | None) -> None:
    from zakaz.order_preflight import require_confirmed_substitutions

    try:
        plan = PLAN.validate_python(payload) if payload is not None else None
    except ValidationError as exc:
        raise ConflictError("План заполнения устарел. Проверьте черновик.") from exc
    await require_confirmed_substitutions(session, source, job.draft_id, job.version, plan)


def _route_key(payload: dict | None) -> tuple:
    if not isinstance(payload, dict):
        return _LEGACY_ROUTE
    return payload.get("target_base", "Alpha"), payload.get("route")


def _matches_operation_plan(stored: dict | None, supplied: dict | None) -> bool:
    if _route_key(stored) != _LEGACY_ROUTE or _route_key(supplied) != _LEGACY_ROUTE:
        return stored == supplied
    return supplied is None or stored is None or stored == supplied


def _bind_route(source: Draft, job: FillJob, supplied: dict | None) -> dict | None:
    stored = job.prepared_plan
    if _route_key(stored) != _LEGACY_ROUTE:
        if not _matches_operation_plan(stored, supplied):
            raise OneCReadError(_ROUTE_CHANGED)
        validate_pdf_payload(source, stored, job.mode)
        return stored
    if _route_key(supplied) == _LEGACY_ROUTE:
        return stored
    if job.has_form_history:
        raise OneCReadError(_ROUTE_CHANGED)
    planned = validate_pdf_payload(source, supplied, job.mode)
    if planned.route is None:
        raise OneCReadError(_ROUTE_CHANGED)
    if stored is not None and destination_plan(validate_pdf_payload(source, stored, job.mode), planned.route) != planned:
        raise OneCReadError(_ROUTE_CHANGED)
    return supplied


def _preserve_route(approved: dict, stored: dict | None) -> dict:
    target_base, route = _route_key(stored)
    if (target_base, route) == _LEGACY_ROUTE:
        return approved
    payload = {**approved, "target_base": target_base, "route": route}
    if target_base == "Beta" and approved.get("supplier_pdf"):
        payload["header"] = {**approved["header"], "warehouse": "", "station": ""}
    return payload


async def _source_hashes(session: AsyncSession, draft_id: str) -> list[str]:
    hashes = await session.scalars(select(Page.sha256).join(DraftPage, DraftPage.page_id == Page.id)
                                  .where(DraftPage.draft_id == draft_id).order_by(Page.sha256))
    return list(hashes)


def _photo_save_key(hashes: list[str]) -> str:
    return "photo:" + hashlib.sha256("\n".join(hashes).encode()).hexdigest()


async def _available_save_key(session: AsyncSession, draft_id: str) -> str | None:
    hashes = await _source_hashes(session, draft_id)
    key = _photo_save_key(hashes) if hashes else "draft:" + draft_id
    reservation = await session.scalar(select(FillJobRow.id).where(
        or_((FillJobRow.draft_id == draft_id) & _write_protected(), FillJobRow.save_key == key),
    ).limit(1))
    if reservation is not None:
        return None
    draft = await session.get(DraftRow, draft_id)
    if draft and len(hashes) == 1 and (draft.attachment_media_type or "").startswith("image/"):
        if await _prior_photo_save(session, draft):
            return None
    return key


def _saved_photo_job(owner_id: int, sha256: str):
    return select(FillJobRow).join(DraftRow).join(Batch).where(
        FillJobRow.save_key == _photo_save_key([sha256]),
        FillJobRow.mode == "test_save", FillJobRow.state == "done",
        FillJobRow.owner_id == owner_id, Batch.owner_id == owner_id,
    )


async def _saved_draft_snapshot(session: AsyncSession, job: FillJobRow) -> Draft | None:
    # The current draft can have changed since that attempt.
    snapshot = AuditEvent.details["after"]
    versions = (await session.scalars(select(snapshot).where(
        AuditEvent.object_type == "draft", AuditEvent.object_id == job.draft_id,
        AuditEvent.action.in_(("draft_created", "draft_changed")),
        snapshot["version"].as_integer() == job.version,
    ).limit(2))).all()
    return Draft.model_validate(versions[0]) if len(versions) == 1 else None


async def archived_saved_photo(session: AsyncSession, owner_id: int, sha256: str) -> tuple[FillJobRow, str] | None:
    """Find a proved 1C receipt for an exact upload of the owner's archived source photo."""
    other_page = aliased(DraftPage)
    multiple_origins = select(other_page.page_id).where(
        other_page.draft_id == DraftPage.draft_id, other_page.page_id != DraftPage.page_id,
    ).correlate(DraftPage).exists()
    result = (await session.execute(_saved_photo_job(owner_id, sha256)
        .join(DraftPage, DraftPage.draft_id == DraftRow.id).join(Page, Page.id == DraftPage.page_id)
        .where(Batch.state == ARCHIVED_BATCH_STATE, DraftPage.position == 0, Page.batch_id == Batch.id,
               Page.sha256 == sha256, Page.media_type.like("image/%"), ~multiple_origins)
        .add_columns(Page.id))).one_or_none()
    if result is None:
        return None
    job, source_page_id = result
    if not _valid_number(job.saved_number) or job.prepared_plan is None:
        return None
    try:
        draft = await _saved_draft_snapshot(session, job)
        plan = PLAN.validate_python(job.prepared_plan)
    except ValidationError:
        return None
    if (draft is None or draft.pages != [source_page_id] or plan.supplier_pdf
            or not plan.header.plate or plan.header.plate != draft.plate or plan.header.mileage != draft.mileage):
        return None
    return job, source_page_id


async def _known_duplicate_detail(session: AsyncSession, draft: DraftRow, owner_id: int) -> str | None:
    """Disclose only the owner's verified 1C number for the same unambiguous source photo."""
    if not (draft.attachment_media_type or "").startswith("image/"):
        return None
    identity = PhotoIdentity.from_draft(draft.source_draft())
    hashes = await _source_hashes(session, draft.id)
    if identity is None or len(hashes) != 1:
        return None
    original = await session.scalar(_saved_photo_job(owner_id, hashes[0]))
    if original is None or not _valid_number(original.saved_number):
        return None

    recorded = await session.get(PhotoSaveIdentity, original.id)
    try:
        if recorded is not None:
            saved = PhotoIdentity.model_validate(recorded.identity)
        else:
            snapshot = await _saved_draft_snapshot(session, original)
            saved = PhotoIdentity.from_draft(snapshot) if snapshot else None
    except ValidationError:
        return None
    if saved is None or saved.document_key != identity.document_key:
        return None
    same, different = identity.vehicle_evidence(saved)
    if not same or different:
        return None
    return f"Заказ уже записан в 1С без проведения, № {original.saved_number}."


async def _prior_photo_save(session: AsyncSession, draft: DraftRow) -> bool:
    original_hashes = select(Page.sha256).join(DraftPage, DraftPage.page_id == Page.id)
    attached_hashes = select(Page.sha256).join(DraftPhotoSource, DraftPhotoSource.page_id == Page.id)
    hashes = original_hashes.where(DraftPage.draft_id == draft.id).union(
        attached_hashes.where(DraftPhotoSource.draft_id == draft.id)
    )
    another_page = aliased(DraftPage)
    multiple_origins = select(another_page.page_id).where(
        another_page.draft_id == DraftPage.draft_id, another_page.position != 0,
    ).exists()
    matching = select(DraftPage.draft_id).join(Page, Page.id == DraftPage.page_id).where(
        Page.media_type.like("image/%"), Page.sha256.in_(hashes), ~multiple_origins,
    ).union(select(DraftPhotoSource.draft_id).join(Page, Page.id == DraftPhotoSource.page_id)
            .where(Page.sha256.in_(hashes)))
    if await session.scalar(select(FillJobRow.id).where(
        _write_protected(), FillJobRow.draft_id.in_(matching),
    ).limit(1)) is not None:
        return True

    identities = [PhotoIdentity.from_draft(draft.source_draft())]
    original = await session.scalar(select(DraftPhotoSource.signature).where(
        DraftPhotoSource.draft_id == draft.id, DraftPhotoSource.document_key.is_not(None),
    ).limit(1))
    if original:
        identities.append(PhotoIdentity.model_validate(original["identity"]))
    else:
        created = await session.scalar(select(AuditEvent.details).where(
            AuditEvent.object_type == "draft", AuditEvent.object_id == draft.id, AuditEvent.action == "draft_created",
        ).limit(1))
        if created and created.get("after"):
            identities.append(PhotoIdentity.from_draft(Draft.model_validate(created["after"])))
    for identity in {value.model_dump_json(): value for value in identities if value}.values():
        if await _document_write_reserved(session, identity):
            return True
    return False


async def _document_write_reserved(session: AsyncSession, identity: PhotoIdentity) -> bool:
    latest = await session.scalars(select(PhotoSaveIdentity.identity).join(FillJobRow).where(
        PhotoSaveIdentity.document_key == identity.document_key, FillJobRow.save_key.is_not(None),
    ))
    if any(identity.can_share_write(PhotoIdentity.model_validate(item)) for item in latest):
        return True
    async for _, _, candidate in document_candidates(session, identity):
        if identity.can_share_write(candidate.identity):
            return True
    # Older reservations may have used a manually corrected identity. Compare
    # the exact reviewed version from its audit snapshot, even after later edits.
    snapshot = AuditEvent.details["after"]
    image = (select(Page.id).join(DraftPage, DraftPage.page_id == Page.id)
             .where(DraftPage.draft_id == FillJobRow.draft_id, Page.media_type.like("image/%"))
             .correlate(FillJobRow).exists())
    historical = await session.scalars(select(snapshot).select_from(AuditEvent).join(
        FillJobRow, FillJobRow.draft_id == AuditEvent.object_id,
    ).where(AuditEvent.object_type == "draft", AuditEvent.action.in_(("draft_created", "draft_changed")),
            FillJobRow.save_key.is_not(None), image,
            snapshot["source_date"].as_string() == identity.date.isoformat(),
            snapshot["version"].as_integer() == FillJobRow.version,
            ~select(PhotoSaveIdentity.job_id).where(PhotoSaveIdentity.job_id == FillJobRow.id).exists()))
    for content in historical:
        saved = PhotoIdentity.from_draft(Draft.model_validate(content))
        if saved and identity.can_share_write(saved):
            return True
    return False


async def _record_photo_reservation(session: AsyncSession, job_id: int, draft: DraftRow | None) -> None:
    if draft is None or not (draft.attachment_media_type or "").startswith("image/"):
        return
    identity = PhotoIdentity.from_draft(draft.source_draft())
    if identity is not None:
        values = {"document_key": identity.document_key, "identity": identity.model_dump(mode="json")}
        await session.execute(_insert(session, PhotoSaveIdentity).values(job_id=job_id, **values)
                              .on_conflict_do_update(index_elements=["job_id"], set_=values))


async def _enqueue(session: AsyncSession, owner_id: int, row: DraftRow, mode: str = "preview",
                   prepared_plan: dict | None = None, *, resume_cancelled_attempt: int | None = None,
                   continue_held_form: bool = False) -> FillJob:
    now = utcnow()
    blocked = mode == "test_save" and not continue_held_form and await _available_save_key(session, row.id) is None
    state, detail = "queued", ""
    if blocked:
        duplicate = await _known_duplicate_detail(session, row, owner_id)
        state, detail = ("duplicate", duplicate) if duplicate else ("failed", _DUPLICATE)
    if resume_cancelled_attempt is not None:
        stored = await session.scalar(select(FillJobRow).where(
            *_identity(owner_id, row.id, row.version, mode),
        ).with_for_update())
        if stored is None or stored.state != "cancelled" or stored.attempt != resume_cancelled_attempt:
            raise ConflictError("Задание изменилось. Откройте черновик заново.")
        if (state == "failed" or stored.save_key is not None or stored.saved_number is not None
                or _job(stored).held_form_token):
            raise ConflictError(_DUPLICATE)
        if not prepared_plan:
            raise ConflictError("Проверьте состав заказа перед повторной передачей в 1С.")
        stored.attempt += 1
        stored.state, stored.detail, stored.pending_notice = state, detail, blocked
        stored.prepared_plan = _preserve_route(prepared_plan, stored.prepared_plan)
        stored.queued_at, stored.updated_at = now, now
        return _job(stored)
    insert = _insert(session, FillJobRow).values(
        owner_id=owner_id, draft_id=row.id, version=row.version, mode=mode, attempt=1,
        state=state, detail=detail,
        pending_notice=blocked, queued_at=now, updated_at=now, prepared_plan=prepared_plan,
    )
    await session.execute(insert.on_conflict_do_nothing(index_elements=["owner_id", "draft_id", "version", "mode"]))
    stored = (await session.scalars(select(FillJobRow).where(*_identity(owner_id, row.id, row.version, mode))
                                    .with_for_update())).one()
    if (prepared_plan is None or prepared_plan == stored.prepared_plan or stored.state not in ("queued", "failed")
            or stored.save_key is not None or stored.saved_number is not None or blocked
            or _job(stored).held_form_token):
        return _job(stored)
    draft = row.source_draft()
    if not draft.is_supplier_pdf or (mode == "preview" and await _available_save_key(session, row.id) is None):
        return _job(stored)
    try:
        validate_pdf_payload(draft, stored.prepared_plan, mode)
    except OneCReadError:
        # Keep the original queue row when the owner approves a replacement for an obsolete plan.
        if stored.state == "failed":
            stored.attempt += 1
            stored.queued_at = now
        stored.prepared_plan, stored.state = _preserve_route(prepared_plan, stored.prepared_plan), "queued"
        stored.updated_at, stored.detail, stored.pending_notice = now, "", False
    return _job(stored)


async def enqueue_reviewed(session: AsyncSession, owner_id: int, row: DraftRow, draft: Draft, *,
                           test_save: bool = False, prepared_plan: dict | None = None,
                           resume_cancelled_attempt: int | None = None) -> None:
    if draft.is_supplier_pdf and prepared_plan is None:
        # A legacy button has no confirmation of the header-only 1C order.
        return
    if not await _owned(session, owner_id, row):
        return
    if _route_key(prepared_plan) != _LEGACY_ROUTE:
        raise OneCReadError(_ROUTE_CHANGED)
    try:
        require_fill_profile(draft)
    except OneCReadError:
        return
    mode = "test_save" if test_save and row.test_save_eligible else "preview"
    if draft.is_supplier_pdf:
        validate_pdf_payload(draft, prepared_plan, mode)
    await _enqueue(session, owner_id, row, mode, prepared_plan, resume_cancelled_attempt=resume_cancelled_attempt)


def _jobs_in_unarchived_batches():
    return select(FillJobRow).join(DraftRow).join(Batch).where(Batch.state != ARCHIVED_BATCH_STATE)


def _visible(owner_id: int):
    return (_jobs_in_unarchived_batches().join(User, User.telegram_id == Batch.owner_id)
            .where(FillJobRow.owner_id == owner_id, Batch.owner_id == owner_id,
                   User.active.is_(True), User.role == "worker"))


def _attempt_archived():
    return select(FillQueueArchive.job_id).where(
        FillQueueArchive.job_id == FillJobRow.id, FillQueueArchive.attempt == FillJobRow.attempt,
    ).exists()


def _queue_items(owner_id: int):
    return _visible(owner_id).where(~_attempt_archived(), FillJobRow.state != "cancelled")


def _write_protected():
    return or_(FillJobRow.save_key.is_not(None), FillJobRow.saved_number.is_not(None))


def _pending_recheck():
    return FillJobRow.save_evidence["recheck_pending"].as_boolean().is_(True)


def _recheck_count():
    return func.coalesce(FillJobRow.save_evidence["recheck_count"].as_integer(), 0)


def _recheck_access():
    return (select(DraftRow.id).join(Batch).join(User, User.telegram_id == Batch.owner_id).where(
        DraftRow.id == FillJobRow.draft_id, Batch.owner_id == FillJobRow.owner_id,
        Batch.state.not_in((ARCHIVED_BATCH_STATE, "paused_access_revoked")),
        DraftRow.version == FillJobRow.version, DraftRow.reviewed_version == FillJobRow.version,
        DraftRow.test_save_eligible.is_(True), User.active.is_(True), User.role == "worker",
    ).correlate(FillJobRow).exists())


async def _require_recheck_access(session: AsyncSession, job: FillJob) -> None:
    draft = await _target(session, job.owner_id, job.draft_id, job.version)
    batch = await session.get(Batch, draft.batch_id)
    if batch.state == "paused_access_revoked":
        raise PermissionDenied("Пачка недоступна")
    if not draft.test_save_eligible or draft.reviewed_version != job.version:
        raise ConflictError("Версия черновика не проверена.")


def _start_recheck(row: FillJobRow, evidence: SaveEvidence, *, manual: bool) -> None:
    row.state, row.pending_notice = "queued", False
    row.queued_at = row.updated_at = utcnow()
    row.save_evidence = asdict(replace(evidence, recheck_count=evidence.recheck_count + 1,
                                       recheck_pending=True, recheck_manual=manual))


def _settle_recheck(row: FillJobRow, evidence: SaveEvidence, state: str, detail: str, *, notify: bool) -> None:
    row.browser_slot = row.worker_id = row.claim_token = row.lease_until = None
    row.state, row.detail, row.pending_notice, row.updated_at = state, detail, notify, utcnow()
    row.save_evidence = asdict(replace(evidence, recheck_pending=False))


def _unresolved_recheck_state(evidence: SaveEvidence) -> str:
    if evidence.mileage_discrepancy and evidence.issue not in UNCONFIRMED_FIELDS:
        return "discrepancy"
    return "uncertain"


def _active_held_form():
    held = FillJobRow.save_evidence["held_form_token"].as_string().is_not(None)
    refused = FillJobRow.save_evidence["mileage_rejected"].as_boolean().is_(True)
    return held & or_(
        FillJobRow.state.in_(("queued", *_ACTIVE)),
        (FillJobRow.state == "failed") & refused & FillJobRow.save_key.is_not(None),
    )


async def has_active_held_mileage_form(session: AsyncSession, draft_id: str) -> bool:
    return await session.scalar(select(FillJobRow.id).where(
        FillJobRow.draft_id == draft_id, _active_held_form(), ~_attempt_archived(),
    ).limit(1)) is not None


async def _held_reservation(session: AsyncSession, job: FillJob) -> FillJobRow | None:
    """Only the corrected version of an archived refusal can take its existing write key."""
    saved_proof = FillJobRow.save_evidence
    linked_correction = saved_proof["mileage_question_message_id"].as_integer().is_not(None)
    if job.automatic_mileage_continuation:
        linked_correction = or_(linked_correction, (
            (saved_proof["automatic_mileage_minimum"].as_integer() == job.save_evidence.planned_mileage)
            & (saved_proof["one_c_mileage"].as_integer() == job.save_evidence.planned_mileage)
        ))
    reservation = await session.scalar(select(FillJobRow).join(FillQueueArchive, (
        FillQueueArchive.job_id == FillJobRow.id) & (FillQueueArchive.attempt == FillJobRow.attempt),
    ).where(
        *_identity(job.owner_id, job.draft_id, job.version - 1, "test_save"),
        FillJobRow.state == "failed", FillJobRow.save_key.is_not(None), FillJobRow.saved_number.is_(None),
        saved_proof["held_form_token"].as_string() == job.held_form_token,
        saved_proof["mileage_rejected"].as_boolean().is_(True), linked_correction,
    ).with_for_update(of=FillJobRow))
    if reservation is not None and _route_key(reservation.prepared_plan) == _route_key(job.prepared_plan):
        return reservation
    return None


def _clearable():
    return ~_active_held_form() & or_(
        FillJobRow.state.in_(_TERMINAL),
        (FillJobRow.state == "queued") & FillJobRow.save_key.is_(None) & FillJobRow.saved_number.is_(None),
    )


def _clear_snapshot(owner_id: int, rows, active: int) -> QueueClearPreview:
    digest = hashlib.sha256(str(owner_id).encode())
    for row in rows:
        digest.update(f"|{row.id}:{row.attempt}:{row.state}:{row.updated_at.isoformat()}".encode())
    queued = sum(row.state == "queued" for row in rows)
    return QueueClearPreview(digest.hexdigest()[:32], queued, len(rows) - queued, active,
                             sum(row.state in ("uncertain", "discrepancy") for row in rows))


def _select_job(owner_id: int, draft_id: str, version: int, mode: str | None):
    query = _visible(owner_id).where(FillJobRow.draft_id == draft_id, FillJobRow.version == version)
    if mode:
        return query.where(FillJobRow.mode == mode)
    return query.order_by((FillJobRow.mode == "test_save").desc()).limit(1)


async def mileage_receipt_job(session: AsyncSession, job: FillJob, *, lock: bool = False) -> FillJob | None:
    """Resolve a receipt that arrived after its refusal was continued automatically."""
    query = _select_job(job.owner_id, job.draft_id, job.version, job.mode)
    if lock:
        query = query.with_for_update(of=FillJobRow)
    row = await session.scalar(query)
    if row is None:
        return None
    latest = _job(row)
    evidence = latest.save_evidence
    if (evidence and evidence.mileage_rejected and evidence.automatic_mileage_minimum is not None
            and evidence.one_c_mileage == evidence.automatic_mileage_minimum):
        next_query = _select_job(latest.owner_id, latest.draft_id, latest.version + 1, latest.mode)
        next_row = await session.scalar(next_query.where(
            ~_attempt_archived(),
            FillJobRow.save_evidence["automatic_mileage_minimum"].as_integer() == evidence.one_c_mileage,
        ))
        if next_row is not None:
            return _job(next_row)
    return latest


class FillJobStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, catalog_path: Path | None = None):
        self.sessions = sessions
        self.catalog_path = catalog_path

    async def enqueue(self, owner_id: int, draft_id: str, version: int) -> FillJob:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            row = await _target(session, owner_id, draft_id, version)
            if row.state == PHOTO_ALREADY_SAVED:
                raise ConflictError("У этого фото уже есть квитанция о записи в 1С.")
            draft = row.source_draft()
            require_fill_profile(draft)
            await _require_current_mileage(session, draft)
            from zakaz.service_oils import pending_oils

            if (row.attachment_media_type or "").startswith("image/") and pending_oils(draft):
                raise ValueError(oil_model_conflict_message(draft)
                                 or "Откройте черновик и уточните масло и объём перед передачей в 1С.")
            return await _enqueue(session, owner_id, row)

    async def get(self, owner_id: int, draft_id: str, version: int, *, mode: str | None = None) -> FillJob | None:
        async with self.sessions() as session:
            row = await session.scalar(_select_job(owner_id, draft_id, version, mode))
            return _job(row) if row is not None else None

    async def reserved_for_draft(self, owner_id: int, draft_id: str) -> FillJob | None:
        async with self.sessions() as session:
            row = await session.scalar(_visible(owner_id).where(
                FillJobRow.draft_id == draft_id, FillJobRow.save_key.is_not(None),
            ))
            return _job(row) if row is not None else None

    async def resume_with_mileage(self, owner_id: int, message_id: int, mileage: int) -> FillJob | None:
        """Consume the bound question, revise the draft, and enqueue in one transaction."""
        if not 0 < mileage <= 999_999_999:
            raise ValueError("Укажите пробег целым положительным числом.")
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            question = await session.scalar(_queue_items(owner_id).join(FillStatusMessage).where(
                FillStatusMessage.owner_id == owner_id, FillStatusMessage.message_id == message_id,
            ))
            if question is None or not _job(question).awaiting_mileage:
                return None
            row = await _target(session, owner_id, question.draft_id, question.version)
            await session.refresh(question, with_for_update=True)
            bound = await session.get(FillStatusMessage, question.id, with_for_update=True)
            job = _job(question)
            if (not job.awaiting_mileage or bound is None or (bound.owner_id, bound.message_id) != (owner_id, message_id)
                    or job.save_evidence.mileage_question_message_id != message_id
                    or await session.get(FillQueueArchive, (job.row_id, job.attempt)) is not None
                    or not row.test_save_eligible or row.reviewed_version != job.version
                    or (not job.held_form_token and await _available_save_key(session, row.id) is None)):
                return None
            evidence = job.save_evidence
            minimum = evidence.one_c_mileage if evidence.issue == _NATIVE_MILEAGE_REJECTED else None
            if minimum is not None and mileage < minimum:
                formatted_minimum = f"{minimum:,}".replace(",", "\u202f")
                raise ValueError(f"1С не принимает пробег меньше {formatted_minimum} км. Ответьте на тот же вопрос.")
            return await self._resume_mileage(session, row, question, job, mileage, bound)

    @staticmethod
    async def _resume_mileage(session, row, refused, job, mileage, bound, *, automatic=False) -> FillJob:
        from zakaz.mileage_question_sources import source_document_mileage
        from zakaz.order_preflight import carry_work_choices

        evidence = job.save_evidence
        previous = await refresh_pdf_mileage(session, row.source_draft())
        old_plan = validate_pdf_payload(previous, job.prepared_plan, job.mode)
        if old_plan.header.mileage != previous.mileage or old_plan.header.mileage != evidence.planned_mileage:
            raise ConflictError("Данные пробега изменились. Откройте актуальный заказ.")
        confirmation = previous.photo_mileage_confirmation if mileage == previous.mileage else None
        if (confirmation is None and previous.photo_header_first is not None
                and previous.source_date and previous.plate):
            confirmation = PhotoMileageConfirmation(source_date=previous.source_date, plate=previous.plate,
                vin=previous.vin, mileage=mileage, basis=previous.photo_mileage_basis)
        corrected = previous.model_copy(update={
            "version": row.version + 1, "mileage": mileage, "photo_mileage_issue": None,
            "photo_mileage_confirmation": confirmation, "pdf_mileage_adjustment": None,
        })
        if issues := validate_draft(corrected):
            raise ValueError(" ".join(issue.message for issue in issues))
        if not await photo_plate_still_current(session, corrected):
            raise ConflictError("Карточка машины изменилась. Сначала сверьте госномер и VIN.")
        require_fill_profile(corrected)
        if evidence.held_form_token:
            # The owned 1C editor still contains the approved form, including its original date.
            plan = replace(old_plan, header=replace(old_plan.header, mileage=mileage), pdf_mileage_adjustment=None)
        else:
            plan = (destination_plan(prepare_fill(corrected, test_save=True), old_plan.route)
                    if corrected.is_supplier_pdf else
                    replace(old_plan, header=replace(old_plan.header, mileage=mileage,
                                                    date=utcnow().astimezone(ZoneInfo("Europe/Moscow")).date())))
        payload = PLAN.dump_python(plan, mode="json")
        validate_pdf_payload(corrected, payload, job.mode)
        original_mileage = evidence.original_document_mileage
        if original_mileage is None:
            original_mileage = source_document_mileage(previous)
        before = row.content
        row.content = corrected.model_dump(mode="json")
        row.version = row.reviewed_version = corrected.version
        row.state, row.updated_at = "reviewed_locally", utcnow()
        await carry_work_choices(session, row.id, job.version, previous, corrected)
        await session.flush()
        await session.refresh(row, attribute_names=["attachment_media_type"])
        next_job = await _enqueue(session, job.owner_id, row, job.mode, payload,
                                  continue_held_form=bool(job.held_form_token))
        if next_job.state != "queued":
            raise ConflictError(_DUPLICATE)
        resumed = await session.get(FillJobRow, next_job.row_id)
        auto_minimum = mileage if automatic else evidence.automatic_mileage_minimum
        resumed.save_evidence = asdict(SaveEvidence(mileage,
            closed_order_number=evidence.closed_order_number,
            closed_order_verified_only=evidence.closed_order_verified_only,
            original_document_mileage=original_mileage,
            mileage_corrected=True,
            held_form_token=evidence.held_form_token,
            before_click_document_date=evidence.before_click_document_date if evidence.held_form_token else None,
            automatic_mileage_minimum=auto_minimum,
        ))
        if automatic:
            refused.save_evidence = asdict(replace(evidence, automatic_mileage_minimum=auto_minimum))
        refused.pending_notice = False
        if bound is not None:
            bound.job_id = next_job.row_id
        session.add(FillQueueArchive(job_id=job.row_id, attempt=job.attempt, prior_state=job.state,
                                     owner_id=job.owner_id, archived_at=utcnow()))
        DraftService._audit(session, job.owner_id, "draft_changed", "draft", row.id, {
            "version": corrected.version, "before": before, "after": row.content,
            "source": "1c_mileage_auto_minimum" if automatic else "1c_mileage_reply",
        })
        return _job(resumed)

    async def _resume_automatic_mileage(self, session, refused, evidence):
        from zakaz.one_c_test_save import automatic_mileage_minimum

        if (minimum := automatic_mileage_minimum(evidence)) is None:
            return
        try:
            # If validation changed since the refusal, leave the original question pending.
            async with session.begin_nested():
                await session.refresh(refused)
                job = _job(refused)
                draft = await _target(session, job.owner_id, job.draft_id, job.version)
                if not draft.test_save_eligible or draft.reviewed_version != job.version:
                    return
                bound = await session.get(FillStatusMessage, job.row_id, with_for_update=True)
                await self._resume_mileage(session, draft, refused, job, minimum, bound, automatic=True)
        except (ConflictError, OneCReadError, PermissionDenied, ValueError):
            pass

    async def bind_mileage_question(self, job: FillJob, message_id: int) -> bool:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            row = await session.scalar(_queue_items(job.owner_id).where(
                FillJobRow.id == job.row_id, FillJobRow.attempt == job.attempt,
            ).with_for_update(of=FillJobRow))
            if row is None or not _job(row).awaiting_mileage or not row.pending_notice:
                return False
            await session.merge(FillStatusMessage(job_id=job.row_id, owner_id=job.owner_id, message_id=message_id))
            row.save_evidence = asdict(replace(SaveEvidence(**row.save_evidence), mileage_question_message_id=message_id))
            row.pending_notice = False
            return True

    async def list_for_owner(self, owner_id: int, limit: int = 10) -> list[FillJob]:
        async with self.sessions() as session:
            rows = await session.scalars(_queue_items(owner_id)
                .order_by(FillJobRow.updated_at.desc(), FillJobRow.id.desc()).limit(limit))
            return [_job(row) for row in rows]

    async def blocks_fleet_sync(self, *, include_mileage_wait: bool = True) -> bool:
        """Use committed queue state, including backoff and actionable mileage questions."""
        attempts = _jobs_in_unarchived_batches().where(~_attempt_archived())
        active = or_(FillJobRow.state.in_(_ACTIVE),
                     (FillJobRow.state == "queued") & or_(~_pending_recheck(), _recheck_access()))
        async with self.sessions() as session:
            if not include_mileage_wait:
                query = attempts.with_only_columns(FillJobRow.id).where(active).limit(1)
                return await session.scalar(query) is not None
            worker = select(User.telegram_id).where(
                User.telegram_id == FillJobRow.owner_id, User.active.is_(True), User.role == "worker",
            ).exists()
            mileage_question = (
                (FillJobRow.state == "failed") & (FillJobRow.mode == "test_save")
                & FillJobRow.save_evidence["mileage_rejected"].as_boolean().is_(True)
                & (DraftRow.version == FillJobRow.version) & (DraftRow.reviewed_version == FillJobRow.version)
                & DraftRow.test_save_eligible.is_(True) & (Batch.owner_id == FillJobRow.owner_id)
                & worker
            )
            rows = await session.scalars(attempts.where(or_(active, mileage_question)))
            return any(row.state != "failed" or _job(row).awaiting_mileage for row in rows)

    async def next_requiring_attention(self, owner_id: int, draft_ids: set[str]) -> FillJob | None:
        if not draft_ids:
            return None
        previous = aliased(FillJobRow)
        save_protected = select(previous.id).where(
            previous.draft_id == DraftRow.id, previous.owner_id == owner_id,
            or_(previous.save_key.is_not(None), previous.saved_number.is_not(None),
                (previous.version == DraftRow.version) & (previous.state == "duplicate")),
        ).exists()
        # A permitted write can still require reconciliation after the draft changes.
        uncertain_save = ((FillJobRow.mode == "test_save") & FillJobRow.state.in_(("uncertain", "discrepancy"))
                          & _write_protected())
        query = _queue_items(owner_id).where(
            FillJobRow.draft_id.in_(draft_ids),
            or_(uncertain_save, (FillJobRow.version == DraftRow.version)
                & FillJobRow.state.in_(("failed", "uncertain")) & (~save_protected | _active_held_form())),
        ).order_by((FillJobRow.state == "failed").desc(), FillJobRow.id).limit(1)
        async with self.sessions() as session:
            row = await session.scalar(query)
            return _job(row) if row is not None else None

    async def last_cancelled_attempt(self, job: FillJob) -> int | None:
        """Find the cancellation that required a fresh submission from the draft."""
        owned_job = _select_job(job.owner_id, job.draft_id, job.version, job.mode).with_only_columns(FillJobRow.id)
        async with self.sessions() as session:
            return await session.scalar(select(func.max(FillQueueArchive.attempt)).where(
                FillQueueArchive.job_id == job.row_id, FillQueueArchive.job_id.in_(owned_job),
                FillQueueArchive.owner_id == job.owner_id, FillQueueArchive.prior_state == "queued",
                FillQueueArchive.attempt < job.attempt,
            ))

    async def _clear_candidates(self, session, owner_id, *, lock=False):
        worker = select(User.telegram_id).where(User.telegram_id == owner_id, User.active.is_(True), User.role == "worker")
        if await session.scalar(worker.with_for_update() if lock else worker) is None:
            raise PermissionDenied("Очередь доступна только рабочему пользователю")
        visible = _queue_items(owner_id)
        active = await session.scalar(select(func.count()).select_from(
            visible.with_only_columns(FillJobRow.id).where(~_clearable()).subquery()))
        candidates = visible.where(_clearable()).order_by(FillJobRow.id).options(load_only(
            FillJobRow.id, FillJobRow.state, FillJobRow.attempt, FillJobRow.updated_at,
        ))
        rows = list(await session.scalars(candidates.with_for_update(of=FillJobRow) if lock else candidates))
        return _clear_snapshot(owner_id, rows, active), rows

    async def preview_clear(self, owner_id: int) -> QueueClearPreview:
        async with self.sessions() as session:
            snapshot, _ = await self._clear_candidates(session, owner_id)
            return snapshot

    async def clear_queue(self, owner_id: int, token: str) -> QueueClearPreview:
        """Hide only the results and queued attempts that the owner just confirmed."""
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            snapshot, rows = await self._clear_candidates(session, owner_id, lock=True)
            if snapshot.token != token:
                raise ConflictError("Очередь изменилась. Проверьте список и подтвердите очистку заново.")
            now = utcnow()
            for row in rows:
                session.add(FillQueueArchive(job_id=row.id, attempt=row.attempt, prior_state=row.state,
                                             owner_id=owner_id, archived_at=now))
                row.pending_notice = False
                if row.state == "queued":
                    row.state, row.updated_at = "cancelled", now
                    row.detail = "Владелец снял ожидающее задание из очереди 1С."
            return snapshot

    async def retry(self, owner_id: int, draft_id: str, version: int, request_id: str, *,
                    mode: str | None = None) -> FillJob:
        return await self._resolve(owner_id, draft_id, version, request_id, retry=True, mode=mode)

    async def confirm(self, owner_id: int, draft_id: str, version: int, request_id: str, *,
                      saved_number: str | None = None, mode: str | None = None) -> FillJob:
        return await self._resolve(owner_id, draft_id, version, request_id, retry=False,
                                   mode=mode, saved_number=saved_number)

    async def _resolve(self, owner_id: int, draft_id: str, version: int, request_id: str, *,
                       retry: bool, mode: str | None, saved_number: str | None = None) -> FillJob:
        if not request_id or len(request_id) > 150:
            raise ValueError("Некорректный идентификатор запроса")
        receipt = ("retry:" if retry else "confirm:") + request_id
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            draft = await _target(session, owner_id, draft_id, None)
            saved = await session.get(FillRequestRow, (owner_id, draft_id, version, receipt))
            row = await session.scalar(_select_job(owner_id, draft_id, version, saved.mode if saved else mode)
                                       .with_for_update(of=FillJobRow))
            if saved is None:
                saved = FillRequestRow(owner_id=owner_id, draft_id=draft_id, version=version,
                                       request_id=receipt, mode=row.mode if row else mode or "preview", outcome="accepted")
                session.add(saved)
                if retry and draft.version != version:
                    saved.outcome = "stale"
                elif row is None:
                    saved.outcome = "no_job"
                elif retry and row.mode == "test_save" and (
                    not _job(row).may_retry_save or await _available_save_key(session, draft_id) is None
                ):
                    pass  # Return the existing status; a click permit is irreversible.
                elif retry and row.state in _TERMINAL:
                    source = draft.source_draft()
                    require_fill_profile(source)
                    await _require_current_mileage(session, source)
                    if source.is_supplier_pdf and (row.prepared_plan is not None or row.mode == "test_save"):
                        validate_pdf_payload(source, row.prepared_plan, row.mode)
                    row.queued_at = row.updated_at = utcnow()
                    row.state, row.detail, row.pending_notice = "queued", "", False
                    row.attempt += 1
                elif not retry and row.mode == "test_save" and row.state in ("uncertain", "done", "discrepancy"):
                    if row.save_key is None or not _valid_number(saved_number):
                        saved.outcome = "number_required"
                    elif row.saved_number and row.saved_number != saved_number:
                        saved.outcome = "number_mismatch"
                    elif row.state == "uncertain" and row.saved_number is None:
                        # A manually supplied number is a lead, not proof of the document or its fields.
                        if row.save_evidence is not None:
                            evidence = SaveEvidence(**row.save_evidence)
                        else:
                            plan_header = (row.prepared_plan or {}).get("header") or {}
                            evidence = SaveEvidence(planned_mileage=plan_header.get("mileage"))
                        row.save_evidence = asdict(replace(evidence, candidate_number=saved_number))
                        row.updated_at = utcnow()
                elif not retry and row.state == "uncertain":
                    row.state = "done"
                    row.detail = "Владелец проверил форму на рабочем ПК и подтвердил заполнение."
                    row.updated_at, row.pending_notice = utcnow(), False
                elif not retry and row.state == "done":
                    row.pending_notice = False
                elif not retry:
                    saved.outcome = "invalid_state"
            outcome = saved.outcome
            job = _job(row) if row is not None else None
        # The negative receipt must commit before raising. A delayed redelivery
        # cannot act on a job or attempt which appeared after the original request.
        if outcome == "stale":
            raise ConflictError("Черновик изменён")
        if outcome == "invalid_state":
            raise ConflictError("Подтвердить можно только результат прерванного заполнения")
        if outcome == "number_required":
            raise ValueError("Укажите номер сохранённого заказ-наряда из журнала 1С.")
        if outcome == "number_mismatch":
            raise ConflictError("Для этой записи уже подтверждён другой номер заказ-наряда.")
        if outcome == "no_job" or job is None:
            raise ValueError("Задача заполнения не найдена")
        return job

    async def request_recheck(self, job: FillJob, *, expected_count: int, read_only: bool = False) -> FillJob:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            await _require_recheck_access(session, job)
            row = await session.scalar(select(FillJobRow).where(
                *_identity(job.owner_id, job.draft_id, job.version, job.mode), FillJobRow.id == job.row_id,
                FillJobRow.attempt == job.attempt, ~_attempt_archived(),
            ).with_for_update())
            if row is None:
                raise ConflictError("Задание изменилось. Откройте черновик заново.")
            current = _job(row)
            evidence = current.save_evidence
            if (current.rechecking and evidence is not None
                    and 0 <= expected_count <= evidence.recheck_count <= expected_count + 1):
                return current
            if not current.may_recheck or evidence is None or evidence.recheck_count != expected_count:
                raise ConflictError("Повторная сверка недоступна. Откройте актуальный результат.")
            _start_recheck(row, evidence, manual=not read_only)
            return _job(row)

    async def claim(self, worker_id: str, *, allow_recheck: bool = False) -> FillJob | None:
        async with self.sessions.begin() as session:
            if session.get_bind().dialect.name == "postgresql":
                # One short transaction elects the next job for the shared browser.
                locked = await session.scalar(select(func.pg_try_advisory_xact_lock(func.hashtext("zakaz.fill_jobs"))))
                if not locked:
                    return None
            else:
                await lock_sqlite_writer(session)
            now = utcnow()
            await self._interrupt(session, or_(FillJobRow.lease_until <= now, FillJobRow.state == "queued"))
            if await session.scalar(select(FillJobRow.id).where(FillJobRow.browser_slot == 1)):
                return None
            proof = FillJobRow.save_evidence
            held = proof["held_form_token"].as_string().is_not(None)
            automatic = held & (proof["automatic_mileage_minimum"].as_integer() == proof["planned_mileage"].as_integer())
            row = await session.scalar(_jobs_in_unarchived_batches().where(FillJobRow.state == "queued", ~_pending_recheck())
                                       .order_by(case((automatic, 0), (held, 1), else_=2),
                                                 FillJobRow.queued_at, FillJobRow.id).limit(1)
                                       .with_for_update(of=FillJobRow))
            if row is None and allow_recheck:
                row = await self._claimable_recheck(session)
            if row is None:
                return None
            now = utcnow()
            row.state, row.browser_slot, row.worker_id = "preparing", 1, worker_id
            row.claim_token, row.lease_until = str(uuid4()), now + timedelta(seconds=LEASE_SECONDS)
            row.updated_at = now
            return _job(row)

    @staticmethod
    async def _claimable_recheck(session: AsyncSession) -> FillJobRow | None:
        pending = (FillJobRow.state == "queued") & _pending_recheck()
        automatic = (FillJobRow.state == "uncertain") & (~_pending_recheck()) & (_recheck_count() == 0)
        rows = await session.scalars(select(FillJobRow).where(
            FillJobRow.mode == "test_save", FillJobRow.save_key.is_not(None), ~_attempt_archived(), _recheck_access(),
            FillJobRow.save_evidence["held_form_token"].as_string().is_(None), or_(pending, automatic),
        ).order_by(case((pending, 0), else_=1), FillJobRow.queued_at, FillJobRow.id)
            .with_for_update(skip_locked=True))
        for row in rows:
            job = _job(row)
            if job.rechecking:
                return row
            if job.may_recheck and job.save_evidence is not None:
                _start_recheck(row, job.save_evidence, manual=False)
                return row
        return None

    @staticmethod
    def _claim(job: FillJob, worker_id: str):
        return (*_identity(job.owner_id, job.draft_id, job.version, job.mode), FillJobRow.worker_id == worker_id,
                FillJobRow.attempt == job.attempt, FillJobRow.claim_token == job.claim_token,
                FillJobRow.lease_until > utcnow(), _pending_recheck() if job.rechecking else ~_pending_recheck())

    async def renew(self, job: FillJob, worker_id: str) -> bool:
        async with self.sessions.begin() as session:
            query = update(FillJobRow).where(*self._claim(job, worker_id), FillJobRow.state.in_(_ACTIVE))
            if job.rechecking:
                query = query.where(~_attempt_archived(), _recheck_access())
            result = await session.execute(query.values(lease_until=utcnow() + timedelta(seconds=LEASE_SECONDS)))
            return result.rowcount == 1

    async def begin(self, job: FillJob, worker_id: str, *, prepared_plan: dict | None = None) -> bool:
        if job.rechecking:
            return await self._begin_recheck(job, worker_id, prepared_plan)
        from zakaz.fill_preflight import require_current_job_oils

        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            try:
                draft = await _target(session, job.owner_id, job.draft_id, job.version)
                row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                    FillJobRow.state == "preparing").with_for_update())
                if row is None:
                    return False
                job = _job(row)
                source = draft.source_draft()
                plan = _bind_route(source, job, prepared_plan)
                await _require_current_mileage(session, source)
                if ((draft.content.get("photo_plate_match") or draft.content.get("photo_header_first"))
                        and not await photo_plate_still_current(session, source)):
                    raise ConflictError("Данные машины изменились после восстановления госномера. Сверьте госномер и VIN.")
                if job.mode == "test_save":
                    if not draft.test_save_eligible or draft.reviewed_version != job.version:
                        raise ConflictError("Версия черновика не проверена.")
                    if job.held_form_token:
                        if await _held_reservation(session, job) is None:
                            raise ConflictError("Связь с ожидающей формой 1С не подтверждена.")
                    elif await _available_save_key(session, draft.id) is None:
                        duplicate = await _known_duplicate_detail(session, draft, job.owner_id)
                        if duplicate:
                            await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                                FillJobRow.state == "preparing").values(**_UNCLAIM, state="duplicate",
                                updated_at=utcnow(), detail=duplicate, pending_notice=True))
                            return False
                        raise ConflictError(_DUPLICATE)
                await require_current_job_oils(session, source, replace(job, prepared_plan=plan), self.catalog_path)
                await _require_work_substitutions(session, source, job, plan)
            except (PermissionDenied, ConflictError, OneCReadError) as error:
                if job.held_form_token:
                    # The dispatcher finalizes the correction and makes the old reservation reconcilable.
                    raise OneCReadError(str(error)) from error
                await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                    FillJobRow.state == "preparing").values(**_UNCLAIM, state="failed", updated_at=utcnow(),
                    detail=f"Заполнение отменено. {error}", pending_notice=True))
                return False
            values = {"prepared_plan": plan} if plan != row.prepared_plan else {}
            result = await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "preparing").values(state="running", updated_at=utcnow(), **values))
            return result.rowcount == 1

    async def _begin_recheck(self, job: FillJob, worker_id: str, prepared_plan: dict | None) -> bool:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            try:
                await _require_recheck_access(session, job)
            except (PermissionDenied, ConflictError):
                await self._interrupt(session, *self._claim(job, worker_id), FillJobRow.state == "preparing",
                                      recheck_notify=False)
                return False
            row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "preparing", ~_attempt_archived()).with_for_update())
            if row is None:
                return False
            if not _matches_operation_plan(row.prepared_plan, prepared_plan):
                raise OneCReadError(_ROUTE_CHANGED)
            result = await session.execute(update(FillJobRow).where(
                *self._claim(job, worker_id), FillJobRow.state == "preparing", ~_attempt_archived(),
            ).values(state="running", updated_at=utcnow()))
            return result.rowcount == 1

    async def authorize_save(self, job: FillJob, worker_id: str, *, prepared_plan: dict | None = None,
                             evidence: SaveEvidence | None = None) -> bool:
        """Durably consume the only permission to click Записать, before returning True."""
        if job.rechecking or job.mode != "test_save" or (evidence is not None and (evidence.planned_mileage is None
                or evidence.before_click_mileage != evidence.planned_mileage)):
            return False
        if evidence is not None and evidence.before_click_status is not None and not is_completed_status(
            evidence.before_click_status,
        ):
            return False
        from zakaz.fill_preflight import require_current_job_oils

        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            try:
                draft = await _target(session, job.owner_id, job.draft_id, job.version)
            except (PermissionDenied, ConflictError):
                return False
            row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "running", FillJobRow.save_key.is_(None)).with_for_update())
            if row is None or not _matches_operation_plan(row.prepared_plan, prepared_plan):
                return False
            job = _job(row)
            if job.held_form_token:
                previous_date = job.save_evidence.before_click_document_date
                if (evidence is None or (previous_date and evidence.before_click_document_date != previous_date)
                        or evidence.planned_mileage != job.save_evidence.planned_mileage):
                    return False
            plan = row.prepared_plan if row.prepared_plan is not None else prepared_plan
            if not draft.test_save_eligible or draft.reviewed_version != job.version:
                return False
            source = draft.source_draft()
            if ((draft.content.get("photo_plate_match") or draft.content.get("photo_header_first"))
                    and not await photo_plate_still_current(session, source)):
                return False
            try:
                await _require_current_mileage(session, source)
                await require_current_job_oils(session, source, job, self.catalog_path)
                await _require_work_substitutions(session, source, job, plan)
            except (ConflictError, OneCReadError):
                return False
            reservation = None
            if job.held_form_token:
                reservation = await _held_reservation(session, job)
                if reservation is None:
                    return False
                key = reservation.save_key
                # The key remains on the original refused job until the exact continuation is permitted.
                # No other transaction can observe a gap in the reservation.
                reservation.save_key = None
                await session.flush()
            else:
                key = await _available_save_key(session, draft.id)
                if key is None:
                    return False
            values = {"prepared_plan": plan} if row.prepared_plan is None and plan is not None else {}
            if evidence is not None:
                if job.held_form_token:
                    evidence = replace(evidence, held_form_token=job.held_form_token)
                evidence = _preserve_mileage_correction(evidence, job.save_evidence)
                values["save_evidence"] = asdict(evidence)
            result = await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "running", FillJobRow.save_key.is_(None)).values(
                    save_key=key, updated_at=utcnow(), **values))
            if reservation is not None:
                if result.rowcount != 1:
                    reservation.save_key = key
                else:
                    await session.execute(update(PhotoSaveIdentity).where(
                        PhotoSaveIdentity.job_id == reservation.id,
                    ).values(job_id=job.row_id))
            if result.rowcount == 1:
                await _record_photo_reservation(session, job.row_id, draft)
            return result.rowcount == 1

    async def authorize_repair(self, job: FillJob, worker_id: str, evidence: SaveEvidence, *,
                               prepared_plan: dict | None = None) -> bool:
        """Consume the repair permission for this saved document, before invoking its save command."""
        if not job.rechecking or not _valid_number(job.saved_number) or evidence.candidate_number != job.saved_number:
            return False
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            try:
                await _require_recheck_access(session, job)
            except (PermissionDenied, ConflictError):
                return False
            row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "running", FillJobRow.save_key.is_not(None), ~_attempt_archived(),
                FillJobRow.saved_number == job.saved_number).with_for_update())
            if row is None or not _matches_operation_plan(row.prepared_plan, prepared_plan):
                return False
            known = SaveEvidence(**row.save_evidence)
            planned = ((row.prepared_plan or {}).get("header") or {}).get("mileage")
            if (not known.recheck_manual or known.repair_started or not known.document_date
                    or evidence.document_date != known.document_date
                    or planned is None or not planned == known.planned_mileage == evidence.planned_mileage):
                return False
            row.save_evidence = asdict(replace(known, repair_started=True))
            row.updated_at = utcnow()
            return True

    async def record_save_evidence(self, job: FillJob, worker_id: str, evidence: SaveEvidence,
                                   saved_number: str | None, *, prepared_plan: dict | None = None) -> bool:
        if job.rechecking or job.mode != "test_save":
            return False
        if saved_number is None:
            closing, closed = evidence.closing_order_number, evidence.closed_order_number
            if bool(closing) == bool(closed) or not re.fullmatch(r"[0-9]{11}", closing or closed or ""):
                return False
            stored = FillJobRow.save_evidence
            expected = (stored["closing_order_number"].as_string() == closed if closed
                        else stored["closing_order_number"].as_string().is_(None))
            conditions = (FillJobRow.save_key.is_(None), FillJobRow.saved_number.is_(None), expected,
                          stored["closed_order_number"].as_string().is_(None))
        elif _valid_number(saved_number) and evidence.document_date:
            conditions = (FillJobRow.save_key.is_not(None),
                          or_(FillJobRow.saved_number.is_(None), FillJobRow.saved_number == saved_number))
        else:
            return False
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            if saved_number is None and evidence.closing_order_number:
                try:
                    draft = await _target(session, job.owner_id, job.draft_id, job.version)
                except (PermissionDenied, ConflictError):
                    return False
                if not draft.test_save_eligible or draft.reviewed_version != job.version:
                    return False
                base, _ = _route_key(prepared_plan or job.prepared_plan)
                previous_base = FillJobRow.prepared_plan["target_base"].as_string()
                earlier = select(FillJobRow.id).where(
                    or_(previous_base == base, previous_base.is_(None)) if base == "Alpha"
                    else previous_base == base,
                    FillJobRow.save_evidence["closing_order_number"].as_string() == evidence.closing_order_number,
                ).exists()
                if await session.scalar(select(earlier)):
                    # The same document can block another worker only inside its own base.
                    # A lost response must not authorize another click on that document.
                    return False
            row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "running", *conditions).with_for_update())
            if row is None or not _matches_operation_plan(row.prepared_plan, prepared_plan):
                return False
            evidence = _preserve_mileage_correction(evidence, job.save_evidence)
            result = await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state == "running", *conditions,
            ).values(saved_number=saved_number, save_evidence=asdict(evidence), updated_at=utcnow()))
            return result.rowcount == 1

    async def finish(self, job: FillJob, worker_id: str, state: str, detail: str, *,
                     saved_number: str | None = None, evidence: SaveEvidence | None = None,
                     prepared_plan: dict | None = None) -> bool:
        if job.rechecking:
            return await self._finish_recheck(job, worker_id, state, detail, saved_number, evidence)
        not_sent = state == "not_sent" and job.mode == "test_save"
        mileage_rejected = state == "mileage_rejected" and job.mode == "test_save"
        held_before_click = state == "mileage_held_before_click" and job.mode == "test_save"
        states = ("done", "failed", "uncertain", "queued")
        if job.mode == "test_save":
            states += ("discrepancy",)
        if not (not_sent or mileage_rejected or held_before_click) and state not in states:
            raise ValueError("Некорректное состояние очереди")
        previous = (("running",) if not_sent or mileage_rejected or held_before_click
                    or state in {"done", "uncertain", "discrepancy"} else _ACTIVE)
        values = {}
        reservation = None
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            if job.mode == "test_save":
                row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                    FillJobRow.state.in_(previous)).with_for_update())
                if row is None:
                    return False
                if prepared_plan is not None and not _matches_operation_plan(row.prepared_plan, prepared_plan):
                    return False
                known = SaveEvidence(**row.save_evidence) if row.save_evidence else None
                if evidence is not None and known is not None:
                    closed = evidence.closed_order_number or known.closed_order_number
                    closing = None if closed else evidence.closing_order_number or known.closing_order_number
                    evidence = replace(evidence, closing_order_number=closing, closed_order_number=closed,
                                       closing_order_date=known.closing_order_date if closing else None,
                                       closing_order_certificate=known.closing_order_certificate if closing else None,
                                       closing_order_model=known.closing_order_model if closing else None,
                                       closed_order_verified_only=evidence.closed_order_verified_only
                                       or known.closed_order_verified_only)
                if evidence is not None:
                    evidence = _preserve_mileage_correction(evidence, job.save_evidence)
                if held_before_click:
                    payload = row.prepared_plan if row.prepared_plan is not None else prepared_plan
                    plan_mileage = ((payload or {}).get("header") or {}).get("mileage")
                    held_before_click = bool(
                        not (row.save_key or row.saved_number or saved_number) and evidence
                        and evidence.held_form_token and evidence.mileage_rejected
                        and evidence.planned_mileage == plan_mileage and isinstance(plan_mileage, int)
                        and isinstance(evidence.one_c_mileage, int) and 0 < evidence.one_c_mileage != plan_mileage
                        and not (evidence.document_date or evidence.candidate_number or evidence.closing_order_number)
                    )
                    if held_before_click:
                        if job.held_form_token:
                            reservation = await _held_reservation(session, job)
                            key = reservation.save_key if reservation is not None else None
                        else:
                            key = await _available_save_key(session, job.draft_id)
                        held_before_click = key is not None
                    if held_before_click:
                        if reservation is not None:
                            reservation.save_key = None
                            await session.flush()
                        previous_date = job.save_evidence.before_click_document_date if job.save_evidence else None
                        evidence = replace(evidence, before_click_document_date=evidence.before_click_document_date
                                           or previous_date)
                        values.update(save_key=key, save_evidence=asdict(evidence), prepared_plan=payload)
                    else:
                        detail, evidence = _HELD_FORM_LOST, None
                    state = "failed"
                if evidence is not None and not (mileage_rejected or held_before_click) and state in {"failed", "not_sent"}:
                    evidence = replace(evidence, held_form_token=job.held_form_token)
                if (job.held_form_token and not row.save_key and not held_before_click
                        and state in {"failed", "uncertain", "not_sent"}):
                    reservation = await _held_reservation(session, job)
                    if reservation is not None:
                        values["save_key"] = reservation.save_key
                        reservation.save_key = None
                        await session.flush()
                        state = "uncertain"
                        if evidence is None or evidence.issue != HELD_MILEAGE_WAIT_EXPIRED:
                            detail = _HELD_FORM_LOST
                        evidence = evidence or known
                        not_sent = False
                if mileage_rejected:
                    # The native refusal applies only to the same still-owned, permitted click.
                    # If evidence or identity contradicts it, keep the irreversible-write lock.
                    plan_mileage = ((row.prepared_plan or {}).get("header") or {}).get("mileage")
                    mileage_rejected = bool(row.save_key and not (row.saved_number or saved_number)
                        and evidence is not None and known is not None
                        and _confirmed_mileage_rejection(evidence, known, plan_mileage))
                    if not mileage_rejected:
                        state = "uncertain"
                        detail = (_CHECK_SAVE if row.save_key or row.saved_number else
                                  "1С не подтвердила отказ по пробегу.")
                        saved_number, evidence = None, None
                if held_before_click:
                    pass  # The same editor is retained; the reserved key is not permission for another click.
                elif mileage_rejected:
                    values.update(save_key=row.save_key if evidence.held_form_token else None,
                                  save_evidence=asdict(evidence))
                    state = "failed"
                elif not_sent and not row.saved_number:
                    # Only the still-owning browser call can attest it never invoked click().
                    # A lost worker or a crash after permission keeps the key permanently.
                    if job.held_form_token:
                        state, detail = "uncertain", _HELD_FORM_LOST
                    else:
                        row.save_key, state = None, "failed"
                    saved_number = None
                    if _route_key(row.prepared_plan) == _LEGACY_ROUTE and job.prepared_plan is None:
                        row.prepared_plan = None
                    if evidence is not None:
                        row.save_evidence = asdict(evidence)
                elif row.save_key is not None or row.saved_number is not None or reservation is not None:
                    if row.saved_number and (saved_number != row.saved_number or evidence is None):
                        # A timeout, late error or conflicting response cannot erase a known identity.
                        saved_number = row.saved_number
                        evidence = SaveEvidence(**row.save_evidence) if row.save_evidence is not None else None
                        state = "uncertain"
                    elif not _valid_number(saved_number) or (evidence is not None and not evidence.document_date):
                        saved_number = None
                    if saved_number and evidence and evidence.mileage_discrepancy and evidence.issue not in UNCONFIRMED_FIELDS:
                        state, detail = "discrepancy", _SAVE_DISCREPANCY
                    elif (state != "done" or saved_number is None or (evidence is not None and evidence.issue)
                          or (evidence is not None and evidence.before_click_status is not None
                              and not evidence.saved_status_confirmed)):
                        state, detail = "uncertain", detail if state == "uncertain" and detail else _CHECK_SAVE
                    if evidence is not None:
                        values["save_evidence"] = asdict(evidence)
                elif state in ("uncertain", "done", "discrepancy"):
                    detail = ("Запись отклонена: разрешение на команду «Записать» не выдавалось."
                              if state == "done" else f"Команда записи не выдавалась. {detail}")
                    state, saved_number = "failed", None
                elif evidence is not None and state == "failed":
                    values["save_evidence"] = asdict(evidence)
                    if row.prepared_plan is None and prepared_plan is not None and evidence.mileage_rejected:
                        values["prepared_plan"] = prepared_plan
            if job.mode != "test_save" or state not in ("done", "uncertain", "discrepancy"):
                saved_number = None
            result = await session.execute(update(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state.in_(previous)).values(**_UNCLAIM, state=state, detail=detail, saved_number=saved_number,
                                                       pending_notice=state in _TERMINAL, updated_at=utcnow(), **values)
                .execution_options(synchronize_session=False))
            if reservation is not None:
                if result.rowcount == 1:
                    await session.execute(update(PhotoSaveIdentity).where(
                        PhotoSaveIdentity.job_id == reservation.id,
                    ).values(job_id=job.row_id))
                else:
                    reservation.save_key = values["save_key"]
            elif held_before_click and result.rowcount == 1:
                await _record_photo_reservation(session, job.row_id, await session.get(DraftRow, job.draft_id))
            if mileage_rejected and result.rowcount == 1:
                await self._resume_automatic_mileage(session, row, evidence)
            return result.rowcount == 1

    async def _finish_recheck(self, job: FillJob, worker_id: str, state: str, detail: str,
                              saved_number: str | None, evidence: SaveEvidence | None) -> bool:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            try:
                await _require_recheck_access(session, job)
            except (PermissionDenied, ConflictError):
                await self._interrupt(session, *self._claim(job, worker_id), recheck_notify=False)
                return False
            row = await session.scalar(select(FillJobRow).where(*self._claim(job, worker_id),
                FillJobRow.state.in_(_ACTIVE), FillJobRow.save_key.is_not(None), ~_attempt_archived(),
            ).with_for_update())
            if row is None:
                return False
            known = SaveEvidence(**row.save_evidence)
            if state == "queued" and not known.repair_started:
                row.browser_slot = row.worker_id = row.claim_token = row.lease_until = None
                row.state, row.detail, row.updated_at = "queued", detail, utcnow()
                return True
            planned = ((row.prepared_plan or {}).get("header") or {}).get("mileage")
            confirmed = False
            if (row.state == "running" and evidence is not None and _valid_number(saved_number)
                    and evidence.document_date and planned is not None
                    and evidence.planned_mileage == planned and known.planned_mileage in (None, planned)):
                if row.saved_number:
                    confirmed = saved_number == row.saved_number and evidence.document_date == known.document_date
                else:
                    expected_date = _exact_recheck_date(known.before_click_document_date)
                    confirmed = (expected_date is not None and _exact_recheck_date(evidence.document_date) == expected_date
                                 and known.candidate_number in (None, saved_number))
                if confirmed:
                    row.saved_number = saved_number
                    known = replace(known, document_date=evidence.document_date, planned_mileage=planned,
                                    readback_mileage=evidence.readback_mileage, readback_status=evidence.readback_status,
                                    issue=evidence.issue, failure_stage=evidence.failure_stage,
                                    window_step=evidence.window_step, window_text=evidence.window_text)
            elif evidence is not None and evidence.issue and not saved_number:
                # Failure without a verified document can add a reason but cannot replace its identity or fields.
                known = replace(known, issue=evidence.issue, failure_stage=evidence.failure_stage or known.failure_stage,
                                window_step=evidence.window_step or known.window_step,
                                window_text=evidence.window_text or known.window_text)
            verified = (state == "done" and confirmed and not known.issue
                        and known.readback_mileage == planned and is_completed_status(known.readback_status))
            if state == "done" and not verified:
                detail = "Повторная сверка не подтвердила номер, пробег или статус сохранённого заказа."
            _settle_recheck(row, known, "done" if verified else _unresolved_recheck_state(known),
                            detail or _CHECK_SAVE, notify=True)
            return True

    @staticmethod
    async def _interrupt(session: AsyncSession, *conditions, recheck_notify: bool = True) -> None:
        rechecks = await session.execute(select(FillJobRow, _recheck_access() & ~_attempt_archived()).where(
            *conditions, FillJobRow.state.in_(_ACTIVE), _pending_recheck(), FillJobRow.save_key.is_not(None),
        ).with_for_update())
        for row, has_access in rechecks:
            evidence = SaveEvidence(**row.save_evidence)
            notify = recheck_notify and has_access
            detail = _RECHECK_INTERRUPTED if notify else row.detail
            _settle_recheck(row, evidence, _unresolved_recheck_state(evidence), detail, notify=notify)
        after_permit = _write_protected()
        closing = FillJobRow.save_evidence["closing_order_number"].as_string().is_not(None) & ~after_permit
        mileage = func.coalesce(FillJobRow.save_evidence["readback_mileage"].as_integer(),
                                FillJobRow.save_evidence["response_mileage"].as_integer())
        issue = FillJobRow.save_evidence["issue"].as_string()
        discrepancy = ((FillJobRow.saved_number.is_not(None)) & (after_permit)
                       & FillJobRow.save_evidence["document_date"].as_string().is_not(None)
                       & (mileage != FillJobRow.save_evidence["planned_mileage"].as_integer())
                       & or_(issue.is_(None), issue.not_in(UNCONFIRMED_FIELDS)))
        interrupted = or_(after_permit, (FillJobRow.state == "running") & (FillJobRow.mode == "preview"))
        eligible = or_(FillJobRow.state.in_(_ACTIVE), (FillJobRow.state == "queued") & after_permit)
        await session.execute(update(FillJobRow).where(*conditions, eligible, ~_pending_recheck()).values(
            **_UNCLAIM, state=case((discrepancy, "discrepancy"), (interrupted, "uncertain"),
                                  (closing, "failed"), else_="queued"),
            detail=case((discrepancy, _SAVE_DISCREPANCY), (after_permit, _CHECK_SAVE),
                        (interrupted, INTERRUPTED), (closing, "Запись нового заказ-наряда не начиналась."),
                        else_=FillJobRow.detail),
            pending_notice=case((or_(interrupted, closing), True), else_=False), updated_at=utcnow(),
        ))

    async def release(self, worker_id: str) -> None:
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            await self._interrupt(session, FillJobRow.worker_id == worker_id)

    async def pdf_callback_job(self, owner_id: int, row_id: int, version: int, attempt: int) -> FillJob | None:
        async with self.sessions() as session:
            row = await session.scalar(_queue_items(owner_id).where(
                FillJobRow.id == row_id, FillJobRow.version == version, FillJobRow.attempt == attempt,
                FillJobRow.mode == "test_save",
            ))
            return _job(row) if row is not None else None

    async def notice_pending(self, job: FillJob) -> bool:
        async with self.sessions() as session:
            query = _queue_items(job.owner_id).where(
                FillJobRow.id == job.row_id, FillJobRow.version == job.version,
                FillJobRow.attempt == job.attempt, FillJobRow.state == job.state,
                _recheck_count() == (job.save_evidence.recheck_count if job.save_evidence else 0),
                FillJobRow.pending_notice.is_(True),
            )
            if job.pdf_receipt:
                query = query.where(FillJobRow.saved_number == job.saved_number)
            return bool(await session.scalar(select(query.exists())))

    async def pdf_notice_pending(self, job: FillJob) -> bool:
        return job.pdf_receipt and await self.notice_pending(job)

    async def pending_notices(self, limit: int = 10, *, after_id: int = 0,
                              saved: bool | None = None, photo_receipts: bool = False) -> list[FillJob]:
        async with self.sessions() as session:
            query = _jobs_in_unarchived_batches().where(FillJobRow.pending_notice.is_(True),
                                                       FillJobRow.id > after_id)
            if photo_receipts:
                query = query.where(DraftRow.state == PHOTO_ALREADY_SAVED,
                                    Batch.state != "paused_access_revoked")
            else:
                query = query.where(DraftRow.state != PHOTO_ALREADY_SAVED)
            if saved is not None:
                saved_order = ((FillJobRow.mode == "test_save") & (FillJobRow.state == "done")
                               & FillJobRow.save_key.is_not(None) & FillJobRow.saved_number.is_not(None)
                               & FillJobRow.prepared_plan.is_not(None))
                query = query.where(saved_order if saved else ~saved_order)
                if saved:
                    query = query.join(FillStatusMessage, (FillStatusMessage.job_id == FillJobRow.id)
                                       & (FillStatusMessage.owner_id == FillJobRow.owner_id))
            rows = await session.scalars(query.order_by(FillJobRow.id).limit(limit))
            return [_job(row) for row in rows]

    async def notified(self, job: FillJob) -> bool:
        async with self.sessions.begin() as session:
            result = await session.execute(update(FillJobRow).where(*_identity(job.owner_id, job.draft_id, job.version,
                job.mode),
                _recheck_count() == (job.save_evidence.recheck_count if job.save_evidence else 0),
                FillJobRow.attempt == job.attempt, FillJobRow.state == job.state, FillJobRow.pending_notice.is_(True))
                .values(pending_notice=False))
            return result.rowcount == 1
