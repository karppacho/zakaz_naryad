import json
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr
from typer.testing import CliRunner

from zakaz import contract_check_delivery as delivery
from zakaz.cli import app
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_rules import reconcile_contracts

DAY = date(2026, 12, 9)


def _record_completed_base(directory, base, *, day=DAY, mode="journal", plate_count=1):
    collected_at = datetime.fromisoformat(f"{day.isoformat()}T12:00:00+03:00")
    run_id = f"{base}-{day}"
    plates = [f"А{number:03}АА77" for number in range(100, 100 + plate_count)]
    result = reconcile_contracts(
        base=base, as_of=day, source=run_id, deadline_source=mode,
        status_rows=[
            {"plate": plate, "driver": "Первый Тестовый Водитель", "status": "На линии"}
            for plate in plates
        ],
        contract_rows=[
            {"plate": plate, "driver": "Второй Тестовый Водитель", "status": "Действующий",
             "number": f"ТЕСТ-{plate}", "starts_on": "2026-11-01", "ends_on": "2027-01-01"}
            for plate in plates
        ],
    )
    ContractCheckHistory(directory / "history.sqlite3").record_run(
        result, run_id=run_id, collected_at=collected_at, exports={
            name: {
                "base": base, "run_id": run_id, "as_of": day.isoformat(), "complete": True,
                "captured_at": collected_at.isoformat(), "row_count": plate_count,
                "expected_row_count": plate_count, "sha256": "a" * 64,
            }
            for name in ("vehicles", "contracts")
        },
    )
    state = directory / day.isoformat() / base / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"status": "complete", "run_id": run_id}), encoding="utf-8")


@pytest.fixture
def fake_telegram(monkeypatch):
    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(username="ContractTestBot")),
        get_chat=AsyncMock(return_value=SimpleNamespace(id=42, type="private")),
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=91)),
        send_document=AsyncMock(return_value=SimpleNamespace(message_id=92)),
    )
    api = MagicMock()
    api.return_value.__aenter__.return_value = bot
    settings = SimpleNamespace(
        bot_token=None, bot_username=None,
        contract_pilot_bot_token=SecretStr("fake"),
        contract_pilot_bot_username="ContractTestBot", contract_pilot_chat_id=42,
    )
    monkeypatch.setattr(delivery, "Bot", api)
    monkeypatch.setattr(delivery, "ContractDeliverySettings", lambda: settings)
    monkeypatch.setattr(delivery, "_today", lambda: SimpleNamespace(date=lambda: DAY))
    return bot, api


def _send(directory):
    return CliRunner().invoke(app, ["contract-pilot-send", str(directory), "--send"])


def test_contract_pilot_send_without_flag_never_calls_telegram(tmp_path, monkeypatch):
    day = date(2026, 12, 9)
    monkeypatch.setattr(delivery, "_today", lambda: SimpleNamespace(date=lambda: day))
    checked = []

    def body(directory, as_of):
        checked.append((directory, as_of))
        return "three bases ready"

    api = MagicMock()
    monkeypatch.setattr(delivery, "_body", body)
    monkeypatch.setattr(delivery, "Bot", api)

    result = CliRunner().invoke(app, ["contract-pilot-send", str(tmp_path)])

    assert result.exit_code == 0
    assert checked == [(tmp_path.resolve(), day)]
    api.assert_not_called()


async def test_contract_digest_receipt_rejects_another_chat(tmp_path):
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=91)))
    assert await delivery._send_once(bot, 42, tmp_path, "digest") == 91
    with pytest.raises(ValueError):
        await delivery._send_once(bot, 43, tmp_path, "digest")
    bot.send_message.assert_awaited_once_with(42, "digest", parse_mode=None)


@pytest.mark.parametrize("mode", ["cards", "journal"])
async def test_digest_contains_all_three_complete_reports_and_does_not_repeat(tmp_path, fake_telegram, mode):
    bot, api = fake_telegram
    for base in ("Alpha", "Beta", "Gamma"):
        _record_completed_base(tmp_path, base, mode=mode)
    # These legacy snapshots can be inspected but cannot authorize a live command.
    assert _send(tmp_path).exit_code == 1
    api.assert_not_called()
    body = delivery._body(tmp_path, DAY)
    for _ in range(2):
        assert await delivery._send_once(bot, 42, tmp_path / DAY.isoformat(), body) == 91
    bot.send_message.assert_awaited_once()
    bot.send_document.assert_not_awaited()
    chat_id, body = bot.send_message.await_args.args
    assert chat_id == 42
    for base in ("Alpha", "Beta", "Gamma"):
        assert f"{base} · 2026-12-09" in body
    for detail in (
        "А100АА77", "Первый Тестовый Водитель", "Второй Тестовый Водитель",
        "Договор № ТЕСТ-А100АА77", "Действующий", "по 2027-01-01",
        "Действующий договор оформлен на другого водителя",
    ):
        assert body.count(detail) >= 3


@pytest.mark.parametrize("invalid", ["other_day", "missing", "different_mode", "unfinished"])
def test_no_telegram_without_three_full_reports_of_one_day_and_mode(tmp_path, fake_telegram, invalid):
    bot, api = fake_telegram
    _record_completed_base(tmp_path, "Alpha")
    _record_completed_base(tmp_path, "Beta")
    if invalid == "other_day":
        _record_completed_base(tmp_path, "Gamma", day=date(2026, 12, 8))
    elif invalid == "different_mode":
        _record_completed_base(tmp_path, "Gamma", mode="cards")
    elif invalid == "unfinished":
        _record_completed_base(tmp_path, "Gamma")
        state = tmp_path / DAY.isoformat() / "Gamma" / "state.json"
        state.write_text(json.dumps({"status": "captured", "run_id": f"Gamma-{DAY}"}), encoding="utf-8")
    with pytest.raises(ValueError):
        delivery._body(tmp_path, DAY)
    result = _send(tmp_path)
    assert result.exit_code == 1
    api.assert_not_called()
    bot.send_message.assert_not_awaited()
    bot.send_document.assert_not_awaited()


async def test_long_digest_is_one_document_without_truncating_the_last_base(tmp_path, fake_telegram):
    bot, _ = fake_telegram
    for base in ("Alpha", "Beta", "Gamma"):
        _record_completed_base(tmp_path, base, plate_count=20)
    await delivery._send_once(bot, 42, tmp_path / DAY.isoformat(), delivery._body(tmp_path, DAY))
    bot.send_message.assert_not_awaited()
    bot.send_document.assert_awaited_once()
    chat_id, file = bot.send_document.await_args.args
    assert chat_id == 42
    assert file.filename == "contract-check-2026-12-09.txt"
    body = file.data.decode("utf-8")
    assert len(body.encode("utf-16-le")) // 2 > 4096
    assert "Договор № ТЕСТ-А119АА77" in body.split("Gamma · 2026-12-09")[-1]


async def test_unknown_delivery_result_prevents_repeating_the_send(tmp_path, fake_telegram):
    bot, _ = fake_telegram
    for base in ("Alpha", "Beta", "Gamma"):
        _record_completed_base(tmp_path, base)
    bot.send_message.side_effect = TimeoutError
    body = delivery._body(tmp_path, DAY)
    with pytest.raises(ValueError, match="Доставка не подтверждена"):
        await delivery._send_once(bot, 42, tmp_path / DAY.isoformat(), body)
    receipt = tmp_path / DAY.isoformat() / "delivery.json"
    assert json.loads(receipt.read_text(encoding="utf-8"))["status"] == "pending"
    with pytest.raises(ValueError, match="Предыдущая доставка не подтверждена"):
        await delivery._send_once(bot, 42, tmp_path / DAY.isoformat(), body)
    bot.send_message.assert_awaited_once()
