"""Private Windows profile → preflight → exactly one mocked delivery."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from test_contract_check_package import _row, _save
from test_driver_pilot import NOW
from typer.testing import CliRunner

from zakaz import contract_check_delivery as channel
from zakaz import contract_check_preflight as check
from zakaz import contract_pilot_setup as setup
from zakaz.cli import app
from zakaz.contract_check_receipts import DeliveryLog
from zakaz.contract_check_source import BASES
from zakaz.maintenance import _publication_owner


def test_protected_route_used_for_both_commands_only_after_explicit_send(tmp_path_factory, monkeypatch):
    # Keep the deeply nested run-<sha256> package paths below Windows MAX_PATH.
    tmp_path = tmp_path_factory.mktemp("pc")
    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(NOW.timestamp(), tz)

    monkeypatch.setattr(check, "datetime", FixedClock)
    monkeypatch.setattr(channel, "_today", lambda: NOW)
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".private/contract-check-pilot"
    directory = root / "r"
    _save(directory, custom={base: [_row(end="2026-12-31")] for base in BASES[1:]})
    monkeypatch.setenv("ZAKAZ_BOT_TOKEN", "123456:" + "A" * 35)
    monkeypatch.setenv("ZAKAZ_BOT_USERNAME", "OrderTestBot")
    monkeypatch.setattr(setup, "_interactive", lambda: True)
    token = "234567:" + "B" * 35
    answers = iter(["@SyntheticCheckBot", token, "987654321", "ПОДТВЕРЖДАЮ 987654321"])
    monkeypatch.setattr(setup, "_read_hidden", lambda _: next(answers))
    vault = {}

    def protect(raw, *, protect):
        if protect:
            vault[b"protected"] = raw
            return b"protected"
        return vault[raw]

    monkeypatch.setattr(setup, "_dpapi", protect)
    chat = SimpleNamespace(id=987654321, type="private")

    def transmit(**kwargs):
        # A concurrent setup must not replace the recipient between reserve
        # and Telegram's acknowledgement, even for first-time configuration.
        with _publication_owner(root / "pilot-channel.dpapi") as acquired:
            assert not acquired
        return SimpleNamespace(chat=chat, message_id=15)

    bot = SimpleNamespace(
        get_me=AsyncMock(return_value=SimpleNamespace(username="SyntheticCheckBot", id=234567)),
        get_chat=AsyncMock(return_value=chat),
        send_document=AsyncMock(side_effect=transmit),
    )
    client = MagicMock()
    client.return_value.__aenter__.return_value = bot
    monkeypatch.setattr(channel, "Bot", client)
    cli = CliRunner()

    def invoke(*args, expected=0):
        result = cli.invoke(app, list(args))
        assert result.exit_code == expected, result.output
        assert all(v not in result.output for v in (token, "987654321", "SyntheticCheckBot"))
        return result.output

    invoke("contract-pilot-setup", str(directory))
    assert "3/3" in invoke("contract-pilot-check", str(directory))
    assert not DeliveryLog(directory).path.exists()
    assert not list(directory.rglob("delivery.json"))
    client.assert_not_called()
    invoke("contract-package", str(directory), str(NOW.date()), "--send")
    assert "подтверждена" in invoke("contract-pilot-check", str(directory), expected=1)
    invoke("contract-pilot-send", str(directory), "--send")
    client.assert_called_once_with(token)
    bot.send_document.assert_awaited_once()
    assert bot.send_document.await_args.kwargs["chat_id"] == 987654321
    (root / "pilot-channel.dpapi").write_bytes(b"damaged")
    invoke("contract-pilot-check", str(directory), expected=1)
    invoke("contract-pilot-send", str(directory), "--send", expected=1)
    client.assert_called_once()


def test_setup_cannot_accept_secret_as_a_command_line_argument(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(app, ["contract-pilot-setup", str(tmp_path), "--token", "dummy"])
    assert result.exit_code != 0 and not list(tmp_path.iterdir())
