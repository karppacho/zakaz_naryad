"""Verify and save a 1C vehicle-card reference on one exact repair order."""

import asyncio
import re
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime

from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from zakaz.fill_jobs import lock_sqlite_writer
from zakaz.oil_store import card_code
from zakaz.one_c_pdf import _REGISTRATION, _verify_pdf
from zakaz.one_c_search import OrderCandidate, validated_plate
from zakaz.one_c_search import vehicle_display_certificate as _vehicle_certificate
from zakaz.onec_snapshot import OneCSnapshot
from zakaz.order_vin import (
    _OTHER_SUBJECT,
    _SECTION_END,
    document_vin_candidates,
    normalize_order_vin,
)
from zakaz.service import aware, utcnow
from zakaz.storage import FleetOrderRow, FleetVehicleRow, OilVehicleRow, VehicleHistoryRow

_ORDER = TypeAdapter(OrderCandidate)
_KEY = ("plate", "number", "order_date")
_BASES = {"last_order_certificate", "other_order_same_vin", "master_full_vin", "reconciled_vehicle_card"}
_ORDER_FORM_SOURCE = "Alpha / Автосервис / Заказ-наряд"
_PRINT_LABEL = re.compile(r"^(?:VIN|ВИН)\s*:", re.I)
_PRINT_VALUE = re.compile(r"\s*([0-9A-Za-zА-Яа-яЁё]{17})(?:\s+Класс\s*:.*)?\s*", re.I)


def printed_vehicle_vin(plate: str, verified_text: str) -> str | None:
    """Return the raw vehicle VIN, '' for an explicitly empty cell, or None for unknown/ambiguous."""
    reg = _REGISTRATION.search(verified_text)
    if not reg or validated_plate(reg[1]) != plate:
        return None
    fields = set()
    for line in verified_text[reg.end():].splitlines():
        line = line.lstrip()
        if _SECTION_END.match(line) or (line.rstrip().endswith(":") and _OTHER_SUBJECT.search(line)):
            break
        if label := _PRINT_LABEL.match(line):
            cell = line[label.end():]
            if value := _PRINT_VALUE.fullmatch(cell):
                fields.add(value[1])
            elif re.fullmatch(r"\s{2,}Класс\s*:.*", cell, re.I):
                fields.add("")
            else:
                return None
    return next(iter(fields)) if len(fields) == 1 else None


def _key(source):
    if not isinstance(source, Mapping):
        return None
    fields = tuple(source.get(name) for name in _KEY)
    if all(isinstance(value, str) and value for value in fields) and validated_plate(fields[0]) == fields[0]:
        return fields
    return None


def _indexed_order(row):
    order = _ORDER.validate_json(row.summary)
    if (row.plate, row.number, row.order_date) != (order.plate, order.number, order.date):
        raise ValueError("Order identity differs from its index")
    return order


def _verified_order_form(row, form, sts):
    if not isinstance(form, Mapping) or form.get("source") != _ORDER_FORM_SOURCE:
        raise ValueError("Unknown repair order form")
    order = _indexed_order(row)
    if not re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}:[0-9]{2}:[0-9]{2}", order.date):
        raise ValueError("Missing complete order timestamp")
    datetime.strptime(order.date, "%d.%m.%Y %H:%M:%S")
    display = form.get("vehicle_display")
    if ((validated_plate(form.get("plate")), form.get("number"), form.get("order_date")) !=
            (order.plate, order.number, order.date) or _vehicle_certificate(order.plate, display) != sts):
        raise ValueError("Open order or its vehicle differs from the indexed order")
    return {"source": _ORDER_FORM_SOURCE, "plate": order.plate, "number": order.number,
            "order_date": order.date, "vehicle_display": display}


def _vehicle_document(row):
    order = _indexed_order(row)
    snapshot = OneCSnapshot.model_validate(row.snapshot)
    if not snapshot.source_identity_verified or not order.matches_snapshot(snapshot):
        raise ValueError("Unverified vehicle reference")
    sts = _vehicle_certificate(row.plate, snapshot.vehicle_display)
    text = _verify_pdf(row.pdf, order) if row.pdf is not None else ""
    return sts, document_vin_candidates(snapshot, text), printed_vehicle_vin(row.plate, text)


async def _plate_cards(session, plate):
    fleet = await session.scalars(select(FleetVehicleRow.code).where(FleetVehicleRow.plate == plate)
                                 .with_for_update(read=True))
    cards = await session.execute(select(OilVehicleRow.code, OilVehicleRow.registration_certificate)
                                  .where(OilVehicleRow.plate == plate).with_for_update(read=True))
    return [card_code(raw) for raw in fleet], [(card_code(raw), cert) for raw, cert in cards]


async def _known_card(session, plate, code, sts):
    fleet, pairs = await _plate_cards(session, plate)
    return (fleet.count(code) == 1 and [candidate for candidate, cert in pairs if cert == sts] == [code]
            and [cert for candidate, cert in pairs if candidate == code] == [sts])


async def _revoke_ambiguous_other(session, record, key, checked):
    from zakaz.vehicle_catalog_match import visual_vin

    plate = key[0]
    source_key = _key(record.get("source_order"))
    vin = normalize_order_vin(record.get("vin"))
    code, sts, previous_at = (record.get(name) for name in ("card_code", "sts", "expected_checked_at"))
    source, cards = record.get("master_source"), record.get("duplicate_cards")
    if (not vin or record.get("vin_conflict") or not source_key or source_key[0] != plate or source_key == key
            or not isinstance(code, str) or not code or not isinstance(sts, str) or not re.fullmatch(r"[0-9]{10}", sts)
            or not isinstance(source, str) or not source.strip() or not isinstance(previous_at, str)
            or not isinstance(cards, (list, tuple)) or len(cards) < 2):
        return "rejected"
    codes = set()
    for card in cards:
        if (not isinstance(card, Mapping) or card.get("plate") != plate or visual_vin(card.get("vin")) != vin
                or not isinstance(card.get("code"), str)):
            return "rejected"
        candidate = card_code(card["code"])
        if not candidate or candidate in codes:
            return "rejected"
        codes.add(candidate)
    if code not in codes:
        return "rejected"
    try:
        expected_at = datetime.fromisoformat(previous_at)
    except ValueError:
        return "rejected"
    if expected_at.tzinfo is None or checked <= expected_at:
        return "rejected"

    await lock_sqlite_writer(session)
    await session.scalar(select(VehicleHistoryRow.plate).where(VehicleHistoryRow.plate == plate).with_for_update())
    row = await session.get(FleetOrderRow, key, with_for_update=True)
    if not row or row.vin_conflict or row.vin != vin:
        return "rejected"
    proof = {"status": "revoked", "reason": "other_order_vin_not_unique", "master_source": source,
             "duplicate_codes": sorted(codes), "vin": vin, "previous_code": code, "previous_sts": sts,
             "previous_source_order": dict(zip(_KEY, source_key, strict=True)), "previous_checked_at": previous_at}
    old = row.vehicle_match_evidence or {}
    if row.vehicle_code is None and all(old.get(k) == v for k, v in proof.items()):
        return "unchanged"
    if (row.vehicle_code != code or old.get("basis") != "other_order_same_vin" or old.get("sts") != sts
            or _key(old.get("source_order")) != source_key or old.get("checked_at") != previous_at
            or old.get("order_form")):
        return "rejected"
    if row.snapshot is not None:
        try:
            own_sts, own_vins, _ = await asyncio.to_thread(_vehicle_document, row)
        except ValueError:
            own_sts, own_vins = None, set()
        if own_sts == sts and (not own_vins or own_vins == {vin}):
            # A native document may have arrived after the operator selected the legacy link.
            return "rejected"
    fleet, oil = await _plate_cards(session, plate)
    oil_codes = [c for c, _ in oil]
    if (any(fleet.count(c) != 1 or oil_codes.count(c) != 1 for c in codes) or (code, sts) not in oil):
        return "rejected"
    row.vehicle_code = None
    row.vehicle_match_evidence = {**proof, "checked_at": checked.isoformat()}
    return "revoked"


def _master_uniqueness(evidence):
    """A missing or invalid alternative VIN cannot exclude the corresponding card."""
    unknown = evidence.get("other_cards_missing_vin")
    flag = evidence.get("unique_vin_for_plate")
    if not isinstance(unknown, list) or not isinstance(flag, bool):
        return None
    return flag and not unknown


async def revoke_dependent_order_matches(session: AsyncSession, keys: Collection[tuple[str, str, str]]) -> None:
    """Revoke references to orders that became conflicted in this same writer transaction."""
    if not keys:
        return
    table = FleetOrderRow
    conflicted = set(keys)
    rows = await session.execute(select(table.plate, table.number, table.order_date, table.vin,
                                        table.vehicle_match_evidence).where(
        table.plate.in_({key[0] for key in conflicted}), table.vehicle_code.is_not(None),
        table.vehicle_match_evidence["basis"].as_string() == "other_order_same_vin",
    ).order_by(table.plate, table.number, table.order_date).with_for_update())
    for row in rows:
        evidence = row.vehicle_match_evidence
        if _key(evidence.get("source_order")) not in conflicted:
            continue
        changes = {"vehicle_code": None, "vehicle_match_evidence": None}
        if row.vin and evidence.get("master_vin") == row.vin and _master_uniqueness(evidence) is True:
            # The exact VIN independently located this card in the master catalogue.
            remaining = {name: value for name, value in evidence.items() if name != "source_order"}
            changes = {"vehicle_match_evidence": {**remaining, "basis": "master_full_vin"}}
        await session.execute(update(table).where(table.plate == row.plate, table.number == row.number,
                                                  table.order_date == row.order_date).values(**changes))


def _strength(evidence):
    return {"reconciled_vehicle_card": 4, "last_order_certificate": 3,
            "master_full_vin": 2, "other_order_same_vin": 1}[evidence["basis"]]


async def _apply(session, record, key, checked):
    if record.get("action") == "revoke_ambiguous_other_order":
        return await _revoke_ambiguous_other(session, record, key, checked)
    plate = key[0]
    basis, code, sts = (record.get(name) for name in ("basis", "card_code", "sts"))
    if (basis not in _BASES or record.get("vin_conflict") or not isinstance(code, str)
            or not code or card_code(code) != code or not isinstance(sts, str) or not re.fullmatch(r"[0-9]{10}", sts)):
        return "rejected"
    observed = normalize_order_vin(record.get("vin"))
    if record.get("vin") is not None and observed is None:
        return "rejected"
    master = record.get("master_card")
    master_vin = None
    if master is not None:
        if (not isinstance(master, Mapping) or master.get("plate") != plate or master.get("code") != code
                or master.get("sts") != sts or not isinstance(master.get("source"), str) or not master["source"].strip()):
            return "rejected"
        master_vin = normalize_order_vin(master.get("vin"))
        if master.get("vin") is not None and master_vin is None:
            return "rejected"

    source_key = _key(record.get("source_order"))
    if basis in {"last_order_certificate", "reconciled_vehicle_card"}:
        if source_key is not None and source_key != key:
            return "rejected"
        source_key = key
    elif basis == "other_order_same_vin":
        if source_key is None or source_key[0] != plate or source_key == key or not observed:
            return "rejected"
    elif source_key is not None:
        return "rejected"
    if basis in {"master_full_vin", "reconciled_vehicle_card"} and master_vin is None:
        return "rejected"

    await lock_sqlite_writer(session)
    await session.scalar(select(VehicleHistoryRow.plate).where(VehicleHistoryRow.plate == plate).with_for_update())
    rows = {}
    for pk in sorted({key, source_key} if source_key is not None else {key}):
        row = await session.get(FleetOrderRow, pk, with_for_update=True)
        if row is None or row.vin_conflict:
            return "rejected"
        rows[pk] = row
    row = rows[key]
    if not await _known_card(session, plate, code, sts):
        return "rejected"
    if (observed and row.vin != observed) or (master_vin and row.vin and row.vin != master_vin):
        return "rejected"
    if basis == "master_full_vin" and (not observed or row.vin != master_vin):
        return "rejected"
    if basis == "other_order_same_vin" and rows[source_key].vin != row.vin:
        return "rejected"

    form = record.get("order_form")
    if form is not None:
        if basis != "last_order_certificate" or (record.get("source_order") is not None
                                                  and _key(record["source_order"]) != key):
            return "rejected"
        try:
            form = _verified_order_form(row, form, sts)
        except ValueError:
            return "rejected"
    printed = None
    own_certificate = form is not None
    for pk, current in rows.items():
        if current.snapshot is None:
            if (pk == source_key and form is None) or current.pdf is not None:
                return "rejected"
            continue
        try:
            certificate, document_vins, raw_printed = await asyncio.to_thread(_vehicle_document, current)
        except ValueError:
            return "rejected"
        if certificate != sts and (pk == source_key or certificate is not None):
            return "rejected"
        if document_vins and document_vins != {row.vin or master_vin}:
            return "rejected"
        if basis == "other_order_same_vin" and pk == source_key and document_vins != {observed}:
            return "rejected"
        if pk == key:
            printed = raw_printed
            own_certificate = certificate == sts

    if master_vin:
        from zakaz.vehicle_catalog_match import visual_vin

        raw_master = master.get("raw_vin", master_vin)
        if visual_vin(raw_master) != master_vin:
            return "rejected"
        if master.get("printed_vin") is not None and master["printed_vin"] != printed:
            return "rejected"
        if printed and visual_vin(printed) != master_vin:
            return "rejected"
        if not raw_master.isascii() and not printed and not (observed == row.vin == master_vin):
            return "rejected"
        if not row.vin and row.pdf and printed is None:
            return "rejected"

    unique = _master_uniqueness(master) if master_vin else None
    if own_certificate and basis in {"other_order_same_vin", "master_full_vin"}:
        basis, source_key = "last_order_certificate", key
    elif basis == "other_order_same_vin" and unique is not True:
        return "rejected"

    old = row.vehicle_match_evidence or {}
    if old.get("status") == "revoked":
        # A slower worker with yesterday's catalogue must not resurrect the withdrawn link.
        if aware(datetime.fromisoformat(old["checked_at"])) >= checked:
            return "rejected"
        old = {}
    if row.vehicle_code and (row.vehicle_code != code or old.get("sts") != sts):
        if (old.get("basis") not in {"other_order_same_vin", "master_full_vin"} or old.get("order_form") or not own_certificate
                or source_key != key or checked <= aware(datetime.fromisoformat(old["checked_at"]))):
            return "rejected"
        # A direct reference supersedes a prior inference. Evidence for the old code cannot follow it.
        old = {}
    if old and (old.get("sts") != sts or old.get("basis") not in _BASES
                or (old.get("master_vin") and master_vin and old["master_vin"] != master_vin)):
        return "rejected"
    old_at = aware(datetime.fromisoformat(old["checked_at"])) if old else None
    if basis == "master_full_vin" and unique is not True:
        if unique is not False or old.get("master_vin") != master_vin or old_at >= checked:
            return "rejected"
        if old.get("basis") in {"master_full_vin", "other_order_same_vin"}:
            row.vehicle_code = None
            row.vehicle_match_evidence = {"status": "revoked", "reason": "master_vin_not_unique",
                                          "master_source": master["source"], "checked_at": checked.isoformat()}
            return "revoked"
        if old.get("unique_vin_for_plate") is not True:
            return "rejected"
        # A previous document still supports the saved card; remove only the independent master claim.
        row.vehicle_match_evidence = {**old, "unique_vin_for_plate": False, "checked_at": checked.isoformat()}
        return "applied"
    evidence = {"basis": basis, "sts": sts, "source": "Alpha"}
    if source_key is not None:
        evidence["source_order"] = dict(zip(_KEY, source_key, strict=True))
    former_master_only = old.get("basis") == "master_full_vin" and unique is False
    if old and not former_master_only and _strength(old) >= _strength(evidence):
        evidence = dict(old)
    if form is not None:
        evidence["order_form"] = form
    if master_vin and not evidence.get("master_vin"):
        evidence.update(master_vin=master_vin, master_source=master["source"])
        for field in ("raw_vin", "printed_vin", "vin_evidence", "other_cards_missing_vin"):
            if master.get(field) is not None:
                evidence[field] = master[field]
    elif old.get("master_vin") and "master_vin" not in evidence:
        for field in ("master_vin", "master_source", "raw_vin", "printed_vin", "vin_evidence", "other_cards_missing_vin",
                      "unique_vin_for_plate"):
            if field in old:
                evidence[field] = old[field]
    if isinstance(unique, bool):
        if old.get("unique_vin_for_plate") is not unique and old_at and old_at >= checked:
            return "rejected"
        evidence["unique_vin_for_plate"] = unique
        if "other_cards_missing_vin" in master:
            evidence["other_cards_missing_vin"] = master["other_cards_missing_vin"]
    fill_vin = not row.vin and master_vin and source_key == key and row.snapshot is not None
    if row.vehicle_code == code and old == evidence and not fill_vin:
        # A newer confirmation must also outrank an older, delayed report that uniqueness was lost.
        if isinstance(unique, bool) and old_at < checked:
            row.vehicle_match_evidence = {**old, "checked_at": checked.isoformat()}
        return "unchanged"
    if old_at and old_at > checked:
        return "rejected"
    row.vehicle_code = code
    row.vehicle_match_evidence = {**evidence, "checked_at": checked.isoformat()}
    if fill_vin:
        row.vin = master_vin
    return "applied"


async def apply_order_vehicle_matches(
    sessions: async_sessionmaker[AsyncSession], records: Iterable[Mapping], *, checked_at: datetime | None = None,
) -> dict[tuple[str, str, str], str]:
    """Revalidate each proposal and return applied/unchanged/rejected/revoked by exact order key.

    A proposal has plate, number, order_date, vin as originally observed, card_code, sts, basis and
    optional source_order with the same three key fields. The caller must establish the uniqueness of
    a master VIN in its complete catalogue and explicitly set master_card.unique_vin_for_plate
    for a master-only or other-order VIN match, with an explicit empty other_cards_missing_vin list.
    A different order's certificate cannot resolve duplicate VINs or vehicles with an unverified alternative VIN.
    For last_order_certificate the caller may supply order_form with the exact source, plate,
    number, order_date with time and vehicle_display read from the open original Alpha form.
    To withdraw one previous other_order_same_vin link, pass action="revoke_ambiguous_other_order",
    its exact key, vin, card_code, sts, source_order and expected_checked_at from its saved evidence,
    plus master_source and duplicate_cards=[{code,plate,vin}, ...] from that catalogue observation.
    """
    checked = aware(checked_at or utcnow())
    proposals = {}
    for record in records:
        key = _key(record)
        if key is None or key in proposals:
            raise ValueError("Invalid or repeated repair order key")
        proposals[key] = record
    results = {}
    for key, record in proposals.items():
        async with sessions.begin() as session:
            results[key] = await _apply(session, record, key, checked)
    return results
