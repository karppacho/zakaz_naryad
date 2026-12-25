"""Operator commands for engine service evidence and explicitly requested Telegram deliveries."""
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer
from aiogram import Bot
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.engine_due_daily import collect_digest, collect_maintenance_digest, readonly_sessions
from zakaz.engine_due_delivery import _day, _request_key, deliver_digest
from zakaz.engine_due_outbox import EngineDueReceiptRow
from zakaz.storage import User

Database = Annotated[Path, typer.Option(exists=True, dir_okay=False)]


async def _manual_send(database, reports, request_id, full):
    from zakaz.bot import check_bot_identity

    settings = Settings()
    chat = settings.engine_due_chat_id
    if not chat or not settings.bot_token or not settings.bot_username:
        raise ValueError("Для отправки нужны адресат, имя и токен действующего бота.")
    if chat < 0 and not settings.engine_due_group_enabled:
        raise ValueError("Группа отключена в настройках.")
    now = datetime.now(UTC)
    key = _request_key(_day(chat, now), chat, request_id)
    url = URL.create("sqlite+aiosqlite", database=database.resolve().as_uri(),
                     query={"mode": "rw", "uri": "true"})
    engine = create_async_engine(url, connect_args={"timeout": 30})
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with sessions() as session:
            previous = await session.get(EngineDueReceiptRow, key)
            if previous is not None and previous.chat_id == chat:
                if previous.state == "sent":
                    return f"Telegram подтвердил сообщение №{previous.message_id}."
                if previous.state in {"uncertain", "rejected", "expired"}:
                    raise ValueError(f"Запрос уже зарегистрирован. Состояние доставки: {previous.state}.")
                if previous.state == "empty":
                    return "Для этого запроса новых уведомлений нет."
        async with readonly_sessions(database) as source:
            reports_db = reports or settings.drivematics_database
            if settings.engine_due_gearbox_enabled:
                digest = await collect_maintenance_digest(source, now, reports_db, include_gearbox=True,
                                                          morning_only=False)
            else:
                digest = await collect_digest(source, now, reports_db, morning_only=False)
        if digest.errors and not digest.alerts:
            raise ValueError("Свежих данных для отправки нет.")
        async with Bot(settings.bot_token.get_secret_value()) as bot:
            identity = await bot.get_me()
            check_bot_identity(identity.username, settings.bot_username)
            if chat > 0:
                async with sessions() as session:
                    user = await session.get(User, chat)
                    if user is None or not user.active or user.role != "worker":
                        raise ValueError("У адресата нет доступа к рабочим уведомлениям.")
            sending_at = datetime.now(UTC)
            if _day(chat, sending_at) != _day(chat, now):
                raise ValueError("Сменился московский день. Пересчитайте сводку перед отправкой.")
            outcome = await deliver_digest(sessions, bot, chat, digest, sending_at,
                                           request_id=request_id, include_seen=full)
        async with sessions() as session:
            receipt = await session.get(EngineDueReceiptRow, key)
            if receipt and receipt.state == "sent":
                return f"Telegram подтвердил сообщение №{receipt.message_id}."
        if outcome == "empty" or (outcome == "done" and receipt and receipt.state == "empty"):
            return "Для этого запроса новых уведомлений нет."
        raise ValueError(f"Доставка не подтверждена ({outcome}). Для проверки используйте тот же идентификатор.")
    finally:
        await engine.dispose()


def engine_due_send(database: Database, request_id: Annotated[str, typer.Option()],
                    drivematics_database: Annotated[Path | None, typer.Option(exists=True, dir_okay=False)] = None,
                    full: Annotated[bool, typer.Option(help="Явно включить уже отправленные приглашения.")] = False):
    """Отправить в настроенный чат по идентификатору запроса. Повтор команды защищён от дублей."""
    try:
        result = asyncio.run(_manual_send(database, drivematics_database, request_id, full))
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    except Exception as exc:
        typer.echo(f"Ошибка обращения к боту или журналу отправки ({type(exc).__name__}).", err=True)
        raise typer.Exit(1) from None
    typer.echo(result)


def gps_calibration(database: Database) -> None:
    """Сопоставить интервалы 1С и СТЕЛС без сбора, записи и отправки."""
    from zakaz.gps_calibration import format_gps_calibration, load_gps_calibration

    async def read():
        async with readonly_sessions(database) as sessions:
            return await load_gps_calibration(sessions, now=datetime.now(UTC))

    typer.echo(format_gps_calibration(asyncio.run(read())))


def maintenance_review(database: Database, drivematics_database: Database,
                       all_anomalies: Annotated[bool, typer.Option()] = False):
    """Показать исходные показания и заказы, требующие сверки."""
    from zakaz.maintenance_review import format_maintenance_review, load_maintenance_review

    async def read():
        async with readonly_sessions(database) as orders, readonly_sessions(drivematics_database) as reports:
            result = await load_maintenance_review(orders, reports, now=datetime.now(UTC))
        return format_maintenance_review(result, anomaly_limit=None if all_anomalies else 40)

    typer.echo(asyncio.run(read()))
