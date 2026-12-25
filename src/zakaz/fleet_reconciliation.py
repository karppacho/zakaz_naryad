"""Reconcile the current fleet once per set of nightly 1C exports, independently of order processing."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from zakaz.config import Settings
from zakaz.contract_check_source import BASES
from zakaz.drivematics_roster import choose_export, expected_roster, report_receipts
from zakaz.fleet_coverage import reconcile_fleet
from zakaz.fleet_store import HistoryStore
from zakaz.fleet_suffix import check_suffixes
from zakaz.maintenance_monitor import stels_client
from zakaz.stels import StelsObject
from zakaz.telematics_schedule import DRIVEMATICS_TIME, MOSCOW, moscow_slot

logger = logging.getLogger(__name__)


def _drive_report(database: Path, cutoff: datetime, now: datetime):
    # After midnight the night still belongs to the preceding 22:00 slot.
    start = moscow_slot(cutoff, DRIVEMATICS_TIME)
    receipts = report_receipts(database, now, start=start)
    if not receipts:
        return None, {"status": "no_receipt"}
    roster = expected_roster(database, start.date(), confirmed_before=now)
    expected = roster.vins if roster else None
    exports = defaultdict(list)
    times = {}
    bounds = tuple(t.astimezone(UTC).replace(tzinfo=None).isoformat(" ", timespec="microseconds")
                   for t in (start, now))
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        for report, timestamp, digest, vin, number in db.execute(
            """SELECT r.id, r.exported_at, r.content_sha256, v.vin, v.number
               FROM drivematics_reports r JOIN drivematics_readings v ON r.id = v.report_id
               WHERE r.exported_at >= ? AND r.exported_at <= ? ORDER BY r.exported_at, v.vin""", bounds
        ):
            stamp = datetime.fromisoformat(timestamp).replace(tzinfo=UTC)
            if (stamp, digest) in receipts:
                exports[report].append({"vin": vin, "plate": number})
                times[report] = stamp.isoformat()
    vins = {key: {row["vin"] for row in rows} for key, rows in exports.items()}
    report = choose_export(expected, vins)
    if report is None:
        return None, {"status": "no_verified_export"}
    missing = len(expected - vins[report]) if expected else None
    return exports[report], {
        "exported_at": times[report], "rows": len(exports[report]), "missing": missing,
        "status": "complete" if missing == 0 else "partial" if missing else "roster_unknown",
    }


@dataclass
class NightRegistry:
    """Keep the one successful registry response in memory for retries of other sources."""

    cutoff: datetime | None = None
    checked_at: datetime | None = None
    objects: tuple[StelsObject, ...] = ()

    async def read(self, settings, cutoff: datetime):
        if self.cutoff != cutoff or not self.objects:
            async with stels_client(settings) as client:
                registry = await client.list_objects()
            if not registry:
                return None, {"status": "empty_registry"}
            self.cutoff, self.checked_at, self.objects = cutoff, datetime.now(UTC), tuple(registry)
        return self.objects, {
            "status": "complete", "checked_at": self.checked_at.isoformat(), "rows": len(self.objects),
        }


async def _sources(settings: Settings, cutoff: datetime, now: datetime, registry: NightRegistry, deadline: float):
    drive = objects = None
    drive_info = stels_info = {"status": "not_configured"}
    if settings.drivematics_database:
        try:
            drive, drive_info = await asyncio.to_thread(_drive_report, settings.drivematics_database, cutoff, now)
        except Exception as exc:
            logger.warning("Fleet Drivematics source unavailable (%s)", type(exc).__name__)
            drive_info = {"status": "error"}
    if settings.stels_username and settings.stels_password:
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Night window has closed")
        try:
            # The mileage cache omits unbound objects. Fetch the registry once,
            # without requesting tracks or changing existing mileage bindings.
            objects, stels_info = await registry.read(settings, cutoff)
        except Exception as exc:
            logger.warning("Fleet STELS source unavailable (%s)", type(exc).__name__)
            stels_info = {"status": "error"}
    return drive, objects, {"drivematics": drive_info, "stels": stels_info}


async def reconcile_night(store: HistoryStore, cutoff: datetime, *, settings: Settings, now: datetime | None = None,
                          registry: NightRegistry | None = None):
    """Retry missing evidence without treating an older catalogue as a current one."""
    now = now or datetime.now(UTC)
    if now.utcoffset() is None or cutoff.utcoffset() is None:
        raise ValueError("Fleet reconciliation requires timezone-aware timestamps")
    end = cutoff + timedelta(hours=5)
    if not cutoff <= now < end:
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (end - now).total_seconds()
    slot = cutoff.astimezone(MOSCOW).isoformat()
    snapshots = {}
    stamps = {}
    for base in BASES:
        snapshot = await store.current_fleet_snapshot(base=base)
        stamps[base] = snapshot["captured_at"] if snapshot else None
        if snapshot and cutoff <= datetime.fromisoformat(snapshot["captured_at"]) <= now:
            snapshots[base] = snapshot
    previous = await store.fleet_coverage(base=BASES[0])
    if previous and previous["night"] == slot and previous["catalogues"] == stamps:
        if not previous["retry_sources"] or now < datetime.fromisoformat(previous["checked_at"]) + timedelta(minutes=15):
            return
    missing = [base for base in BASES if base not in snapshots]
    if snapshots:
        async with asyncio.timeout_at(deadline):
            drive, objects, details = await _sources(settings, cutoff, now, registry or NightRegistry(), deadline)
    else:
        drive = objects = None
        details = {}
    retry_sources = any(detail["status"] not in ("complete", "not_configured", "roster_unknown")
                        for detail in details.values())
    ready = bool(details) and all(detail["status"] == "complete" for detail in details.values())
    # Keep the old completeness flag honest while allowing a per-car decision.
    individual = check_suffixes(snapshots.values(), at=now).ready
    suffix = individual and all(
        all(v.get("vin") is not None for v in snapshot["vehicles"]) and any(v["vin"] for v in snapshot["vehicles"])
        for snapshot in snapshots.values()
    )
    reports = []
    for base in BASES:
        if base not in snapshots:
            report = {"base": base, "captured_at": None, "status": "missing_snapshot"}
        else:
            report = await asyncio.to_thread(
                reconcile_fleet, snapshots[base], drivematics=drive, stels_objects=objects,
                fleet_snapshots=snapshots.values(), allow_suffix=individual,
                drivematics_complete=details["drivematics"]["status"] == "complete",
            )
            report["status"] = "complete" if ready and suffix else "partial"
        report.update(night=slot, checked_at=now.astimezone(UTC).isoformat(), catalogues=stamps,
                      missing_bases=missing, source_details=details, retry_sources=retry_sources,
                      suffix_check=suffix, suffix_check_individual=individual)
        reports.append(report)
    # Never interrupt an in-progress transaction at the end of the window.
    if loop.time() >= deadline:
        return
    if not await store.save_fleet_coverage(reports, stamps):
        logger.info("Fleet coverage deferred because a 1C catalogue changed")
        return
    for report in reports:
        logger.info("Fleet coverage %s for %s: %s, 1C captured_at=%s, counts=%s, sources=%s",
                    report["base"], slot, report["status"], report["captured_at"], report.get("counts"), details)
