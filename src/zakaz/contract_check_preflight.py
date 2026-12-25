"""Local checks only: no Telegram client, network identity claim or delivery reservation."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr

from zakaz.contract_check_receipts import DeliveryLog
from zakaz.contract_check_source import MOSCOW

if TYPE_CHECKING:
    from zakaz.contract_check_delivery import ContractDeliverySettings

# Same token envelope as the Windows kit. Compare the bot number as well as the
# username: rotating a secret does not turn the order bot into a separate bot.
_TOKEN = re.compile(r"([0-9]{5,20}):[A-Za-z0-9_-]{20,200}")
_USERNAME = re.compile(r"@?[a-z][a-z0-9_]{1,28}bot", re.ASCII | re.IGNORECASE)
_RIGHTS = "Не подтверждены права на все три базы."
_RECEIPT_ERROR = "Не удалось проверить квитанции. До ручной сверки повтор запрещён."
_RECEIPT_ISSUES = {
    "sent": "Доставка за эту дату уже подтверждена. Повтор не нужен.",
    "pending": "Есть незавершённая доставка. Сначала проверьте личный чат.",
    "conflict": "Квитанция относится к другому составу или правам. Нужна ручная сверка.",
    "retry": "После временного отказа ещё не истекла пауза перед повтором.",
}


@dataclass(frozen=True)
class PilotReadiness:
    """Deliberately excludes all recipient, credential, source and report data."""

    day: date | None
    issues: tuple[str, ...] = ()

    @property
    def local_ready(self) -> bool:
        return not self.issues

    @property
    def lines(self) -> tuple[str, ...]:
        stamp = f" за {self.day:%d.%m.%Y} МСК" if self.day else ""
        status = ("пройдена: настройки, права, комплект 3/3 и квитанции"
                  if self.local_ready else "не пройдена")
        return (
            f"Локальная проверка{stamp} {status}.", *self.issues,
            "Telegram не вызывался. Личность бота и тип чата нужно проверить отдельно.",
            "Согласование с пользователем не проверялось. Отправки не было.",
        )


def _bot_number(secret: object) -> int | None:
    if not isinstance(secret, SecretStr):
        return None
    match = _TOKEN.fullmatch(secret.get_secret_value())
    return (int(match[1]) or None) if match else None


def _username(value: object) -> str | None:
    if isinstance(value, str) and _USERNAME.fullmatch(value):
        return value.removeprefix("@").lower()
    return None


def _same_directory(directory: Path, configured: object) -> bool:
    if not isinstance(configured, Path) or not isinstance(directory, Path):
        return False
    if any(str(path).startswith(("\\\\", "//")) for path in (directory, configured)):
        return False
    try:
        return directory.resolve(strict=True) == configured.resolve(strict=True) and directory.is_dir()
    except (OSError, RuntimeError, ValueError):
        return False


def _channel_issues(directory: Path, settings: ContractDeliverySettings) -> tuple[str, ...]:
    issues = []
    pilot = _bot_number(getattr(settings, "contract_pilot_bot_token", None))
    main = _bot_number(getattr(settings, "bot_token", None))
    username = _username(getattr(settings, "contract_pilot_bot_username", None))
    main_username = getattr(settings, "bot_username", None)
    if not pilot:
        issues.append("Не задан или неверно записан токен бота сверки.")
    if not username:
        issues.append("Не задано или неверно записано имя бота сверки.")
    if not main or (main_username and not _username(main_username)):
        issues.append("Не удалось проверить реквизиты основного бота.")
    if (pilot and pilot == main) or (username and username == _username(main_username)):
        issues.append("Для сверки нужен отдельный бот, не бот заказ-нарядов.")
    chat_id = getattr(settings, "contract_pilot_chat_id", None)
    if type(chat_id) is not int or not 0 < chat_id < 2**63:
        issues.append("Не задан или неверно указан личный чат получателя.")
    if not _same_directory(directory, getattr(settings, "contract_check_pilot_dir", None)):
        issues.append("Не подтверждена единая локальная папка сбора и выдачи.")
    version = getattr(settings, "contract_pilot_all_bases_version", None)
    if not isinstance(version, str) or not version.strip():
        issues.append(_RIGHTS)
    return tuple(issues)


def require_pilot_channel(directory: Path, settings: ContractDeliverySettings) -> None:
    """Reject invalid local channel settings before constructing a Telegram client."""
    issues = _channel_issues(directory, settings)
    if issues:
        raise ValueError(" ".join(issues))


def check_pilot_readiness(
    directory: Path, *, settings: ContractDeliverySettings | None = None, now: datetime | None = None,
) -> PilotReadiness:
    """Rebuild today's dispatch candidate in memory. A pass never authorizes a send."""
    from zakaz import contract_check_dispatch as dispatch
    from zakaz.contract_pilot_setup import load_pilot_settings

    clock = now if now is not None else datetime.now(MOSCOW)
    if not isinstance(clock, datetime) or clock.utcoffset() is None:
        return PilotReadiness(None, ("Не подтверждено московское время проверки.",))
    day = clock.astimezone(MOSCOW).date()
    if settings is None:
        try:
            settings = load_pilot_settings(directory)
        except (ValueError, OSError, TypeError):
            # Validation errors can contain the failed input, including credentials.
            return PilotReadiness(day, ("Не удалось прочитать локальные настройки выдачи.",))
    issues = _channel_issues(directory, settings)
    if issues:
        return PilotReadiness(day, issues)
    try:
        access = dispatch.pilot_access(settings)
    except (ValueError, TypeError):
        return PilotReadiness(day, (_RIGHTS,))
    try:
        # Reuse the dispatcher's exact sources, previous confirmed baseline and
        # byte-level manifest. Never reserve a slot or update retry state here.
        package = dispatch.prepare(directory, day, access)
        item = dispatch._delivery_item(package, access.chat_id)
    except (ValueError, OSError, sqlite3.Error, TypeError):
        return PilotReadiness(day, ("Не подтверждены комплект 3/3 за сегодня или предыдущая выдача.",))
    checked_at = now if now is not None else datetime.now(MOSCOW)
    if checked_at.astimezone(MOSCOW).date() != day:
        return PilotReadiness(day, ("Московский день сменился. Нужна свежая сверка.",))
    try:
        status = DeliveryLog(directory).inspect(item, now=checked_at.timestamp())
    except (ValueError, OSError, sqlite3.Error, TypeError):
        return PilotReadiness(day, (_RECEIPT_ERROR,))
    if status != "ready":
        return PilotReadiness(day, (_RECEIPT_ISSUES.get(status, _RECEIPT_ERROR),))
    return PilotReadiness(day)
