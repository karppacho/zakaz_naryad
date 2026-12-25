"""Exercise the Windows kit setup without credentials, browsers or Telegram access."""

import getpass
import importlib.util
import logging
import os
import shutil
import stat
import subprocess
import sys
import warnings
from pathlib import Path
from types import SimpleNamespace

import pytest
from alembic import command
from dotenv import dotenv_values

from zakaz.config import Settings

KIT = Path(__file__).resolve().parents[1] / "tools/windows_1c"
TOKEN = ":".join(("123456789", "LocalOnlyToken_FakeToken123456789ABC"))
GEMINI_KEY = "LocalOnlyGemini_FakeKey123456789ABCDEFGHIJKLM"
WORKER_ID = "424242"
BOT_USERNAME = "FixtureOrderBot"


def import_helper(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def local_kit(tmp_path, monkeypatch):
    root = tmp_path / "Набор с пробелом % и !"
    root.mkdir()
    for filename in ("setup_local_bot.py", "secret_input.py", "run_local_bot.py"):
        shutil.copyfile(KIT / filename, root / filename)
    setup = import_helper("test_kit_setup", root / "setup_local_bot.py")
    run = import_helper("test_kit_run", root / "run_local_bot.py")
    monkeypatch.setitem(sys.modules, "setup_local_bot", setup)
    # main restores its trusted sibling path for isolated Python. Keep that
    # process-global change, and its cwd, scoped to this test.
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.chdir(tmp_path)
    return SimpleNamespace(root=root, setup=setup, run=run)


def write_configuration(kit):
    values = {
        "ZAKAZ_BOT_TOKEN": TOKEN,
        "ZAKAZ_GEMINI_API_KEY": GEMINI_KEY,
        "ZAKAZ_INITIAL_WORKER_IDS": WORKER_ID,
        "ZAKAZ_BOT_USERNAME": BOT_USERNAME,
        **kit.setup.CONFIG_DEFAULTS,
    }
    kit.setup._save_configuration(kit.setup.CONFIG_PATH, values)
    return values


def assert_no_secrets(captured):
    output = captured.out + captured.err
    assert TOKEN not in output
    assert GEMINI_KEY not in output
    assert WORKER_ID not in output
    assert BOT_USERNAME not in output


def test_local_configuration_accepts_explicit_order_vehicle_check_path(local_kit, tmp_path):
    values = write_configuration(local_kit)
    target = tmp_path / "сверка 1С.json"
    values["ZAKAZ_ORDER_VEHICLE_CHECK_PATH"] = str(target)
    local_kit.setup._save_configuration(local_kit.setup.CONFIG_PATH, values)
    assert local_kit.setup.load_local_settings().order_vehicle_check_path == target


def test_local_configuration_accepts_contract_pilot_dir(local_kit, tmp_path):
    values = write_configuration(local_kit)
    target = tmp_path / "сверка договоров"
    values["ZAKAZ_CONTRACT_CHECK_PILOT_DIR"] = str(target)
    local_kit.setup._save_configuration(local_kit.setup.CONFIG_PATH, values)
    assert local_kit.setup.load_local_settings().contract_check_pilot_dir == target


def test_local_configuration_accepts_opt_in_auxiliary_folder(local_kit, tmp_path):
    values = write_configuration(local_kit)
    target = tmp_path / "проверка баз"
    values["ZAKAZ_ONE_C_AUX_EXPORT_DIR"] = str(target)
    local_kit.setup._save_configuration(local_kit.setup.CONFIG_PATH, values)
    assert local_kit.setup.load_local_settings().one_c_aux_export_dir == target
    assert not target.exists()


def test_setup_hidden_input_writes_private_read_only_configuration(
    local_kit, monkeypatch, capsys,
):
    prompts = []
    replies = iter((TOKEN, GEMINI_KEY, WORKER_ID, "@" + BOT_USERNAME))

    def hidden_input(prompt):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", hidden_input)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("echoed input was used"))
    profile = local_kit.root / ".private/chrome"
    profile.mkdir(parents=True)
    profile_marker = profile / "existing-profile-marker"
    profile_marker.write_text("existing kit profile", encoding="utf-8")
    assert local_kit.setup.main([]) == 0
    path = local_kit.setup.CONFIG_PATH
    values = dotenv_values(path, interpolate=False)
    assert values["ZAKAZ_BOT_TOKEN"] == TOKEN
    assert values["ZAKAZ_GEMINI_API_KEY"] == GEMINI_KEY
    assert len(prompts) == 4
    assert "Telegram ID" in prompts[2] and "Имя" in prompts[3]
    assert all("скрыт" in prompt for prompt in prompts)
    settings = local_kit.setup.load_local_settings()
    assert isinstance(settings, Settings)
    assert settings.worker_ids == [int(WORKER_ID)]
    assert settings.test_mode is True
    assert settings.admin_id is None
    assert settings.login_contact_id is None
    assert settings.bot_username == BOT_USERNAME
    assert settings.ocr_provider == "gemini"
    assert settings.gemini_model == "gemini-3.5-flash"
    assert "ZAKAZ_GEMINI_FALLBACK_LOCAL" not in values
    assert settings.one_c_read_enabled is True
    assert settings.one_c_write_enabled is False
    assert settings.one_c_profile_dir == Path(".private/chrome")
    assert settings.one_c_helpers_dir == Path(".")
    assert settings.one_c_url == "https://one-c.example.invalid:8443/Alpha/ru/"
    assert settings.database_url == "sqlite+aiosqlite:///.private/bot-test/zakaz.db"
    assert settings.storage_dir == Path(".private/bot-test/files")
    assert settings.catalog_path == Path(".private/bot-test/catalog.json")
    assert settings.history_path == Path(".private/bot-test/history.json")
    assert profile_marker.read_text(encoding="utf-8") == "existing kit profile"
    assert not list(local_kit.root.glob(".env.bot-local.*.tmp"))
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert_no_secrets(capsys.readouterr())


def test_existing_kit_can_read_configuration_with_retired_fallback_setting(local_kit):
    write_configuration(local_kit)
    with local_kit.setup.CONFIG_PATH.open("a", encoding="utf-8") as config:
        config.write("ZAKAZ_GEMINI_FALLBACK_LOCAL=false\n")
    assert local_kit.setup.load_local_settings().ocr_provider == "gemini"


@pytest.mark.parametrize("wrapped", [
    "{key}", '"{key}"', "'{key}'", "\ufeff{key}\u200b\r\n",
    "ZAKAZ_GEMINI_API_KEY={key}", 'GEMINI_API_KEY = "{key}"',
    "GOOGLE_API_KEY='{key}'",
])
def test_clipboard_wrappers_are_removed_without_changing_the_key(
    local_kit, monkeypatch, capsys, wrapped,
):
    replies = iter((TOKEN, wrapped.format(key=GEMINI_KEY), WORKER_ID, BOT_USERNAME))
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: next(replies))
    assert local_kit.setup.main([]) == 0
    values = dotenv_values(local_kit.setup.CONFIG_PATH, interpolate=False)
    assert values["ZAKAZ_GEMINI_API_KEY"] == GEMINI_KEY
    assert_no_secrets(capsys.readouterr())


def test_usual_google_key_shape_passes_format_check(local_kit):
    synthetic = "AI" + "za" + "NotARealKey" * 3 + "XY"
    assert len(synthetic) == 39
    assert local_kit.setup.SECRET_PATTERNS["ZAKAZ_GEMINI_API_KEY"].fullmatch(synthetic)


def test_identity_retries_use_only_the_explicit_values(local_kit, monkeypatch, capsys):
    replies = iter((TOKEN, GEMINI_KEY, "1,2", "73", "@@bad_bot", "Another_Kit_BOT"))
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: next(replies))
    assert local_kit.setup.main([]) == 0
    settings = local_kit.setup.load_local_settings()
    assert settings.worker_ids == [73]
    assert settings.bot_username == "Another_Kit_BOT"
    captured = capsys.readouterr()
    assert "Telegram ID" in captured.out and "Имя бота" in captured.out
    assert "@@bad_bot" not in captured.out + captured.err
    assert_no_secrets(captured)


@pytest.mark.parametrize("valid_values", [(), (WORKER_ID,)])
def test_missing_identity_never_falls_back_to_environment_or_overwrites_existing_config(
    local_kit, monkeypatch, capsys, valid_values,
):
    write_configuration(local_kit)
    original = local_kit.setup.CONFIG_PATH.read_bytes()
    monkeypatch.setenv("ZAKAZ_INITIAL_WORKER_IDS", "81")
    monkeypatch.setenv("ZAKAZ_BOT_USERNAME", "other_env_bot")
    replies = iter((TOKEN, GEMINI_KEY, *valid_values, "", "", ""))
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: next(replies))
    assert local_kit.setup.main(["--reconfigure"]) == 1
    assert local_kit.setup.CONFIG_PATH.read_bytes() == original
    assert_no_secrets(capsys.readouterr())


@pytest.mark.parametrize("invalid,message", [
    ("", "Поле пустое"),
    ("\x16", "служебная клавиша"),
    (GEMINI_KEY + "\x16", "служебная клавиша"),
    ("••••••••••••", "скрытое значение"),
    (GEMINI_KEY[:10] + "\n" + GEMINI_KEY[10:], "перенос строки"),
])
def test_rejected_input_explains_category_without_revealing_content(
    local_kit, monkeypatch, capsys, invalid, message,
):
    replies = iter((TOKEN, invalid, invalid, invalid))
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: next(replies))
    assert local_kit.setup.main([]) == 1
    assert not local_kit.setup.CONFIG_PATH.exists()
    captured = capsys.readouterr()
    assert message in captured.out
    if invalid:
        assert invalid not in captured.out + captured.err
    assert_no_secrets(captured)


def test_windows_setup_uses_console_helper_instead_of_stdlib_getpass(
    local_kit, monkeypatch,
):
    calls = []

    def read_secret(prompt):
        calls.append(prompt)
        return GEMINI_KEY

    helper = SimpleNamespace(SecretInputError=RuntimeError, read_windows_secret=read_secret)
    monkeypatch.setitem(sys.modules, "secret_input", helper)
    monkeypatch.setattr(local_kit.setup, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(getpass, "getpass", lambda *_: pytest.fail("old Windows input used"))
    assert local_kit.setup._prompt_secret("Gemini", "ZAKAZ_GEMINI_API_KEY") == GEMINI_KEY
    assert calls == ["Gemini (ввод скрыт): "]


def test_windows_clipboard_error_is_reported_without_exposing_values(
    local_kit, monkeypatch, capsys,
):
    def failed_read(_prompt):
        raise RuntimeError("Не удалось прочитать текст из буфера обмена.")

    helper = SimpleNamespace(SecretInputError=RuntimeError, read_windows_secret=failed_read)
    monkeypatch.setitem(sys.modules, "secret_input", helper)
    monkeypatch.setattr(local_kit.setup, "os", SimpleNamespace(name="nt"))
    with pytest.raises(local_kit.setup.LocalConfigurationError, match="буфера обмена"):
        local_kit.setup._prompt_secret("Gemini", "ZAKAZ_GEMINI_API_KEY")
    assert_no_secrets(capsys.readouterr())


def test_saved_configuration_is_reused_byte_for_byte_without_prompt(
    local_kit, monkeypatch, capsys,
):
    write_configuration(local_kit)
    path = local_kit.setup.CONFIG_PATH
    original = b"# User kept this comment.\n" + path.read_bytes()
    path.write_bytes(original)
    original_mtime = path.stat().st_mtime_ns
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: pytest.fail("credentials requested again"))
    assert local_kit.setup.main([]) == 0
    assert path.read_bytes() == original
    assert path.stat().st_mtime_ns == original_mtime
    assert_no_secrets(capsys.readouterr())


@pytest.mark.parametrize("existing", [False, True])
def test_cancelled_second_secret_never_creates_or_replaces_configuration(
    local_kit, monkeypatch, capsys, existing,
):
    if existing:
        write_configuration(local_kit)
    path = local_kit.setup.CONFIG_PATH
    original = path.read_bytes() if existing else None
    calls = 0

    def cancel_second(_prompt):
        nonlocal calls
        calls += 1
        if calls == 1:
            return TOKEN
        raise KeyboardInterrupt

    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", cancel_second)
    assert local_kit.setup.main(["--reconfigure"] if existing else []) == 130
    assert (path.read_bytes() if path.exists() else None) == original
    assert not list(local_kit.root.glob(".env.bot-local.*.tmp"))
    assert_no_secrets(capsys.readouterr())


@pytest.mark.parametrize("stage", ["token", "gemini"])
def test_three_invalid_attempts_leave_no_partial_configuration(
    local_kit, monkeypatch, capsys, stage,
):
    replies = iter(([TOKEN] if stage == "gemini" else []) + ["invalid private value"] * 3)
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: next(replies))
    assert local_kit.setup.main([]) == 1
    assert not local_kit.setup.CONFIG_PATH.exists()
    assert list(local_kit.root.glob(".env.bot-local.*.tmp")) == []
    captured = capsys.readouterr()
    assert "invalid private value" not in captured.out + captured.err
    assert_no_secrets(captured)


@pytest.mark.parametrize("failure", ["warning", "eof"])
def test_no_echo_fallback_when_hidden_console_input_is_unavailable(
    local_kit, monkeypatch, capsys, failure,
):
    def unavailable(_prompt):
        if failure == "warning":
            warnings.warn("Synthetic console cannot hide input", getpass.GetPassWarning)
            pytest.fail("getpass warning did not stop before fallback")
        raise EOFError

    # Exercise the getpass fallback even when the test host uses the Windows helper.
    monkeypatch.setattr(local_kit.setup, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(getpass, "getpass", unavailable)
    monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("echoed fallback was used"))
    assert local_kit.setup.main([]) == 1
    assert not local_kit.setup.CONFIG_PATH.exists()
    captured = capsys.readouterr()
    assert "Скрытый ввод недоступен" in captured.err
    assert "Synthetic console" not in captured.err
    assert_no_secrets(captured)


def test_configuration_replace_is_atomic_and_failure_preserves_previous_file(
    local_kit, monkeypatch, capsys,
):
    values = write_configuration(local_kit)
    path = local_kit.setup.CONFIG_PATH
    original = path.read_bytes()
    observed_temporary = []

    def failing_replace(source, destination):
        temporary = Path(source)
        observed_temporary.append(temporary)
        assert temporary.parent == destination.parent == path.parent
        assert temporary != destination
        assert path.read_bytes() == original
        assert temporary.read_text(encoding="utf-8").endswith("ZAKAZ_ONE_C_WRITE_ENABLED=false\n")
        if os.name == "posix":
            assert stat.S_IMODE(temporary.stat().st_mode) == 0o600
        raise OSError(f"synthetic secret-containing failure {TOKEN} {GEMINI_KEY}")

    monkeypatch.setattr(local_kit.setup.os, "replace", failing_replace)
    with pytest.raises(local_kit.setup.LocalConfigurationError) as error:
        local_kit.setup._save_configuration(path, values)
    assert observed_temporary
    assert path.read_bytes() == original
    assert not observed_temporary[0].exists()
    assert TOKEN not in str(error.value)
    assert GEMINI_KEY not in str(error.value)
    assert_no_secrets(capsys.readouterr())


def test_setup_rejects_credentials_on_command_line_without_echoing_them(
    local_kit, monkeypatch, capsys,
):
    monkeypatch.setattr(local_kit.setup, "_read_hidden_secret", lambda *_: pytest.fail("unexpected prompt"))
    assert local_kit.setup.main([TOKEN, GEMINI_KEY]) == 2
    assert not local_kit.setup.CONFIG_PATH.exists()
    assert_no_secrets(capsys.readouterr())


def test_private_kit_accepts_explicit_digest_settings(local_kit):
    values = write_configuration(local_kit)
    values.update(ZAKAZ_ENGINE_DUE_CHAT_ID=WORKER_ID, ZAKAZ_ENGINE_DUE_HOUR_MSK="10",
                  ZAKAZ_ENGINE_DUE_MINUTE_MSK="30",
                  ZAKAZ_DRIVEMATICS_DATABASE=".private/drivematics-pilot/zakaz-pilot.db")
    local_kit.setup.CONFIG_PATH.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8"
    )
    settings = local_kit.setup.load_local_settings()
    assert settings.engine_due_chat_id == settings.worker_ids[0]
    assert (settings.engine_due_hour_msk, settings.engine_due_minute_msk) == (10, 30)
    assert settings.drivematics_database == Path(values["ZAKAZ_DRIVEMATICS_DATABASE"])


def test_private_settings_ignore_ambient_environment_and_dotenv(local_kit, monkeypatch):
    write_configuration(local_kit)
    monkeypatch.setenv("ZAKAZ_BOT_TOKEN", "unrelated-environment-token")
    monkeypatch.setenv("ZAKAZ_GEMINI_API_KEY", "unrelated-environment-key")
    monkeypatch.setenv("ZAKAZ_INITIAL_WORKER_IDS", "1")
    monkeypatch.setenv("ZAKAZ_BOT_USERNAME", "unrelated_bot")
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", "sqlite+aiosqlite:///unrelated-environment.db")
    monkeypatch.setenv("ZAKAZ_ONE_C_WRITE_ENABLED", "true")
    monkeypatch.setenv("ZAKAZ_ONE_C_READ_ENABLED", "false")
    monkeypatch.setenv("ZAKAZ_ADMIN_ID", WORKER_ID)
    monkeypatch.setenv("ZAKAZ_LOGIN_CONTACT_ID", "99")
    monkeypatch.setenv("ZAKAZ_ENGINE_DUE_CHAT_ID", "99")
    monkeypatch.setenv("ZAKAZ_OCR_CONCURRENCY", "-1")
    monkeypatch.setenv("ZAKAZ_ONE_C_PROFILE_DIR", "personal-chrome-profile")
    (Path.cwd() / ".env").write_text("ZAKAZ_TEST_MODE=false\n", encoding="utf-8")
    settings = local_kit.setup.load_local_settings()
    assert settings.engine_due_chat_id is None
    assert settings.bot_token.get_secret_value() == TOKEN
    assert settings.gemini_api_key.get_secret_value() == GEMINI_KEY
    assert settings.worker_ids == [int(WORKER_ID)]
    assert settings.bot_username == BOT_USERNAME
    assert settings.database_url == "sqlite+aiosqlite:///.private/bot-test/zakaz.db"
    assert settings.one_c_write_enabled is False
    assert settings.one_c_read_enabled is True
    assert settings.admin_id is None
    assert settings.login_contact_id is None
    assert settings.ocr_concurrency == 1
    assert settings.one_c_profile_dir == Path(".private/chrome")
    assert settings.test_mode is True


@pytest.mark.parametrize("key,value", [
    ("ZAKAZ_INITIAL_WORKER_IDS", "42,43"),
    ("ZAKAZ_INITIAL_WORKER_IDS", "0"),
    ("ZAKAZ_INITIAL_WORKER_IDS", "-123"),
    ("ZAKAZ_INITIAL_WORKER_IDS", "１２３４"),
    ("ZAKAZ_INITIAL_WORKER_IDS", str(2**63)),
    ("ZAKAZ_BOT_USERNAME", "invalid-user"),
    ("ZAKAZ_BOT_USERNAME", "@@other_bot"),
    ("ZAKAZ_BOT_USERNAME", "SomeOtherUser"),
    ("ZAKAZ_BOT_USERNAME", "A" * 30 + "bot"),
    ("ZAKAZ_BOT_USERNAME", "${FALLBACK}"),
    ("ZAKAZ_ONE_C_WRITE_ENABLED", "true"),
    ("ZAKAZ_ONE_C_PROFILE_DIR", "personal-profile"),
    ("ZAKAZ_DATABASE_URL", "sqlite+aiosqlite:///other.db"),
    ("ZAKAZ_BOT_TOKEN", "invalid-token-with-private-content"),
    ("ZAKAZ_GEMINI_API_KEY", "invalid key with private content"),
    ("ZAKAZ_UNEXPECTED", "unknown-private-content"),
])
def test_modified_local_config_is_rejected_without_echoing_values(local_kit, key, value):
    values = write_configuration(local_kit)
    values[key] = value
    path = local_kit.setup.CONFIG_PATH
    path.write_text("".join(f"{name}={item}\n" for name, item in values.items()), encoding="utf-8")
    with pytest.raises(local_kit.setup.LocalConfigurationError) as error:
        local_kit.setup.load_local_settings()
    assert value not in str(error.value)
    assert TOKEN not in str(error.value)
    assert GEMINI_KEY not in str(error.value)


@pytest.mark.parametrize("key,override", [
    ("ZAKAZ_INITIAL_WORKER_IDS", "72"),
    ("ZAKAZ_BOT_USERNAME", "AnotherOrderBot"),
])
def test_identity_must_appear_exactly_once(local_kit, key, override):
    values = write_configuration(local_kit)
    path = local_kit.setup.CONFIG_PATH
    with path.open("a", encoding="utf-8") as stream:
        stream.write(f"{key}={override}\n")
    with pytest.raises(local_kit.setup.LocalConfigurationError):
        local_kit.setup.load_local_settings()
    del values[key]
    path.write_text("".join(f"{name}={item}\n" for name, item in values.items()), encoding="utf-8")
    with pytest.raises(local_kit.setup.LocalConfigurationError):
        local_kit.setup.load_local_settings()


def prepare_runtime(local_kit, monkeypatch, fake_run_bot):
    write_configuration(local_kit)
    source = local_kit.run.SOURCE
    (source / "migrations").mkdir(parents=True)
    (source / "src").mkdir()
    (source / "alembic.ini").write_text("[alembic]\n", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "zakaz.bot", SimpleNamespace(run_bot=fake_run_bot))
    # Test logger formatting separately; do not replace pytest's own handlers.
    monkeypatch.setattr(local_kit.run, "_configure_logging", lambda settings: None)


def test_runtime_migrates_and_runs_same_validated_settings_in_kit_root(
    local_kit, monkeypatch, capsys,
):
    migrated = []
    polled = []

    def fake_upgrade(config, revision):
        assert Path.cwd() == local_kit.root
        assert revision == "head"
        assert config.config_file_name == str(local_kit.run.SOURCE / "alembic.ini")
        assert config.get_main_option("script_location") == str(local_kit.run.SOURCE / "migrations")
        assert config.get_main_option("prepend_sys_path") == str(local_kit.run.SOURCE / "src")
        assert config.attributes["configure_logger"] is False
        settings = config.attributes["settings"]
        assert isinstance(settings, Settings)
        assert config.get_main_option("sqlalchemy.url") == settings.database_url
        migrated.append(settings)

    async def fake_run_bot(settings):
        assert Path.cwd() == local_kit.root
        assert settings is migrated[0]
        assert settings.one_c_read_enabled is True
        assert settings.one_c_write_enabled is False
        polled.append(settings)

    prepare_runtime(local_kit, monkeypatch, fake_run_bot)
    monkeypatch.setattr(command, "upgrade", fake_upgrade)
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", "sqlite+aiosqlite:///must-not-use.db")
    assert local_kit.run.main() == 0
    assert len(migrated) == len(polled) == 1
    assert not (local_kit.root / "must-not-use.db").exists()
    assert_no_secrets(capsys.readouterr())


@pytest.mark.parametrize("code", [
    "RuntimeError", "TelegramUnauthorizedError", "TelegramConflictError", "OneCReadError",
])
def test_runtime_errors_hide_tokens_urls_and_exception_details(
    local_kit, monkeypatch, capsys, code,
):
    failure = type(code, (Exception,), {})

    async def failed_run(_settings):
        raise failure(f"https://api.telegram.org/bot{TOKEN}/getUpdates?key={GEMINI_KEY}")

    prepare_runtime(local_kit, monkeypatch, failed_run)
    monkeypatch.setattr(command, "upgrade", lambda *_: None)
    assert local_kit.run.main() == 1
    captured = capsys.readouterr()
    assert code in captured.err
    assert "getUpdates" not in captured.err
    assert "api.telegram.org" not in captured.err
    assert "Traceback" not in captured.err
    assert_no_secrets(captured)


def test_runtime_ctrl_c_exits_gracefully(local_kit, monkeypatch, capsys):
    async def interrupted(_settings):
        raise KeyboardInterrupt

    prepare_runtime(local_kit, monkeypatch, interrupted)
    monkeypatch.setattr(command, "upgrade", lambda *_: None)
    assert local_kit.run.main() == 0
    captured = capsys.readouterr()
    assert "остановлен" in captured.out
    assert "Traceback" not in captured.err
    assert_no_secrets(captured)


def test_failed_migration_stops_before_bot_start_without_echoing_secrets(
    local_kit, monkeypatch, capsys,
):
    async def unexpected_run(_settings):
        pytest.fail("bot started despite failed database migration")

    def failed_upgrade(_config, _revision):
        raise RuntimeError(f"synthetic migration error with {TOKEN} and {GEMINI_KEY}")

    prepare_runtime(local_kit, monkeypatch, unexpected_run)
    monkeypatch.setattr(command, "upgrade", failed_upgrade)
    assert local_kit.run.main() == 1
    captured = capsys.readouterr()
    assert "RuntimeError" in captured.err
    assert "synthetic migration error" not in captured.err
    assert_no_secrets(captured)
    # Failure released the lock, allowing the operator to try again.
    with local_kit.run._single_instance():
        pass


def test_runtime_rejects_second_instance_and_releases_lock_after_stop(local_kit):
    with local_kit.run._single_instance():
        with pytest.raises(local_kit.run.LocalRunError, match="уже запущен"):
            with local_kit.run._single_instance():
                pytest.fail("duplicate bot was allowed")
    with local_kit.run._single_instance():
        pass


def test_pilot_lock_coordinates_separate_processes_in_explicit_directory(local_kit, tmp_path):
    pilot = tmp_path / "отдельный пилот"
    command = [
        sys.executable, "-I", "-c",
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, sys.argv[1])\n"
        "from run_local_bot import LocalRunError, _single_instance\n"
        "try:\n"
        "    with _single_instance(Path(sys.argv[2])): pass\n"
        "except LocalRunError:\n"
        "    sys.exit(23)\n",
        str(local_kit.root), str(pilot),
    ]
    with local_kit.run._single_instance():
        with local_kit.run._single_instance(pilot):
            assert subprocess.run(command, timeout=15).returncode == 23
        assert subprocess.run(command, timeout=15).returncode == 0


def test_console_formatter_identifies_queue_failure_without_its_payload(local_kit):
    formatter = local_kit.run.SafeConsoleFormatter((TOKEN,))
    record = logging.LogRecord("zakaz.fill_dispatch", logging.WARNING, __file__, 94,
                               "%s", (TOKEN,), None, "_work")
    assert formatter.format(record) == "WARNING: zakaz.fill_dispatch._work:94 (подробности скрыты)"


@pytest.mark.parametrize("level", [logging.INFO, logging.WARNING, logging.ERROR])
def test_console_formatter_hides_keys_and_network_exception_details(local_kit, level):
    formatter = local_kit.run.SafeConsoleFormatter((TOKEN, GEMINI_KEY))
    message = f"request https://api.telegram.org/bot{TOKEN}/getUpdates?key={GEMINI_KEY}"
    record = logging.LogRecord("synthetic-client", level, __file__, 1, "%s", (message,), None)
    try:
        raise RuntimeError(message)
    except RuntimeError:
        record.exc_info = sys.exc_info()
    rendered = formatter.format(record)
    assert TOKEN not in rendered
    assert GEMINI_KEY not in rendered
    assert "Traceback" not in rendered
    if level >= logging.WARNING:
        assert "api.telegram.org" not in rendered


def test_windows_launcher_integrity_and_no_secret_command_line():
    raw = (KIT / "Start_Bot.cmd").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.count(b"\n") == raw.count(b"\r\n")
    text = raw.decode("utf-8")
    lower = text.lower()
    assert "disabledelayedexpansion" in lower
    assert 'pushd "%ZAKAZ_LOCAL_ROOT%"' in text
    assert 'set "UV_PROJECT_ENVIRONMENT=%ZAKAZ_LOCAL_ROOT%.bot-venv"' in text
    assert "--frozen --no-dev --extra browser --managed-python --python 3.12" in text
    assert '--project ".bot-source"' in text
    assert 'python.exe" -I "setup_local_bot.py"' in text
    assert 'if not exist "secret_input.py" goto fail' in text
    assert 'python.exe" -I "run_local_bot.py"' in text
    assert 'python.exe" -I "launch_1c.py" --check-browser' in text
    assert "%PROCESSOR_ARCHITECTURE%" in text
    assert "%PROCESSOR_ARCHITEW6432%" in text
    assert '=="ARM64" goto unsupported_arch' in text
    assert '=="AMD64" goto supported_arch' in text
    assert "uv-x86_64-pc-windows-msvc.zip" in text
    assert "a2a8820d5eea32f08ef467ef3b7f66883a9b076d5737a2fc2fbb5f458d1bb50f" in text
    assert text.count("Get-FileHash") >= 2
    assert text.index("SHA256 mismatch") < text.index("Expand-Archive")
    assert "executionpolicy" not in lower
    assert "bypass" not in lower
    assert "ignore_https_errors" not in lower
    assert "insecure" not in lower
    assert "--no-sandbox" not in lower
    assert "zakaz_bot_token" not in lower
    assert "zakaz_gemini_api_key" not in lower
    assert "set /p" not in lower
