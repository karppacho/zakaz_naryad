"""Send one maintenance digest per Moscow day to the configured Telegram chat."""

import asyncio
import logging
import re
from datetime import UTC, date, datetime, timedelta
from time import monotonic
from typing import Literal
from zoneinfo import ZoneInfo

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.types import BufferedInputFile
from sqlalchemy import delete, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.engine_due import REGISTER_MAX_AGE, EngineAlert, EngineDigest, format_maintenance_message
from zakaz.engine_due_outbox import (
    EngineDueDeliveryRow,
    EngineDueReceiptItemRow,
    EngineDueReceiptRow,
)
from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.fleet_store import _REGISTER, _REGISTER_PARTIAL
from zakaz.storage import ServiceMeta

logger = logging.getLogger(__name__)
_MOSCOW = ZoneInfo("Europe/Moscow")
_REQUEST_TIMEOUT = 90
_PENDING_LIFETIME = timedelta(minutes=5)
_DEFINITE_REJECTIONS = (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramUnauthorizedError,
)

DeliveryStatus = Literal["sent", "empty", "done", "retry", "pending", "uncertain", "rejected", "unavailable"]


def _day(chat_id: int, now: datetime) -> date:
    if type(chat_id) is not int or chat_id == 0 or not -(2**63) <= chat_id < 2**63:
        raise ValueError("Нужен один числовой Telegram chat_id")
    if now.utcoffset() is None:
        raise ValueError("Для сводки ТО нужна дата с часовым поясом")
    return now.astimezone(_MOSCOW).date()


async def daily_done(sessions: async_sessionmaker, chat_id: int, now: datetime) -> bool:
    """Whether the specified recipient can no longer make an attempt for this day."""
    day = _day(chat_id, now)
    async with sessions() as session:
        await _check_migrated_history(session)
        row = await session.get(EngineDueReceiptRow, f"daily/{day.isoformat()}")
        return row is not None and (row.chat_id != chat_id or row.state not in {"retry", "pending"})


def _request_key(day: date, chat_id: int, request_id: str | None) -> str:
    if request_id is None:
        return f"daily/{day.isoformat()}"
    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,72}", request_id):
        raise ValueError("Укажите постоянный идентификатор ручной отправки (1–72 символа).")
    return f"manual/{chat_id}/{request_id}"


async def _check_migrated_history(session: AsyncSession) -> None:
    # create_all() can create empty receipt tables on a 0021 database; only
    # Alembic transfers historical Telegram deliveries. Never send over that gap.
    legacy = EngineDueDeliveryRow
    receipts = EngineDueReceiptRow
    copied = select(receipts.request_key).where(receipts.day == legacy.day, receipts.kind == "daily").exists()
    if await session.scalar(select(legacy.day).where(~copied).limit(1)) is not None:
        raise ValueError("Сначала перенесите журнал отправок миграцией 0022_engine_due_receipts.")


async def _lock_delivery(session: AsyncSession) -> None:
    if session.get_bind().dialect.name == "postgresql":
        # Serialize alert selection across dates as well as across processes on the same day.
        await session.execute(text("SELECT pg_advisory_xact_lock(315, 2)"))
    else:
        await lock_sqlite_writer(session)


def _receipt_service_id(alert: EngineAlert) -> str:
    # Keep old engine receipts readable. Real service IDs start with "1c:",
    # so the gearbox prefix reserves a separate namespace without a migration.
    return f"gearbox:{alert.service_id}" if alert.unit == "gearbox" else alert.service_id


async def _new_alerts(session: AsyncSession, alerts: tuple[EngineAlert, ...], *, include_seen: bool = False) -> list[EngineAlert]:
    candidates: dict[tuple[str, str], EngineAlert] = {}
    for alert in alerts:
        key = (alert.vehicle_key, _receipt_service_id(alert))
        if key not in candidates or alert.action == "invite":
            candidates[key] = alert

    seen: set[tuple[str, str, str]] = set()
    if include_seen:
        return list(candidates.values())
    keys = list(candidates)
    items = EngineDueReceiptItemRow
    query = (
        select(items.vehicle_key, items.service_id, items.action)
        .join(EngineDueReceiptRow, EngineDueReceiptRow.request_key == items.request_key)
        .where(EngineDueReceiptRow.state.in_(("sent", "uncertain")))
    )
    # Keep the query below SQLite's parameter limit, including on older installations.
    for offset in range(0, len(keys), 400):
        rows = await session.execute(
            query.where(
                tuple_(items.vehicle_key, items.service_id).in_(
                    keys[offset : offset + 400]
                )
            )
        )
        seen.update((vehicle_key, service_id, action) for vehicle_key, service_id, action in rows)
    return [
        alert
        for key, alert in candidates.items()
        if (*key, alert.action) not in seen and (*key, "invite") not in seen
    ]


async def _reserve(
    sessions: async_sessionmaker, chat_id: int, day: date, digest: EngineDigest, now: datetime,
    request_key: str, manual: bool, include_seen: bool, started: float,
) -> tuple[DeliveryStatus, str | None]:
    async with sessions.begin() as session:
        await _lock_delivery(session)
        await _check_migrated_history(session)
        deliveries = EngineDueReceiptRow
        abandoned = await session.scalars(
            update(deliveries)
            .where(
                deliveries.state == "pending", deliveries.attempted_at <= now - _PENDING_LIFETIME
            )
            .values(state="uncertain", error="interrupted")
            .returning(deliveries.day)
        )
        for abandoned_day in abandoned:
            logger.warning(
                "Не подтверждена доставка сводки ТО за %s после прерывания", abandoned_day
            )

        row = await session.get(deliveries, request_key)
        if row is not None and row.day != day:
            return "done", None
        if row is not None and (row.chat_id != chat_id or row.state not in {"pending", "retry"}):
            return (
                "uncertain" if row.chat_id == chat_id and row.state == "uncertain" else "done"
            ), None

        # Keep a later digest from overtaking a still-running request or an active rate limit.
        if await session.scalar(
            select(deliveries.day).where(deliveries.state == "pending").limit(1)
        ):
            return "pending", None
        if await session.scalar(
            select(deliveries.day)
            .where(deliveries.state == "retry", deliveries.retry_at > now)
            .limit(1)
        ):
            return "retry", None

        # A definitely rejected previous-day request may be recalculated for today.
        await session.execute(
            update(deliveries)
            .where(deliveries.day < day, deliveries.state == "retry")
            .values(state="expired", retry_at=None)
        )
        alerts = await _new_alerts(session, digest.alerts, include_seen=include_seen)
        if not alerts and digest.errors:
            # Keep the day open so a recovering source can still contribute new alerts.
            return "retry", None
        if digest.register_at is not None:
            # Identity checks and the writer lock can outlast the remaining freshness window.
            # Recheck both markers together before consuming the daily slot or a manual ID.
            markers = dict((await session.execute(
                select(ServiceMeta.key, ServiceMeta.value).where(ServiceMeta.key.in_((_REGISTER, _REGISTER_PARTIAL)))
            )).all())
            at_reservation = now + timedelta(seconds=monotonic() - started)
            if (_REGISTER_PARTIAL in markers or _REGISTER not in markers
                    or datetime.fromisoformat(markers[_REGISTER]) != digest.register_at
                    or not at_reservation - REGISTER_MAX_AGE <= digest.register_at <= at_reservation):
                logger.warning("Maintenance digest skipped: 1C register changed, incomplete or expired")
                return "unavailable", None
        if row is None:
            row = deliveries(request_key=request_key, day=day, kind="manual" if manual else "daily",
                             chat_id=chat_id, state="empty")
            session.add(row)
        else:
            # Telegram confirmed the earlier rejection, so replace its alerts with today's fresh data.
            await session.execute(delete(EngineDueReceiptItemRow).where(EngineDueReceiptItemRow.request_key == request_key))
            row.retry_at, row.error = None, None
        if not alerts:
            row.state, row.body, row.attempted_at = "empty", None, None
            return "empty", None

        body = format_maintenance_message(day, alerts, digest)
        row.state, row.body, row.attempted_at = "pending", body, now
        await session.flush()
        session.add_all(
            EngineDueReceiptItemRow(
                request_key=request_key,
                vehicle_key=alert.vehicle_key,
                service_id=_receipt_service_id(alert),
                action=alert.action,
            )
            for alert in alerts
        )
        return "pending", body


async def _send(bot, chat_id: int, day: date, body: str) -> int:
    async with asyncio.timeout(_REQUEST_TIMEOUT):
        if len(body.encode("utf-16-le")) // 2 <= 4096:
            message = await bot.send_message(chat_id, body, parse_mode=None)
        else:
            message = await bot.send_document(
                chat_id,
                BufferedInputFile(body.encode("utf-8"), filename=f"to-{day:%Y-%m-%d}.txt"),
                caption=f"Сводка ТО за {day:%d.%m.%Y}",
                parse_mode=None,
            )
    return message.message_id


async def deliver_digest(
    sessions: async_sessionmaker, bot, chat_id: int, digest: EngineDigest, now: datetime,
    *, request_id: str | None = None, include_seen: bool = False,
) -> DeliveryStatus:
    """Reserve locally before calling Telegram. Retry only a known rate-limit rejection."""
    day = _day(chat_id, now)
    key = _request_key(day, chat_id, request_id)
    if include_seen and request_id is None:
        raise ValueError("Полная сводка доступна только по явному ручному запросу.")
    now = now.astimezone(UTC)
    started = monotonic()
    status, body = await _reserve(sessions, chat_id, day, digest, now, key, request_id is not None, include_seen, started)
    if body is None:
        return status

    retry_at = message_id = error = None
    try:
        message_id = await _send(bot, chat_id, day, body)
    except TelegramRetryAfter as exc:
        status = "retry"
        retry_at = now + timedelta(seconds=max(1, exc.retry_after) + monotonic() - started)
        error = type(exc).__name__
    except _DEFINITE_REJECTIONS as exc:
        status, error = "rejected", type(exc).__name__
    except Exception as exc:
        # The request may already have reached Telegram. Cancellation leaves pending for recovery.
        status, error = "uncertain", type(exc).__name__
    else:
        status = "sent"

    async with sessions.begin() as session:
        await _lock_delivery(session)
        deliveries = EngineDueReceiptRow
        await session.execute(
            update(deliveries)
            .where(
                deliveries.request_key == key,
                deliveries.chat_id == chat_id,
                deliveries.attempted_at == now,
                deliveries.state.in_(("pending", "uncertain")),
            )
            .values(state=status, retry_at=retry_at, message_id=message_id, error=error)
        )
    if error:
        logger.warning("Сводка ТО за %s: %s (%s)", day, status, error)
    return status


async def record_confirmed_receipt(
    sessions: async_sessionmaker, chat_id: int, message_id: int, sent_at: datetime,
    body: str, alerts: tuple[EngineAlert, ...],
) -> bool:
    """Reconcile a known Telegram response without making a network request."""
    day = _day(chat_id, sent_at)
    if type(message_id) is not int or message_id <= 0 or not body.strip() or not alerts:
        raise ValueError("Нужны подтверждённое сообщение Telegram и фактически отправленные строки.")
    actions = {(alert.vehicle_key, _receipt_service_id(alert)): alert.action for alert in alerts}
    if len(actions) != len(alerts):
        raise ValueError("В подтверждении повторяются строки одного цикла ТО.")
    items = {(*key, action) for key, action in actions.items()}
    async with sessions.begin() as session:
        await _lock_delivery(session)
        await _check_migrated_history(session)
        existing = await session.scalar(select(EngineDueReceiptRow).where(
            EngineDueReceiptRow.chat_id == chat_id, EngineDueReceiptRow.message_id == message_id,
        ))
        if existing is not None:
            table = EngineDueReceiptItemRow
            recorded = set((await session.execute(select(table.vehicle_key, table.service_id, table.action)
                           .where(table.request_key == existing.request_key))).all())
            if existing.state != "sent" or existing.day != day or existing.body != body or recorded != items:
                raise ValueError("Подтверждение расходится с сохранённой записью Telegram.")
            return False
        key = f"confirmed/{chat_id}/{message_id}"
        session.add(EngineDueReceiptRow(request_key=key, day=day, kind="manual", chat_id=chat_id,
                                       state="sent", body=body, attempted_at=sent_at.astimezone(UTC),
                                       message_id=message_id))
        await session.flush()
        session.add_all(EngineDueReceiptItemRow(request_key=key, vehicle_key=vehicle,
                                                service_id=service, action=action)
                        for vehicle, service, action in items)
    return True
