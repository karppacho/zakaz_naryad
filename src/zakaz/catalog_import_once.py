"""Explicitly armed, process-bound imports of Alpha data."""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from zakaz.fleet_sync import CachedHistoryReader

logger = logging.getLogger(__name__)


async def serve_import_once(cached: CachedHistoryReader, directory: Path, *, sleep=asyncio.sleep) -> None:
    """Claim the current .import once. Neither a probe nor a restart can authorize a write."""
    if not cached.pick_catalogs_enabled:
        raise ValueError("Разовый импорт требует включённых справочников подбора.")
    await _serve_once(directory, cached.import_pick_catalogs_once, "catalogs", "1C import once", sleep=sleep)


async def serve_register_import_once(cached: CachedHistoryReader, directory: Path, *, sleep=asyncio.sleep) -> None:
    """Claim a separate request to import the Alpha order register once."""
    await _serve_once(directory, cached.import_register_once, "register", "1C register import once", sleep=sleep)


async def _serve_once(
    directory: Path,
    run_import: Callable[[], Awaitable[dict]],
    result_key: str,
    log_prefix: str,
    *,
    sleep: Callable[[float], Awaitable[None]],
) -> None:
    waiting = directory / f"{os.getpid()}-{uuid4().hex}.waiting"
    request = waiting.with_suffix(".import")
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        waiting.touch(mode=0o600, exist_ok=False)
        try:
            async with asyncio.timeout(30 * 60):
                while not request.is_file():
                    await sleep(2)
                request.rename(waiting.with_suffix(".consumed"))
        except TimeoutError:
            logger.info("%s: request expired without a read", log_prefix)
            return
        finally:
            waiting.unlink(missing_ok=True)
        started = datetime.now(UTC)
        results = await run_import()
        report = {"started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat(),
                  result_key: results}
        temp = waiting.with_suffix(".tmp")
        with temp.open("x", encoding="utf-8") as output:
            json.dump(report, output, ensure_ascii=False)
            output.flush()
            os.fsync(output.fileno())
        temp.rename(waiting.with_suffix(".result.json"))
        logger.info("%s: finished %s; no delivery", log_prefix, results)
    except OSError as exc:
        # A failed receipt is not a reason to run the import again.
        logger.warning("%s: request/receipt failure (%s); check persisted status", log_prefix, type(exc).__name__)
