"""Send a single three-base digest on explicit operator request."""

import asyncio
import hashlib
import json
import re
import time
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from aiogram import Bot
from aiogram.types import BufferedInputFile
from pydantic import Field, SecretStr, field_validator

from zakaz.config import Settings
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_pilot import _today
from zakaz.contract_check_preflight import require_pilot_channel
from zakaz.contract_check_receipts import Delivery, DeliveryLog
from zakaz.contract_check_report import format_contract_report
from zakaz.contract_check_source import BASES


class ContractDeliverySettings(Settings):
    contract_pilot_bot_token: SecretStr | None = None
    contract_pilot_bot_username: str | None = None
    contract_pilot_chat_id: int | None = Field(default=None, gt=0, lt=2**63)
    contract_pilot_all_bases_version: str | None = None

    @field_validator("contract_pilot_chat_id", mode="before")
    @classmethod
    def _exact_private_id(cls, value):
        if value is None or type(value) is int:
            return value
        if isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,18}", value):
            return int(value)
        raise ValueError("Для личного чата нужен положительный числовой идентификатор.")


def _body(directory: Path, day: date) -> str:
    history = ContractCheckHistory(directory / "history.sqlite3")
    sections = [f"Тестовая сверка договоров · {day:%d.%m.%Y}"]
    missing = []
    modes = set()
    for base in BASES:
        state_path = directory / day.isoformat() / base / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8")) if state_path.is_file() else {}
        run_id = state.get("run_id")
        entry = history.get_run(base, run_id) if run_id else None
        if not entry or state.get("status") != "complete":
            missing.append(base)
            continue
        result = entry["result"]
        if (result["as_of"] != day.isoformat() or result["complete"] is not True
                or result["source"] != state.get("run_id")):
            missing.append(base)
            continue
        modes.add(result.get("deadline_source", "cards"))
        sections.append(format_contract_report({
            "base": base, "as_of": result["as_of"], "complete": True,
            "vehicles_checked": len(result["vehicles"]),
            "contracts_read": entry["exports"]["contracts"]["row_count"],
            "unlinked_contracts": result.get("unlinked_contracts", []),
            "changes": entry["changes"],
        }))
    if missing:
        raise ValueError(f"Нет полного подтверждённого отчёта за {day}: {', '.join(missing)}.")
    if len(modes) != 1 or not modes <= {"cards", "journal"}:
        raise ValueError(f"Отчёты за {day} должны использовать один способ проверки сроков.")
    return "\n\n".join(sections)


async def _send_once(bot, chat_id: int, run: Path, body: str, *, day: date | None = None) -> int:
    if type(chat_id) is not int or not 0 < chat_id < 2**63:
        raise ValueError("Разрешён только один личный Telegram-чат.")
    today = _today().date()
    if day is not None and (today != day or run.name != day.isoformat()):
        raise ValueError("Московский день сменился. Нужна свежая сверка.")
    day = today
    directory = run.parent if run.name == day.isoformat() else run
    log = DeliveryLog(directory)
    item = Delivery(day, chat_id, "legacy", {}, ("legacy",), hashlib.sha256(body.encode()).hexdigest())
    confirmed = log.reserve(item, now=time.time())
    if confirmed is not None:
        return confirmed[0]

    try:
        async with asyncio.timeout(90):
            if len(body.encode("utf-16-le")) // 2 <= 4096:
                message = await bot.send_message(chat_id, body, parse_mode=None)
            else:
                file = BufferedInputFile(
                    body.encode("utf-8"), filename=f"contract-check-{run.name}.txt",
                )
                message = await bot.send_document(chat_id, file)
        log.finish(item, [message.message_id], None)
    except Exception as error:
        raise ValueError(
            f"Доставка не подтверждена ({type(error).__name__}). Проверьте личный чат перед повтором."
        ) from None
    return message.message_id


@asynccontextmanager
async def verified_channel(directory: Path, day: date, settings: ContractDeliverySettings):
    from zakaz.bot import check_bot_identity

    require_pilot_channel(directory, settings)
    token = settings.contract_pilot_bot_token
    username = settings.contract_pilot_bot_username.removeprefix("@")
    chat_id = settings.contract_pilot_chat_id
    async with Bot(token.get_secret_value()) as bot:
        identity = await bot.get_me()
        if identity.id != int(token.get_secret_value().partition(":")[0]):
            raise ValueError("Номер бота сверки не соответствует настройкам.")
        check_bot_identity(identity.username, username)
        chat = await bot.get_chat(chat_id)
        if chat.id != chat_id or chat.type != "private":
            raise ValueError("Telegram не подтвердил настроенный личный чат.")
        if _today().date() != day:
            raise ValueError("Московский день сменился. Нужна свежая сверка.")
        yield bot, chat_id


def contract_pilot_send(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False, help="Папка живого пилота")],
    send: Annotated[bool, typer.Option(help="Действительно отправить разовую сводку")] = False,
) -> None:
    """Проверить готовность трёх баз и, по явной команде, отправить одну сводку."""
    directory = directory.resolve()
    day = _today().date()
    if send:
        # Backwards-compatible command, never an alternate authorization or receipt path.
        from zakaz.contract_check_dispatch import contract_package

        contract_package(directory, day.isoformat(), send=True)
        return
    try:
        _body(directory, day)
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from None
    except Exception as error:
        typer.echo(f"Ошибка проверки отчётов или Telegram ({type(error).__name__}).", err=True)
        raise typer.Exit(1) from None
    typer.echo("Три отчёта готовы. Telegram не вызывался; сводка не отправлена.")
