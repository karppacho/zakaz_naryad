import json
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zakaz import contract_check_delivery as channel
from zakaz import contract_pilot_setup as setup
from zakaz.contract_check_dispatch import pilot_access

_MAIN = "123456:" + "A" * 35
_TOKEN = "234567:" + "B" * 35
_NAME = "@SyntheticCheckBot"
_CHAT = "987654321"
_YES = "ПОДТВЕРЖДАЮ " + _CHAT


def _answers(monkeypatch, *values):
    reader = Mock(side_effect=values or [_NAME, _TOKEN, _CHAT, _YES])
    monkeypatch.setattr(setup, "_read_hidden", reader)
    return reader


def _no_secrets(text):
    for private in (_MAIN, _TOKEN, _CHAT, _NAME, "PRIVATE"):
        assert private not in text


@pytest.fixture
def local(tmp_path, monkeypatch, capsys, caplog):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / ".private" / "contract-check-pilot"
    source = root / "recheck-test"
    source.mkdir(parents=True)
    (source / "history.sqlite3").write_bytes(b"untouched fixture")
    monkeypatch.setenv("ZAKAZ_BOT_TOKEN", _MAIN)
    monkeypatch.setenv("ZAKAZ_BOT_USERNAME", "OrderTestBot")
    monkeypatch.setattr(setup, "_interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("unhidden input"))
    monkeypatch.setattr("getpass.getpass", lambda *_: pytest.fail("unsafe fallback"))
    bot = Mock(side_effect=AssertionError("unexpected Telegram client"))
    monkeypatch.setattr(channel, "Bot", bot)
    vault = {}

    def fake_protection(raw, *, protect):
        if not protect:
            return vault[raw]
        key = b"synthetic ciphertext" + bytes([len(vault)])
        vault[key] = raw
        return key

    monkeypatch.setattr(setup, "_dpapi", fake_protection)
    yield SimpleNamespace(
        root=root, source=source, vault=vault, profile=root / "pilot-channel.dpapi",
    )
    out = capsys.readouterr()
    _no_secrets(out.out + out.err + caplog.text)
    bot.assert_not_called()
    assert not (tmp_path / ".env").exists()
    assert (source / "history.sqlite3").read_bytes() == b"untouched fixture"
    assert not list(tmp_path.rglob("delivery.json"))
    assert not list(tmp_path.rglob("contract-deliveries.sqlite3"))


@pytest.mark.parametrize("use_root", [True, False])
def test_hidden_setup_pins_the_existing_source_without_a_plaintext_file(local, monkeypatch, use_root):
    source = local.root if use_root else local.source
    reader = _answers(monkeypatch)
    assert setup.setup_pilot(source) is None
    assert reader.call_count == 4
    _no_secrets(str(reader.call_args_list))
    for name in ("Alpha", "Beta", "Gamma"):
        assert name in reader.call_args_list[-1].args[0]
    assert local.profile.read_bytes() in local.vault
    assert list(local.root.rglob("*.dpapi")) == [local.profile]
    for file in local.root.rglob("*"):
        if file.is_file():
            _no_secrets(file.read_bytes().decode("utf-8", errors="ignore"))
    cfg = setup.load_pilot_settings(source)
    assert cfg.contract_check_pilot_dir == source
    assert cfg.contract_pilot_bot_token.get_secret_value() == _TOKEN
    assert cfg.contract_pilot_chat_id == int(_CHAT)
    assert cfg.contract_pilot_bot_username.lstrip("@") == _NAME[1:]
    access = pilot_access(cfg)
    assert access.full_scope and not access.include_debt_comment and not access.include_work_conditions
    assert setup.load_pilot_settings(source).contract_pilot_all_bases_version == access.version


def test_no_profile_preserves_environment_mode_and_does_not_create_any_files(local, monkeypatch):
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_CHAT_ID", "45")
    monkeypatch.setenv("ZAKAZ_CONTRACT_CHECK_PILOT_DIR", str(local.source))
    cfg = setup.load_pilot_settings(local.source)
    assert cfg.contract_pilot_chat_id == 45 and cfg.contract_check_pilot_dir == local.source
    assert not local.profile.exists() and not local.vault


def _legacy_env(monkeypatch, source):
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_BOT_TOKEN", "456789:" + "C" * 35)
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_BOT_USERNAME", "LegacyTestBot")
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_CHAT_ID", "45")
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_ALL_BASES_VERSION", "old")
    monkeypatch.setenv("ZAKAZ_CONTRACT_CHECK_PILOT_DIR", str(source))


def _directory_link(link, target):
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if sys.platform != "win32" or error.winerror != 1314:
            raise
        # A local directory junction exercises the same canonicalization when
        # the test account lacks SeCreateSymbolicLinkPrivilege.
        import _winapi

        _winapi.CreateJunction(str(target), str(link))


@pytest.mark.parametrize("use_root", [True, False])
@pytest.mark.parametrize("alias", [True, False])
def test_real_source_profile_cannot_be_bypassed_from_foreign_cwd(
    local, tmp_path, monkeypatch, use_root, alias,
):
    source = local.root if use_root else local.source
    _answers(monkeypatch)
    setup.setup_pilot(source)
    other = tmp_path / "unrelated"
    other.mkdir()
    if alias:
        link = tmp_path / "alias"
        _directory_link(link, source)
        source = link
    _legacy_env(monkeypatch, source)
    monkeypatch.chdir(other)
    with pytest.raises(ValueError):
        setup.load_pilot_settings(source)
    assert not list(other.iterdir())


@pytest.mark.parametrize("use_root", [True, False])
def test_first_profile_cannot_be_created_during_environment_delivery(
    local, tmp_path, monkeypatch, use_root,
):
    source = local.root if use_root else local.source
    _legacy_env(monkeypatch, source)
    other = tmp_path / "unrelated"
    other.mkdir()
    monkeypatch.chdir(other)
    assert setup.load_pilot_settings(source).contract_pilot_chat_id == 45
    assert not list(local.root.glob("*.lock"))  # Checking readiness never acquires the lock.
    with setup.pilot_channel_guard(source):
        assert not list(other.iterdir())
        monkeypatch.chdir(tmp_path)
        _answers(monkeypatch)
        with pytest.raises(ValueError):
            setup.setup_pilot(source)
        assert not local.profile.exists()
    _answers(monkeypatch)
    setup.setup_pilot(source)
    assert setup.load_pilot_settings(source).contract_pilot_chat_id == int(_CHAT)


def test_guard_pins_profile_even_via_alias_and_releases_after_exception(local, tmp_path, monkeypatch):
    _answers(monkeypatch)
    setup.setup_pilot(local.source)
    original = local.profile.read_bytes()
    alias = tmp_path / "alias"
    _directory_link(alias, local.source)
    with pytest.raises(RuntimeError, match="dispatch interrupted"):
        with setup.pilot_channel_guard(alias):
            assert setup.load_pilot_settings(alias).contract_pilot_chat_id == int(_CHAT)
            _answers(monkeypatch, "ЗАМЕНИТЬ", _NAME, _TOKEN, _CHAT, _YES)
            with pytest.raises(ValueError):
                setup.setup_pilot(local.source)
            assert local.profile.read_bytes() == original
            raise RuntimeError("dispatch interrupted")
    _answers(monkeypatch, "ЗАМЕНИТЬ", _NAME, _TOKEN, _CHAT, _YES)
    setup.setup_pilot(local.source)
    assert local.profile.read_bytes() != original


def test_external_legacy_guard_never_creates_a_directory_or_lock(local, tmp_path, monkeypatch):
    source, other = tmp_path / "external", tmp_path / "unrelated"
    source.mkdir()
    other.mkdir()
    monkeypatch.chdir(other)
    _legacy_env(monkeypatch, source)
    with setup.pilot_channel_guard(source):
        assert setup.load_pilot_settings(source).contract_pilot_chat_id == 45
    assert not list(source.iterdir()) and not list(other.iterdir()) and not list(local.root.glob("*.lock"))


def test_fixed_profile_cannot_be_bypassed_by_another_source_or_cloned_folder(local, monkeypatch, tmp_path):
    _answers(monkeypatch)
    setup.setup_pilot(local.source)
    old = local.profile.read_bytes()
    copy = local.root / "other"
    shutil.copytree(local.source, copy)
    reader = _answers(monkeypatch, "ЗАМЕНИТЬ", _NAME, _TOKEN, _CHAT, _YES)
    for candidate in (local.root, copy):
        with pytest.raises(ValueError):
            setup.load_pilot_settings(candidate)
        with pytest.raises(ValueError):
            setup.setup_pilot(candidate)
    assert local.profile.read_bytes() == old
    other_project = tmp_path / "other-project"
    copied_root = other_project / ".private" / "contract-check-pilot"
    shutil.copytree(local.root, copied_root)
    monkeypatch.chdir(other_project)
    with pytest.raises(ValueError):
        setup.load_pilot_settings(copied_root / "recheck-test")
    reader.assert_not_called()


def test_loaded_profile_wins_over_stale_env_but_conflicting_source_is_blocked(local, monkeypatch):
    _answers(monkeypatch)
    setup.setup_pilot(local.source)
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_CHAT_ID", "PRIVATE-BAD")
    monkeypatch.setenv("ZAKAZ_CONTRACT_PILOT_BOT_TOKEN", _MAIN)
    assert setup.load_pilot_settings(local.source).contract_pilot_chat_id == int(_CHAT)
    monkeypatch.setenv("ZAKAZ_CONTRACT_CHECK_PILOT_DIR", str(local.root))
    with pytest.raises(ValueError):
        setup.load_pilot_settings(local.source)
    with pytest.raises(ValueError):
        setup.setup_pilot(local.source)


@pytest.mark.parametrize("bad", ["absent", "outside", "no_history", "nested", "env", "not_tty"])
def test_setup_requires_interactive_existing_local_storage_before_prompt(local, monkeypatch, tmp_path, bad):
    reader = _answers(monkeypatch)
    source = local.source
    if bad == "absent":
        source = local.root / "missing"
    elif bad == "outside":
        source = tmp_path
    elif bad == "no_history":
        source = local.root / "empty"
        source.mkdir()
    elif bad == "nested":
        source = local.source / "child"
        source.mkdir()
        (source / "history.sqlite3").touch()
    elif bad == "env":
        monkeypatch.setenv("ZAKAZ_CONTRACT_CHECK_PILOT_DIR", str(local.root))
    else:
        monkeypatch.setattr(setup, "_interactive", lambda: False)
    with pytest.raises(ValueError):
        setup.setup_pilot(source)
    reader.assert_not_called()
    assert not local.profile.exists() and not (local.root / "missing").exists()


@pytest.mark.parametrize("data", [
    [_NAME, _TOKEN, _CHAT, ""], [_NAME, _TOKEN, _CHAT, "ДА"],
    [_NAME, _TOKEN, _CHAT, "ПОДТВЕРЖДАЮ 12345"], [_NAME, _TOKEN, "0", _YES],
    [_NAME, _TOKEN, "-4", _YES], [_NAME, _TOKEN, "1.5", _YES],
    [_NAME, _MAIN, _CHAT, _YES], [_NAME, "123456:" + "C" * 35, _CHAT, _YES],
    ["@ordertestbot", _TOKEN, _CHAT, _YES], [_NAME, "PRIVATE", _CHAT, _YES],
    [_NAME, EOFError("PRIVATE")], [_NAME, KeyboardInterrupt()], [_NAME, RuntimeError("PRIVATE")],
])
def test_no_secret_leaks_or_write_on_failed_identity_consent_or_console(local, monkeypatch, data):
    _answers(monkeypatch, *data)
    with pytest.raises(ValueError) as error:
        setup.setup_pilot(local.source)
    _no_secrets(str(error.value))
    assert not local.profile.exists() and not local.vault


def test_only_explicit_replacement_changes_rights_and_failed_publish_keeps_old_profile(local, monkeypatch):
    _answers(monkeypatch)
    setup.setup_pilot(local.source)
    original = local.profile.read_bytes()
    cfg = setup.load_pilot_settings(local.source)
    _answers(monkeypatch, "Нет")
    with pytest.raises(ValueError):
        setup.setup_pilot(local.source)
    assert local.profile.read_bytes() == original
    with monkeypatch.context() as patch:
        _answers(patch, "ЗАМЕНИТЬ", _NAME, _TOKEN, _CHAT, _YES)
        patch.setattr(os, "replace", Mock(side_effect=OSError("PRIVATE")))
        with pytest.raises(ValueError) as error:
            setup.setup_pilot(local.source)
        _no_secrets(str(error.value))
    assert local.profile.read_bytes() == original
    assert not list(local.root.glob("*.tmp"))
    _answers(monkeypatch, "ЗАМЕНИТЬ", _NAME, _TOKEN, _CHAT, _YES)
    setup.setup_pilot(local.source)
    assert local.profile.read_bytes() != original
    assert setup.load_pilot_settings(local.source).contract_pilot_all_bases_version != cfg.contract_pilot_all_bases_version


@pytest.mark.parametrize("damage", ["unknown", "not_json", "schema", "right", "wrong_chat", "reused_bot"])
def test_invalid_saved_profile_never_falls_back_to_environment(local, monkeypatch, damage):
    _answers(monkeypatch)
    setup.setup_pilot(local.source)
    key = local.profile.read_bytes()
    payload = json.loads(local.vault[key])
    if damage == "unknown":
        local.profile.write_bytes(b"other encrypted data")
    elif damage == "not_json":
        local.vault[key] = b"PRIVATE"
    elif damage == "reused_bot":
        monkeypatch.setenv("ZAKAZ_BOT_TOKEN", _TOKEN)
    else:
        payload.update({"schema": 2} if damage == "schema" else
                       {"rights": ""} if damage == "right" else {"chat_id": True})
        local.vault[key] = json.dumps(payload).encode()
    with pytest.raises(ValueError) as error:
        setup.load_pilot_settings(local.source)
    _no_secrets(str(error.value))


def test_dpapi_failures_leave_no_plaintext_or_profile(local, monkeypatch):
    _answers(monkeypatch)
    monkeypatch.setattr(setup, "_dpapi", Mock(side_effect=OSError("PRIVATE " + _TOKEN)))
    with pytest.raises(ValueError) as error:
        setup.setup_pilot(local.source)
    _no_secrets(str(error.value))
    assert not local.profile.exists()


def test_concurrent_first_setup_is_never_replaced_without_confirmation(local, monkeypatch):
    def competing_configuration(prompt):
        if "ПОДТВЕРЖДАЮ" in prompt:
            local.profile.write_bytes(b"another configuration")
        return next(answers)

    answers = iter([_NAME, _TOKEN, _CHAT, _YES])
    monkeypatch.setattr(setup, "_read_hidden", competing_configuration)
    with pytest.raises(ValueError):
        setup.setup_pilot(local.source)
    assert local.profile.read_bytes() == b"another configuration"


@pytest.mark.parametrize("layout", ["checkout", "kit", "broken_console"])
def test_hidden_console_uses_trusted_helper_without_fallback(local, tmp_path, monkeypatch, layout):
    checkout = Path(__file__).resolve().parents[1]
    installed = Path(setup.__file__).resolve().parents[2].name == ".bot-source"
    if layout == "kit" and not installed:
        kit = tmp_path / "synthetic-kit"
        kit.mkdir()
        shutil.copyfile(checkout / "tools/windows_1c/secret_input.py", kit / "secret_input.py")
        monkeypatch.setattr(setup, "__file__", str(kit / ".bot-source/src/zakaz/contract_pilot_setup.py"))
    elif layout == "checkout" and installed:
        monkeypatch.setattr(setup, "__file__", str(checkout / "src/zakaz/contract_pilot_setup.py"))
    (tmp_path / "secret_input.py").write_text("raise AssertionError('untrusted helper')", encoding="utf-8")
    keys = iter("\r".join([_NAME, _TOKEN, _CHAT, _YES, ""]))
    displayed = []

    def getwch():
        if layout == "broken_console":
            raise OSError("PRIVATE")
        return next(keys)

    if sys.platform == "win32":
        import msvcrt

        # Keep the OS file-locking API used for publication intact.
        monkeypatch.setattr(msvcrt, "getwch", getwch)
        monkeypatch.setattr(msvcrt, "putwch", displayed.append)
    else:
        monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(getwch=getwch, putwch=displayed.append))
    if layout == "broken_console":
        with pytest.raises(ValueError) as error:
            setup.setup_pilot(local.source)
        _no_secrets(str(error.value))
        assert not local.profile.exists()
    else:
        setup.setup_pilot(local.source)
        assert setup.load_pilot_settings(local.source).contract_pilot_chat_id == int(_CHAT)
    _no_secrets("".join(displayed))


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DPAPI")
def test_windows_dpapi_roundtrip_and_integrity_on_synthetic_bytes(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = b"synthetic data for isolated DPAPI test"
    encrypted = setup._dpapi(raw, protect=True)
    assert raw not in encrypted and encrypted != raw
    assert setup._dpapi(encrypted, protect=False) == raw
    with pytest.raises(ValueError):
        setup._dpapi(encrypted[:-1], protect=False)
