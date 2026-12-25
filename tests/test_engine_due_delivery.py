"""Exercise the daily outbox with isolated storage and no Telegram traffic."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.exceptions import (
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.methods import SendMessage
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.engine_due import EngineAlert, EngineDigest
from zakaz.engine_due_delivery import daily_done, deliver_digest, record_confirmed_receipt
from zakaz.engine_due_outbox import (
    EngineDueAlertRow,
    EngineDueDeliveryRow,
    EngineDueReceiptItemRow,
    EngineDueReceiptRow,
)
from zakaz.storage import Base

CHAT_ID = 101
NOW = datetime(2026, 12, 1, 16, tzinfo=UTC)
DAY = timedelta(days=1)
FIRST = EngineAlert(
    "drivematics", "VIN:first", "А123ВС799", "service1", 100_000, 110_200, 200, "invite"
)
SECOND = EngineAlert("stels", "VIN:second", "М456ЕК799", "service1", 90_000, 100_250, 250, "verify")
ENGINE_SHARED = replace(FIRST, service_id="1c:2026:123")
GEARBOX_SHARED = replace(ENGINE_SHARED, unit="gearbox")


class Bot:
    def __init__(self, *, error=None):
        self.error = error
        self.calls = []

    async def send_message(self, chat_id, text, **kwargs):
        assert kwargs["parse_mode"] is None
        self.calls.append((chat_id, text, None))
        if self.error:
            raise self.error
        return SimpleNamespace(message_id=500 + len(self.calls))

    async def send_document(self, chat_id, document, **kwargs):
        assert kwargs["parse_mode"] is None
        assert kwargs["caption"] == "Сводка ТО за 01.12.2026"
        self.calls.append((chat_id, document.data.decode("utf-8"), document.filename))
        return SimpleNamespace(message_id=500 + len(self.calls))


def digest(*alerts):
    return EngineDigest(alerts, {"drivematics": (1, 0), "stels": (2, 1)}, {})


def without_drivematics(*alerts):
    return EngineDigest(alerts, {"stels": (2, 1)}, {"drivematics": "нет XLSX"})


@pytest.fixture
async def sessions(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'alerts.sqlite3'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield async_sessionmaker(engine)
    finally:
        await engine.dispose()


async def test_one_digest_and_exact_recipient_per_day(sessions):
    bot = Bot()
    assert not await daily_done(sessions, CHAT_ID, NOW)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), NOW) == "sent"
    restarted = async_sessionmaker(sessions.kw["bind"])
    assert await daily_done(restarted, CHAT_ID, NOW)
    assert await deliver_digest(restarted, bot, CHAT_ID, digest(FIRST, SECOND), NOW) == "done"
    assert await daily_done(restarted, CHAT_ID + 1, NOW)
    assert await deliver_digest(restarted, bot, CHAT_ID + 1, digest(SECOND), NOW) == "done"
    assert (
        await deliver_digest(restarted, bot, CHAT_ID + 1, digest(FIRST, SECOND), NOW + DAY)
        == "empty"
    )

    [(recipient, text, filename)] = bot.calls
    assert (recipient, filename) == (CHAT_ID, None)
    title, invitations, questions = text.split("\n\n")
    assert title == "ТО · 1 декабря"
    assert invitations.startswith("Пригласить на ТО\n") and FIRST.plate in invitations
    assert questions.startswith("Уточнить у водителя показания одометра\n") and SECOND.plate in questions
    async with sessions() as session:
        deliveries = (
            await session.scalars(select(EngineDueReceiptRow).order_by(EngineDueReceiptRow.day))
        ).all()
        assert [(row.state, row.message_id) for row in deliveries] == [
            ("sent", 501),
            ("empty", None),
        ]


async def test_moscow_midnight_and_empty_day(sessions):
    before_midnight = datetime(2026, 12, 1, 20, 59, tzinfo=UTC)
    moscow_midnight = datetime(2026, 12, 1, 21, tzinfo=UTC)
    bot = Bot()
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(), before_midnight) == "empty"
    assert await daily_done(sessions, CHAT_ID, before_midnight)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), before_midnight) == "done"
    assert not await daily_done(sessions, CHAT_ID, moscow_midnight)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), moscow_midnight) == "sent"
    assert len(bot.calls) == 1 and bot.calls[0][1].startswith("ТО · 2 декабря\n")


async def test_partial_outage_leaves_day_open_if_other_source_alert_was_already_sent(sessions):
    bot = Bot()
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), NOW) == "sent"
    today = NOW + DAY
    assert (
        await deliver_digest(sessions, bot, CHAT_ID, without_drivematics(SECOND), today) == "retry"
    )
    assert not await daily_done(sessions, CHAT_ID, today)
    assert len(bot.calls) == 1

    recovered = today + timedelta(minutes=5)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), recovered) == "sent"
    assert FIRST.plate in bot.calls[-1][1] and SECOND.plate not in bot.calls[-1][1]
    assert await daily_done(sessions, CHAT_ID, recovered)


async def test_partial_outage_sends_new_alert_from_the_available_source_immediately(sessions):
    bot = Bot()
    assert await deliver_digest(sessions, bot, CHAT_ID, without_drivematics(SECOND), NOW) == "sent"
    assert SECOND.plate in bot.calls[0][1]
    assert bot.calls[0][1].endswith("Неполные данные: Драйвматика — нет XLSX.")
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), NOW) == "done"
    assert len(bot.calls) == 1


async def test_verify_then_invite_then_regression_and_new_cycle(sessions):
    bot = Bot()
    await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), NOW)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), NOW + DAY) == "empty"
    invite = replace(SECOND, action="invite")
    assert (
        await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND, invite), NOW + 2 * DAY)
        == "sent"
    )
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), NOW + 3 * DAY) == "empty"
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(invite), NOW + 4 * DAY) == "empty"
    later_service = replace(SECOND, service_id="service2", service_km=110_000, current_km=120_200)
    assert (
        await deliver_digest(sessions, bot, CHAT_ID, digest(later_service), NOW + 5 * DAY) == "sent"
    )
    assert [SECOND.plate in body.split("Уточнить у водителя показания одометра\n")[1]
            for _, body, _ in bot.calls] == [True, False, True]
    async with sessions() as session:
        recorded = (
            await session.scalars(select(EngineDueReceiptItemRow).order_by(EngineDueReceiptItemRow.request_key))
        ).all()
        assert [(row.service_id, row.action) for row in recorded] == [
            ("service1", "verify"),
            ("service1", "invite"),
            ("service2", "verify"),
        ]


async def test_old_engine_receipt_does_not_suppress_gearbox(sessions):
    # Store an unqualified key as it existed before gearbox notifications.
    async with sessions.begin() as session:
        session.add(EngineDueReceiptRow(request_key="old", day=NOW.date(), kind="manual", chat_id=CHAT_ID,
                                       state="sent", body="old", attempted_at=NOW, message_id=449))
        await session.flush()
        session.add(EngineDueReceiptItemRow(request_key="old", vehicle_key=ENGINE_SHARED.vehicle_key,
                                           service_id=ENGINE_SHARED.service_id, action="invite"))

    assert not await record_confirmed_receipt(sessions, CHAT_ID, 449, NOW, "old", (ENGINE_SHARED,))
    bot = Bot()
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(ENGINE_SHARED, GEARBOX_SHARED), NOW + DAY) == "sent"
    assert "КПП" in bot.calls[0][1] and "ДВС" not in bot.calls[0][1]
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(ENGINE_SHARED, GEARBOX_SHARED), NOW + 2 * DAY) == "empty"


async def test_one_service_document_can_notify_for_both_units(sessions):
    bot = Bot()
    both = digest(ENGINE_SHARED, GEARBOX_SHARED)
    assert await deliver_digest(sessions, bot, CHAT_ID, both, NOW) == "sent"
    [(recipient, body, filename)] = bot.calls
    assert (recipient, filename) == (CHAT_ID, None)
    assert ENGINE_SHARED.plate in body and "ДВС" in body and "КПП" in body
    async with sessions() as session:
        keys = set(await session.scalars(select(EngineDueReceiptItemRow.service_id)))
        assert keys == {ENGINE_SHARED.service_id, f"gearbox:{GEARBOX_SHARED.service_id}"}
    assert not await record_confirmed_receipt(sessions, CHAT_ID, 501, NOW, body, both.alerts)
    assert await record_confirmed_receipt(sessions, CHAT_ID, 502, NOW, body, both.alerts)
    assert not await record_confirmed_receipt(sessions, CHAT_ID, 502, NOW, body, both.alerts)
    with pytest.raises(ValueError, match="повторяются"):
        await record_confirmed_receipt(sessions, CHAT_ID, 503, NOW, body, (GEARBOX_SHARED, GEARBOX_SHARED))
    assert await deliver_digest(sessions, bot, CHAT_ID, both, NOW + DAY) == "empty"


async def test_shared_cycle_transitions_and_unknown_delivery_are_independent(sessions):
    engine_verify = replace(ENGINE_SHARED, action="verify")
    gearbox_verify = replace(GEARBOX_SHARED, action="verify")
    bot = Bot()
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(engine_verify, gearbox_verify), NOW) == "sent"

    bot.error = TimeoutError("test")
    first_invite = digest(ENGINE_SHARED, gearbox_verify)
    assert await deliver_digest(sessions, bot, CHAT_ID, first_invite, NOW + DAY) == "uncertain"
    restarted = async_sessionmaker(sessions.kw["bind"])
    bot.error = None
    assert await deliver_digest(restarted, bot, CHAT_ID, first_invite, NOW + DAY) == "uncertain"

    both_invites = digest(ENGINE_SHARED, GEARBOX_SHARED)
    assert await deliver_digest(restarted, bot, CHAT_ID, both_invites, NOW + 2 * DAY) == "sent"
    assert await deliver_digest(restarted, bot, CHAT_ID, both_invites, NOW + 3 * DAY) == "empty"
    assert await deliver_digest(restarted, bot, CHAT_ID, digest(engine_verify, gearbox_verify), NOW + 4 * DAY) == "empty"
    assert len(bot.calls) == 3
    assert "ДВС" in bot.calls[1][1] and "КПП" not in bot.calls[1][1]
    assert "КПП" in bot.calls[2][1] and "ДВС" not in bot.calls[2][1]


async def test_parallel_runs_and_moscow_day_rollover(sessions):
    class BlockedBot(Bot):
        async def send_message(self, chat_id, text, **kwargs):
            entered.set()
            await release.wait()
            return await super().send_message(chat_id, text, **kwargs)

    entered, release = asyncio.Event(), asyncio.Event()
    bot = BlockedBot()
    before_midnight = datetime(2026, 12, 1, 20, 59, tzinfo=UTC)
    midnight = before_midnight + timedelta(minutes=1)
    first = asyncio.create_task(
        deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), before_midnight)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        invite = replace(SECOND, action="invite")
        results = await asyncio.gather(
            deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), before_midnight),
            deliver_digest(sessions, bot, CHAT_ID + 1, digest(invite), before_midnight),
            deliver_digest(sessions, bot, CHAT_ID, digest(invite), midnight),
        )
        assert results == ["pending", "done", "pending"]
    finally:
        release.set()
        assert await first == "sent"
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(invite), midnight) == "sent"
    assert len(bot.calls) == 2


async def test_large_fleet_is_one_untruncated_text_document(sessions):
    bot = Bot()
    fleet = [
        replace(FIRST, vehicle_key=f"VIN:{i}", plate=f"Госномер {i:04d} 🚗") for i in range(425)
    ]
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(*fleet), NOW) == "sent"
    [(recipient, body, filename)] = bot.calls
    assert recipient == CHAT_ID and filename == "to-2026-12-01.txt"
    assert len(body) > 4096
    assert all(body.count(vehicle.plate) == 1 for vehicle in fleet)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(*fleet), NOW + DAY) == "empty"


async def test_rate_limit_delays_retry_and_rechecks_candidates(sessions):
    method = SendMessage(chat_id=CHAT_ID, text="test")
    bot = Bot(error=TelegramRetryAfter(method, "test", 60))
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "retry"
    assert not await daily_done(sessions, CHAT_ID, NOW)
    bot.error = None
    assert (
        await deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), NOW + timedelta(seconds=59))
        == "retry"
    )
    assert len(bot.calls) == 1
    later = NOW + timedelta(seconds=61)
    assert sorted(
        await asyncio.gather(
            deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), later),
            deliver_digest(sessions, bot, CHAT_ID, digest(SECOND), later),
        )
    ) in (["done", "sent"], ["pending", "sent"])
    assert len(bot.calls) == 2
    assert FIRST.plate in bot.calls[0][1] and FIRST.plate not in bot.calls[1][1]
    assert SECOND.plate in bot.calls[1][1]
    async with sessions() as session:
        recorded = (await session.scalars(select(EngineDueReceiptItemRow))).one()
        assert recorded.vehicle_key == SECOND.vehicle_key


async def test_rate_limit_retry_becomes_empty_if_all_candidates_disappeared(sessions):
    method = SendMessage(chat_id=CHAT_ID, text="test")
    bot = Bot(error=TelegramRetryAfter(method, "test", 60))
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "retry"
    later = NOW + timedelta(seconds=61)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(), later) == "empty"
    assert await daily_done(sessions, CHAT_ID, later)
    assert len(bot.calls) == 1
    async with sessions() as session:
        assert not (await session.scalars(select(EngineDueReceiptItemRow))).all()


async def test_rate_limit_keeps_day_open_if_a_source_is_unavailable_at_retry(sessions):
    method = SendMessage(chat_id=CHAT_ID, text="test")
    bot = Bot(error=TelegramRetryAfter(method, "test", 60))
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "retry"
    bot.error = None
    later = NOW + timedelta(minutes=5)
    assert await deliver_digest(sessions, bot, CHAT_ID, without_drivematics(), later) == "retry"
    assert not await daily_done(sessions, CHAT_ID, later)
    assert len(bot.calls) == 1
    recovered = later + timedelta(minutes=5)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), recovered) == "sent"
    assert len(bot.calls) == 2


async def test_rollover_after_rate_limit_recalculates_without_sending_old_digest(sessions):
    method = SendMessage(chat_id=CHAT_ID, text="test")
    bot = Bot(error=TelegramRetryAfter(method, "test", 90))
    before_midnight = datetime(2026, 12, 1, 20, 59, tzinfo=UTC)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), before_midnight) == "retry"
    bot.error = None
    assert (
        await deliver_digest(
            sessions, bot, CHAT_ID, digest(FIRST), before_midnight + timedelta(seconds=60)
        )
        == "retry"
    )
    assert (
        await deliver_digest(
            sessions, bot, CHAT_ID, digest(SECOND), before_midnight + timedelta(seconds=91)
        )
        == "sent"
    )
    assert FIRST.plate not in bot.calls[-1][1] and SECOND.plate in bot.calls[-1][1]
    async with sessions() as session:
        assert (await session.get(EngineDueReceiptRow, "daily/2026-12-01")).state == "expired"


@pytest.mark.parametrize("error_type", [TelegramNetworkError, TelegramServerError, TimeoutError])
async def test_unknown_result_is_terminal_and_suppresses_duplicate_alerts(sessions, error_type):
    error = (
        error_type("test")
        if error_type is TimeoutError
        else error_type(SendMessage(chat_id=CHAT_ID, text="test"), "test")
    )
    bot = Bot(error=error)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "uncertain"
    assert await daily_done(sessions, CHAT_ID, NOW)
    bot.error = None
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "uncertain"
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), NOW + DAY) == "sent"
    assert FIRST.plate not in bot.calls[-1][1] and SECOND.plate in bot.calls[-1][1]
    assert len(bot.calls) == 2


@pytest.mark.parametrize("migrated", [False, True])
async def test_definite_rejection_does_not_send_elsewhere_or_consume_the_alert(sessions, migrated):
    group_id = -1001234567890
    method = SendMessage(chat_id=group_id, text="test")
    error = (
        TelegramMigrateToChat(method, "test", -1001234567891)
        if migrated
        else TelegramForbiddenError(method, "test")
    )
    bot = Bot(error=error)
    assert await deliver_digest(sessions, bot, group_id, digest(FIRST), NOW) == "rejected"
    assert await daily_done(sessions, group_id, NOW)
    bot.error = None
    assert await deliver_digest(sessions, bot, group_id, digest(FIRST), NOW) == "done"
    assert await deliver_digest(sessions, bot, group_id, digest(FIRST), NOW + DAY) == "sent"
    assert [call[0] for call in bot.calls] == [group_id, group_id]


async def test_interruption_stops_unknown_delivery_from_repeating_after_restart(sessions):
    class InterruptedBot(Bot):
        async def send_message(self, chat_id, text, **kwargs):
            await super().send_message(chat_id, text, **kwargs)
            raise asyncio.CancelledError

    interrupted = InterruptedBot()
    with pytest.raises(asyncio.CancelledError):
        await deliver_digest(sessions, interrupted, CHAT_ID, digest(FIRST), NOW)
    assert len(interrupted.calls) == 1
    restarted = async_sessionmaker(sessions.kw["bind"])
    fresh = Bot()
    assert not await daily_done(restarted, CHAT_ID, NOW)
    assert (
        await deliver_digest(restarted, fresh, CHAT_ID, digest(FIRST), NOW + timedelta(minutes=1))
        == "pending"
    )
    recovered_at = NOW + timedelta(minutes=5)
    assert (
        await deliver_digest(restarted, fresh, CHAT_ID, digest(FIRST), recovered_at) == "uncertain"
    )
    assert await daily_done(restarted, CHAT_ID, recovered_at)
    assert await deliver_digest(restarted, fresh, CHAT_ID, digest(FIRST), NOW + DAY) == "empty"
    assert not fresh.calls


async def test_manual_receipt_import_and_daily_replay(sessions):
    bot = Bot()
    extra = replace(FIRST, plate="В222АС777", vehicle_key="card:extra", service_id="other")
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW) == "sent"
    assert await record_confirmed_receipt(sessions, CHAT_ID, 449, NOW, "full", (FIRST, SECOND))
    assert not await record_confirmed_receipt(sessions, CHAT_ID, 449, NOW, "full", (FIRST, SECOND))
    with pytest.raises(ValueError, match="расходится"):
        await record_confirmed_receipt(sessions, CHAT_ID, 449, NOW, "full", (extra,))
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND, extra), NOW + DAY) == "sent"
    assert extra.plate in bot.calls[-1][1] and FIRST.plate not in bot.calls[-1][1] and SECOND.plate not in bot.calls[-1][1]
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(extra), NOW + 2 * DAY) == "empty"


async def test_unmigrated_legacy_history_prevents_duplicate(sessions):
    async with sessions.begin() as session:
        session.add(EngineDueDeliveryRow(day=NOW.date(), state="sent", chat_id=CHAT_ID, message_id=448))
    bot = Bot()
    with pytest.raises(ValueError, match="0022"):
        await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW)
    assert not bot.calls


async def test_manual_request_retries_do_not_send_or_close_the_daily_slot(sessions):
    bot = Bot()
    await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW, request_id="check-1")
    assert not await daily_done(sessions, CHAT_ID, NOW)
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST), NOW, request_id="check-1") == "done"
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), NOW) == "sent"
    assert FIRST.plate not in bot.calls[-1][1]
    assert await deliver_digest(sessions, bot, CHAT_ID, digest(FIRST, SECOND), NOW, request_id="explicit", include_seen=True) == "sent"
    assert FIRST.plate in bot.calls[-1][1] and SECOND.plate in bot.calls[-1][1]
    assert len(bot.calls) == 3


@pytest.mark.parametrize("chat_id", [0, True, "@group", [101, 102]])
async def test_delivery_requires_one_exact_numeric_recipient(sessions, chat_id):
    bot = Bot()
    with pytest.raises(ValueError, match="chat_id"):
        await deliver_digest(sessions, bot, chat_id, digest(FIRST), NOW)
    assert not bot.calls


@pytest.mark.parametrize("orm_created_first", [False, True])
def test_migration_adds_and_removes_only_alert_tables(tmp_path, orm_created_first):
    root = Path(__file__).resolve().parents[1]
    db = tmp_path / "migration.sqlite3"
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(
        settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{db}"),
        configure_logger=False,
    )
    engine = create_engine(f"sqlite:///{db}")
    tables = [EngineDueDeliveryRow.__table__, EngineDueAlertRow.__table__]
    names = {table.name for table in tables}
    try:
        command.upgrade(config, "0019_drivematics_reports")
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "INSERT INTO fleet_vehicles(code, registration, model) VALUES ('1', 'A123', 'Rio')"
            )
            before = set(inspect(conn).get_table_names())
            assert not before & names
            if orm_created_first:
                Base.metadata.create_all(conn, tables=tables)
        command.upgrade(config, "0020_engine_due_alerts")
        with engine.connect() as conn:
            schema = inspect(conn)
            assert set(schema.get_table_names()) == before | names
            for table in tables:
                assert {col["name"] for col in schema.get_columns(table.name)} == set(
                    table.columns.keys()
                )
                assert schema.get_pk_constraint(table.name)["constrained_columns"] == list(
                    table.primary_key.columns.keys()
                )
            assert (
                schema.get_foreign_keys("engine_due_alerts")[0]["referred_table"]
                == "engine_due_deliveries"
            )
        command.downgrade(config, "0019_drivematics_reports")
        with engine.connect() as conn:
            assert set(inspect(conn).get_table_names()) == before
            assert (
                conn.exec_driver_sql("SELECT registration FROM fleet_vehicles").scalar_one()
                == "A123"
            )
    finally:
        engine.dispose()
