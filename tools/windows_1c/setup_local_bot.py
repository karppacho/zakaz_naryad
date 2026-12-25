"""One-time private configuration for the Windows bot test kit."""

from __future__ import annotations

import getpass
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zakaz.config import Settings

ROOT = Path(__file__).resolve().parent
CONFIG_PATH = ROOT / ".env.bot-local"
ONE_C_URL = "https://one-c.example.invalid:8443/Alpha/ru/"
CONFIG_DEFAULTS = {
    "ZAKAZ_TEST_MODE": "true",
    "ZAKAZ_OCR_PROVIDER": "gemini",
    "ZAKAZ_GEMINI_MODEL": "gemini-3.5-flash",
    "ZAKAZ_DATABASE_URL": "sqlite+aiosqlite:///.private/bot-test/zakaz.db",
    "ZAKAZ_STORAGE_DIR": ".private/bot-test/files",
    "ZAKAZ_CATALOG_PATH": ".private/bot-test/catalog.json",
    "ZAKAZ_HISTORY_PATH": ".private/bot-test/history.json",
    "ZAKAZ_ONE_C_READ_ENABLED": "true",
    "ZAKAZ_ONE_C_PROFILE_DIR": ".private/chrome",
    "ZAKAZ_ONE_C_HELPERS_DIR": ".",
    "ZAKAZ_ONE_C_URL": ONE_C_URL,
    "ZAKAZ_ONE_C_WRITE_ENABLED": "false",
}
SECRET_PATTERNS = {
    "ZAKAZ_BOT_TOKEN": re.compile(r"[0-9]{5,20}:[A-Za-z0-9_-]{20,200}\Z"),
    "ZAKAZ_GEMINI_API_KEY": re.compile(r"[A-Za-z0-9_-]{20,200}\Z"),
}
IDENTITY_PROMPTS = {
    "ZAKAZ_INITIAL_WORKER_IDS": "Ваш числовой Telegram ID",
    "ZAKAZ_BOT_USERNAME": "Имя тестового бота из BotFather (можно с @)",
}


class LocalConfigurationError(Exception):
    """A configuration problem whose static message may be shown to the user."""


def _validate_identity(key: str, value: str | None) -> None:
    if key == "ZAKAZ_INITIAL_WORKER_IDS":
        if not value or not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
            raise LocalConfigurationError("Укажите один положительный Telegram ID без пробелов.")
    elif not value or not re.fullmatch(r"[a-z][a-z0-9_]{1,28}bot", value, re.ASCII | re.IGNORECASE):
        raise LocalConfigurationError(
            "Имя бота должно начинаться с латинской буквы и заканчиваться на bot. "
            "Допустимы 5–32 латинские буквы, цифры и знак подчёркивания."
        )


def _validate_values(values: dict[str, str | None]) -> None:
    expected = set(CONFIG_DEFAULTS) | set(SECRET_PATTERNS) | set(IDENTITY_PROMPTS)
    optional = {"ZAKAZ_ORDER_VEHICLE_CHECK_PATH", "ZAKAZ_DRIVEMATICS_DATABASE",
                "ZAKAZ_CONTRACT_CHECK_PILOT_DIR", "ZAKAZ_ONE_C_AUX_EXPORT_DIR",
                "ZAKAZ_ENGINE_DUE_CHAT_ID", "ZAKAZ_ENGINE_DUE_GROUP_ENABLED", "ZAKAZ_ENGINE_DUE_GEARBOX_ENABLED",
                "ZAKAZ_ENGINE_DUE_HOUR_MSK", "ZAKAZ_ENGINE_DUE_MINUTE_MSK", "ZAKAZ_TELEMATICS_START_DATE"}
    if not expected <= values.keys() or values.keys() - expected - optional:
        raise LocalConfigurationError(
            "Локальная конфигурация неполная. Запустите setup_local_bot.py --reconfigure."
        )
    # This kit has one explicit test user and one isolated, read-only configuration.
    # Do not silently accept an edited database, role, browser profile or write flag.
    if any(values.get(key) != value for key, value in CONFIG_DEFAULTS.items()):
        raise LocalConfigurationError(
            "Настройки локального теста изменены. Запустите setup_local_bot.py --reconfigure."
        )
    for key in IDENTITY_PROMPTS:
        _validate_identity(key, values[key])
    for key, pattern in SECRET_PATTERNS.items():
        value = values.get(key)
        if not isinstance(value, str) or pattern.fullmatch(value) is None:
            label = "Токен Telegram" if key == "ZAKAZ_BOT_TOKEN" else "Ключ Gemini"
            raise LocalConfigurationError(
                f"{label} имеет неверный формат. Запустите setup_local_bot.py --reconfigure."
            )


def load_local_settings(path: Path | None = None) -> Settings:
    """Read this kit's configuration without inherited ZAKAZ_* overrides."""
    from dotenv.parser import parse_stream

    from zakaz.config import Settings

    path = CONFIG_PATH if path is None else path
    if not path.is_file() or path.is_symlink():
        raise LocalConfigurationError("Сначала запустите Start_Bot.cmd для ввода ключей.")
    try:
        # Parse literals without environment interpolation or last-key-wins overrides.
        values: dict[str, str | None] = {}
        with path.open(encoding="utf-8") as stream:
            for binding in parse_stream(stream):
                if binding.error or binding.key in values:
                    raise LocalConfigurationError("Проверьте синтаксис и повторяющиеся поля в .env.bot-local.")
                if binding.key is not None:
                    values[binding.key] = binding.value
    except LocalConfigurationError:
        raise
    except Exception:
        raise LocalConfigurationError("Не удалось прочитать .env.bot-local.") from None
    # Older kits wrote this retired setting alongside the credentials.
    values.pop("ZAKAZ_GEMINI_FALLBACK_LOCAL", None)
    _validate_values(values)
    # Pass every field explicitly: init values take priority over BaseSettings'
    # environment source, including fields absent from our private dotenv file.
    fields = {
        name: field.get_default(call_default_factory=True)
        for name, field in Settings.model_fields.items()
    }
    fields.update({key.removeprefix("ZAKAZ_").lower(): value for key, value in values.items()})
    try:
        settings = Settings(_env_file=None, _secrets_dir=None, **fields)
    except Exception:
        raise LocalConfigurationError(
            "Локальная конфигурация не прошла проверку. Запустите setup_local_bot.py --reconfigure."
        ) from None
    return settings


def _read_hidden_secret(prompt: str) -> str:
    if os.name == "nt":
        # Isolated Python (-I) omits the script directory. Restore only this
        # trusted kit path so the Windows console helper can be imported.
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from secret_input import SecretInputError, read_windows_secret

        try:
            return read_windows_secret(prompt)
        except SecretInputError as exc:
            raise LocalConfigurationError(str(exc)) from None
    try:
        with warnings.catch_warnings():
            # getpass normally falls back to echoed input. This kit must not.
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass(prompt)
    except (getpass.GetPassWarning, EOFError):
        raise LocalConfigurationError(
            "Скрытый ввод недоступен. Откройте Start_Bot.cmd обычным двойным щелчком."
        ) from None


def _normalize_secret(value: str, key: str) -> str:
    # Clipboard copies sometimes include a BOM, boundary zero-width characters,
    # matching quotes or the known .env variable name. Keep the key itself intact.
    boundary = " \t\r\n\ufeff\u200b"
    value = value.strip(boundary)
    names = {key}
    if key == "ZAKAZ_GEMINI_API_KEY":
        names.update({"GEMINI_API_KEY", "GOOGLE_API_KEY"})
    name, separator, remainder = value.partition("=")
    if separator and name.strip() in names:
        value = remainder.strip(boundary)
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        value = value[1:-1].strip(boundary)
    return value


def _secret_input_error(value: str) -> str:
    # Explain only the category, never characters, prefixes or clipboard contents.
    if not value:
        return "Поле пустое: скопируйте ключ и вставьте Ctrl+V или правой кнопкой мыши."
    if any(ord(char) < 32 and not char.isspace() for char in value):
        return "Получена служебная клавиша вместо ключа. Повторите вставку Ctrl+V или правой кнопкой."
    if any(char in value for char in ("*", "•", "…")):
        return "Похоже, скопировано скрытое значение. В AI Studio используйте кнопку копирования API key."
    if any(char.isspace() for char in value):
        return "Внутри значения есть пробелы или перенос строки. Вставьте только один ключ целиком."
    return "Неверный формат. Используйте кнопку копирования ключа и вставьте значение целиком."


def _prompt_secret(label: str, key: str) -> str:
    for _attempt in range(3):
        value = _normalize_secret(_read_hidden_secret(f"{label} (ввод скрыт): "), key)
        if SECRET_PATTERNS[key].fullmatch(value):
            return value
        print(_secret_input_error(value))
    raise LocalConfigurationError("Ключ не сохранён: три попытки ввода имеют неверный формат.")


def _prompt_identity(key: str) -> str:
    for _attempt in range(3):
        value = _read_hidden_secret(f"{IDENTITY_PROMPTS[key]} (ввод скрыт): ").strip()
        if key == "ZAKAZ_BOT_USERNAME":
            value = value.removeprefix("@")
        try:
            _validate_identity(key, value)
        except LocalConfigurationError as exc:
            print(exc)
        else:
            return value
    raise LocalConfigurationError("Три неудачные попытки. Настройки не изменены.")


def _save_configuration(path: Path, values: dict[str, str | None]) -> None:
    _validate_values(values)
    content = "# Private local test configuration. Do not share this file.\n"
    content += "".join(f"{key}={value}\n" for key, value in values.items())
    temporary: Path | None = None
    try:
        descriptor, name = tempfile.mkstemp(prefix=".env.bot-local.", suffix=".tmp", dir=path.parent)
        temporary = Path(name)
        if os.name == "posix":
            os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError:
        raise LocalConfigurationError(
            "Не удалось сохранить .env.bot-local. Распакуйте набор в доступную для записи папку."
        ) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args not in ([], ["--reconfigure"]):
        print("Использование: setup_local_bot.py [--reconfigure]", file=sys.stderr)
        return 2
    try:
        if CONFIG_PATH.exists() and not args:
            load_local_settings()
            print("Настройки загружены из .env.bot-local.")
            return 0
        print("Используйте отдельного тестового бота. Первый доступ получит указанный пользователь Telegram.")
        print("Настройки и ключи сохранятся в .env.bot-local этой папки. Никому не передавайте файл.")
        print("Ввод скрыт. Для вставки используйте Ctrl+V или правую кнопку мыши.")
        token = _prompt_secret("Токен тестового бота из BotFather", "ZAKAZ_BOT_TOKEN")
        gemini_key = _prompt_secret("API key из Google AI Studio", "ZAKAZ_GEMINI_API_KEY")
        values = {
            "ZAKAZ_BOT_TOKEN": token,
            "ZAKAZ_GEMINI_API_KEY": gemini_key,
            **{key: _prompt_identity(key) for key in IDENTITY_PROMPTS},
            **CONFIG_DEFAULTS,
        }
        _save_configuration(CONFIG_PATH, values)
        print("Настройки сохранены. Для чтения 1С нужно адаптировать тестовый адрес. Запись отключена.")
        return 0
    except KeyboardInterrupt:
        print("\nВвод отменён. Существующая конфигурация сохранена без изменений.")
        return 130
    except LocalConfigurationError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception:
        print("Не удалось подготовить локальную конфигурацию. Ключи не выводятся.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
