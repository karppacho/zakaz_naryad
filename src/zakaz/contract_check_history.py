"""Durable snapshots and changes for complete contract checks, per 1C database."""

import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime, timezone
from functools import partial
from operator import itemgetter
from pathlib import Path
from zoneinfo import ZoneInfo

from zakaz.contract_check_rules import journal_case_comparison
from zakaz.contract_check_source import DIRECT_EXPORT_METHODS
from zakaz.domain import normalize_plate

_APPLICATION_ID = 0x43434831  # CCH1
_SCHEMA_VERSION = 1
_BASES = {"Alpha", "Beta", "Gamma"}
_MOSCOW = ZoneInfo("Europe/Moscow")
_EXPORTS = {"vehicles", "contracts"}
_SHA256 = re.compile(r"[0-9a-f]{64}")


class ContractCheckHistoryError(ValueError):
    """The snapshot or history file cannot be accepted."""


class ContractCheckHistory:
    def __init__(self, path: str | Path):
        self.path = Path(path).resolve()

    def record_run(
        self,
        result: dict,
        *,
        run_id: str,
        collected_at: datetime,
        exports: Mapping[str, Mapping],
        before_commit: Callable[[], None] | None = None,
    ) -> dict:
        """Record one complete base and return its changes as JSON-compatible data.

        Export metadata must come from the reader's completeness checks. Each of
        ``vehicles`` and ``contracts`` confirms ``base``, ``run_id``, ``as_of``,
        ``complete``, ``row_count``, ``expected_row_count``, ``captured_at`` and
        ``sha256`` for this run. Direct journal exports have no expected total;
        driver exports include one only if the directory exposes a reliable count.
        ``captured_at`` is the list's own ISO timestamp.
        Replaying the same run with the same data returns its archived changes.
        """
        base, as_of, timestamp, vehicles = _validate(result, run_id, collected_at, exports)
        result_json = _json(result)
        exports_json = _json({name: dict(export) for name, export in exports.items()})
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)

        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                # The write lock allocates the first SQLite page in memory even
                # for a fresh file. The file on disk remains empty until commit.
                if not _has_history_schema(db, empty=self.path.stat().st_size == 0):
                    _initialize_history(db)

                saved = _select_run(db, base, run_id)
                if saved is not None:
                    if (saved["collected_at"], saved["result_json"], saved["exports_json"]) != (
                        timestamp,
                        result_json,
                        exports_json,
                    ):
                        raise ContractCheckHistoryError("Run ID already has a different snapshot")
                    return json.loads(saved["changes_json"])

                previous = _select_run(db, base)
                if previous is not None and timestamp <= previous["collected_at"]:
                    raise ContractCheckHistoryError(
                        "Snapshot is older than or tied with the latest run"
                    )

                previous_run_id, previous_vehicles = None, {}
                previous_result = {}
                if previous is not None:
                    _validate_list_progress(json.loads(previous["exports_json"]), exports)
                    previous_run_id = previous["run_id"]
                    previous_result = json.loads(previous["result_json"])
                    previous_vehicles = _index_vehicles(previous_result["vehicles"])
                compare_journal = "journal" in (
                    previous_result.get("deadline_source"), result.get("deadline_source"),
                )
                if compare_journal:
                    case_key = journal_case_comparison
                    registry_key = partial(journal_case_comparison, registry=True)
                else:
                    case_key = itemgetter("fingerprint", "outcome", "division")
                    registry_key = itemgetter("registry_fingerprint", "division")
                changes = {
                    "base": base,
                    "as_of": as_of,
                    "run_id": run_id,
                    "previous_run_id": previous_run_id,
                    **_changes(
                        previous_vehicles,
                        vehicles,
                        is_open=lambda vehicle: vehicle["outcome"] != "ok",
                        comparison_key=case_key,
                    ),
                    "registry": _changes(
                        previous_vehicles,
                        vehicles,
                        is_open=lambda vehicle: bool(vehicle.get("registry_contracts")),
                        comparison_key=registry_key,
                    ),
                }
                db.execute(
                    """
                    INSERT INTO contract_check_runs
                        (base, run_id, collected_at, result_json, exports_json, changes_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (base, run_id, timestamp, result_json, exports_json, _json(changes)),
                )
                # Recheck the live pilot's day after calculation and lock waits.
                # Raising here rolls back the insert in the same transaction.
                if before_commit is not None:
                    before_commit()
            return changes
        except sqlite3.DatabaseError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_NOTADB:
                raise ContractCheckHistoryError(
                    "The path is not a contract check history database"
                ) from error
            raise

    def latest_run(self, base: str) -> dict | None:
        """Return the latest committed snapshot and changes for the base."""
        return self._get_run(base, None)

    def get_run(self, base: str, run_id: str) -> dict | None:
        """Return an archived snapshot, export metadata and changes for the run."""
        return self._get_run(base, run_id)

    def _get_run(self, base: str, run_id: str | None) -> dict | None:
        if not self.path.exists():
            return None
        try:
            with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                if not _has_history_schema(
                    db, empty=db.execute("PRAGMA page_count").fetchone()[0] == 0
                ):
                    return None
                saved = _select_run(db, base, run_id)
        except sqlite3.DatabaseError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_NOTADB:
                raise ContractCheckHistoryError(
                    "The path is not a contract check history database"
                ) from error
            raise
        if saved is None:
            return None
        return {
            "collected_at": saved["collected_at"],
            "result": json.loads(saved["result_json"]),
            "exports": json.loads(saved["exports_json"]),
            "changes": json.loads(saved["changes_json"]),
        }


def _validate(
    result: dict, run_id: str, collected_at: datetime, exports: Mapping[str, Mapping]
) -> tuple[str, str, str, dict]:
    if (
        not isinstance(result, dict)
        or result.get("complete") is not True
        or result.get("issues") != []
    ):
        raise ContractCheckHistoryError(
            "The contract check result must be complete and have no source issues"
        )
    base = result.get("base")
    if not isinstance(base, str) or base not in _BASES:
        raise ContractCheckHistoryError("Unknown 1C database")
    if not isinstance(run_id, str) or not run_id.strip() or result.get("source") != run_id:
        raise ContractCheckHistoryError("Snapshot source must match the run ID")
    if not isinstance(collected_at, datetime) or collected_at.utcoffset() is None:
        raise ContractCheckHistoryError("Collection time must include a time zone")

    as_of = collected_at.astimezone(_MOSCOW).date().isoformat()
    if result.get("as_of") != as_of:
        raise ContractCheckHistoryError("Snapshot date must match the Moscow collection date")
    if not isinstance(exports, Mapping) or set(exports) not in (_EXPORTS, _EXPORTS | {"drivers"}):
        raise ContractCheckHistoryError("Both vehicle and contract exports are required")
    for name, export in exports.items():
        if (
            not isinstance(export, Mapping)
            or export.get("base") != base
            or export.get("run_id") != run_id
            or export.get("as_of") != as_of
            or export.get("complete") is not True
        ):
            raise ContractCheckHistoryError(
                f"{name} export must be complete and match the snapshot"
            )
        actual = export.get("row_count")
        expected = export.get("expected_row_count")
        if type(actual) is not int or actual < 1:
            raise ContractCheckHistoryError(f"{name} export must have a positive row count")
        if name == "drivers":
            if (export.get("method") != "driver_directory" or result.get("deadline_source") != "journal"
                    or (expected is not None and (type(expected) is not int or expected != actual))
                    or not isinstance(export.get("source_sha256"), str)
                    or not _SHA256.fullmatch(export["source_sha256"])):
                raise ContractCheckHistoryError("Invalid driver directory metadata")
        elif export.get("method") == DIRECT_EXPORT_METHODS["contracts"]:
            if name != "contracts" or result.get("deadline_source") != "journal" or expected is not None:
                raise ContractCheckHistoryError("Invalid direct journal export metadata")
        elif type(expected) is not int or actual != expected:
            raise ContractCheckHistoryError(
                f"{name} export must match a positive expected row count"
            )
        raw_capture_time = export.get("captured_at")
        if not isinstance(raw_capture_time, str):
            raise ContractCheckHistoryError(f"{name} export must specify its capture time")
        try:
            captured_at = datetime.fromisoformat(raw_capture_time)
        except ValueError as error:
            raise ContractCheckHistoryError(
                f"{name} export must specify its capture time"
            ) from error
        if (
            captured_at.utcoffset() is None
            or captured_at > collected_at
            or captured_at.astimezone(_MOSCOW).date().isoformat() != as_of
        ):
            raise ContractCheckHistoryError(
                f"{name} export capture time is outside the snapshot date"
            )
        digest = export.get("sha256")
        if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
            raise ContractCheckHistoryError(f"{name} export must have a SHA-256 digest")

    vehicles = result.get("vehicles")
    if not isinstance(vehicles, list) or len(vehicles) != exports["vehicles"]["row_count"]:
        raise ContractCheckHistoryError("Result must cover every row of the vehicle export")
    timestamp = collected_at.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return base, as_of, timestamp, _index_vehicles(vehicles)


def _validate_list_progress(previous: dict, current: Mapping[str, Mapping]) -> None:
    for name in sorted(previous.keys() & current.keys()):
        earlier, candidate = previous[name], current[name]
        earlier_time = datetime.fromisoformat(earlier["captured_at"])
        candidate_time = datetime.fromisoformat(candidate["captured_at"])
        if candidate_time < earlier_time:
            raise ContractCheckHistoryError(
                f"{name} export is older than its latest accepted version"
            )
        if candidate_time == earlier_time and candidate["sha256"] != earlier["sha256"]:
            raise ContractCheckHistoryError(
                f"{name} export has different content for a previously accepted capture time"
            )


def _index_vehicles(vehicles: list[dict]) -> dict[str, dict]:
    indexed = {}
    for vehicle in vehicles:
        if not isinstance(vehicle, dict) or not isinstance(vehicle.get("division"), str):
            raise ContractCheckHistoryError("Every vehicle must identify its division")
        for field in ("plate", "outcome", "fingerprint"):
            value = vehicle.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ContractCheckHistoryError(f"Every vehicle must have {field}")
        registry = vehicle.get("registry_contracts", [])
        registry_fingerprint = vehicle.get("registry_fingerprint")
        if not isinstance(registry, list) or (
            registry
            and (not isinstance(registry_fingerprint, str) or not registry_fingerprint.strip())
        ):
            raise ContractCheckHistoryError(
                "Every registry case must have a list and a fingerprint"
            )
        plate = normalize_plate(vehicle["plate"])
        if not plate or plate in indexed:
            raise ContractCheckHistoryError(
                "Vehicle plates must be nonempty and unique within each base"
            )
        indexed[plate] = vehicle
    return indexed


def _changes(
    previous: dict[str, dict],
    current: dict[str, dict],
    *,
    is_open: Callable[[dict], bool],
    comparison_key: Callable[[dict], object],
) -> dict:
    old_open = {plate for plate, vehicle in previous.items() if is_open(vehicle)}
    new_open = {plate for plate, vehicle in current.items() if is_open(vehicle)}
    changed = []
    unchanged = Counter()
    for plate in sorted(old_open & new_open):
        before, after = previous[plate], current[plate]
        if comparison_key(before) != comparison_key(after):
            changed.append({"previous": before, "current": after})
        else:
            unchanged[after["division"]] += 1

    return {
        "new": [current[plate] for plate in sorted(new_open - old_open)],
        "changed": changed,
        "closed": [
            {"previous": previous[plate], "current": current.get(plate)}
            for plate in sorted(old_open - new_open)
        ],
        "unchanged_open_count": unchanged.total(),
        "unchanged_open_count_by_division": dict(unchanged),
        "open_count": len(new_open),
    }


def _json(value: dict) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def _has_history_schema(db: sqlite3.Connection, *, empty: bool) -> bool:
    application_id = db.execute("PRAGMA application_id").fetchone()[0]
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if application_id == _APPLICATION_ID and version == _SCHEMA_VERSION:
        return True
    if empty and application_id == 0 and version == 0:
        return False
    raise ContractCheckHistoryError("The path is not a supported contract check history database")


def _initialize_history(db: sqlite3.Connection) -> None:
    db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
    db.execute(f"PRAGMA user_version = {_SCHEMA_VERSION}")
    db.execute("""
        CREATE TABLE contract_check_runs (
            base TEXT NOT NULL,
            run_id TEXT NOT NULL,
            collected_at TEXT NOT NULL,
            result_json TEXT NOT NULL,
            exports_json TEXT NOT NULL,
            changes_json TEXT NOT NULL,
            PRIMARY KEY (base, run_id),
            UNIQUE (base, collected_at)
        )
    """)


def _select_run(db: sqlite3.Connection, base: str, run_id: str | None = None) -> sqlite3.Row | None:
    if run_id is None:
        return db.execute(
            "SELECT * FROM contract_check_runs WHERE base = ? ORDER BY collected_at DESC LIMIT 1",
            (base,),
        ).fetchone()
    return db.execute(
        "SELECT * FROM contract_check_runs WHERE base = ? AND run_id = ?",
        (base, run_id),
    ).fetchone()
