"""Local, single-use requests for an explicitly enabled, already running broker."""

import asyncio
import json
import logging
import os
import re
import tempfile
from datetime import date, datetime
from pathlib import Path
from uuid import uuid4

from zakaz.base_export import ExportError, Period, atomic_write
from zakaz.base_export_batch import collect_period
from zakaz.maintenance import _publication_owner
from zakaz.repair_period_audit import format_period_audit
from zakaz.telematics_schedule import MOSCOW

logger = logging.getLogger(__name__)
_BASES = ("Beta", "Gamma")
_TICKET = re.compile("[0-9a-f]{32}")


def _now() -> datetime:
    return datetime.now(MOSCOW)


def _arguments(base: str, period: Period, resume: bool) -> dict:
    if base not in _BASES or type(resume) is not bool or period.last > _now().date():
        raise ValueError("Нужны Beta или Gamma и даты не позже сегодняшнего дня.")
    return {"base": base, "since": period.first.isoformat(), "through": period.last.isoformat(),
            "resume": resume, "day": _now().date().isoformat()}


def request_collection(directory: Path, base: str, period: Period, *, resume=False) -> Path:
    """Refuse an absent/stale listener. Never choose or start a browser from the CLI."""
    payload = _arguments(base, period, resume)
    waiting = directory / "waiting"
    if not waiting.is_file() or waiting.is_symlink() or waiting.stat().st_size != 32:
        raise ValueError("Нет ожидающего исполнителя выгрузки.")
    ticket = waiting.read_text(encoding="ascii")
    if not _TICKET.fullmatch(ticket):
        raise ValueError("Неверное состояние исполнителя.")
    with _publication_owner(directory / "listener") as inactive:
        if inactive:
            raise ValueError("Исполнитель был остановлен.")
    # Publish atomically without replacing a competing request. Old tickets
    # are not reused, even if a process died while reading a native form.
    target = directory / f"{ticket}.request"
    with tempfile.TemporaryDirectory(dir=directory) as temp:
        file = Path(temp) / "request"
        file.write_text(json.dumps(payload), encoding="utf-8")
        try:
            os.link(file, target)
        except FileExistsError:
            raise ValueError("Запрос уже зарегистрирован.") from None
    return directory / f"{ticket}.result.json"


async def _run_request(cached, directory: Path, request: Path) -> dict:
    try:
        if request.is_symlink() or request.stat().st_size > 1024:
            raise ValueError
        data = json.loads(request.read_bytes())
        base = data["base"]
        period = Period(date.fromisoformat(data["since"]), date.fromisoformat(data["through"]))
        if data != _arguments(base, period, data["resume"]):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        return {"state": "failed", "stage": "request"}

    try:
        audit = await collect_period(cached, directory, base, period, resume=data["resume"])
    except ExportError as error:
        stages = {"restore", "busy", "stale", "register", "pdf", "verify_pdf", "audit", "period",
                  "search", "print", "cancelled", "origin", "route", "document", "ownership"}
        return {"state": "failed", "stage": str(error) if str(error) in stages else "read"}
    except Exception:
        return {"state": "failed", "stage": "local"}
    if audit.base != base or audit.period != period:
        return {"state": "failed", "stage": "source"}
    return {"state": "complete" if audit.complete else "partial", "audit": format_period_audit(audit)}


async def serve_exports(cached, directory: Path, *, sleep=asyncio.sleep) -> None:
    """Only the holder of the listener lock serves requests. No schedule or automatic retries."""
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _publication_owner(directory / "listener") as acquired:
            if not acquired:
                return
            waiting = directory / "waiting"
            while True:
                ticket = uuid4().hex
                request = directory / f"{ticket}.request"
                atomic_write(waiting, ticket.encode("ascii"))
                try:
                    while not request.is_file():
                        await sleep(2)
                finally:
                    waiting.unlink(missing_ok=True)
                result = await _run_request(cached, directory, request)
                result["finished_at"] = _now().isoformat()
                atomic_write(directory / f"{ticket}.result.json",
                             json.dumps(result, ensure_ascii=False).encode("utf-8"))
                logger.info("Auxiliary export: %s (%s)", result["state"], result.get("stage", "audit"))
    except OSError:
        logger.warning("Auxiliary export storage unavailable; listener stopped without retry")
