"""Read selected 1C order vehicle references using the bot's existing browser and a private checkpoint."""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import tempfile
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from zakaz.oil_store import card_code
from zakaz.one_c_pdf import _verify_pdf
from zakaz.one_c_search import validated_plate, vehicle_display_certificate
from zakaz.one_c_worker import (
    HistoryOrderDocument,
    OneCReadError,
    OneCUnavailableError,
    OrderVehicleReadError,
    _HistoryTablesLoading,
)
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vehicle_match import _ORDER_FORM_SOURCE, _indexed_order, printed_vehicle_vin
from zakaz.storage import FleetOrderRow
from zakaz.vehicle_catalog_match import visual_vin

logger = logging.getLogger(__name__)
_FIELDS = ("plate", "number", "order_date")
_DATE = re.compile(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}:[0-9]{2}:[0-9]{2}")


def _encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _request(source):
    request = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(request, dict) or set(request) - {"orders", "directory", "print_vins"}:
        raise ValueError("Invalid request")
    directory = request.get("directory", False)
    if type(directory) is not bool or not isinstance(request.get("orders"), list):
        raise ValueError("Invalid request")
    def key(row):
        if not isinstance(row, dict) or set(row) != set(_FIELDS):
            raise ValueError("Invalid order reference")
        plate, number, date = (row[f] for f in _FIELDS)
        if (not isinstance(plate, str) or validated_plate(plate) != plate or not isinstance(number, str)
                or not number.strip() or len(number) > 40 or not isinstance(date, str) or not _DATE.fullmatch(date)):
            raise ValueError("Invalid order reference")
        datetime.strptime(date, "%d.%m.%Y %H:%M:%S")
        return plate, number, date

    keys = [key(row) for row in request["orders"]]
    if not keys or len(set(keys)) != len(keys):
        raise ValueError("Empty or repeated order references")
    requested = request.get("print_vins", [])
    if not isinstance(requested, list):
        raise ValueError("Invalid print references")
    prints = {key(row) for row in requested}
    if len(prints) != len(requested) or not prints.issubset(keys):
        raise ValueError("Unknown or repeated print references")
    return directory, keys, prints


def _checkpoint(source, directory, keys, prints, secret):
    digest_input = [directory, sorted(keys)]
    if prints:
        digest_input.append(sorted(prints))
    request = hashlib.sha256(_encoded(digest_input)).hexdigest()
    initial = {"version": 1, "request_sha256": request, "status": "running",
               "directory": {"status": "pending" if directory else "not_requested", "complete": False},
               "orders": [{**dict(zip(_FIELDS, key, strict=True)), "status": "pending"} for key in keys]}
    try:
        saved = json.loads(source.with_suffix(".result.json").read_text(encoding="utf-8"))
        signature = saved.pop("checkpoint_mac")
        if (hmac.compare_digest(signature, hmac.digest(secret, _encoded(saved), "sha256").hex())
                and saved["request_sha256"] == request and saved["version"] == initial["version"]
                and sorted(tuple(r[f] for f in _FIELDS) for r in saved["orders"]) == sorted(keys)):
            return saved
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError):
        pass
    return initial


def _write(path, result, secret):
    signed = {**result, "checkpoint_mac": hmac.digest(secret, _encoded(result), "sha256").hex()}
    name = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as out:
            name = Path(out.name)
            out.write(_encoded(signed))
            out.flush()
            os.fsync(out.fileno())
        os.replace(name, path)
    finally:
        if name is not None:
            name.unlink(missing_ok=True)


async def _indexed(reader, key):
    t = FleetOrderRow
    async with reader.store.sessions() as session:
        row = (await session.execute(select(t.plate, t.number, t.order_date, t.summary).where(
            t.plate == key[0], t.number == key[1], t.order_date == key[2],
        ))).one_or_none()
    return _indexed_order(row) if row is not None else None


def _directory(rows, plates):
    cards = []
    codes = set()
    complete_codes = True
    for row in rows:
        code = card_code(row.code)
        if not code or code in codes:
            complete_codes = False
        codes.add(code)
        plate = validated_plate(row.registration)
        if plate in plates:
            cards.append({"plate": plate, "code": code, "sts": row.registration_certificate, "vin": row.vin})
    missing = sorted(plates - {c["plate"] for c in cards})
    columns_read = all(c["sts"] is not None and c["vin"] is not None for c in cards)
    complete = bool(rows) and complete_codes and columns_read and not missing
    return {"status": "ok" if complete else "incomplete", "complete": complete, "total_count": len(rows),
            "selected_count": len(cards), "selected_plates": len({c["plate"] for c in cards}),
            "columns_read": columns_read, "missing_plates": missing, "cards": cards}


def _confirmed_certificate(order, snapshot):
    if (not isinstance(snapshot, OneCSnapshot) or not snapshot.source_identity_verified
            or not _DATE.fullmatch(snapshot.document.date) or not order.matches_snapshot(snapshot)
            or (order.mileage is not None and order.mileage != snapshot.mileage)):
        return None
    return vehicle_display_certificate(order.plate, snapshot.vehicle_display)


async def _read_order(reader, order):
    try:
        snapshot = await reader.check_order_vehicle(order)
    except _HistoryTablesLoading as exc:
        snapshot = exc.snapshot
    if not _confirmed_certificate(order, snapshot):
        return {"status": "identity_mismatch"}
    return {"status": "ok", "order_form": {"source": _ORDER_FORM_SOURCE, "plate": order.plate,
            "number": order.number, "order_date": order.date, "vehicle_display": snapshot.vehicle_display}}


def _print_result(document, order, form):
    unreadable = {"status": "unreadable", "raw_vin": None, "pdf_sha256": None}
    sts = vehicle_display_certificate(order.plate, form["vehicle_display"])
    if (not sts or not isinstance(document, HistoryOrderDocument)
            or _confirmed_certificate(order, document.snapshot) != sts or not document.pdf):
        return unreadable
    try:
        text = _verify_pdf(document.pdf, order)
    except ValueError:
        return unreadable
    digest = hashlib.sha256(document.pdf).hexdigest()
    raw = printed_vehicle_vin(order.plate, text)
    if raw is None or (raw and not visual_vin(raw)):
        return {**unreadable, "pdf_sha256": digest}
    return {"status": "confirmed" if raw else "blank", "raw_vin": raw, "pdf_sha256": digest}


async def check_order_vehicles_once(reader, source: Path, *, checkpoint_key: bytes) -> str:
    """Make a read-only pass and reuse previously verified results from the same run."""
    secret = hmac.digest(checkpoint_key, b"zakaz-order-vehicle-check-v1\0" + os.fsencode(source.resolve()), "sha256")
    target = source.with_suffix(".result.json")
    try:
        directory, keys, prints = _request(source)
    except FileNotFoundError:
        return "missing_input"
    except (ValueError, UnicodeError):
        _write(target, {"version": 1, "status": "invalid_request"}, secret)
        return "invalid_request"
    result = _checkpoint(source, directory, keys, prints, secret)
    result["status"] = "running"
    _write(target, result, secret)
    if directory and not result["directory"]["complete"]:
        try:
            result["directory"] = _directory(await reader.check_vehicle_directory(), {key[0] for key in keys})
        except OneCReadError as exc:
            result["directory"] = {"status": "deferred" if isinstance(exc, OneCUnavailableError) else "read_error",
                                   "complete": False}
        _write(target, result, secret)

    consecutive_errors = 0
    # Give previously unvisited orders a turn after a partial pass.
    for entry in sorted(result["orders"], key=lambda r: r["status"] not in {"pending", "ok"}):
        key = tuple(entry[field] for field in _FIELDS)
        deferred_print = False
        try:
            order = await _indexed(reader, key)
            fingerprint = hashlib.sha256(_encoded([key, order.mileage])).hexdigest() if order is not None else None
            if entry["status"] == "ok" and fingerprint and entry.get("index_sha256") == fingerprint:
                if key not in prints or entry.get("print_vin", {}).get("status") in {"confirmed", "blank"}:
                    continue
                response = dict(entry)
            else:
                response = await _read_order(reader, order) if order is not None else {"status": "not_indexed"}
            if response["status"] == "ok":
                response["index_sha256"] = fingerprint
            consecutive_errors = consecutive_errors + 1 if response["status"] == "identity_mismatch" else 0
        except OneCUnavailableError:
            response = {"status": "deferred"}
        except OrderVehicleReadError as exc:
            response = {"status": "read_error", "stage": exc.stage, "error_type": exc.error_type}
            consecutive_errors += 1
        except (OneCReadError, ValueError):
            response = {"status": "read_error"}
            consecutive_errors += 1
        entry.clear()
        entry.update(zip(_FIELDS, key, strict=True))
        entry.update(response, checked_at=datetime.now(UTC).isoformat())
        _write(target, result, secret)
        if entry["status"] == "ok" and key in prints:
            try:
                document = await reader.check_order_vehicle_print(order)
                entry["print_vin"] = await asyncio.to_thread(_print_result, document, order, entry["order_form"])
            except OneCReadError as exc:
                entry["print_vin"] = {"status": "unreadable", "raw_vin": None, "pdf_sha256": None}
                deferred_print = isinstance(exc, OneCUnavailableError)
            _write(target, result, secret)
        if entry["status"] == "deferred" or deferred_print or consecutive_errors >= 3:
            result["status"] = "deferred"
            break
    else:
        done = all(r["status"] == "ok" and (tuple(r[f] for f in _FIELDS) not in prints
                   or r.get("print_vin", {}).get("status") in {"confirmed", "blank"}) for r in result["orders"])
        done = done and (not directory or result["directory"]["complete"])
        result["status"] = "complete" if done else "partial"
    _write(target, result, secret)
    return result["status"]


async def run_order_vehicle_check(reader, source: Path, *, checkpoint_key: bytes | None = None, retry_seconds: int = 300):
    """Retry recoverable requests in the background without publishing anything to chat."""
    # Retry completed reads within this run. A new process revalidates the original forms.
    if checkpoint_key is None:
        checkpoint_key = os.urandom(32)
    startup_delays = iter((15, 45))
    while True:
        delay = retry_seconds
        try:
            status = await check_order_vehicles_once(reader, source, checkpoint_key=checkpoint_key)
            if status in {"complete", "invalid_request"}:
                return
            if status == "deferred":
                # The browser can still be opening Alpha when the first request arrives.
                delay = min(retry_seconds, next(startup_delays, retry_seconds))
        except (OSError, ValueError, SQLAlchemyError) as exc:
            logger.warning("Order vehicle check unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(delay)
