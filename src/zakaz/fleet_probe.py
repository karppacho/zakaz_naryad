"""Explicit, read-only catalogue checks in the shared bot, independent of the night job."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from zakaz.catalog_store import CatalogStore
from zakaz.contract_check_source import BASES
from zakaz.fleet_store import prepare_current_fleet
from zakaz.fleet_sync import CachedHistoryReader, pick_catalog_read_failure_stage
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCBackgroundDeferred
from zakaz.order_vin import normalize_order_vin
from zakaz.vehicle_catalog_match import visual_vin

logger = logging.getLogger(__name__)


def rejected_vin_details(vehicles: tuple[FleetVehicle, ...]) -> dict[str, dict]:
    """Inspect an already validated directory in memory, before losing rejected text.

    Card codes are local to one base. Do not log this mapping or use a visual
    candidate as a corrected VIN. The ordinary probe only publishes counts.
    """
    details = {}
    for row in vehicles:
        code = "".join(row.code.split())
        if not isinstance(row.vin, str):
            details[code] = {"issues": ["unread"]}
            continue
        value = row.vin.strip()
        if not value or normalize_order_vin(value):
            continue
        issues = []
        if len(value) != 17:
            issues.append("length")
        if len(value) == 17 and len(set(value.upper())) == 1:
            issues.append("placeholder")
        positions: dict[str, list[int]] = {}
        for index, char in enumerate(value, 1):
            if char.isspace():
                reason = "whitespace"
            elif not char.isascii():
                reason = "non_ascii"
            elif char.upper() in "IOQ":
                reason = "forbidden_letter"
            elif not char.isalnum():
                reason = "other_character"
            else:
                continue
            positions.setdefault(reason, []).append(index)
        details[code] = {
            "issues": [*issues, *positions], "length": len(value), "positions": positions,
            "visual_candidate": visual_vin(value) is not None,
        }
    return details


def _comparison(base: str, vehicles, previous: dict | None) -> dict:
    # Validate exactly as for storage, without opening a write transaction.
    rows, vins = prepare_current_fleet(vehicles, base=base)
    after = {row["code"]: {**row, "vin": vins[row["code"]]} for row in rows}
    stats = {
        "codes": len(after),
        "blank_vin": sum(v == "" for v in vins.values()),
        "unresolved_vin": sum(v is None for v in vins.values()),
        "visual_vin": sum("vin_visual" in row for row in rows),
        "vin_review": sum(row["vin"] is None and "vin_visual" not in row for row in after.values()),
        "vin_issues": dict(Counter(reason for item in rejected_vin_details(vehicles).values()
                                   for reason in item["issues"])),
        "previous": None,
    }
    if previous is None:
        return stats
    before = {row["code"]: row for row in previous["vehicles"]}
    common = before.keys() & after.keys()

    def comparable(value):
        return " ".join(value.split()) if isinstance(value, str) else value

    return {
        **stats, "previous": len(before), "previous_at": previous["captured_at"],
        "added": len(after.keys() - before.keys()), "missing": len(before.keys() - after.keys()),
        "changed": {
            field: sum(comparable(before[k].get(field)) != comparable(after[k].get(field)) for k in common)
            for field in ("registration", "model", "registration_certificate", "vin",
                          "vin_visual", "vin_issue", "vin_tail_hint")
        },
    }


async def probe_fleets(cached: CachedHistoryReader) -> dict:
    """Do not enqueue retries. Release the browser between bases for interactive work."""
    results = {base: {"deferred": True} for base in BASES}
    for base in BASES:
        started = monotonic()
        try:
            logger.info("1C fleet probe %s: checking availability", base)
            vehicles, evidence = await cached.probe_current_fleet(base=base)
            previous = await cached.store.current_fleet_snapshot(base=base)
            results[base] = {
                "source": evidence.source, "form_count": evidence.expected_count,
                **_comparison(base, vehicles, previous), "elapsed_s": round(monotonic() - started, 1),
            }
        except OneCBackgroundDeferred:
            logger.info("1C fleet probe %s: deferred, no automatic retry", base)
            break
        except Exception as exc:
            # Browser exceptions can contain 1C data. Never copy text, paths or rows into the result.
            results[base] = {"error": type(exc).__name__}
        logger.info("1C fleet probe %s: %s", base, results[base])
    return results


async def probe_pick_catalogs(cached: CachedHistoryReader) -> dict:
    """Compare two complete lists with local snapshots without saving either list."""
    catalog = CatalogStore(cached.store.sessions)
    results = {
        "works": {"deferred": True, "stage": "availability"},
        "materials": {"deferred": True, "stage": "availability"},
    }
    for kind, snapshot in (("works", catalog.works), ("materials", catalog.materials)):
        stage = "read"
        try:
            read = await cached.probe_pick_catalog(kind)
            stage = "compare"
            if (read.source not in ("xlsx", "text", "grid") or type(read.expected_count) is not int
                    or not read.rows or len(read.rows) != read.expected_count):
                raise ValueError("Не подтверждён полный список подбора.")
            previous = await snapshot()
            added = missing = None
            if previous is not None:
                before = Counter((item.name, item.code, item.article) for item in previous.items)
                after = Counter(read.rows)
                added = (after - before).total()
                missing = (before - after).total()
            results[kind] = {
                "source": read.source, "count": len(read.rows), "expected_count": read.expected_count,
                "added": added, "missing": missing,
            }
        except OneCBackgroundDeferred:
            break
        except Exception as exc:
            if stage == "read":
                stage = pick_catalog_read_failure_stage(exc)
            results[kind] = {"error": type(exc).__name__, "stage": stage}
        logger.info("1C selection catalogue probe %s: %s", kind, results[kind])
    return results


async def fleet_probe_loop(
    cached: CachedHistoryReader, directory: Path, *, sleep=asyncio.sleep, pick_catalogs: bool = False,
) -> None:
    """Rename the current .waiting to .ready to request a single check in this process."""
    while True:
        try:
            directory.mkdir(exist_ok=True, parents=True)
            if pick_catalogs:
                await _serve_probe_request(cached, directory, sleep, probe_pick_catalogs, "catalogs")
            else:
                await _serve_request(cached, directory, sleep)
        except OSError as exc:
            # Never re-run a claimed read, even when writing its report failed.
            logger.info("1C fleet probe: local request file failure (%s); waiting for a new request",
                        type(exc).__name__)
            await sleep(5)


async def _serve_request(cached: CachedHistoryReader, directory: Path, sleep) -> None:
    await _serve_probe_request(cached, directory, sleep, probe_fleets, "bases")


async def _serve_probe_request(cached: CachedHistoryReader, directory: Path, sleep, probe, result_key: str) -> None:
    # A previous process's request must never run on startup. Waiting alone is not a request.
    waiting = directory / f"{os.getpid()}-{uuid4().hex}.waiting"
    ready = waiting.with_suffix(".ready")
    waiting.touch(exist_ok=False)
    try:
        while not ready.is_file():
            await sleep(2)
        ready.rename(waiting.with_suffix(".consumed"))
    finally:
        waiting.unlink(missing_ok=True)
    started = datetime.now(UTC)
    results = await probe(cached)
    report = {"started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat(), result_key: results}
    temp = waiting.with_suffix(".tmp")
    with temp.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False)
        output.flush()
        os.fsync(output.fileno())
    temp.rename(waiting.with_suffix(".result.json"))
    logger.info("1C fleet probe finished; no import, no delivery")
