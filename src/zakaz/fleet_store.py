"""Local copy of complete 1C catalogue and per-vehicle reads."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import TypeAdapter
from sqlalchemy import String, and_, case, delete, func, insert, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.contract_check_source import BASES
from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import OrderCandidate, OrderChoices, validated_plate, validated_plate_query
from zakaz.one_c_worker import HistoryOrderDocument, OneCUnavailableError
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vehicle_match import revoke_dependent_order_matches
from zakaz.order_vin import document_vin_candidates, normalize_order_vin
from zakaz.service import aware, six_months_later, utcnow
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    CurrentFleetVehicleRow,
    FleetOrderRow,
    FleetVehicleRow,
    ServiceMeta,
    VehicleHistoryRow,
)
from zakaz.vehicle_catalog_match import visual_vin

if TYPE_CHECKING:
    from zakaz.one_c_search import FleetVehicle

_CANDIDATE = TypeAdapter(OrderCandidate)


def _current_fleet_key(base: str) -> str:
    if base not in BASES:
        raise ValueError("Unknown 1C base")
    return CURRENT_FLEET_CATALOGUE if base == "Alpha" else f"{CURRENT_FLEET_CATALOGUE}.{base}"
_CATALOGUE = "fleet.catalogue_at"
_LAST_DAY = "fleet.last_sync_day"
_PDF_PENDING = "fleet.pending_pdf_review_day"
_PDF_PAUSE = "fleet.pdf_pause_until"
_FIRST_DAY = "fleet.scheduled_from"
_REGISTER = "fleet.order_register_at"
REGISTER_UNINDEXED_BY_DAY = "fleet.order_register_unindexed_by_day"
_REGISTER_ATTEMPT = "fleet.order_register_attempt_at"
_REGISTER_PARTIAL = "fleet.order_register_incomplete"
_MERGED = "fleet.partial_history_at."
_SNAPSHOT_CHECKED = "_cache_composition_checked_at"
_VIN_CHECKED = "_vin_observed_at"
_PDF_FREE_RESERVE = 64 * 1024 * 1024


def unindexed_in_period(raw: str | None, register_at: datetime | None, since: date, through: date) -> int | None:
    """Count inclusive document dates, only for the matching complete register (None = unknown)."""
    if (not isinstance(raw, str) or not isinstance(register_at, datetime) or register_at.utcoffset() is None
            or type(since) is not date or type(through) is not date or since > through):
        return None

    def unique_keys(pairs):
        values = dict(pairs)
        if len(values) != len(pairs):
            raise ValueError("Duplicate register counter key")
        return values

    try:
        data = json.loads(raw, object_pairs_hook=unique_keys)
        if (not isinstance(data, dict) or set(data) != {"version", "register_at", "total", "days"}
                or type(data["version"]) is not int or data["version"] != 1
                or data["register_at"] != register_at.astimezone(UTC).isoformat()
                or type(data["total"]) is not int or not isinstance(data["days"], dict)):
            return None
        total = count = 0
        for key, value in data["days"].items():
            day = date.fromisoformat(key)
            if day.isoformat() != key or type(value) is not int or value <= 0:
                return None
            total += value
            if since <= day <= through:
                count += value
        return count if total == data["total"] else None
    except (ValueError, OverflowError, RecursionError):
        return None


class PdfStorageUnavailable(OneCUnavailableError):
    """Background PDF downloads are waiting for free space on the local database volume."""


def _upsert(session: AsyncSession, table):
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return pg_insert(table)
    if dialect == "sqlite":
        return sqlite_insert(table)
    raise ValueError(f"Unsupported fleet cache database: {dialect}")


def _summary(order: OrderCandidate) -> str:
    # VIN has its own column. Keep the identity of previously indexed summaries byte-for-byte.
    return _CANDIDATE.dump_json(order, exclude={"vin"}).decode("utf-8")


def _order_key(plate, number, date):
    return (FleetOrderRow.plate == plate, FleetOrderRow.number == number, FleetOrderRow.order_date == date)


def _identity(order: OrderCandidate):
    return (*_order_key(order.plate, order.number, order.date), FleetOrderRow.summary == _summary(order))


def _same_order(order: OrderCandidate):
    identity = _identity(order)
    vin = normalize_order_vin(order.vin)
    return (*identity, FleetOrderRow.vin_conflict.is_(False),
            or_(FleetOrderRow.vin.is_(None), FleetOrderRow.vin == vin)) if vin else identity


def _vin_state(current, conflict, candidates):
    values = set(candidates)
    if known := normalize_order_vin(current):
        values.add(known)
    if conflict or len(values) > 1:
        return {"vin": None, "vin_conflict": True}
    return {"vin": next(iter(values), None), "vin_conflict": False}


def _document_is_newer(checked, document_at, vin_at):
    return (document_at is not None and aware(document_at) > checked) or (
        vin_at is not None and datetime.fromisoformat(vin_at) > checked
    )


async def _legacy_vins(session, key, summary):
    from zakaz.order_vin_sync import cached_document_vins

    cached = (await session.execute(select(FleetOrderRow.snapshot, FleetOrderRow.pdf)
                                    .where(*_order_key(*key)))).one()
    if cached.snapshot is None and cached.pdf is None:
        return set()
    try:
        return await asyncio.to_thread(cached_document_vins, key, summary, cached.snapshot, cached.pdf)
    except ValueError:
        return None  # A damaged legacy document must not be served as evidence for a new VIN.


async def _document_state(session, order, checked, candidates):
    # Register writers lock the plate before its orders. XLS and backfill writers lock the order.
    await lock_sqlite_writer(session)
    watermark = await session.scalar(select(VehicleHistoryRow.checked_at)
                                     .where(VehicleHistoryRow.plate == order.plate).with_for_update())
    partial = await session.get(ServiceMeta, _MERGED + order.plate)
    if partial:
        partial_at = datetime.fromisoformat(partial.value)
        watermark = max(aware(watermark), partial_at) if watermark else partial_at
    row = (await session.execute(select(FleetOrderRow.snapshot, FleetOrderRow.document_at, FleetOrderRow.vin,
                                        FleetOrderRow.vin_conflict, FleetOrderRow.pdf.is_not(None).label("has_pdf"))
                                 .where(*_identity(order)).with_for_update())).one_or_none()
    if row is None or _document_is_newer(checked, row.document_at, (row.snapshot or {}).get(_VIN_CHECKED)):
        return None
    if register_vin := normalize_order_vin(order.vin):
        candidates.add(register_vin)
    if watermark and aware(watermark) > checked and candidates and (
        row.vin_conflict or (row.vin and candidates != {row.vin})
    ):
        return None
    invalid_cache = False
    if not row.vin and not row.vin_conflict and (row.has_pdf or row.snapshot):
        legacy = await _legacy_vins(session, (order.plate, order.number, order.date), _summary(order))
        invalid_cache = legacy is None
        candidates.update(legacy or ())
    update_vin = _vin_state(row.vin, row.vin_conflict, candidates)
    if update_vin["vin_conflict"]:
        update_vin.update(vehicle_code=None, vehicle_match_evidence=None)
    return row, update_vin, invalid_cache


async def _clear_reclaimed_bytes(session: AsyncSession) -> None:
    # The local SQLite build otherwise leaves deleted BLOB bytes in its free pages.
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(text("PRAGMA secure_delete=ON"))


async def _reconcile_orders(session, incoming, previous, removed, checked):
    """Keep a known VIN across register refreshes and invalidate a changed document's cache."""
    table = FleetOrderRow.__table__
    keys = (table.c.plate, table.c.number, table.c.order_date)
    changes, invalid_cache = [], []
    for key, order in incoming.items():
        summary, vin = _summary(order), normalize_order_vin(order.vin)
        old = previous.get(key)
        if old is not None and old.summary == summary and (not vin or old.vin == vin or old.vin_conflict):
            continue
        if old is not None and _document_is_newer(checked, old.document_at, old.vin_at):
            continue
        state = _vin_state(old.vin if old else None, old.vin_conflict if old else False, {vin} if vin else set())
        if old is not None and old.document_at and not old.vin and not old.vin_conflict:
            legacy = await _legacy_vins(session, key, old.summary)
            if legacy is None:
                invalid_cache.append(key)
            else:
                state = _vin_state(vin, False, legacy)
        plate, number, day = key
        changes.append({"plate": plate, "number": number, "order_date": day, "summary": summary, **state})
    if removed or changes:
        await _clear_reclaimed_bytes(session)
    for offset in range(0, len(removed), 250):
        await session.execute(delete(table).where(tuple_(*keys).in_(removed[offset:offset + 250])))
    for offset in range(0, len(invalid_cache), 250):
        await session.execute(update(table).where(tuple_(*keys).in_(invalid_cache[offset:offset + 250]))
                              .values(snapshot=None, pdf=None, document_at=None, expires_at=None))
    if changes:
        stmt = _upsert(session, table)
        conflict = or_(table.c.vin_conflict, stmt.excluded.vin_conflict, and_(
            table.c.vin.is_not(None), stmt.excluded.vin.is_not(None), table.c.vin != stmt.excluded.vin,
        ))
        stale = or_(table.c.summary != stmt.excluded.summary, and_(~table.c.vin_conflict, conflict))
        cache = {name: case((stale, None), else_=table.c[name])
                 for name in ("snapshot", "pdf", "document_at", "expires_at")}
        await session.execute(stmt.on_conflict_do_update(index_elements=keys, set_={
            **cache, "summary": stmt.excluded.summary, "vin_conflict": conflict,
            "vin": case((conflict, None), else_=func.coalesce(stmt.excluded.vin, table.c.vin)),
            "vehicle_code": case((conflict, None), else_=table.c.vehicle_code),
            "vehicle_match_evidence": case((conflict, None), else_=table.c.vehicle_match_evidence),
        }), changes)
        await revoke_dependent_order_matches(session, [(r["plate"], r["number"], r["order_date"]) for r in changes
                                                       if r["vin_conflict"]])


async def read_current_fleet_snapshot(session: AsyncSession, *, base: str) -> dict | None:
    key = _current_fleet_key(base)
    if base == "Alpha":
        table = CurrentFleetVehicleRow.__table__
        query = select(table, ServiceMeta.value.label("captured_at")).join(
            ServiceMeta, ServiceMeta.key == key,
        ).order_by(table.c.code)
        rows = [dict(row) for row in (await session.execute(query)).mappings()]
        if not rows:
            return None
        captured_at = rows[0]["captured_at"]
        vin_meta = await session.get(ServiceMeta, f"{key}.vins")
        payload = json.loads(vin_meta.value) if vin_meta else {}
        if payload.get("captured_at") != captured_at:
            payload = {}
        vins = payload.get("vins", {})
        checks = payload.get("vin_checks", {})
        for row in rows:
            del row["captured_at"]
            row["vin"] = vins.get(row["code"])
            if row["vin"] is None and (check := checks.get(row["code"])):
                for field in ("vin_visual", "vin_issue", "vin_tail_hint"):
                    if field in check:
                        row[field] = check[field]
    else:
        result = await session.execute(select(ServiceMeta.key, ServiceMeta.value)
                                       .where(ServiceMeta.key.in_((key, f"{key}.rows"))))
        meta = dict(result.all())
        if key not in meta or f"{key}.rows" not in meta:
            return None
        captured_at, rows = meta[key], json.loads(meta[f"{key}.rows"])
        for row in rows:
            row.setdefault("vin", None)
    return {"base": base, "captured_at": captured_at, "vehicles": rows}


def prepare_current_fleet(vehicles: tuple[FleetVehicle, ...], *, base: str) -> tuple[list[dict], dict]:
    if not vehicles:
        raise ValueError("Current vehicle directory is empty")
    rows = []
    vins = {}
    codes = set()
    for vehicle in vehicles:
        code = "".join(vehicle.code.split())
        plate = validated_plate(vehicle.registration)
        raw = vehicle.registration_certificate
        if (not code or len(code) > 100 or code in codes or raw is None):
            raise ValueError("Incomplete or ambiguous current vehicle directory")
        certificate = "".join(raw.split())
        # Some cards have no usable STS, but their plates still count toward ambiguity.
        rows.append({"code": code, "registration": vehicle.registration, "model": vehicle.model,
                     "plate": plate, "registration_certificate":
                     certificate if re.fullmatch(r"[0-9]{10}", certificate) else None})
        # A blank, visible VIN cell is different from a missing/virtualized column.
        vin = normalize_order_vin(vehicle.vin)
        vins[code] = vin if vin else "" if isinstance(vehicle.vin, str) and not vehicle.vin.strip() else None
        # A comparison key is not a VIN supplied by 1C. Never put it in the strict map.
        if vins[code] is None and isinstance(vehicle.vin, str):
            if candidate := visual_vin(vehicle.vin):
                rows[-1]["vin_visual"] = candidate
            else:
                rows[-1]["vin_issue"] = "invalid_length" if len(vehicle.vin.strip()) != 17 else "invalid_value"
                # A rejected value can rule out a competing tracker, never confirm one.
                if tail := re.search(r"[0-9]{6}$", vehicle.vin.strip()):
                    rows[-1]["vin_tail_hint"] = tail.group()
        if base != "Alpha":
            rows[-1]["vin"] = vins[code]
        codes.add(code)
    if not any(row["plate"] and row["registration_certificate"] for row in rows):
        raise ValueError("No complete plate and STS in the current vehicle directory")
    return rows, vins


class HistoryStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]):
        self.sessions = sessions

    async def replace_fleet(self, vehicles: tuple[FleetVehicle, ...]) -> None:
        rows = []
        codes = set()
        for vehicle in vehicles:
            if not vehicle.code.strip() or len(vehicle.code) > 100 or vehicle.code in codes:
                raise ValueError("Incomplete or ambiguous 1C vehicle catalogue")
            codes.add(vehicle.code)
            rows.append({"code": vehicle.code, "registration": vehicle.registration, "model": vehicle.model,
                         "plate": validated_plate(vehicle.registration)})
        async with self.sessions.begin() as session:
            # Serialize whole-catalogue replacements through the marker in the same transaction.
            marker = _upsert(session, ServiceMeta).values(key=_CATALOGUE, value=utcnow().isoformat())
            await session.execute(marker.on_conflict_do_update(
                index_elements=[ServiceMeta.key], set_={"value": marker.excluded.value},
            ))
            await session.execute(delete(FleetVehicleRow))
            if rows:
                await session.execute(insert(FleetVehicleRow.__table__), rows)

    async def replace_current_fleet(self, vehicles: tuple[FleetVehicle, ...], *, started_at: datetime,
                                    base: str = "Alpha") -> None:
        marker_key = _current_fleet_key(base)
        if started_at.utcoffset() is None:
            raise ValueError("Current vehicle directory needs a capture time with timezone")
        rows, vins = prepare_current_fleet(vehicles, base=base)
        async with self.sessions.begin() as session:
            marker = _upsert(session, ServiceMeta).values(
                key=marker_key, value=started_at.astimezone(UTC).isoformat(),
            )
            updated = await session.execute(marker.on_conflict_do_update(
                index_elements=[ServiceMeta.key], set_={"value": marker.excluded.value},
                where=ServiceMeta.value < marker.excluded.value,
            ).returning(ServiceMeta.key))
            if updated.scalar_one_or_none() is not None:
                if base == "Alpha":
                    checks = {}
                    for row in rows:
                        check = {k: row.pop(k) for k in ("vin_visual", "vin_issue", "vin_tail_hint") if k in row}
                        if check:
                            checks[row["code"]] = check
                    await session.execute(delete(CurrentFleetVehicleRow))
                    await session.execute(insert(CurrentFleetVehicleRow.__table__), rows)
                    # Preserve the existing order lookup table. A timestamp binds the
                    # VIN map to this exact inventory, even across a client rollback.
                    payload = {"captured_at": started_at.astimezone(UTC).isoformat(),
                               "vins": vins, "vin_checks": checks}
                    key = f"{marker_key}.vins"
                else:
                    payload = rows
                    key = f"{marker_key}.rows"
                snapshot = _upsert(session, ServiceMeta).values(key=key, value=json.dumps(payload, ensure_ascii=False))
                await session.execute(snapshot.on_conflict_do_update(
                    index_elements=[ServiceMeta.key], set_={"value": snapshot.excluded.value},
                ))

    async def current_fleet_time(self, *, base: str = "Alpha") -> datetime | None:
        async with self.sessions() as session:
            meta = await session.get(ServiceMeta, _current_fleet_key(base))
            return datetime.fromisoformat(meta.value) if meta else None

    async def current_fleet_snapshot(self, *, base: str) -> dict | None:
        async with self.sessions() as session:
            return await read_current_fleet_snapshot(session, base=base)

    async def current_fleet_plates(self) -> tuple[str, ...]:
        async with self.sessions() as session:
            return tuple(await session.scalars(
                select(CurrentFleetVehicleRow.plate).distinct()
                .join(ServiceMeta, ServiceMeta.key == CURRENT_FLEET_CATALOGUE)
                .where(CurrentFleetVehicleRow.plate.is_not(None))
            ))

    async def fleet_coverage(self, *, base: str, last_complete: bool = False) -> dict | None:
        _current_fleet_key(base)
        key = f"fleet.coverage.complete.{base}" if last_complete else f"fleet.coverage.latest.{base}"
        async with self.sessions() as session:
            meta = await session.get(ServiceMeta, key)
            return json.loads(meta.value) if meta else None

    async def save_fleet_coverage(self, reports: list[dict], stamps: dict[str, str | None]) -> bool:
        """Publish a single consistent set only if the underlying 1C data still matches."""
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            expected = {_current_fleet_key(base): stamp for base, stamp in stamps.items() if stamp}
            actual = dict((await session.execute(
                select(ServiceMeta.key, ServiceMeta.value)
                .where(ServiceMeta.key.in_([_current_fleet_key(base) for base in BASES]))
                .order_by(ServiceMeta.key).with_for_update()
            )).all())
            if expected != actual:
                return False
            for report in reports:
                base = report["base"]
                _current_fleet_key(base)
                payload = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
                for kind in (("latest", "complete") if report["status"] == "complete" else ("latest",)):
                    record = _upsert(session, ServiceMeta).values(key=f"fleet.coverage.{kind}.{base}", value=payload)
                    await session.execute(record.on_conflict_do_update(
                        index_elements=[ServiceMeta.key], set_={"value": record.excluded.value},
                    ))
        return True

    async def current_vehicle_certificates(self, plate: str) -> tuple[str | None, ...] | None:
        if validated_plate(plate) != plate:
            raise ValueError("Invalid complete plate")
        async with self.sessions() as session:
            if await session.get(ServiceMeta, CURRENT_FLEET_CATALOGUE) is None:
                return None
            return tuple(await session.scalars(
                select(CurrentFleetVehicleRow.registration_certificate)
                .where(CurrentFleetVehicleRow.plate == plate).limit(2)
            ))

    async def search_plates(self, query: str) -> tuple[str, ...] | None:
        matches, complete = await self.search_plates_with_coverage(query)
        return matches if complete else None

    async def search_plates_with_coverage(self, query: str) -> tuple[tuple[str, ...], bool]:
        fragment = validated_plate_query(query)
        if fragment is None:
            raise ValueError("Invalid plate query")
        pattern = ("_" if fragment[0].isdigit() else "") + fragment + "%"
        def lookup(plate):
            match = plate == fragment if validated_plate(fragment) else plate.like(pattern)
            return select(plate).where(match)

        async with self.sessions() as session:
            current = lookup(CurrentFleetVehicleRow.plate).join(
                ServiceMeta, ServiceMeta.key == CURRENT_FLEET_CATALOGUE,
            )
            matches = current.union(lookup(FleetOrderRow.plate)).order_by("plate")
            flags = set(await session.scalars(select(ServiceMeta.key).where(
                ServiceMeta.key.in_((_REGISTER, _REGISTER_PARTIAL, CURRENT_FLEET_CATALOGUE)),
            )))
            complete = CURRENT_FLEET_CATALOGUE in flags and _REGISTER in flags and _REGISTER_PARTIAL not in flags
            return tuple(await session.scalars(matches)), complete

    async def save_history(self, plate: str, orders: tuple[OrderCandidate, ...], *,
                           started_at: datetime | None = None, preserve_missing: bool = False) -> None:
        if validated_plate(plate) != plate or not OrderChoices(orders, True).complete_for(plate):
            raise ValueError("Unconfirmed vehicle history")
        incoming = {}
        for order in orders:
            if order.plate != plate or not order.number or len(order.number) > 40:
                raise ValueError("Invalid order identity")
            order.sort_key()  # A malformed date must never replace the previous complete listing.
            incoming[plate, order.number, order.date] = order
        checked = aware(started_at or utcnow())
        async with self.sessions.begin() as session:
            await lock_sqlite_writer(session)
            old_stamp = await session.scalar(select(VehicleHistoryRow.checked_at)
                                             .where(VehicleHistoryRow.plate == plate).with_for_update())
            partial = await session.get(ServiceMeta, _MERGED + plate)
            if partial and datetime.fromisoformat(partial.value) > checked:
                return
            header = _upsert(session, VehicleHistoryRow).values(plate=plate, checked_at=checked)
            saved = await session.execute(header.on_conflict_do_update(
                index_elements=[VehicleHistoryRow.plate], set_={"checked_at": checked},
                where=VehicleHistoryRow.checked_at <= checked,
            ))
            if not saved.rowcount:
                return
            rows = await session.execute(select(FleetOrderRow.number, FleetOrderRow.order_date,
                                                FleetOrderRow.summary, FleetOrderRow.vin,
                                                FleetOrderRow.vin_conflict, FleetOrderRow.document_at,
                                                FleetOrderRow.snapshot[_VIN_CHECKED].as_string().label("vin_at"))
                                         .where(FleetOrderRow.plate == plate)
                                         .order_by(FleetOrderRow.number, FleetOrderRow.order_date).with_for_update())
            previous = {(plate, row.number, row.order_date): row for row in rows}
            keep = previous.keys() - incoming.keys() if preserve_missing else set()
            if keep:
                await self._keep_partial_stamp(session, plate, old_stamp, checked)
            elif partial:
                await session.delete(partial)
            await _reconcile_orders(session, incoming, previous, list(previous.keys() - incoming.keys() - keep), checked)

    @staticmethod
    async def _keep_partial_stamp(session, plate: str, previous: datetime, write: datetime) -> None:
        # Expose the last complete verification to the user, and retain a separate
        # CAS watermark so an older in-flight job cannot overwrite the additions.
        await session.execute(update(VehicleHistoryRow).where(VehicleHistoryRow.plate == plate)
                              .values(checked_at=previous))
        marker = _upsert(session, ServiceMeta).values(key=_MERGED + plate, value=write.astimezone(UTC).isoformat())
        await session.execute(marker.on_conflict_do_update(index_elements=[ServiceMeta.key],
                                                          set_={"value": marker.excluded.value}))

    async def history(self, plate: str) -> tuple[OrderCandidate, ...] | None:
        result = await self.history_with_time(plate)
        return result[0] if result is not None else None

    async def orders_by_number(self, plate: str, number: str) -> tuple[OrderCandidate, ...]:
        async with self.sessions() as session:
            rows = await session.execute(select(FleetOrderRow.summary, FleetOrderRow.vin).where(
                FleetOrderRow.plate == plate, FleetOrderRow.number == number,
            ))
            try:
                return tuple(replace(_CANDIDATE.validate_json(summary), vin=vin) for summary, vin in rows)
            except ValueError:
                return ()

    async def history_with_time(self, plate: str) -> tuple[tuple[OrderCandidate, ...], datetime] | None:
        async with self.sessions() as session:
            rows = (await session.execute(select(VehicleHistoryRow.checked_at, FleetOrderRow.summary, FleetOrderRow.vin)
                                          .outerjoin(FleetOrderRow, VehicleHistoryRow.plate == FleetOrderRow.plate)
                                          .where(VehicleHistoryRow.plate == plate))).all()
            if not rows:
                return None
            orders = (replace(_CANDIDATE.validate_json(summary), vin=vin)
                      for _, summary, vin in rows if summary is not None)
            return tuple(sorted(orders, key=OrderCandidate.sort_key, reverse=True)), aware(rows[0][0])

    async def indexed_plates(self) -> tuple[str, ...]:
        async with self.sessions() as session:
            return tuple(await session.scalars(select(VehicleHistoryRow.plate)))

    async def register_time(self, *, require_complete: bool = False) -> datetime | None:
        async with self.sessions() as session:
            if require_complete and await session.get(ServiceMeta, _REGISTER_PARTIAL):
                return None
            meta = await session.get(ServiceMeta, _REGISTER)
            return datetime.fromisoformat(meta.value) if meta else None

    async def missing_register_plates(self, orders: tuple[OrderCandidate, ...], *, started_at: datetime):
        seen = {(o.plate, o.number, o.date) for o in orders}
        async with self.sessions() as session:
            rows = await session.execute(select(FleetOrderRow.plate, FleetOrderRow.number, FleetOrderRow.order_date)
                                         .join(VehicleHistoryRow, VehicleHistoryRow.plate == FleetOrderRow.plate)
                                         .where(VehicleHistoryRow.checked_at <= aware(started_at)))
            result: dict[str, set[tuple[str, str, str]]] = {}
            for plate, number, day in rows:
                if (plate, number, day) not in seen:
                    result.setdefault(plate, set()).add((plate, number, day))
            return result

    async def save_register(self, orders: tuple[OrderCandidate, ...], fleet_plates: Iterable[str], *,
                            started_at: datetime, confirmed_missing: frozenset[tuple[str, str, str]] = frozenset(),
                            consistent: bool = True, mixed_plates: frozenset[str] = frozenset(),
                            unindexed_by_day: dict[date, int] | None = None) -> bool:
        """Replace only from a proven complete register; newer individual reads win."""
        checked = aware(started_at).astimezone(UTC)
        coverage = None
        if unindexed_by_day is not None:
            if any(type(day) is not date or type(count) is not int or count <= 0
                   for day, count in unindexed_by_day.items()):
                raise ValueError("Invalid daily register counts")
            coverage = json.dumps({
                "version": 1, "register_at": checked.isoformat(), "total": sum(unindexed_by_day.values()),
                "days": {day.isoformat(): count for day, count in unindexed_by_day.items()},
            }, sort_keys=True)
        plates = set(fleet_plates)
        groups = {}
        incoming = {}
        for order in orders:
            if not order.number or len(order.number) > 40:
                raise ValueError("Invalid order identity")
            order.sort_key()
            groups.setdefault(order.plate, []).append(order)
            incoming[order.plate, order.number, order.date] = order
        plates.update(groups)
        if (any(not plate or validated_plate(plate) != plate for plate in plates)
                or any(not OrderChoices(tuple(rows), True).complete_for(plate) for plate, rows in groups.items())):
            raise ValueError("Unconfirmed order register")
        # A first full register can cover many pre-migration PDFs. Verify them before the bulk
        # writer lock; the transaction below still rechecks current rows and newly arrived evidence.
        if vin_keys := [key for key, order in incoming.items() if normalize_order_vin(order.vin)]:
            from zakaz.order_vin_sync import backfill_cached_order_vins

            await backfill_cached_order_vins(self, keys=vin_keys)
        async with self.sessions.begin() as session:
            marker = _upsert(session, ServiceMeta).values(key=_REGISTER_ATTEMPT, value=checked.isoformat())
            accepted = await session.execute(marker.on_conflict_do_update(
                index_elements=[ServiceMeta.key], set_={"value": marker.excluded.value},
                where=ServiceMeta.value <= marker.excluded.value,
            ))
            if not accepted.rowcount:
                return False
            previous_success = await session.get(ServiceMeta, _REGISTER)
            if previous_success and datetime.fromisoformat(previous_success.value) > checked:
                return False
            old_stamps = dict((await session.execute(select(VehicleHistoryRow.plate, VehicleHistoryRow.checked_at)
                                                    .order_by(VehicleHistoryRow.plate).with_for_update())).all())
            partials = {key[len(_MERGED):]: datetime.fromisoformat(stamp) for key, stamp in
                        (await session.execute(select(ServiceMeta.key, ServiceMeta.value)
                                               .where(ServiceMeta.key.startswith(_MERGED, autoescape=True)))).all()}
            plates.update(old_stamps)
            plates.difference_update(plate for plate, stamp in partials.items() if stamp > checked)
            ordered = sorted(plates)
            writable = set()
            for offset in range(0, len(ordered), 250):
                header = _upsert(session, VehicleHistoryRow).values(
                    [{"plate": plate, "checked_at": checked} for plate in ordered[offset:offset + 250]])
                saved = await session.scalars(header.on_conflict_do_update(
                    index_elements=[VehicleHistoryRow.plate], set_={"checked_at": checked},
                    where=VehicleHistoryRow.checked_at <= checked,
                ).returning(VehicleHistoryRow.plate))
                writable.update(saved)
            current = await session.execute(select(FleetOrderRow.plate, FleetOrderRow.number,
                                                   FleetOrderRow.order_date, FleetOrderRow.summary, FleetOrderRow.vin,
                                                   FleetOrderRow.vin_conflict, FleetOrderRow.document_at,
                                                   FleetOrderRow.snapshot[_VIN_CHECKED].as_string().label("vin_at"))
                                            .order_by(FleetOrderRow.plate, FleetOrderRow.number, FleetOrderRow.order_date)
                                            .with_for_update())
            previous = {(row.plate, row.number, row.order_date): row for row in current if row.plate in writable}
            keep = previous.keys() - incoming.keys() - confirmed_missing
            mixed = {plate for plate, _, _ in keep} | (mixed_plates & writable & old_stamps.keys())
            for plate in mixed:
                await self._keep_partial_stamp(session, plate, old_stamps[plate], checked)
            cleared = sorted((_MERGED + p) for p in writable.intersection(partials) - mixed)
            for offset in range(0, len(cleared), 250):
                await session.execute(delete(ServiceMeta).where(ServiceMeta.key.in_(cleared[offset:offset + 250])))
            await _reconcile_orders(session, {key: value for key, value in incoming.items() if key[0] in writable},
                                    previous, list(previous.keys() - incoming.keys() - keep), checked)
            if mixed or not consistent:
                flag = _upsert(session, ServiceMeta).values(key=_REGISTER_PARTIAL, value=checked.isoformat())
                await session.execute(flag.on_conflict_do_update(index_elements=[ServiceMeta.key],
                                                                set_={"value": flag.excluded.value}))
                return False
            await session.execute(delete(ServiceMeta).where(ServiceMeta.key == _REGISTER_PARTIAL))
            verified = _upsert(session, ServiceMeta).values(key=_REGISTER, value=checked.isoformat())
            await session.execute(verified.on_conflict_do_update(index_elements=[ServiceMeta.key],
                                                                 set_={"value": verified.excluded.value}))
            if coverage is None:
                # Legacy readers may already have discarded the rows. Absence is not a recorded zero.
                await session.execute(delete(ServiceMeta).where(ServiceMeta.key == REGISTER_UNINDEXED_BY_DAY))
            else:
                counts = _upsert(session, ServiceMeta).values(key=REGISTER_UNINDEXED_BY_DAY, value=coverage)
                await session.execute(counts.on_conflict_do_update(index_elements=[ServiceMeta.key],
                                                                   set_={"value": counts.excluded.value}))
            return True

    async def require_pdf_space(self, size: int = 0) -> None:
        async with self.sessions() as session:
            url = session.get_bind().url
        if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
            return
        # Keep headroom for SQLite transactions and the next browser printout.
        free = (await asyncio.to_thread(shutil.disk_usage, Path(url.database).resolve().parent)).free
        if free < _PDF_FREE_RESERVE + 2 * size:
            raise PdfStorageUnavailable("Автоматическая загрузка PDF ожидает свободного места на диске базы.")

    async def prefetch_rows(self, *, since: date | None = None,
                            through: date | None = None) -> list[tuple[OrderCandidate, datetime | None]]:
        """Fetch only order summaries and current file timestamps, including cache misses."""
        query = select(FleetOrderRow.summary, FleetOrderRow.vin, FleetOrderRow.expires_at, FleetOrderRow.document_at)
        if since is not None or through is not None:
            # The native register uses DD.MM.YYYY with optional time. Older imports can
            # have a single-digit day or month; check that small subset in Python.
            raw = FleetOrderRow.order_date
            iso = (func.substr(raw, 7, 4, type_=String) + func.substr(raw, 4, 2, type_=String)
                   + func.substr(raw, 1, 2, type_=String))
            query = query.where(or_(~raw.like("__.__.____%"), iso.between(
                (since or date.min).isoformat().replace("-", ""), (through or date.max).isoformat().replace("-", ""),
            )))
        async with self.sessions() as session:
            rows = await session.execute(query)
            now = utcnow()
            result = []
            for summary, vin, expiry, stamp in rows:
                order = replace(_CANDIDATE.validate_json(summary), vin=vin)
                if since is not None or through is not None:
                    try:
                        day = order.sort_key()[0].date()
                    except ValueError:
                        continue
                    if (since and day < since) or (through and day > through):
                        continue
                result.append((order, aware(stamp) if stamp and expiry and aware(expiry) > now else None))
            return result

    async def history_time(self, plate: str) -> datetime | None:
        async with self.sessions() as session:
            stamp = await session.scalar(select(VehicleHistoryRow.checked_at).where(VehicleHistoryRow.plate == plate))
            return aware(stamp) if stamp else None

    async def save_document(self, order: OrderCandidate, document: HistoryOrderDocument, *,
                            started_at: datetime | None = None) -> bool:
        checked = aware(started_at or utcnow())
        if not document.pdf or not order.matches_snapshot(document.snapshot):
            return False
        try:
            verified_text = await asyncio.to_thread(_verify_pdf, document.pdf, order)
        except ValueError:
            return False
        candidates = document_vin_candidates(document.snapshot, verified_text)
        snapshot = document.snapshot.model_dump(mode="json")
        snapshot["_vin_pdf_checked_at"] = checked.isoformat()
        async with self.sessions.begin() as session:
            state = await _document_state(session, order, checked, candidates)
            if state is None:
                return False
            _, vin_update, _ = state
            await _clear_reclaimed_bytes(session)
            result = await session.execute(update(FleetOrderRow).where(*_identity(order))
                                           .values(snapshot=snapshot, pdf=document.pdf, document_at=checked,
                                                   expires_at=six_months_later(checked), **vin_update))
            if result.rowcount and vin_update["vin_conflict"]:
                await revoke_dependent_order_matches(session, [(order.plate, order.number, order.date)])
            return bool(result.rowcount)

    async def save_snapshot(self, order: OrderCandidate, snapshot: OneCSnapshot, *, started_at: datetime) -> None:
        """A complete live composition can invalidate a cached printout even when printing fails."""
        if not order.matches_snapshot(snapshot) or not snapshot.source_identity_verified:
            return
        partial = {issue.partition(".")[0] for issue in snapshot.issues
                   if issue.endswith((".truncated", ".row_count_unverified", ".row_count_mismatch"))}
        candidates = document_vin_candidates(snapshot)
        checked = aware(started_at)
        current = _identity(order)
        async with self.sessions.begin() as session:
            state = await _document_state(session, order, checked, candidates)
            if state is None:
                return
            row, vin_update, invalid_cache = state
            if invalid_cache or (vin_update["vin_conflict"] and not row.vin_conflict):
                await _clear_reclaimed_bytes(session)
                await session.execute(update(FleetOrderRow).where(*current).values(
                    snapshot=snapshot.model_dump(mode="json"), pdf=None, expires_at=None,
                    document_at=checked, **vin_update,
                ))
                if vin_update["vin_conflict"]:
                    await revoke_dependent_order_matches(session, [(order.plate, order.number, order.date)])
                return
            if vin_update["vin"] != row.vin:
                # Keep the physical print/composition timestamp when only the vehicle was read.
                observed = ({"snapshot": {**row.snapshot, _VIN_CHECKED: checked.isoformat()}} if row.snapshot
                            else {"document_at": checked})
                await session.execute(update(FleetOrderRow).where(*current).values(**observed, **vin_update))
            if not snapshot.source_row_counts_verified and not partial:
                return
            if partial:
                # A missing table cannot replace a saved full composition. A different
                # independently complete table does still prove the old printout is stale.
                if row.has_pdf and row.snapshot:
                    old = OneCSnapshot.model_validate(row.snapshot)
                    differs = any(name not in partial and getattr(old, name) != getattr(snapshot, name)
                                  for name in ("works", "materials"))
                    if differs or (snapshot.mileage is not None and old.mileage != snapshot.mileage):
                        await _clear_reclaimed_bytes(session)
                        retained = dict(row.snapshot)
                        retained.setdefault(_SNAPSHOT_CHECKED, aware(row.document_at).isoformat())
                        await session.execute(update(FleetOrderRow).where(*current,
                            FleetOrderRow.document_at == row.document_at,
                        ).values(snapshot=retained, document_at=checked, pdf=None, expires_at=None))
                return
            if row.has_pdf and row.snapshot:
                old = OneCSnapshot.model_validate(row.snapshot)
                if (old.document, old.plate, old.mileage, old.works, old.materials) == (
                    snapshot.document, snapshot.plate, snapshot.mileage, snapshot.works, snapshot.materials
                ):
                    return  # Reading the composition never extends the life of the previous file.
            await _clear_reclaimed_bytes(session)
            await session.execute(update(FleetOrderRow).where(*current,
                or_(FleetOrderRow.document_at.is_(None), FleetOrderRow.document_at <= checked),
            ).values(snapshot=snapshot.model_dump(mode="json"), pdf=None, expires_at=None, document_at=checked))

    async def document(self, order: OrderCandidate) -> HistoryOrderDocument | None:
        async with self.sessions() as session:
            row = (await session.execute(select(FleetOrderRow.snapshot, FleetOrderRow.pdf, FleetOrderRow.document_at).where(
                *_same_order(order), FleetOrderRow.expires_at > utcnow(),
            ))).one_or_none()
            if row is None:
                return None
            snapshot = OneCSnapshot.model_validate(row.snapshot)
            if not order.matches_snapshot(snapshot):
                return None
            return HistoryOrderDocument(snapshot=snapshot, pdf=row.pdf, checked_at=aware(row.document_at))

    async def snapshot(self, order: OrderCandidate) -> tuple[OneCSnapshot, datetime] | None:
        """The last checked composition remains available after the file retention period."""
        async with self.sessions() as session:
            row = (await session.execute(select(FleetOrderRow.snapshot, FleetOrderRow.document_at)
                                         .where(*_same_order(order)))).one_or_none()
            if row is None or row.snapshot is None or row.document_at is None:
                return None
            snapshot = OneCSnapshot.model_validate(row.snapshot)
            original = row.snapshot.get(_SNAPSHOT_CHECKED)
            checked = datetime.fromisoformat(original) if original else aware(row.document_at)
            return (snapshot, checked) if order.matches_snapshot(snapshot) else None

    async def document_time(self, order: OrderCandidate) -> datetime | None:
        async with self.sessions() as session:
            stamp = await session.scalar(select(FleetOrderRow.document_at).where(
                *_same_order(order), FleetOrderRow.expires_at > utcnow(),
            ))
            return aware(stamp) if stamp else None

    async def document_times(self, plate: str) -> dict[tuple[str, str], datetime]:
        async with self.sessions() as session:
            rows = await session.execute(select(FleetOrderRow.number, FleetOrderRow.order_date, FleetOrderRow.document_at)
                                         .where(FleetOrderRow.plate == plate, FleetOrderRow.expires_at > utcnow()))
            return {(number, day): aware(stamp) for number, day, stamp in rows}

    async def prune_expired(self, now: datetime | None = None) -> int:
        async with self.sessions.begin() as session:
            await _clear_reclaimed_bytes(session)
            result = await session.execute(update(FleetOrderRow).where(FleetOrderRow.expires_at <= (now or utcnow()))
                                           .values(pdf=None, expires_at=None))
            return result.rowcount

    async def scheduled_from(self, day: date) -> date:
        async with self.sessions.begin() as session:
            setting = _upsert(session, ServiceMeta).values(key=_FIRST_DAY, value=day.isoformat())
            # A schedule change can bring the first run forward, including to this evening.
            await session.execute(setting.on_conflict_do_update(
                index_elements=[ServiceMeta.key], set_={"value": setting.excluded.value},
                where=ServiceMeta.value > setting.excluded.value,
            ))
            return date.fromisoformat((await session.get(ServiceMeta, _FIRST_DAY)).value)

    async def last_sync_day(self) -> date | None:
        async with self.sessions() as session:
            row = await session.get(ServiceMeta, _LAST_DAY)
            return date.fromisoformat(row.value) if row else None

    async def set_sync_day(self, day: date, *, review_pdfs: bool = False) -> None:
        async with self.sessions.begin() as session:
            setting = _upsert(session, ServiceMeta).values(key=_LAST_DAY, value=day.isoformat())
            changed = await session.execute(setting.on_conflict_do_update(
                index_elements=[ServiceMeta.key], set_={"value": setting.excluded.value},
                where=ServiceMeta.value < setting.excluded.value,
            ))
            if changed.rowcount and review_pdfs:
                pending = _upsert(session, ServiceMeta).values(key=_PDF_PENDING, value=day.isoformat())
                await session.execute(pending.on_conflict_do_update(
                    index_elements=[ServiceMeta.key], set_={"value": pending.excluded.value},
                ))

    async def pdf_pause_until(self) -> datetime | None:
        """An expired marker still requires one successful background probe."""
        async with self.sessions() as session:
            row = await session.get(ServiceMeta, _PDF_PAUSE)
            return datetime.fromisoformat(row.value) if row else None

    async def set_pdf_pause_until(self, until: datetime | None) -> None:
        async with self.sessions.begin() as session:
            if until is None:
                await session.execute(delete(ServiceMeta).where(ServiceMeta.key == _PDF_PAUSE))
            else:
                setting = _upsert(session, ServiceMeta).values(key=_PDF_PAUSE, value=until.astimezone(UTC).isoformat())
                await session.execute(setting.on_conflict_do_update(
                    index_elements=[ServiceMeta.key], set_={"value": setting.excluded.value},
                ))

    async def pending_pdf_review(self, day: date) -> bool:
        async with self.sessions() as session:
            row = await session.get(ServiceMeta, _PDF_PENDING)
            return row is not None and row.value == day.isoformat()

    async def finish_pdf_review(self, day: date) -> None:
        async with self.sessions.begin() as session:
            await session.execute(delete(ServiceMeta).where(
                ServiceMeta.key == _PDF_PENDING, ServiceMeta.value == day.isoformat(),
            ))
