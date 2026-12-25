"""Reconcile confirmed Alpha order evidence against a vehicle directory read separately."""

import re
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import NotRequired, TypedDict

from zakaz.one_c_search import validated_plate
from zakaz.order_vin import normalize_order_vin

type OrderKey = tuple[str, str, str]
CATALOG_SOURCE = "Alpha / Автопарк / Автомобили"
_LOOKALIKES = str.maketrans("АВЕКМНОРСТХ", "ABEKMHOPCTX")


class CatalogCard(TypedDict):
    code: str
    plate: str
    sts: str
    vin: str | None


class MasterEvidence(CatalogCard):
    source: str
    raw_vin: str
    printed_vin: str | None
    vin_evidence: str
    other_cards_missing_vin: list[str]
    unique_vin_for_plate: bool


class OrderRef(TypedDict):
    plate: str
    number: str
    order_date: str


class OrderEvidence(OrderRef):
    vin: str | None
    vin_conflict: bool
    card_code: str | None
    sts: str | None
    basis: str | None
    source_order: OrderRef | None
    master_card: NotRequired[MasterEvidence]


class CatalogIssue(OrderRef):
    reason: str


@dataclass
class CatalogMatchResult:
    records: list[OrderEvidence]
    issues: list[CatalogIssue]


def visual_vin(value: object) -> str | None:
    """Canonical spelling for comparison only. An isolated mixed-script field proves no VIN."""
    if not isinstance(value, str):
        return None
    return normalize_order_vin(value.strip().translate(_LOOKALIKES))


def _code(value: str | None) -> str:
    return "".join((value or "").split())


def _sts(value: str | None) -> str:
    value = "".join((value or "").split())
    return value if re.fullmatch(r"[0-9]{10}", value) else ""


def _order_key(row: OrderRef) -> OrderKey:
    return validated_plate(row["plate"]) or "", row["number"], row["order_date"]


def _master(card: CatalogCard, reported: str | None, printed: str | None, source: str,
            group: list[CatalogCard], complete_group: bool, unknown_vin_codes: list[str]) -> MasterEvidence:
    raw = (card["vin"] or "").strip()
    vin = visual_vin(raw)
    if not normalize_order_vin(raw):
        proof = "master_visual_matches_document" if reported or normalize_order_vin(printed) else "matching_visual_vins"
    elif printed and not normalize_order_vin(printed):
        proof = "printed_visual_matches_master"
    else:
        proof = "exact" if reported or printed else "master_only_order_blank"
    return MasterEvidence(code=_code(card["code"]), plate=validated_plate(card["plate"]) or "",
                          sts=_sts(card["sts"]), vin=vin, raw_vin=raw,
                          source=source, printed_vin=printed, vin_evidence=proof,
                          unique_vin_for_plate=complete_group and not unknown_vin_codes and vin is not None
                          and sum(visual_vin(c["vin"]) == vin for c in group) == 1,
                          other_cards_missing_vin=unknown_vin_codes)


def match_vehicle_catalog(
    records: Iterable[OrderEvidence], cards: Iterable[CatalogCard], *,
    expected_codes: Mapping[str, Collection[str]],
    printed_vins: Mapping[OrderKey, str] | None = None,
    conflicting_vins: Mapping[OrderKey, Collection[str]] | None = None,
    source: str = CATALOG_SOURCE,
) -> CatalogMatchResult:
    """Match only the same plate and order. The caller supplies complete expected code sets.

    For a missing order VIN, printed_vins must contain its identity-verified original field
    (an empty string means the field was read and was blank). conflicting_vins is restricted
    to independently verified evidence for this exact vehicle, never a plate-only lookup.
    Input records are unmodified. Returned records retain the original order VIN and keys.
    """
    records = list(records)
    cards = list(cards)
    keys = Counter(_order_key(row) for row in records)
    code_counts = Counter(_code(card["code"]) for card in cards)
    by_plate: dict[str, list[CatalogCard]] = defaultdict(list)
    for card in cards:
        if plate := validated_plate(card["plate"]):
            by_plate[plate].append(card)
    expected = {validated_plate(plate): {_code(code) for code in codes}
                for plate, codes in expected_codes.items()}
    result = CatalogMatchResult([], [])

    for row in records:
        key = _order_key(row)
        plate, number, order_date = key
        ref = OrderRef(plate=plate, number=number, order_date=order_date)

        def issue(reason: str) -> None:
            result.issues.append(CatalogIssue(**ref, reason=reason))

        if not all(key) or keys[key] != 1 or row["vin_conflict"]:
            issue("invalid_or_conflicting_order")
            continue
        original = row["vin"]
        reported = normalize_order_vin(original)
        printed = (printed_vins or {}).get(key)
        seen_vin = visual_vin(printed)
        if (original and not reported) or (printed and not seen_vin) or (reported and seen_vin and reported != seen_vin):
            issue("invalid_or_conflicting_document_vin")
            continue
        group = by_plate[plate]
        codes = {_code(c["code"]) for c in group}
        complete_group = (bool(codes) and codes == expected.get(plate)
                          and all(code and code_counts[code] == 1 for code in codes))
        vin_matches = [c for c in group if reported and visual_vin(c["vin"]) == reported]
        unknown_vin_codes = sorted(_code(c["code"]) for c in group if visual_vin(c["vin"]) is None)
        basis = row["basis"]
        documented = basis in {"last_order_certificate", "other_order_same_vin"}
        if documented:
            source_order = row["source_order"]
            if not source_order or _order_key(source_order)[0] != plate or (
                (_order_key(source_order) == key) != (basis == "last_order_certificate")
            ) or not _sts(row["sts"]) or not _code(row["card_code"]) or (basis == "other_order_same_vin" and not reported):
                issue("invalid_documentary_reference")
                continue
            matches = [c for c in group if _code(c["code"]) == _code(row["card_code"])
                       and _sts(c["sts"]) == _sts(row["sts"])]
            # The other order's STS identifies its own vehicle. The tested order
            # needs independent VIN evidence pointing to that very same card.
            if basis == "other_order_same_vin" and (
                not complete_group or unknown_vin_codes or len(vin_matches) != 1 or matches != vin_matches
            ):
                issue("other_order_card_not_proved")
                continue
            if sum(_sts(c["sts"]) == _sts(row["sts"]) for c in group) != 1:
                issue("catalog_certificate_not_unique")
                continue
        else:
            if basis or row["card_code"] or row["sts"] or not reported:
                issue("missing_documentary_identity")
                continue
            if not complete_group:
                issue("incomplete_catalog_group")
                continue
            matches = vin_matches
            if len(matches) == 1 and unknown_vin_codes:
                issue("alternative_card_vin_unknown")
                continue

        if len(matches) != 1 or code_counts[_code(matches[0]["code"])] != 1:
            issue("catalog_card_not_unique" if matches else "no_matching_catalog_card")
            continue
        card = matches[0]
        if not _sts(card["sts"]):
            issue("missing_catalog_certificate")
            continue
        raw = (card["vin"] or "").strip()
        if not raw:
            if documented:
                result.records.append(row.copy())
            issue("missing_master_vin")
            continue
        vin = visual_vin(raw)
        corroborating = {v for v in (reported, seen_vin) if v}
        other = (conflicting_vins or {}).get(key, ())
        if not vin or any(v != vin for v in corroborating) or any(visual_vin(v) != vin for v in other):
            issue("conflicting_or_invalid_master_vin")
            continue
        if not reported and (printed is None or (not seen_vin and not normalize_order_vin(raw))):
            result.records.append(row.copy())
            issue("missing_corroborating_document")
            continue
        matched = row.copy()
        matched["card_code"], matched["sts"] = _code(card["code"]), _sts(card["sts"])
        matched["master_card"] = _master(card, reported, printed, source, group, complete_group, unknown_vin_codes)
        if not documented:
            matched["basis"] = "master_full_vin"
        elif not reported:
            matched["basis"] = "reconciled_vehicle_card"
        result.records.append(matched)
    return result
