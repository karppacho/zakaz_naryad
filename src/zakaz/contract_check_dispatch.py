"""Offline contract bundle and explicit, single-recipient dispatch. No 1C session."""

import asyncio
import hashlib
import json
import tempfile
from datetime import date
from pathlib import Path
from time import time
from typing import Annotated

import typer
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import BufferedInputFile, InputMediaDocument

from zakaz import contract_check_delivery as channel
from zakaz.contract_check_access import ContractAccess
from zakaz.contract_check_delivery import ContractDeliverySettings
from zakaz.contract_check_package import ContractPackage, build_contract_package
from zakaz.contract_check_preflight import require_pilot_channel
from zakaz.contract_check_receipts import Delivery, DeliveryLog
from zakaz.contract_check_source import BASES
from zakaz.contract_pilot_setup import load_pilot_settings, pilot_channel_guard


def pilot_access(settings: ContractDeliverySettings) -> ContractAccess:
    # A configured chat alone is not authorization for the three-base workbook.
    version = settings.contract_pilot_all_bases_version
    if not version or not settings.contract_check_pilot_dir:
        raise ValueError("Не подтверждены права на все три базы или рабочая папка сверки.")
    return ContractAccess(
        chat_id=settings.contract_pilot_chat_id, version=version,
        confirmed=True, bases=frozenset(BASES),
    )


def selected_runs(directory: Path, day: date) -> dict[str, str]:
    runs = {}
    for base in BASES:
        path = directory / day.isoformat() / base / "state.json"
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
            if (state["status"] != "complete"
                    or state["package"] != "run-" + state["run_id"]):
                raise ValueError
            runs[base] = state["run_id"]
        except (OSError, ValueError, TypeError, KeyError):
            raise ValueError(f"{base}: нет подтверждённого запуска за эту дату.") from None
    return runs


def prepare(directory: Path, day: date, access: ContractAccess) -> ContractPackage:
    return build_contract_package(
        directory, day, run_ids=selected_runs(directory, day), access=access,
        previous=DeliveryLog(directory).previous(access.chat_id, day), include_xlsx=True,
    )


def _delivery_item(package: ContractPackage, chat_id: int) -> Delivery:
    parts = tuple(Path(name).suffix for name, _ in package.documents)
    if parts not in {(".xlsx",), (".txt", ".xlsx")}:
        raise ValueError("Неполный комплект сверки.")
    hashes = [hashlib.sha256(package.caption.encode()).hexdigest()]
    hashes.extend((name, hashlib.sha256(data).hexdigest()) for name, data in package.documents)
    digest = hashlib.sha256(json.dumps(hashes).encode()).hexdigest()
    return Delivery(package.day, chat_id, package.access_fingerprint, package.run_ids, parts, digest)


async def _post(bot, chat_id: int, package: ContractPackage) -> list[int]:
    files = [BufferedInputFile(raw, filename=name) for name, raw in package.documents]
    if len(files) == 1:
        messages = [await bot.send_document(
            chat_id=chat_id, document=files[0], caption=package.caption, parse_mode=None,
        )]
    else:
        messages = await bot.send_media_group(chat_id=chat_id, media=[
            InputMediaDocument(media=files[0], caption=package.caption, parse_mode=None),
            InputMediaDocument(media=files[1]),
        ])
        if (len(messages) != 2 or not messages[0].media_group_id
                or messages[0].media_group_id != messages[1].media_group_id):
            raise ValueError("Нет подтверждения обоих файлов одной группы.")
    if any(m.chat.type != "private" or m.chat.id != chat_id for m in messages):
        raise ValueError("Ответ Telegram не соответствует личному чату.")
    return [m.message_id for m in messages]


async def send_prepared(directory: Path, package: ContractPackage) -> tuple[int, ...]:
    settings = load_pilot_settings(directory)
    require_pilot_channel(directory, settings)
    access = pilot_access(settings)
    if package.access_fingerprint != access.fingerprint or channel._today().date() != package.day:
        raise ValueError("Права или дата не соответствуют комплекту.")
    item = _delivery_item(package, access.chat_id)
    log = DeliveryLog(directory)
    if selected_runs(directory, package.day) != package.run_ids:
        raise ValueError("Состав источников изменился.")
    previous = log.prior_confirmation(item, now=time())
    if previous is not None:
        return previous

    def validate_route() -> None:
        current = load_pilot_settings(directory)
        require_pilot_channel(directory, current)
        if (current.contract_check_pilot_dir != settings.contract_check_pilot_dir
                or current.contract_pilot_bot_token != settings.contract_pilot_bot_token
                or current.contract_pilot_bot_username != settings.contract_pilot_bot_username
                or pilot_access(current).fingerprint != item.fingerprint
                or selected_runs(directory, package.day) != package.run_ids
                or channel._today().date() != package.day):
            raise ValueError("Получатель, права, дата или источники изменились.")

    async with channel.verified_channel(directory, package.day, settings) as (bot, chat_id):
        # Serialize first-time setup and replacements with the final check,
        # reservation and acknowledgement, not the initial getMe/getChat.
        with pilot_channel_guard(directory):
            validate_route()
            confirmed = log.reserve(item, now=time(), validate=validate_route)
            if confirmed is not None:
                return confirmed
            if channel._today().date() != package.day:
                raise ValueError("Московский день сменился. Нужна свежая сверка.")
            try:
                async with asyncio.timeout(90):
                    ids = await _post(bot, chat_id, package)
            except TelegramRetryAfter as error:
                log.retry_after(item, until=time() + max(1, error.retry_after))
                raise ValueError("Telegram отклонил запрос. Повтор возможен только после паузы.") from None
            except Exception:
                raise ValueError("Доставка не подтверждена. Сначала проверьте личный чат.") from None
            log.finish(item, ids, package.baseline)
            return tuple(ids)


def save_preview(package: ContractPackage, target: Path) -> None:
    """Publish a complete local review copy without touching the source or receipts."""
    if target.exists():
        raise ValueError("Для примера нужна новая папка.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as temp:
        staging = Path(temp) / "preview"
        staging.mkdir(mode=0o700)
        (staging / "caption.txt").write_text(package.caption, encoding="utf-8", newline="")
        for name, raw in package.documents:
            (staging / name).write_bytes(raw)
        staging.rename(target)


def contract_package(
    directory: Annotated[Path, typer.Argument(exists=True, file_okay=False)],
    day: Annotated[str, typer.Argument(help="Дата подтверждённого сбора, ГГГГ-ММ-ДД")],
    output: Annotated[Path | None, typer.Option(help="Новая локальная папка примера")] = None,
    send: Annotated[bool, typer.Option(help="Отправить только подтверждённому адресату пилота")] = False,
) -> None:
    """Проверить 3/3 без сети. С отправкой — только за текущий день по Москве."""
    try:
        selected = date.fromisoformat(day)
        directory = directory.resolve()
        if not send:
            # Local-only role: never load tokens or use a real chat's comparison history.
            review = ContractAccess(
                chat_id=1, version="offline-review", bases=frozenset(BASES), confirmed=True,
            )
            package = build_contract_package(
                directory, selected, run_ids=selected_runs(directory, selected),
                access=review, include_xlsx=True,
            )
            if output is not None:
                save_preview(package, output.resolve())
            typer.echo(f"Проверено 3/3. Открыто: {package.open_count}. Telegram не вызывался.")
            return
        if output is not None or selected != channel._today().date():
            raise ValueError("Предпросмотр и отправка — разные операции. Нужен свежий сбор.")
        settings = load_pilot_settings(directory)
        require_pilot_channel(directory, settings)
        access = pilot_access(settings)
        package = prepare(directory, selected, access)
        ids = asyncio.run(send_prepared(directory, package))
        typer.echo(f"Подтверждено сообщений: {len(ids)}.")
    except Exception as error:
        # Never echo contents of a malformed source, configuration or Telegram exception.
        typer.echo(f"Проверьте дату, источники, права и квитанции ({type(error).__name__}).", err=True)
        raise typer.Exit(1) from None
