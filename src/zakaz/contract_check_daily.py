"""Resumable daytime collection step. Not scheduled by the bot before pilot acceptance."""

import asyncio
import json
from pathlib import Path

from zakaz import contract_check_pilot as pilot
from zakaz.contract_check_source import BASES
from zakaz.maintenance import _publication_owner


def _read(path: Path) -> dict:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Повреждено состояние ежедневной сверки.")
    return data


async def collect_due(
    reader, directory: Path, *, enabled: bool = False, reconfirmed: frozenset[str] = frozenset(),
) -> dict[str, str] | None:
    """Get today's three run IDs for separate package validation; never send.

    Call only with the existing shared worker. A failed/interrupted browser
    attempt needs explicit session reconfirmation. A captured package can be
    checked again locally without navigating or changing any driver filters.
    """
    now = pilot._today()
    if not enabled or now.hour < 12:
        return None
    day = now.date()
    run = directory / day.isoformat()
    job = run / pilot._DAILY
    with _publication_owner(run / "request") as acquired:
        if not acquired or any((run / name).exists() for name in (*pilot._REQUESTS, pilot._STARTED_ONCE)):
            return None
        if not job.exists():
            if await asyncio.to_thread(pilot._has_day_results, run, day):
                return None
            pilot._write(job, {"day": day.isoformat(), "started": []})
        record = _read(job)
        started = record.get("started")
        if (record.get("day") != day.isoformat() or not isinstance(started, list)
                or any(base not in BASES for base in started)):
            raise ValueError("Не удалось подтвердить состояние ежедневного сбора.")
        runs = {}
        for base in BASES:
            if pilot._today().date() != day:
                return None
            output = run / base
            state_file = output / "state.json"
            state = _read(state_file) if state_file.exists() else {}
            status = state.get("status")
            if base not in started:
                if output.exists():
                    raise ValueError("У базы уже есть материалы другой попытки.")
                started.append(base)
                pilot._write(job, record)
            elif status != "complete":
                recoverable = status in {"publishing", "captured"} and (
                    output / pilot._package_name(state) / "manifest.json"
                ).is_file()
                if not recoverable:
                    # A stop before the atomic rename left no committed package.
                    # Never silently replace a captured or partially present target.
                    unpublished = status == "publishing" and not (output / pilot._package_name(state)).exists()
                    if base not in reconfirmed or not (unpublished or status in {None, "retry"}):
                        continue
            if status != "complete":
                if not await pilot._run_base(reader, directory, day, base, with_drivers=True):
                    continue
                state = _read(state_file)
            run_id = state.get("run_id")
            if (state.get("status") != "complete" or not run_id
                    or pilot._package_name(state) != f"run-{run_id}"):
                raise ValueError("Не удалось подтвердить сохранённый результат сбора.")
            runs[base] = run_id
        if len(runs) != len(BASES) or pilot._today().date() != day:
            return None
        return runs
