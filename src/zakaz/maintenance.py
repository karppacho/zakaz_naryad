"""Lifecycle maintenance for the single bot process."""
import asyncio
import logging
import os
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from zakaz.fleet_store import HistoryStore
    from zakaz.fleet_sync import CachedHistoryReader
    from zakaz.google_sheets import SheetsPublisher

logger = logging.getLogger(__name__)


async def cleanup_loop(service, *, interval_seconds: float = 24 * 60 * 60) -> None:
    """Run at startup and daily. Cancellation always propagates."""
    if interval_seconds <= 0:
        raise ValueError("Интервал очистки должен быть больше нуля")
    while True:
        try:
            result = await service.cleanup_expired()
            log = logger.warning if result["failed"] else logger.info
            log("File cleanup: deleted=%d failed=%d", result["deleted"], result["failed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("File cleanup failed (%s)", type(exc).__name__)
        await asyncio.sleep(interval_seconds)


async def recent_pdf_loop(reader: "CachedHistoryReader", *, sleep=asyncio.sleep, clock=None) -> None:
    """Resume missing PDFs during the evening 1C session."""
    from zakaz.fleet_sync import seconds_until_background_window

    while True:
        now = clock() if clock else None
        until_open = seconds_until_background_window(now)
        if until_open:
            await sleep(min(until_open, 15 * 60))
            continue
        if not reader.night_pdfs_ready(now):
            await sleep(30)
            continue
        delay = 5 * 60
        try:
            batch = await reader.backfill_recent_pdfs(limit=5)
            if batch.pdfs or batch.failures:
                logger.info("Recent PDF batch: missing_at_start=%d saved=%d failed=%d",
                            batch.orders, batch.pdfs, batch.failures)
            if batch.pdf_retry_in:
                delay = batch.pdf_retry_in
            elif batch.pdfs:
                delay = 10
            elif not batch.orders:
                delay = 15 * 60
        except Exception as exc:
            logger.warning("Recent PDF batch paused (%s)", type(exc).__name__)
        await sleep(delay)


@contextmanager
def _publication_owner(baseline: Path | None):
    """The SQLite bot and a standalone worker may share this database."""
    if baseline is None:
        yield True
        return
    lock = baseline.with_name(baseline.name + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a+b") as stream:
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
        except (PermissionError, BlockingIOError):
            yield False
            return
        # Closing the stream releases the OS lock, including on process exit.
        yield True


async def repair_export_loop(store: "HistoryStore", publisher: "SheetsPublisher", *,
                             sleep=asyncio.sleep, clock=None) -> None:
    """Refresh one report when the register or the actual archive rows change."""
    from zakaz.repair_baseline import baseline_path

    path = baseline_path(store)
    while True:
        with _publication_owner(path) as owner:
            if owner:
                await _publish_repairs(store, publisher, path, sleep=sleep, clock=clock)
                return
        await sleep(5 * 60)


async def _publish_repairs(store, publisher, path, *, sleep, clock):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from zakaz.fleet_sync import _SYNC_TIME_MSK, _last_due_day
    from zakaz.repair_baseline import load_baseline, save_baseline
    from zakaz.repair_export import load_archive_repair_export, load_repair_export

    zone = ZoneInfo("Europe/Moscow")
    clock = clock or (lambda: datetime.now(zone))
    baseline = None
    published = None
    while True:
        try:
            if baseline is None and path is not None:
                baseline = await asyncio.to_thread(load_baseline, path, spreadsheet_id=publisher.spreadsheet_id)
            cutoff = datetime.combine(_last_due_day(clock(), zone), _SYNC_TIME_MSK, tzinfo=zone)
            export = await load_repair_export(store, since=cutoff)
            fresh = export is not None and (baseline is None or export.checked_at >= baseline[0])
            if not fresh and baseline is not None:
                export = await load_archive_repair_export(store, checked_at=baseline[0], register=baseline[1])
            if export is not None:
                if (export.checked_at, export.rows) != published:
                    await publisher.publish(export.rows)
                    await publisher.verify_rows(export.rows)
                    published = (export.checked_at, export.rows)
                    logger.info("Google Sheets repairs verified: rows=%d, register_rows=%d, register_at=%s, "
                                "archive_sources=%d, archive_rows=%d, review_rows=%d",
                                len(export.rows), len(export.register), export.checked_at.isoformat(),
                                export.stats.archive_sources, export.stats.archive_rows, export.stats.review_rows)
                if fresh and path is not None and (export.checked_at, export.register) != baseline:
                    await asyncio.to_thread(save_baseline, path, export.register, export.checked_at,
                                            spreadsheet_id=publisher.spreadsheet_id)
                    baseline = (export.checked_at, export.register)
        except Exception as exc:
            logger.warning("Google Sheets repairs export will retry (%s)", type(exc).__name__)
        await sleep(5 * 60)
