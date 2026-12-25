from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from pydantic import SecretStr

from tools.windows_1c import setup_local_bot
from zakaz import (
    engine_due_commands,
    engine_due_daily,
    engine_due_delivery,
    engine_due_drivematics,
    engine_due_stels,
    gearbox_due,
)
from zakaz.config import Settings
from zakaz.engine_due import EngineDigest, EngineReading, SourceUnavailable, evaluate
from zakaz.telematics_schedule import DRIVEMATICS_TIME, moscow_slot

NOW = datetime(2026, 12, 22, 7, 30, tzinfo=UTC)
ENGINE = EngineReading("drivematics", "1c:one", "А001АА77", "order:1", 10_000, 20_150)
GEARBOX = replace(ENGINE, service_km=5_000, current_km=35_001, interval_km=30_000)
OTHER = replace(ENGINE, source="stels", plate="А002АА77", vehicle_key="1c:two")
INTERVALS = {(ENGINE.plate, "one"): GEARBOX.interval_km}


@pytest.fixture
def sources(monkeypatch):
    history = AsyncMock(return_value=NOW)
    drive = AsyncMock(side_effect=[([ENGINE], None), ([GEARBOX], None)])
    stels = AsyncMock(return_value=[])
    intervals = AsyncMock(return_value=INTERVALS)
    monkeypatch.setattr(engine_due_daily.HistoryStore, "register_time", history)
    monkeypatch.setattr(engine_due_drivematics, "collect_drivematics_with_coverage", drive)
    monkeypatch.setattr(engine_due_stels, "collect_stels", stels)
    monkeypatch.setattr(gearbox_due, "load_gearbox_intervals", intervals)
    return SimpleNamespace(history=history, drive=drive, stels=stels, intervals=intervals)


async def test_mixed_units_share_time_and_keep_both_alerts_for_one_order(sources):
    sessions = object()
    digestion = await engine_due_daily.collect_maintenance_digest(
        sessions, NOW, morning_only=True, deadline=NOW, include_gearbox=True,
    )

    assert not digestion.errors
    assert digestion.coverage["drivematics"] == (1, 0)
    assert {(alert.unit, alert.vehicle_key, alert.service_id) for alert in digestion.alerts} == {
        ("engine", ENGINE.vehicle_key, ENGINE.service_id),
        ("gearbox", ENGINE.vehicle_key, ENGINE.service_id),
    }
    for call in sources.drive.await_args_list:
        assert call.args == (sessions, NOW)
        assert call.kwargs["not_before"] == moscow_slot(NOW, DRIVEMATICS_TIME)
        assert call.kwargs["deadline"] == NOW
    assert "gearbox_intervals" not in sources.drive.await_args_list[0].kwargs
    assert sources.drive.await_args_list[1].kwargs["gearbox_intervals"] == INTERVALS
    assert all(call.kwargs == {"require_complete": True} for call in sources.history.await_args_list)


@pytest.mark.parametrize("conflict", [
    {"vehicle_key": "1c:other"},
    {"plate": "А003АА77"},
])
async def test_conflict_between_units_blocks_even_when_other_unit_is_not_due(sources, conflict):
    matching_odometer = GEARBOX.service_km + GEARBOX.interval_km
    unrelated = replace(GEARBOX, current_km=matching_odometer, **conflict)
    sources.drive.side_effect = [([ENGINE], None), ([unrelated], None)]

    digestion = await engine_due_daily.collect_maintenance_digest(object(), NOW, include_gearbox=True)

    assert not digestion.alerts
    assert {plate for _, plate, _ in digestion.review} == {ENGINE.plate, unrelated.plate}
    assert all("карточк" in issue for _, _, issue in digestion.review)


async def test_duplicate_inside_one_unit_is_not_an_additional_alert(sources):
    sources.drive.side_effect = [([ENGINE, ENGINE], None), ([GEARBOX], None)]

    digestion = await engine_due_daily.collect_maintenance_digest(object(), NOW, include_gearbox=True)

    assert [alert.unit for alert in digestion.alerts] == ["gearbox"]
    assert digestion.coverage["drivematics"] == (1, 1)


@pytest.mark.parametrize("both_sources_in_engine", [False, True])
async def test_card_seen_in_different_telematics_sources_blocks_both_units(sources, both_sources_in_engine):
    engine_on_stels = replace(ENGINE, source="stels")
    gearbox_on_stels = replace(GEARBOX, source="stels")
    sources.drive.side_effect = [([ENGINE], None), SourceUnavailable("отчёт недоступен")]
    sources.stels.side_effect = [
        [engine_on_stels] if both_sources_in_engine else SourceUnavailable("сбор не закончен"),
        [gearbox_on_stels],
    ]

    digest = await engine_due_daily.collect_maintenance_digest(object(), NOW, include_gearbox=True)

    assert not digest.alerts
    assert digest.errors["drivematics"] == "КПП: отчёт недоступен"
    assert digest.coverage == {"drivematics": (1, 1), "stels": (1, 1)}


@pytest.mark.parametrize("freshness", [None, timedelta(seconds=1), timedelta(hours=-26, seconds=-1)])
async def test_unavailable_register_prevents_both_calculations(sources, freshness):
    sources.history.return_value = None if freshness is None else NOW + freshness

    digestion = await engine_due_daily.collect_maintenance_digest(object(), NOW, include_gearbox=True)

    assert not digestion.alerts
    assert set(digestion.errors) == {"drivematics", "stels"}
    sources.intervals.assert_not_awaited()
    sources.drive.assert_not_awaited()
    sources.stels.assert_not_awaited()


@pytest.mark.parametrize("refresh_unit", ["engine", "gearbox"])
async def test_register_refresh_invalidates_both_units_until_next_attempt(sources, refresh_unit):
    register = NOW - timedelta(minutes=10)

    async def drive(*args, **kwargs):
        nonlocal register
        is_gearbox = "gearbox_intervals" in kwargs
        if refresh_unit == ("gearbox" if is_gearbox else "engine"):
            register = NOW
        return [GEARBOX if is_gearbox else ENGINE], None

    sources.history.side_effect = lambda **_: register
    sources.drive.side_effect = drive
    sessions = object()

    discarded = await engine_due_daily.collect_maintenance_digest(sessions, NOW, include_gearbox=True)
    retried = await engine_due_daily.collect_maintenance_digest(sessions, NOW, include_gearbox=True)

    assert not discarded.alerts and set(discarded.errors) == {"drivematics", "stels"}
    assert all("изменился" in message for message in discarded.errors.values())
    assert {alert.unit for alert in retried.alerts} == {"engine", "gearbox"}


async def test_single_unit_works_without_loading_gearbox_intervals(sources, monkeypatch):
    monkeypatch.delenv("ZAKAZ_ENGINE_DUE_GEARBOX_ENABLED", raising=False)

    digestion = await engine_due_daily.collect_maintenance_digest(object(), NOW)

    assert not Settings(_env_file=None).engine_due_gearbox_enabled
    assert [alert.unit for alert in digestion.alerts] == ["engine"]
    sources.drive.assert_awaited_once()
    sources.intervals.assert_not_awaited()


def test_windows_kit_requires_explicit_opt_in_in_its_own_file(monkeypatch, tmp_path):
    settings_file = tmp_path / "synthetic-settings"
    monkeypatch.setenv("ZAKAZ_ENGINE_DUE_GEARBOX_ENABLED", "true")
    values = {
        **setup_local_bot.CONFIG_DEFAULTS,
        "ZAKAZ_BOT_USERNAME": "fixture_order_bot",
        "ZAKAZ_INITIAL_WORKER_IDS": "42",
        "ZAKAZ_BOT_TOKEN": "12345:" + "x" * 25,
        "ZAKAZ_GEMINI_API_KEY": "y" * 20,
    }
    setup_local_bot._save_configuration(settings_file, values)
    assert not setup_local_bot.load_local_settings(settings_file).engine_due_gearbox_enabled

    values["ZAKAZ_ENGINE_DUE_GEARBOX_ENABLED"] = "true"
    setup_local_bot._save_configuration(settings_file, values)
    assert setup_local_bot.load_local_settings(settings_file).engine_due_gearbox_enabled


async def test_interval_failure_remains_visible_without_losing_engine_alerts(sources):
    sources.intervals.side_effect = RuntimeError("configuration database unavailable")

    digestion = await engine_due_daily.collect_maintenance_digest(object(), NOW, include_gearbox=True)

    assert [alert.unit for alert in digestion.alerts] == ["engine"]
    assert len(digestion.errors) == 2
    assert all("КПП" in message for message in digestion.errors.values())
    sources.drive.assert_awaited_once()


async def test_daily_delivers_one_summary_despite_different_unit_warnings(sources, monkeypatch):
    sources.drive.side_effect = [SourceUnavailable("нет утренней выгрузки"), ([GEARBOX], None)]
    sources.stels.side_effect = [[OTHER], SourceUnavailable("сбор не закончен")]
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(engine_due_delivery, "daily_done", AsyncMock(return_value=False))
    monkeypatch.setattr(engine_due_delivery, "deliver_digest", send)
    monkeypatch.setenv("ZAKAZ_ENGINE_DUE_GEARBOX_ENABLED", "true")
    settings = Settings(_env_file=None, engine_due_chat_id=123, engine_due_hour_msk=10, engine_due_minute_msk=30)
    service = SimpleNamespace(sessions=object(), get_role=AsyncMock(return_value="worker"))
    bot = object()

    assert await engine_due_daily.check_daily(service, bot, settings, NOW) == "sent"

    send.assert_awaited_once()
    sessions, sent_bot, chat, digest, sent_at = send.await_args.args
    assert (sessions, sent_bot, chat, sent_at) == (service.sessions, bot, 123, NOW)
    assert {alert.unit for alert in digest.alerts} == {"engine", "gearbox"}
    assert digest.errors == {
        "drivematics": "ДВС: нет утренней выгрузки",
        "stels": "КПП: сбор не закончен",
    }
    assert service.get_role.await_count == 2


async def test_disabled_group_is_not_collected_or_sent(monkeypatch):
    collect = AsyncMock()
    send = AsyncMock()
    monkeypatch.setattr(engine_due_daily, "collect_maintenance_digest", collect, raising=False)
    monkeypatch.setattr(engine_due_delivery, "deliver_digest", send)
    settings = Settings(
        _env_file=None, engine_due_chat_id=123, engine_due_group_enabled=False, engine_due_gearbox_enabled=True,
        engine_due_hour_msk=10, engine_due_minute_msk=30, telematics_start_date=None,
    ).model_copy(update={"engine_due_chat_id": -123})

    assert await engine_due_daily.check_daily(object(), object(), settings, NOW) == "inactive"
    collect.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.parametrize("include_gearbox", [False, True])
async def test_manual_uses_configured_recipient_and_one_delivery_path(monkeypatch, tmp_path, include_gearbox):
    settings = Settings(_env_file=None, engine_due_chat_id=123, engine_due_gearbox_enabled=include_gearbox,
                        bot_token=SecretStr("12345:dummy"), bot_username="test_bot")
    monkeypatch.setattr(engine_due_commands, "Settings", lambda: settings)
    engine = SimpleNamespace(dispose=AsyncMock())
    monkeypatch.setattr(engine_due_commands, "create_async_engine", Mock(return_value=engine))
    worker = SimpleNamespace(active=True, role="worker")
    session = SimpleNamespace(get=AsyncMock(side_effect=[None, worker, None]))

    @asynccontextmanager
    async def sessions():
        yield session

    monkeypatch.setattr(engine_due_commands, "async_sessionmaker", Mock(return_value=sessions))
    monkeypatch.setattr(engine_due_commands, "readonly_sessions", lambda _: sessions())
    bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="test_bot")))

    @asynccontextmanager
    async def open_bot(_):
        yield bot

    monkeypatch.setattr(engine_due_commands, "Bot", open_bot)
    engine_result = evaluate([ENGINE], {})
    gearbox_result = evaluate([GEARBOX], {}, unit="gearbox")
    combined = EngineDigest(engine_result.alerts + gearbox_result.alerts, engine_result.coverage, {})
    collect_engine = AsyncMock(return_value=engine_result)
    collect_both = AsyncMock(return_value=combined)
    send = AsyncMock(return_value="empty")
    monkeypatch.setattr(engine_due_commands, "collect_digest", collect_engine)
    monkeypatch.setattr(engine_due_commands, "collect_maintenance_digest", collect_both, raising=False)
    monkeypatch.setattr(engine_due_commands, "deliver_digest", send)
    reports = tmp_path / "reports.sqlite"

    assert await engine_due_commands._manual_send(tmp_path / "orders.sqlite", reports, "operator", True) == (
        "Для этого запроса новых уведомлений нет."
    )

    send.assert_awaited_once()
    assert send.await_args.args[:4] == (sessions, bot, 123, combined if include_gearbox else engine_result)
    assert send.await_args.kwargs == {"request_id": "operator", "include_seen": True}
    if include_gearbox:
        collect_both.assert_awaited_once()
        assert collect_both.await_args.kwargs == {"morning_only": False, "include_gearbox": True}
        collect_engine.assert_not_awaited()
    else:
        collect_engine.assert_awaited_once()
        assert collect_engine.await_args.kwargs == {"morning_only": False}
        collect_both.assert_not_awaited()
