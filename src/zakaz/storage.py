"""Persistent state shared by the Telegram interface and local CLI."""

from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    false,
    select,
    text,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, column_property, mapped_column

from zakaz.domain import Draft


class Base(DeclarativeBase):
    pass


class ServiceMeta(Base):
    __tablename__ = "service_meta"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class MaterialAliasRow(Base):
    __tablename__ = "material_aliases"

    source_article: Mapped[str] = mapped_column(String(80), primary_key=True)
    catalog_code: Mapped[str] = mapped_column(Text)
    catalog_name: Mapped[str] = mapped_column(Text)
    catalog_article: Mapped[str] = mapped_column(Text)
    revision: Mapped[str] = mapped_column(String(36))
    confirmed_by: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"))
    confirmed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class WorkDecisionRow(Base):
    __tablename__ = "work_decisions"

    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"), primary_key=True)
    page_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    work_sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    canonical_name: Mapped[str | None] = mapped_column(Text)
    included: Mapped[bool] = mapped_column(Boolean)
    revision: Mapped[str] = mapped_column(String(36))


class FleetVehicleRow(Base):
    __tablename__ = "fleet_vehicles"

    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    registration: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    plate: Mapped[str | None] = mapped_column(String(9), index=True)


CURRENT_FLEET_CATALOGUE = "fleet.current_catalogue_at"


class CurrentFleetVehicleRow(Base):
    __tablename__ = "current_fleet_vehicles"

    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    registration: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    plate: Mapped[str | None] = mapped_column(String(9), index=True)
    registration_certificate: Mapped[str | None] = mapped_column(String(10))


class OilVehicleRow(Base):
    __tablename__ = "oil_vehicle_cards"

    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    plate: Mapped[str | None] = mapped_column(String(9), index=True)
    registration_certificate: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    gearbox: Mapped[str] = mapped_column(Text)


class OilStandardRow(Base):
    __tablename__ = "oil_model_standards"

    model_key: Mapped[str] = mapped_column(String(240), primary_key=True)
    gearbox: Mapped[str] = mapped_column(String(100), primary_key=True)
    make: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    engine_oil: Mapped[str | None] = mapped_column(Text)
    engine_litres: Mapped[str | None] = mapped_column(String(30))
    gearbox_oil: Mapped[str | None] = mapped_column(Text)
    gearbox_litres: Mapped[str | None] = mapped_column(String(30))
    gearbox_interval_km: Mapped[int | None] = mapped_column(Integer, CheckConstraint("gearbox_interval_km > 0"))


class VehicleOilAnswerRow(Base):
    __tablename__ = "vehicle_oil_answers"

    vehicle_key: Mapped[str] = mapped_column(String(120), primary_key=True)
    kind: Mapped[str] = mapped_column(String(12), primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    litres: Mapped[str] = mapped_column(String(30))
    plate: Mapped[str | None] = mapped_column(String(9), index=True)
    vin: Mapped[str | None] = mapped_column(String(17), index=True)
    card: Mapped[str | None] = mapped_column(String(100), index=True)
    certificate: Mapped[str | None] = mapped_column(Text)
    model_key: Mapped[str | None] = mapped_column(String(240))


class OilPromptRow(Base):
    __tablename__ = "oil_question_prompts"
    __table_args__ = (Index("ix_oil_prompt_volume_reply", "owner_id", "volume_message_id", unique=True),)

    owner_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id", ondelete="CASCADE"))
    version: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(12))
    expected_oil: Mapped[str | None] = mapped_column(String(64))
    oil_selection: Mapped[str | None] = mapped_column(String(8))
    volume_message_id: Mapped[int | None] = mapped_column(BigInteger)


class VehicleHistoryRow(Base):
    __tablename__ = "vehicle_histories"

    plate: Mapped[str] = mapped_column(String(9), primary_key=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FleetOrderRow(Base):
    __tablename__ = "fleet_orders"

    plate: Mapped[str] = mapped_column(String(9), ForeignKey("vehicle_histories.plate"), primary_key=True)
    number: Mapped[str] = mapped_column(String(40), primary_key=True)
    order_date: Mapped[str] = mapped_column(String(28), primary_key=True)
    # Canonical JSON also forms the compare-and-swap condition for a delayed PDF export.
    summary: Mapped[str] = mapped_column(Text)
    vin: Mapped[str | None] = mapped_column(String(17), index=True)
    vin_conflict: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    vehicle_code: Mapped[str | None] = mapped_column(String(100))
    vehicle_match_evidence: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    snapshot: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    pdf: Mapped[bytes | None] = mapped_column(LargeBinary)
    document_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class User(Base):
    __tablename__ = "users"

    telegram_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    role: Mapped[str] = mapped_column(String(20))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Batch(Base):
    __tablename__ = "batches"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"))
    state: Mapped[str] = mapped_column(String(40), default="collecting")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Page(Base):
    __tablename__ = "pages"
    __table_args__ = (UniqueConstraint("batch_id", "sha256", name="uq_page_batch_hash"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("batches.id"), index=True)
    sha256: Mapped[str] = mapped_column(String(64))
    relative_path: Mapped[str] = mapped_column(String(160))
    media_type: Mapped[str] = mapped_column(String(60))
    size_bytes: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(40), default="received")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BatchDeliveryRow(Base):
    __tablename__ = "batch_delivery"

    batch_id: Mapped[str] = mapped_column(ForeignKey("batches.id"), primary_key=True)
    shown_draft_id: Mapped[str | None] = mapped_column(ForeignKey("drafts.id"))
    streaming: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())


class BatchReviewDraft(Base):
    """Orders that passed automatic preparation and need a worker's answer."""

    __tablename__ = "batch_review_drafts"

    batch_id: Mapped[str] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger)


class MaterialQuestionRow(Base):
    """The material options that a worker actually saw, including a pending text reply."""

    __tablename__ = "material_questions"
    __table_args__ = (Index("ix_material_questions_reply", "owner_id", "prompt_id"),)

    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.telegram_id"))
    token: Mapped[str] = mapped_column(String(34), unique=True)
    source_key: Mapped[str] = mapped_column(String(80))
    payload: Mapped[dict] = mapped_column(JSON)
    prompt_id: Mapped[int | None] = mapped_column(BigInteger)


class BatchDeferredDraft(Base):
    __tablename__ = "batch_deferred_drafts"
    __table_args__ = (Index("ix_batch_deferred_draft_button", "draft_id", "message_id", "callback_data"),)

    batch_id: Mapped[str] = mapped_column(ForeignKey("batches.id", ondelete="CASCADE"), primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id", ondelete="CASCADE"), primary_key=True)
    message_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    callback_data: Mapped[str] = mapped_column(String(64), primary_key=True)


class DraftPage(Base):
    __tablename__ = "draft_pages"
    __table_args__ = (UniqueConstraint("page_id", name="uq_draft_page_once"),)

    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id"), primary_key=True)
    page_id: Mapped[str] = mapped_column(String(36), ForeignKey("pages.id"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer)


class DraftPhotoSource(Base):
    __tablename__ = "draft_photo_sources"

    page_id: Mapped[str] = mapped_column(ForeignKey("pages.id"), primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("drafts.id"), index=True)
    document_key: Mapped[str | None] = mapped_column(String(64), index=True)
    signature: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))


class PhotoSaveIdentity(Base):
    __tablename__ = "photo_save_identities"

    job_id: Mapped[int] = mapped_column(ForeignKey("fill_jobs.id"), primary_key=True)
    document_key: Mapped[str] = mapped_column(String(64), index=True)
    identity: Mapped[dict] = mapped_column(JSON)


class PageMessage(Base):
    """The worker's Telegram message that carried a page, so replies can quote the photo."""

    __tablename__ = "page_messages"

    page_id: Mapped[str] = mapped_column(String(36), ForeignKey("pages.id"), primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)


class DraftRow(Base):
    __tablename__ = "drafts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    batch_id: Mapped[str] = mapped_column(String(36), ForeignKey("batches.id"), index=True)
    content: Mapped[dict] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(Integer, default=1)
    state: Mapped[str] = mapped_column(String(40), default="needs_clarification")
    reviewed_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    test_save_eligible: Mapped[bool] = mapped_column(Boolean, server_default=true())
    attachment_media_type: Mapped[str | None] = column_property(
        select(Page.media_type).join(DraftPage, DraftPage.page_id == Page.id)
        .where(DraftPage.draft_id == id, (Page.media_type == "application/pdf") | Page.media_type.like("image/%"))
        .order_by((Page.media_type == "application/pdf").desc()).limit(1)
        .correlate_except(DraftPage, Page).scalar_subquery()
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def source_draft(self) -> Draft:
        return Draft.model_validate(self.content).with_attachment_source(self.attachment_media_type)


class FillStatusMessage(Base):
    __tablename__ = "fill_status_messages"
    __table_args__ = (UniqueConstraint("owner_id", "message_id"),)

    job_id: Mapped[int] = mapped_column(ForeignKey("fill_jobs.id"), primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)


class FillJobRow(Base):
    prepared_plan: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)
    __tablename__ = "fill_jobs"
    __table_args__ = (
        UniqueConstraint("owner_id", "draft_id", "version", "mode", name="uq_fill_job_version_mode"),
        UniqueConstraint("browser_slot", name="uq_fill_job_browser"),
        UniqueConstraint("save_key", name="uq_fill_job_save_key"),
        Index("uq_fill_job_saved_draft", "draft_id", unique=True,
              sqlite_where=text("save_key IS NOT NULL"), postgresql_where=text("save_key IS NOT NULL")),
        Index("ix_fill_jobs_queue", "state", "queued_at", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"))
    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id"))
    version: Mapped[int] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16))
    attempt: Mapped[int] = mapped_column(Integer)
    detail: Mapped[str] = mapped_column(Text)
    pending_notice: Mapped[bool] = mapped_column(Boolean)
    queued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # All active claims use slot 1. Idle jobs have NULL, which is not unique.
    browser_slot: Mapped[int | None] = mapped_column(Integer)
    worker_id: Mapped[str | None] = mapped_column(String(64))
    claim_token: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    mode: Mapped[str] = mapped_column(String(16), server_default="preview")
    save_key: Mapped[str | None] = mapped_column(String(80))
    saved_number: Mapped[str | None] = mapped_column(String(40))
    save_evidence: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class FillRequestRow(Base):
    __tablename__ = "fill_requests"

    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"), primary_key=True)
    draft_id: Mapped[str] = mapped_column(String(36), ForeignKey("drafts.id"), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, primary_key=True)
    request_id: Mapped[str] = mapped_column(String(160), primary_key=True)
    outcome: Mapped[str] = mapped_column(String(16))
    mode: Mapped[str] = mapped_column(String(16), server_default="preview")


class FillQueueArchive(Base):
    __tablename__ = "fill_queue_archive"

    job_id: Mapped[int] = mapped_column(ForeignKey("fill_jobs.id"), primary_key=True)
    attempt: Mapped[int] = mapped_column(Integer, primary_key=True)
    prior_state: Mapped[str] = mapped_column(String(16))
    owner_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.telegram_id"))
    archived_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuditEvent(Base):
    __tablename__ = "audit_events"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_type: Mapped[str] = mapped_column(String(20), default="human")
    action: Mapped[str] = mapped_column(String(80))
    object_type: Mapped[str] = mapped_column(String(40))
    object_id: Mapped[str] = mapped_column(String(36), index=True)
    details: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


from zakaz import order_preflight_models as _order_preflight_models  # noqa: E402, F401
from zakaz import vehicle_attachments as _vehicle_attachments  # noqa: E402, F401


class OneCCatalogRow(Base):
    __tablename__ = "one_c_catalogs"

    kind: Mapped[str] = mapped_column(String(16), primary_key=True)
    origin: Mapped[str] = mapped_column(String(16))
    source_sha256: Mapped[str] = mapped_column(String(64))
    content_sha256: Mapped[str] = mapped_column(String(64))
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    item_count: Mapped[int] = mapped_column(Integer)
    complete: Mapped[bool] = mapped_column(Boolean)


class OneCCatalogItemRow(Base):
    __tablename__ = "one_c_catalog_items"

    kind: Mapped[str] = mapped_column(String(16), ForeignKey("one_c_catalogs.kind"), primary_key=True)
    local_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer)
    name: Mapped[str] = mapped_column(Text)
    code: Mapped[str] = mapped_column(Text)
    article: Mapped[str] = mapped_column(Text)


from zakaz import engine_due_outbox as _engine_due_outbox  # noqa: E402, F401
from zakaz import mileage_fleet as _mileage_fleet  # noqa: E402, F401
from zakaz import mileage_ledger as _mileage_ledger  # noqa: E402, F401
from zakaz import stels_assignment as _stels_assignment  # noqa: E402, F401
from zakaz import stels_observation as _stels_observation  # noqa: E402, F401
