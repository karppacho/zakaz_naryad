import asyncio
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from zakaz.config import Settings
from zakaz.engine_due import (
    EngineReading,
    SourceUnavailable,
    evaluate,
    format_alert,
    format_coverage,
)
from zakaz.engine_due_daily import _next_run, check_daily, collect_digest, engine_due_loop

NOW = datetime(2026, 12, 1, 7, 30, tzinfo=UTC)  # 10:30 МСК
DRIVE = EngineReading("drivematics", "1c:one", "А001АА77", "2026:order:1", 90_000, 100_150)
STELS = EngineReading("stels", "1c:two", "А002АА77", "2026:order:2", 30_000, 40_185, True)


@pytest.mark.parametrize(("extra", "sent"), [(-1, False), (0, False), (149, False), (150, True), (151, True)])
@pytest.mark.parametrize("row", [DRIVE, STELS])
def test_threshold_and_source(row, extra, sent):
    digest = evaluate([replace(row, current_km=row.service_km + 10_000 + extra)], {})
    assert bool(digest.alerts) == sent
    if sent:
        alert, = digest.alerts
        assert alert.overrun_km == extra
        assert ("сверить одометр" if row.estimated else "пригласить на ТО ДВС") in format_alert(alert)


def test_both_fleets_coverage_and_conflicting_identity():
    other = replace(STELS, vehicle_key=DRIVE.vehicle_key, plate="В003ВВ77")
    unresolved = replace(DRIVE, vehicle_key="vin:invalid", plate="В004ВВ77", issue="Уточнить карточку")
    digest = evaluate([DRIVE, other, unresolved, STELS], {})
    assert [a.plate for a in digest.alerts] == [STELS.plate]
    assert digest.coverage == {"drivematics": (2, 2), "stels": (2, 1)}
    assert len(digest.review) == 3


def test_plate_conflict_blocks_invite_even_when_other_source_has_no_card_key():
    disputed = replace(STELS, plate=DRIVE.plate, vehicle_key="stels:unknown", issue="Сверка привязки")
    digest = evaluate([DRIVE, disputed], {})
    assert not digest.alerts and len(digest.review) == 2


@pytest.mark.parametrize("morning_only", [False, True])
async def test_bad_source_still_reports_other_fleet(monkeypatch, tmp_path, morning_only):
    import zakaz.engine_due_drivematics as drive
    import zakaz.engine_due_stels as stels

    bad = AsyncMock(side_effect=SourceUnavailable("Отчёт устарел"))
    monkeypatch.setattr("zakaz.fleet_store.HistoryStore.register_time", AsyncMock(return_value=NOW))
    monkeypatch.setattr(drive, "collect_drivematics_with_coverage", bad)
    good = AsyncMock(return_value=[STELS])
    monkeypatch.setattr(stels, "collect_stels", good)
    sessions = object()
    digest = await collect_digest(
        sessions, NOW, tmp_path / "reports.sqlite", morning_only=morning_only,
    )
    good.assert_awaited_once_with(sessions, NOW)
    assert bad.await_args.kwargs["report_sessions"] is not sessions
    expected_slot = NOW.replace(minute=0) if morning_only else None
    assert bad.await_args.kwargs["not_before"] == expected_slot
    assert digest.alerts[0].vehicle_key == STELS.vehicle_key
    assert "Отчёт устарел" in format_coverage(digest)
    assert not (tmp_path / "reports.sqlite").exists()


def test_recipient_settings():
    assert Settings(_env_file=None, engine_due_chat_id=None).engine_due_chat_id is None
    with pytest.raises(ValidationError, match="в группу"):
        Settings(_env_file=None, engine_due_chat_id=-100)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, engine_due_chat_id=0)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, engine_due_chat_id=2**63)
    assert Settings(_env_file=None, engine_due_chat_id=-100, engine_due_group_enabled=True).engine_due_chat_id == -100


def test_moscow_schedule_settings(monkeypatch):
    monkeypatch.delenv("ZAKAZ_ENGINE_DUE_HOUR_MSK", raising=False)
    monkeypatch.delenv("ZAKAZ_ENGINE_DUE_MINUTE_MSK", raising=False)
    settings = Settings(_env_file=None)
    assert settings.engine_due_time_msk == time(10, 30)
    assert _next_run(NOW, settings.engine_due_time_msk) == NOW + timedelta(days=1)
    assert _next_run(NOW - timedelta(seconds=1), settings.engine_due_time_msk) == NOW
    with pytest.raises(ValidationError):
        Settings(_env_file=None, engine_due_hour_msk=24)
    with pytest.raises(ValidationError):
        Settings(_env_file=None, engine_due_minute_msk=60)

    monkeypatch.setenv("ZAKAZ_ENGINE_DUE_HOUR_MSK", "10")
    assert Settings(_env_file=None).engine_due_time_msk == time(10)
    monkeypatch.setenv("ZAKAZ_ENGINE_DUE_MINUTE_MSK", "45")
    assert Settings(_env_file=None).engine_due_time_msk == time(10, 45)
    monkeypatch.delenv("ZAKAZ_ENGINE_DUE_HOUR_MSK")
    assert Settings(_env_file=None).engine_due_time_msk == time(10, 45)


@pytest.mark.parametrize(("roles", "expected"), [
    ([None], "inactive"), (["admin"], "inactive"), (["worker", None], "inactive"),
    (["worker", "worker"], "sent"),
])
async def test_only_the_selected_active_recipient(monkeypatch, roles, expected):
    import zakaz.engine_due_daily as daily
    import zakaz.engine_due_delivery as delivery

    digest = evaluate([DRIVE, STELS], {})
    collect = AsyncMock(return_value=digest)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(daily, "collect_digest", collect)
    monkeypatch.setattr(delivery, "deliver_digest", send)
    monkeypatch.setattr(delivery, "daily_done", AsyncMock(return_value=False))
    service = SimpleNamespace(sessions=object(), get_role=AsyncMock(side_effect=roles))
    settings = Settings(_env_file=None, engine_due_chat_id=10)
    bot = object()
    assert await check_daily(service, bot, settings, NOW - timedelta(seconds=1)) == "wait"
    assert await check_daily(service, bot, settings, NOW) == expected
    if expected == "sent":
        collect.assert_awaited_once_with(service.sessions, NOW, None, morning_only=True, deadline=NOW)
        send.assert_awaited_once_with(service.sessions, bot, 10, digest, NOW)
    else:
        send.assert_not_awaited()


async def test_pilot_starts_at_digest_time_on_the_configured_moscow_date(monkeypatch):
    import zakaz.engine_due_daily as daily
    import zakaz.engine_due_delivery as delivery

    monkeypatch.setenv("ZAKAZ_TELEMATICS_START_DATE", "2026-12-02")
    settings = Settings(_env_file=None, engine_due_chat_id=10)
    assert settings.telematics_start_date == date(2026, 12, 2)

    digest = evaluate([DRIVE], {})
    done = AsyncMock(return_value=False)
    collect = AsyncMock(return_value=digest)
    send = AsyncMock(return_value="sent")
    monkeypatch.setattr(delivery, "daily_done", done)
    monkeypatch.setattr(daily, "collect_digest", collect)
    monkeypatch.setattr(delivery, "deliver_digest", send)
    service = SimpleNamespace(sessions=object(), get_role=AsyncMock(return_value="worker"))
    bot = object()

    start_slot = NOW + timedelta(days=1)
    assert await check_daily(service, bot, settings, NOW + timedelta(hours=12)) == "wait"
    assert await check_daily(service, bot, settings, start_slot - timedelta(seconds=1)) == "wait"
    done.assert_not_awaited()
    service.get_role.assert_not_awaited()
    collect.assert_not_awaited()
    send.assert_not_awaited()

    assert await check_daily(service, bot, settings, start_slot) == "sent"
    collect.assert_awaited_once_with(service.sessions, start_slot, None, morning_only=True, deadline=start_slot)
    send.assert_awaited_once_with(service.sessions, bot, 10, digest, start_slot)


async def test_digest_that_finished_after_moscow_midnight_is_recalculated(monkeypatch):
    import zakaz.engine_due_daily as daily
    import zakaz.engine_due_delivery as delivery

    before = NOW.replace(hour=20, minute=59, second=59)
    send = AsyncMock()
    monkeypatch.setattr(delivery, "deliver_digest", send)
    monkeypatch.setattr(delivery, "daily_done", AsyncMock(return_value=False))
    monkeypatch.setattr(daily, "collect_digest", AsyncMock(return_value=evaluate([DRIVE], {})))
    service = SimpleNamespace(sessions=object(), get_role=AsyncMock(return_value="worker"))
    settings = Settings(_env_file=None, engine_due_chat_id=10)
    assert await check_daily(service, object(), settings, before,
                             clock=lambda: before + timedelta(seconds=2)) == "rollover"
    send.assert_not_awaited()


async def test_digest_waits_if_wall_clock_moves_before_send_time(monkeypatch):
    import zakaz.engine_due_daily as daily
    import zakaz.engine_due_delivery as delivery

    send = AsyncMock()
    monkeypatch.setattr(delivery, "deliver_digest", send)
    monkeypatch.setattr(delivery, "daily_done", AsyncMock(return_value=False))
    monkeypatch.setattr(daily, "collect_digest", AsyncMock(return_value=evaluate([DRIVE], {})))
    service = SimpleNamespace(sessions=object(), get_role=AsyncMock(return_value="worker"))
    settings = Settings(_env_file=None, engine_due_chat_id=10)
    assert await check_daily(
        service, object(), settings, NOW, clock=lambda: NOW - timedelta(seconds=1),
    ) == "wait"
    send.assert_not_awaited()


async def test_waiting_loop_detects_forward_clock_jump(monkeypatch):
    import zakaz.engine_due_daily as daily
    import zakaz.engine_due_delivery as delivery

    wall_clock = NOW - timedelta(hours=2)
    delays = []

    class Clock:
        @staticmethod
        def now(tz):
            return wall_clock.astimezone(tz)

    async def sleep(delay):
        nonlocal wall_clock
        delays.append(delay)
        if len(delays) == 1:
            wall_clock = NOW + timedelta(minutes=10)
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(daily, "datetime", Clock)
    monkeypatch.setattr(daily, "asyncio", SimpleNamespace(sleep=sleep))
    done = AsyncMock(return_value=True)
    monkeypatch.setattr(delivery, "daily_done", done)
    service = SimpleNamespace(sessions=object())
    settings = Settings(_env_file=None, engine_due_chat_id=10)
    with pytest.raises(asyncio.CancelledError):
        await engine_due_loop(service, object(), settings)
    assert delays[0] == 300
    done.assert_awaited_once_with(service.sessions, 10, wall_clock)
