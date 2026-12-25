import stat
import sys
from types import SimpleNamespace

import pytest
import typer
from dotenv import dotenv_values

from zakaz import cli
from zakaz.bot import check_bot_identity
from zakaz.setup import update_env


def test_env_update_preserves_other_values_and_removes_duplicate_assignments(tmp_path):
    path = tmp_path / ".env"
    path.write_text("# keep comment\nZAKAZ_BOT_TOKEN=old\nOTHER=keep\nexport ZAKAZ_BOT_TOKEN=stale\n")
    update_env(path, {"ZAKAZ_BOT_TOKEN": "12345:private-test-value"})
    values = dotenv_values(path)
    assert values["ZAKAZ_BOT_TOKEN"] == "12345:private-test-value"
    assert values["OTHER"] == "keep"
    assert path.read_text().count("ZAKAZ_BOT_TOKEN=") == 1
    assert "# keep comment" in path.read_text()
    if sys.platform != "win32":  # Windows uses ACLs instead of POSIX permission bits.
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_token_is_hidden_and_saved_only_to_env(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    token = "123456789:" + "B" * 35
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: token)
    cli.setup_token()
    assert dotenv_values(tmp_path / ".env")["ZAKAZ_BOT_TOKEN"] == token
    output = capsys.readouterr()
    assert token not in output.out + output.err


def test_invalid_token_does_not_replace_existing_secret(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / ".env"
    path.write_text("ZAKAZ_BOT_TOKEN=existing-value\n")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "invalid private input")
    with pytest.raises(typer.Exit):
        cli.setup_token()
    assert "existing-value" in path.read_text()
    assert "invalid private input" not in str(capsys.readouterr())


def test_env_rejects_line_injection(tmp_path):
    with pytest.raises(ValueError):
        update_env(tmp_path / ".env", {"ZAKAZ_BOT_TOKEN": "x\nZAKAZ_ADMIN_ID=123"})
    assert not (tmp_path / ".env").exists()


def test_env_does_not_follow_symlink(tmp_path, create_symlink):
    real = tmp_path / "real"
    real.write_text("unchanged")
    target = tmp_path / ".env"
    create_symlink(target, real)
    with pytest.raises(ValueError):
        update_env(target, {"ZAKAZ_BOT_TOKEN": "x"})
    assert real.read_text() == "unchanged"


def test_bot_identity_check_prevents_running_other_bot():
    check_bot_identity("sample_repair_bot", "@sample_repair_bot")
    with pytest.raises(ValueError, match="другому боту"):
        check_bot_identity("other_bot", "sample_repair_bot")
