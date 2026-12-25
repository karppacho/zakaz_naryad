"""Run the isolated, read-only local Telegram/1C test without exposing keys."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

    from zakaz.config import Settings

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / ".bot-source"


class LocalRunError(Exception):
    """An error with a static, safe message for the operator."""


class SafeConsoleFormatter(logging.Formatter):
    """Show progress, but never third-party exception text or tracebacks."""

    def __init__(self, secrets: tuple[str, ...]) -> None:
        super().__init__()
        self.secrets = secrets

    def format(self, record: logging.LogRecord) -> str:
        if record.levelno >= logging.WARNING:
            # Network retry messages can contain a Telegram token URL. Classify
            # known cases, discarding their original text and exception details.
            message = record.getMessage()
            if "TelegramConflictError" in message:
                return "Ошибка: другая копия бота уже получает сообщения. Остановите её."
            if "TelegramUnauthorizedError" in message:
                return "Ошибка: Telegram отклонил токен. Проверьте локальную конфигурацию."
            if (re.fullmatch(r"(?:zakaz|aiogram)(?:\.[a-z][a-z0-9_]*)+", record.name)
                    and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", record.funcName or "")):
                return f"{record.levelname}: {record.name}.{record.funcName}:{record.lineno} (подробности скрыты)"
            return f"{record.levelname}: возникла ошибка; подробности скрыты."
        message = record.getMessage()
        for secret in self.secrets:
            if secret:
                message = message.replace(secret, "[скрыто]")
        message = re.sub(r"\b[0-9]{5,20}:[A-Za-z0-9_-]{20,200}\b", "[скрыто]", message)
        return f"{record.levelname}: {message}"


def _configure_logging(settings: Settings) -> None:
    secrets = tuple(
        value.get_secret_value()
        for value in (settings.bot_token, settings.gemini_api_key, settings.openai_api_key)
        if value is not None
    )
    handler = logging.StreamHandler()
    handler.setFormatter(SafeConsoleFormatter(secrets))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.getLogger("sqlalchemy").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    logging.getLogger("playwright").setLevel(logging.WARNING)


@contextmanager
def _single_instance(private_dir: Path | None = None) -> Iterator[None]:
    """Reject a second launch from the same kit without a stale PID file."""
    if private_dir is None:
        private_dir = ROOT / ".private" / "bot-test"
    private_dir.mkdir(parents=True, exist_ok=True)
    with (private_dir / "bot.lock").open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LocalRunError(
                "Бот из этой папки уже запущен. Используйте первое окно или завершите его Ctrl+C."
            ) from None
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def _migrate(settings: Settings) -> None:
    from alembic import command
    from alembic.config import Config

    config = Config(str(SOURCE / "alembic.ini"))
    config.set_main_option("script_location", str(SOURCE / "migrations").replace("%", "%%"))
    config.set_main_option("prepend_sys_path", str(SOURCE / "src").replace("%", "%%"))
    config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
    # migrations/env.py accepts this validated object instead of loading .env or
    # inherited ZAKAZ_* variables. Keep migrations and polling on the same DB.
    config.attributes["settings"] = settings
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")


def main() -> int:
    # -I intentionally removes the script directory from sys.path. Only restore
    # this trusted kit directory to import its sibling configuration helper.
    sys.path.insert(0, str(ROOT))
    try:
        from setup_local_bot import LocalConfigurationError, load_local_settings
    except Exception:
        print("Комплект неполный. Полностью распакуйте архив заново.", file=sys.stderr)
        return 1
    try:
        os.chdir(ROOT)
        if not (SOURCE / "alembic.ini").is_file() or not (SOURCE / "migrations").is_dir():
            raise LocalRunError("В комплекте отсутствуют исходники или миграции. Распакуйте весь архив.")
        settings = load_local_settings()
        _configure_logging(settings)
        with _single_instance():
            print("Подготовка отдельной локальной базы...")
            _migrate(settings)
            _configure_logging(settings)
            from zakaz.bot import run_bot

            print("Запуск бота и браузера 1С. Логин, пароль и SMS вводите в окне браузера.")
            print("Откройте нужный заказ-наряд. Затем в Telegram нажмите «Сверить с 1С» у черновика.")
            print("Для остановки нажмите Ctrl+C в этом окне. Запись в 1С отключена.")
            asyncio.run(run_bot(settings))
        return 0
    except KeyboardInterrupt:
        print("\nЛокальный бот остановлен.")
        return 0
    except (LocalConfigurationError, LocalRunError) as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        # Do not print str(exc), traceback, Pydantic inputs, Playwright errors or
        # Telegram request URLs: any of them may contain private configuration.
        code = type(exc).__name__
        if code == "TelegramUnauthorizedError":
            message = "Telegram отклонил токен. Повторите настройку: setup_local_bot.py --reconfigure."
        elif code == "TelegramConflictError":
            message = "Остановите другую копию этого Telegram-бота и повторите запуск."
        elif code == "OneCReadError":
            message = "Не удалось открыть 1С. Закройте браузер старого Start_1C.cmd и повторите запуск."
        else:
            message = "Локальный запуск завершился с ошибкой. Передайте этот код для диагностики."
        print(f"{message} Код: {code}.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
