import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMediaGroup
from pydantic import SecretStr
from test_driver_pilot import NOW

from zakaz import contract_check_delivery as delivery
from zakaz import contract_check_dispatch as dispatch
from zakaz.contract_check_receipts import DeliveryLog
from zakaz.contract_check_source import BASES

DAY = NOW.date()


def message(number):
    return SimpleNamespace(
        message_id=number, chat=SimpleNamespace(id=42, type="private"), media_group_id="a",
    )


@pytest.fixture
def channel(tmp_path, monkeypatch):
    cfg = SimpleNamespace(
        contract_check_pilot_dir=tmp_path, contract_pilot_bot_token=SecretStr("234567:" + "B" * 35),
        contract_pilot_bot_username="ContractTestBot", contract_pilot_chat_id=42,
        contract_pilot_all_bases_version="v1", bot_token=SecretStr("123456:" + "A" * 35),
        bot_username="OrderTestBot",
    )
    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(username="ContractTestBot", id=234567)),
        get_chat=AsyncMock(return_value=SimpleNamespace(id=42, type="private")),
        send_media_group=AsyncMock(return_value=[message(91), message(92)]),
        send_document=AsyncMock(return_value=message(93)), send_message=AsyncMock(),
    )
    api = MagicMock()
    api.return_value.__aenter__.return_value = bot
    monkeypatch.setattr(delivery, "Bot", api)
    monkeypatch.setattr(delivery, "_today", lambda: NOW)
    monkeypatch.setattr(dispatch, "load_pilot_settings", lambda directory: cfg)
    runs = {base: str(i) * 64 for i, base in enumerate(BASES)}
    for base, run_id in runs.items():
        folder = tmp_path / DAY.isoformat() / base
        folder.mkdir(parents=True)
        (folder / "state.json").write_text(json.dumps({
            "status": "complete", "package": "run-" + run_id, "run_id": run_id,
        }), encoding="utf-8")
    bundle = SimpleNamespace(
        day=DAY, run_ids=runs, access_fingerprint=dispatch.pilot_access(cfg).fingerprint,
        caption="short", documents=(("all.txt", b"full list"), ("expired.xlsx", b"workbook")),
        baseline="baseline",
    )
    return bot, cfg, bundle


@pytest.mark.parametrize("value", [True, 1.0, "42.0", " 42", "0042", "+42", "42\n"])
def test_pilot_id_never_coerces_invalid_recipient(value):
    with pytest.raises(ValueError):
        delivery.ContractDeliverySettings(_env_file=None, contract_pilot_chat_id=value)
    assert delivery.ContractDeliverySettings(_env_file=None, contract_pilot_chat_id="42").contract_pilot_chat_id == 42


async def test_repeated_delivery_never_calls_telegram_again(tmp_path, channel):
    bot, _, bundle = channel
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)
    bot.get_me.side_effect = AssertionError("no second handshake")
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)
    bot.get_me.assert_awaited_once()


async def test_rotated_token_for_order_bot_rejected_before_connection(tmp_path, channel):
    bot, cfg, bundle = channel
    cfg.contract_pilot_bot_token = SecretStr("123456:" + "C" * 35)
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    bot.get_me.assert_not_awaited()


async def test_response_with_unexpected_bot_number_is_rejected(tmp_path, channel):
    bot, _, bundle = channel
    bot.get_me.return_value.id = 345678
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    bot.get_chat.assert_not_awaited()
    assert not DeliveryLog(tmp_path).path.exists()


async def test_rights_change_while_waiting_for_receipt_lock_does_not_consume_slot(
    tmp_path, channel, monkeypatch,
):
    from contextlib import contextmanager

    bot, cfg, bundle = channel
    transaction = DeliveryLog._transaction

    @contextmanager
    def revoke(self, *, read_only=False):
        with transaction(self, read_only=read_only) as db:
            if not read_only:
                cfg.contract_pilot_all_bases_version = "revoked"
            yield db

    with monkeypatch.context() as patch:
        patch.setattr(DeliveryLog, "_transaction", revoke)
        with pytest.raises(ValueError):
            await dispatch.send_prepared(tmp_path, bundle)
    bot.send_media_group.assert_not_awaited()
    assert not list(tmp_path.rglob("delivery.json"))
    cfg.contract_pilot_all_bases_version = "v1"
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)


def test_preflight_cli_does_not_inherit_missing_credentials_or_expose_ids(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from zakaz.cli import app

    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_CHAT_ID", "PRIVATE-INVALID-ID")
    monkeypatch.setattr(delivery, "Bot", MagicMock(side_effect=AssertionError))
    result = CliRunner().invoke(app, ["contract-pilot-check", str(tmp_path)])
    assert result.exit_code == 1
    assert "Telegram не вызывался" in result.output and "PRIVATE" not in result.output
    assert not list(tmp_path.iterdir())
    delivery.Bot.assert_not_called()


async def test_two_triggers_one_group_one_baseline_and_no_legacy_bypass(tmp_path, channel):
    bot, cfg, bundle = channel
    tasks = [dispatch.send_prepared(tmp_path, bundle) for _ in range(2)]
    result = await asyncio.gather(*tasks, return_exceptions=True)
    assert (91, 92) in result
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)
    bot.send_media_group.assert_awaited_once()
    docs = bot.send_media_group.await_args.kwargs["media"]
    assert [(d.media.data, d.caption) for d in docs] == [(b"full list", "short"), (b"workbook", None)]
    log = DeliveryLog(tmp_path)
    assert log.previous(42, DAY + timedelta(days=1)) == "baseline"
    assert b"full list" not in log.path.read_bytes()
    with pytest.raises(ValueError):
        await delivery._send_once(bot, 42, tmp_path / DAY.isoformat(), "legacy")
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("reason", ["wrong_bot", "order_bot", "group", "chat_changed",
                                   "scope", "day", "missing", "folder"])
async def test_access_and_sources_rechecked_before_network_send(tmp_path, channel, monkeypatch, reason):
    bot, cfg, bundle = channel
    if reason == "wrong_bot":
        bot.get_me.return_value.username = "other"
    elif reason == "order_bot":
        cfg.bot_token = cfg.contract_pilot_bot_token
    elif reason == "group":
        bot.get_chat.return_value.type = "group"
    elif reason == "chat_changed":
        bot.get_chat.return_value.id = 43
    elif reason == "scope":
        def revoke(_):
            cfg.contract_pilot_all_bases_version = "v2"
            return SimpleNamespace(id=42, type="private")
        bot.get_chat.side_effect = revoke
    elif reason == "day":
        monkeypatch.setattr(delivery, "_today", lambda: NOW + timedelta(days=1))
    elif reason == "missing":
        (tmp_path / DAY.isoformat() / "Beta/state.json").write_text("{}", encoding="utf-8")
    elif reason == "folder":
        cfg.contract_check_pilot_dir = tmp_path / "other"
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    bot.send_media_group.assert_not_awaited()
    bot.send_document.assert_not_awaited()
    assert not DeliveryLog(tmp_path).path.exists()


@pytest.mark.parametrize("fail", ["timeout", "partial", "duplicate", "wrong_chat", "wrong_group", "cancel"])
async def test_uncertain_group_stays_blocked_after_restart(tmp_path, channel, fail):
    bot, _, bundle = channel
    if fail == "partial":
        bot.send_media_group.return_value = [message(91)]
    elif fail == "duplicate":
        bot.send_media_group.return_value = [message(91), message(91)]
    elif fail == "wrong_chat":
        bot.send_media_group.return_value[-1].chat.id = 43
    elif fail == "wrong_group":
        bot.send_media_group.return_value[-1].media_group_id = "other"
    else:
        bot.send_media_group.side_effect = TimeoutError if fail == "timeout" else asyncio.CancelledError
    with pytest.raises((ValueError, asyncio.CancelledError)):
        await dispatch.send_prepared(tmp_path, bundle)
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    assert DeliveryLog(tmp_path).previous(42, DAY + timedelta(days=1)) is None
    bot.send_media_group.assert_awaited_once()


async def test_single_workbook_explicit_rate_limit_then_resume(tmp_path, channel, monkeypatch):
    bot, _, bundle = channel
    bundle.documents = bundle.documents[1:]
    stamp = 5
    monkeypatch.setattr(dispatch, "time", lambda: stamp)
    bot.send_document.side_effect = TelegramRetryAfter(
        method=SendMediaGroup.model_construct(), message="wait", retry_after=10,
    )
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    bot.send_document.side_effect = None
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    stamp = 15
    assert await dispatch.send_prepared(tmp_path, bundle) == (93,)
    assert bot.send_document.await_count == 2
    assert bot.send_document.await_args.kwargs["caption"] == bundle.caption


@pytest.mark.parametrize("keep", ["message_ids", "baseline"])
async def test_conflicting_retry_receipt_never_replays_pilot(tmp_path, channel, keep):
    import sqlite3

    from test_contract_check_package import _row, _save

    from zakaz.contract_check_preflight import check_pilot_readiness

    bot, cfg, _ = channel
    rows = [_row(f"С{i:03}АА777", number=f"Номер-{i}") for i in range(101, 131)]
    _save(tmp_path, custom={"Gamma": rows})
    log = DeliveryLog(tmp_path)
    assert check_pilot_readiness(tmp_path, settings=cfg, now=NOW).local_ready
    assert not log.path.exists()
    bundle = dispatch.prepare(tmp_path, DAY, dispatch.pilot_access(cfg))
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)
    media = bot.send_media_group.await_args.kwargs["media"]
    assert tuple(part.media.data for part in media) == tuple(data for _, data in bundle.documents)
    assert await dispatch.send_prepared(tmp_path, bundle) == (91, 92)

    # A rejected request cannot also have evidence of a successful delivery.
    with sqlite3.connect(log.path) as db:
        db.execute(
            """UPDATE deliveries SET state='retry', retry_at=1,
               message_ids=CASE WHEN ?='message_ids' THEN message_ids END,
               baseline=CASE WHEN ?='baseline' THEN baseline END""",
            (keep, keep),
        )
    before = log.path.read_bytes()
    assert not check_pilot_readiness(tmp_path, settings=cfg, now=NOW).local_ready
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    with pytest.raises(ValueError):
        log.reserve(dispatch._delivery_item(bundle, cfg.contract_pilot_chat_id), now=NOW.timestamp())
    assert log.path.read_bytes() == before
    bot.get_me.assert_awaited_once()
    bot.send_media_group.assert_awaited_once()


@pytest.mark.parametrize("ids", ["[]", "[1]", "[false,2]", "[3,3]", "{}", "[1,-1]"])
async def test_malformed_sent_receipt_is_not_authorization_to_resend(tmp_path, channel, ids):
    import sqlite3

    bot, _, bundle = channel
    await dispatch.send_prepared(tmp_path, bundle)
    log = DeliveryLog(tmp_path)
    with sqlite3.connect(log.path) as db:
        db.execute("UPDATE deliveries SET message_ids=?", (ids,))
    with pytest.raises(ValueError):
        await dispatch.send_prepared(tmp_path, bundle)
    with pytest.raises(ValueError):
        log.previous(42, DAY + timedelta(days=1))
    bot.send_media_group.assert_awaited_once()


def test_offline_preview_and_both_cli_routes_share_verified_package(tmp_path, channel, monkeypatch):
    from test_contract_check_package import _row, _save
    from typer.testing import CliRunner

    from zakaz.cli import app

    bot, cfg, _ = channel
    monkeypatch.setattr(delivery, "ContractDeliverySettings", lambda: cfg)
    _save(tmp_path, custom={base: [_row(end="2026-12-31")] for base in BASES[1:]})
    preview = tmp_path / "local"
    runner = CliRunner()
    command = ["contract-package", str(tmp_path), DAY.isoformat()]
    result = runner.invoke(app, [*command, "--output", str(preview)])
    assert result.exit_code == 0, result.output
    assert not DeliveryLog(tmp_path).path.exists()
    assert (preview / "caption.txt").is_file()
    bot.get_me.assert_not_awaited()
    legacy = ["contract-pilot-send", str(tmp_path), "--send"]
    cfg.contract_pilot_all_bases_version = None
    for args in (legacy, [*command, "--send"]):
        assert runner.invoke(app, args).exit_code != 0
    bot.get_me.assert_not_awaited()
    cfg.contract_pilot_all_bases_version = "v1"
    for args in (legacy, [*command, "--send"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
    bot.send_document.assert_awaited_once()
    assert bot.send_document.await_args.kwargs["document"].data == next(preview.glob("*.xlsx")).read_bytes()
    bot.send_message.assert_not_awaited()
