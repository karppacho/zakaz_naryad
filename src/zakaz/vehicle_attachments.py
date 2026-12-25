"""Archive originals from vehicle file cards independently of posted 1C orders."""

import hashlib
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Literal

from sqlalchemy import (
    Date,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    delete,
    exists,
    select,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Mapped, aliased, mapped_column
from sqlalchemy.types import TypeDecorator

from zakaz.one_c_search import validated_plate
from zakaz.storage import CURRENT_FLEET_CATALOGUE, Base, CurrentFleetVehicleRow, ServiceMeta

ParseStatus = Literal["parsed", "partial", "unreadable"]
LineKind = Literal["work", "material"]


@dataclass(frozen=True)
class AttachmentLine:
    kind: LineKind
    name: str
    quantity: Decimal | None = None
    unit: str | None = None
    price: Decimal | None = None
    amount: Decimal | None = None
    article: str | None = None
    section: str | None = None


@dataclass(frozen=True)
class AttachmentParse:
    status: ParseStatus
    lines: tuple[AttachmentLine, ...] = ()
    order_number: str | None = None
    order_date: date | None = None
    total: Decimal | None = None
    detail: str | None = None


@dataclass(frozen=True)
class AttachmentInfo:
    vehicle_code: str
    source_id: str
    filename: str
    registration: str | None
    media_type: str | None
    sha256: str
    size_bytes: int
    revision: int
    imported_at: datetime
    parse_status: ParseStatus | None
    order_number: str | None
    order_date: date | None
    total: Decimal | None


@dataclass(frozen=True)
class SavedAttachment(AttachmentInfo):
    content: bytes
    parsed: AttachmentParse | None


@dataclass(frozen=True)
class AttachmentMatch(AttachmentInfo):
    line: AttachmentLine


class _ExactDecimal(TypeDecorator):
    # SQLite's NUMERIC affinity converts high-precision values to binary floats.
    # A canonical representation also makes exact amount filters portable.
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("Сумма и количество должны быть конечными числами")
        if not number:
            return "0"
        value = format(number, "f")
        return value.rstrip("0").rstrip(".") if "." in value else value

    def process_result_value(self, value, dialect):
        return Decimal(value) if value is not None else None


class AttachmentBlobRow(Base):
    __tablename__ = "vehicle_attachment_blobs"
    sha256: Mapped[str] = mapped_column(String(64), primary_key=True)
    size_bytes: Mapped[int] = mapped_column(Integer)
    content: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    parse_status: Mapped[str | None] = mapped_column(String(15))
    order_number: Mapped[str | None] = mapped_column(Text)
    order_date: Mapped[date | None] = mapped_column(Date)
    total: Mapped[Decimal | None] = mapped_column(_ExactDecimal())
    detail: Mapped[str | None] = mapped_column(Text)


class AttachmentRow(Base):
    __tablename__ = "vehicle_order_attachments"
    # The fleet cache is replaced wholesale. Its native vehicle code remains
    # useful even after a vehicle disappears from the current catalogue.
    vehicle_code: Mapped[str] = mapped_column(String(100), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(512), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(ForeignKey("vehicle_attachment_blobs.sha256"), index=True)
    filename: Mapped[str] = mapped_column(Text)
    registration: Mapped[str | None] = mapped_column(Text)
    plate: Mapped[str | None] = mapped_column(String(9), index=True)
    media_type: Mapped[str | None] = mapped_column(Text)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AttachmentLineRow(Base):
    __tablename__ = "vehicle_attachment_lines"
    sha256: Mapped[str] = mapped_column(ForeignKey("vehicle_attachment_blobs.sha256"), primary_key=True)
    ordinal: Mapped[int] = mapped_column(Integer, primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(Text)
    quantity: Mapped[Decimal | None] = mapped_column(_ExactDecimal())
    unit: Mapped[str | None] = mapped_column(Text)
    price: Mapped[Decimal | None] = mapped_column(_ExactDecimal())
    amount: Mapped[Decimal | None] = mapped_column(_ExactDecimal())
    article: Mapped[str | None] = mapped_column(Text)
    section: Mapped[str | None] = mapped_column(Text)
    search_text: Mapped[str] = mapped_column(Text)


def _line(row):
    return AttachmentLine(row.kind, row.name, row.quantity, row.unit, row.price, row.amount, row.article, row.section)


def _info(row, blob):
    # SQLite returns a naive value even for DateTime(timezone=True); writes are UTC.
    imported_at = row.imported_at if row.imported_at.tzinfo is not None else row.imported_at.replace(tzinfo=UTC)
    return dict(vehicle_code=row.vehicle_code, source_id=row.source_id, revision=row.revision, filename=row.filename,
                registration=row.registration, media_type=row.media_type, sha256=blob.sha256, size_bytes=blob.size_bytes,
                imported_at=imported_at, parse_status=blob.parse_status, order_number=blob.order_number,
                order_date=blob.order_date, total=blob.total)


def _search_text(value):
    return " ".join(value.casefold().split())


def _current():
    newer = aliased(AttachmentRow)
    return ~exists().where(newer.vehicle_code == AttachmentRow.vehicle_code,
                           newer.source_id == AttachmentRow.source_id, newer.revision > AttachmentRow.revision)


async def _parse(session, blob):
    if blob.parse_status is None:
        return None
    rows = await session.scalars(select(AttachmentLineRow).where(AttachmentLineRow.sha256 == blob.sha256)
                                 .order_by(AttachmentLineRow.ordinal))
    return AttachmentParse(blob.parse_status, tuple(_line(row) for row in rows),
                           blob.order_number, blob.order_date, blob.total, blob.detail)


async def _begin_read(session):
    # sqlite3 legacy transaction mode starts no snapshot on SELECT. The header
    # and subsequent line query must observe the same committed parser output.
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(sql_text("BEGIN"))


async def _replace_parse(session, blob, parsed):
    if parsed == await _parse(session, blob):
        return False
    if parsed.status not in ("parsed", "partial", "unreadable"):
        raise ValueError("Неизвестное состояние разбора")
    blob.parse_status, blob.order_number, blob.order_date = parsed.status, parsed.order_number, parsed.order_date
    blob.total, blob.detail = parsed.total, parsed.detail
    await session.execute(delete(AttachmentLineRow).where(AttachmentLineRow.sha256 == blob.sha256))
    for index, line in enumerate(parsed.lines):
        if line.kind not in ("work", "material") or not line.name.strip():
            raise ValueError("Строка заказа должна содержать вид и название")
        session.add(AttachmentLineRow(sha256=blob.sha256, ordinal=index, kind=line.kind, name=line.name,
                                      quantity=line.quantity, unit=line.unit, price=line.price, amount=line.amount,
                                      article=line.article, section=line.section,
                                      search_text=_search_text(f"{line.name} {line.article or ''}")))
    return True


class VehicleAttachmentStore:
    def __init__(self, sessions: async_sessionmaker):
        self.sessions = sessions

    async def put(self, *, vehicle_code: str, source_id: str, filename: str, content: bytes,
                  media_type: str | None = None, registration: str | None = None,
                  parsed: AttachmentParse | None = None) -> Literal["added", "updated", "unchanged"]:
        if (not vehicle_code.strip() or len(vehicle_code) > 100 or not source_id.strip() or len(source_id) > 512
                or not filename.strip() or not isinstance(content, bytes)):
            raise ValueError("Для архива нужны код машины, идентификатор вложения, имя и содержимое файла")
        digest = hashlib.sha256(content).hexdigest()
        async with self.sessions.begin() as session:
            postgres = session.get_bind().dialect.name == "postgresql"
            if postgres:
                # Serialize revisions even before there is a first row to lock.
                key = f"zakaz.attachment\0{vehicle_code}\0{source_id}".encode()
                lock = int.from_bytes(hashlib.sha256(key).digest()[:8], signed=True)
                await session.execute(sql_text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock})
            else:
                await session.execute(sql_text("BEGIN IMMEDIATE"))

            blob = await session.get(AttachmentBlobRow, digest, with_for_update=True)
            if blob is None:
                insert = pg_insert if postgres else sqlite_insert
                await session.execute(insert(AttachmentBlobRow).values(sha256=digest, size_bytes=len(content),
                                      content=content).on_conflict_do_nothing(index_elements=["sha256"]))
                blob = await session.get(AttachmentBlobRow, digest, with_for_update=True)
            changed_parse = await _replace_parse(session, blob, parsed) if parsed is not None else False
            previous = await session.scalar(select(AttachmentRow).where(AttachmentRow.vehicle_code == vehicle_code,
                AttachmentRow.source_id == source_id).order_by(AttachmentRow.revision.desc()).limit(1))
            if registration is None:
                registration = await session.scalar(
                    select(CurrentFleetVehicleRow.registration)
                    .join(ServiceMeta, ServiceMeta.key == CURRENT_FLEET_CATALOGUE)
                    .where(CurrentFleetVehicleRow.code == "".join(vehicle_code.split()))
                )
                if registration is None and previous:
                    registration = previous.registration
            if media_type is None and previous and previous.sha256 == digest:
                media_type = previous.media_type
            if (previous and previous.sha256 == digest and previous.filename == filename
                    and previous.registration == registration and previous.media_type == media_type):
                return "updated" if changed_parse else "unchanged"
            session.add(AttachmentRow(vehicle_code=vehicle_code, source_id=source_id,
                                      revision=previous.revision + 1 if previous else 1, sha256=digest,
                                      filename=filename, registration=registration, plate=validated_plate(registration or ""),
                                      media_type=media_type, imported_at=datetime.now(UTC)))
            return "updated" if previous else "added"

    async def parsed_for_hash(self, sha256: str) -> AttachmentParse | None:
        async with self.sessions.begin() as session:
            await _begin_read(session)
            blob = await session.get(AttachmentBlobRow, sha256, with_for_update={"read": True})
            return await _parse(session, blob) if blob is not None else None

    async def get(self, vehicle_code: str, source_id: str, *, revision: int | None = None) -> SavedAttachment | None:
        async with self.sessions.begin() as session:
            await _begin_read(session)
            query = select(AttachmentRow, AttachmentBlobRow, AttachmentBlobRow.content).join(AttachmentBlobRow).where(
                AttachmentRow.vehicle_code == vehicle_code, AttachmentRow.source_id == source_id)
            if revision is not None:
                query = query.where(AttachmentRow.revision == revision)
            found = (await session.execute(query.order_by(AttachmentRow.revision.desc()).limit(1)
                                           .with_for_update(read=True, of=AttachmentBlobRow))).first()
            if found is None:
                return None
            row, blob, content = found
            return SavedAttachment(**_info(row, blob), content=content, parsed=await _parse(session, blob))

    async def list_for_vehicle(self, vehicle_code: str) -> list[AttachmentInfo]:
        async with self.sessions() as session:
            rows = await session.execute(select(AttachmentRow, AttachmentBlobRow).join(AttachmentBlobRow)
                .where(AttachmentRow.vehicle_code == vehicle_code, _current()).order_by(AttachmentRow.source_id))
            return [AttachmentInfo(**_info(row, blob)) for row, blob in rows]

    async def search(self, query: str = "", *, vehicle_code: str | None = None, registration: str | None = None,
                     kind: LineKind | None = None, amount: Decimal | None = None, total: Decimal | None = None,
                     limit: int = 100) -> list[AttachmentMatch]:
        if limit <= 0:
            raise ValueError("Лимит результатов должен быть больше нуля")
        statement = select(AttachmentRow, AttachmentBlobRow, AttachmentLineRow).select_from(AttachmentRow).join(
            AttachmentBlobRow).join(AttachmentLineRow).where(_current())
        if query.strip():
            statement = statement.where(AttachmentLineRow.search_text.contains(_search_text(query), autoescape=True))
        if vehicle_code is not None:
            statement = statement.where(AttachmentRow.vehicle_code == vehicle_code)
        if registration is not None:
            plate = validated_plate(registration)
            statement = statement.where(AttachmentRow.plate == plate if plate else AttachmentRow.registration == registration)
        if kind is not None:
            statement = statement.where(AttachmentLineRow.kind == kind)
        if amount is not None:
            statement = statement.where(AttachmentLineRow.amount == amount)
        if total is not None:
            statement = statement.where(AttachmentBlobRow.total == total)
        async with self.sessions() as session:
            rows = await session.execute(statement.order_by(AttachmentRow.vehicle_code, AttachmentRow.source_id,
                                                           AttachmentLineRow.ordinal).limit(limit))
            return [AttachmentMatch(**_info(row, blob), line=_line(line)) for row, blob, line in rows]
