"""Reconcile telemetry evidence against a saved, base-scoped 1C fleet."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from zakaz.fleet_suffix import SuffixCheck, check_suffixes
from zakaz.maintenance_monitor import match_objects, verified_object_bindings
from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.order_vin import normalize_order_vin
from zakaz.stels import StelsObject
from zakaz.stels_identity import StelsIdentityProfile, build_identity_profiles
from zakaz.vehicle_catalog_match import visual_vin


@dataclass(frozen=True)
class _Card:
    base: str
    code: str | None
    plate: str | None
    vin: str | None
    certificate: str | None
    visual: bool
    issue: str | None

    @classmethod
    def from_row(cls, base: str, row: Mapping) -> _Card:
        code = row.get("code")
        raw = row.get("vin")
        strict = normalize_order_vin(raw)
        candidate = normalize_order_vin(row.get("vin_visual")) if raw is None else None
        issue = row.get("vin_issue")
        if raw and not strict:
            candidate = visual_vin(raw)
            if not candidate:
                issue = "invalid_length" if isinstance(raw, str) and len(raw.strip()) != 17 else "invalid_value"
        return cls(
            base,
            (card_code(code) or None) if isinstance(code, str) else None,
            validated_plate(row.get("plate", row.get("registration"))),
            strict or candidate,
            row.get("registration_certificate"),
            bool(candidate),
            issue,
        )


def _result(
    status: str, reason: str | None = None, *, method: str | None = None, match: dict | None = None
) -> dict:
    return {"status": status, "method": method, "reason": reason, "match": match}


class _Drivematics:
    def __init__(self, rows: Iterable[Mapping], *, complete: bool) -> None:
        self.complete = complete
        self.by_vin = defaultdict(list)
        self.by_plate = defaultdict(list)
        for row in rows:
            vin = normalize_order_vin(row.get("vin"))
            plate = validated_plate(row.get("plate"))
            value = (vin, plate)
            if vin:
                self.by_vin[vin].append(value)
            if plate:
                self.by_plate[plate].append(value)

    def match(self, card: _Card) -> dict:
        if not card.vin:
            return _result("incomplete", "card_vin_missing")
        vins = self.by_vin.get(card.vin, ())
        plates = self.by_plate.get(card.plate, ())
        if len(vins) > 1 or len(plates) > 1:
            return _result("review", "drivematics_duplicate_match")
        if not vins:
            if plates:
                reason = "drivematics_vin_mismatch" if plates[0][0] else "drivematics_vin_missing"
                return _result("review", reason)
            if not self.complete:
                return _result("incomplete", "drivematics_partial_export")
            return _result("no_match" if card.plate else "incomplete", None if card.plate else "card_plate_missing")

        vin, plate = vins[0]
        evidence = {"vin": vin, "plate": plate}
        if plate and plate == card.plate:
            return _result("matched", method="vin_and_plate", match=evidence)
        if plates:
            return _result("review", "drivematics_plate_points_to_different_vin", match=evidence)
        if not card.plate:
            reason = "card_plate_missing"
        elif not plate:
            reason = "drivematics_plate_missing"
        else:
            reason = "drivematics_plate_mismatch"
        return _result("vin_only", reason, method="vin_only", match=evidence)


class _Stels:
    def __init__(self, rows: Iterable[StelsObject], known_vins: Iterable[str], *, check: SuffixCheck | None) -> None:
        self.check = check
        objects = tuple(rows)
        self.uid_counts = Counter(obj.uid for obj in objects)
        official = match_objects(objects)
        self.verified = verified_object_bindings(objects, official)
        self.by_plate: dict[str, list[StelsIdentityProfile]] = defaultdict(list)
        for profile in build_identity_profiles(objects).values():
            for plate in profile.all_plates:
                self.by_plate[plate].append(profile)
        self.by_suffix: dict[str, set[str]] = defaultdict(set)
        for vin in known_vins:
            for length in (6, 7, 8):
                suffix = vin[-length:]
                if suffix.isdigit():
                    self.by_suffix[suffix].add(vin)

    def match(self, card: _Card) -> dict:
        if not card.plate:
            return _result("incomplete", "card_plate_missing")
        profiles = self.by_plate.get(card.plate, ())
        if not profiles:
            return _result("no_match")
        if len(profiles) != 1 or self.uid_counts[profiles[0].uid] != 1:
            return _result("review", "stels_duplicate_object")
        profile = profiles[0]
        if not profile.uid.strip():
            return _result("review", "stels_object_uid_missing")
        evidence = {"uid": profile.uid}
        vin_hints = profile.full_vins | profile.label_vins | profile.vin_tails
        if vin_hints and not card.vin:
            return _result("incomplete", "card_vin_missing", match=evidence)
        if card.vin and (not profile.vin_agrees(card.vin) or profile.vin_claimed_by_other(card.vin)):
            return _result("review", "stels_vin_or_owner_conflict", match=evidence)
        if card.plate in self.verified:
            return _result("matched", method="official", match=evidence)
        if profile.direct_plates:
            return _result("review", "stels_official_plate_unverified", match=evidence)
        if profile.candidate_plate != card.plate:
            return _result("review", "stels_label_or_vin_unverified", match=evidence)
        if not card.vin:
            return _result("incomplete", "card_vin_missing", match=evidence)
        if profile.full_vins == {card.vin}:
            return _result("matched", method="full_vin", match=evidence)

        suffixes = profile.vin_suffixes
        if len(suffixes) != 1:
            return _result("review", "stels_vin_suffix_unverified", match=evidence)
        suffix = next(iter(suffixes))
        if self.by_suffix.get(suffix) != {card.vin}:
            return _result("review", "stels_vin_suffix_ambiguous", match=evidence)
        if not self.check or not self.check.ready:
            return _result("incomplete", "fleet_snapshots_incomplete", method="vin_suffix_candidate", match=evidence)
        if card.vin not in self.check.eligible_vins or card.visual:
            return _result("review", "stels_vin_suffix_unverified", method="vin_suffix_candidate", match=evidence)
        return _result("matched", method="vin_suffix", match=evidence)


def _fleet_index(fleet: list[_Card]) -> tuple[dict[str, set[str]], set[str]]:
    vins_by_plate = defaultdict(set)
    owners = defaultdict(list)
    codes = Counter((c.base, c.code) for c in fleet if c.code)
    plates = Counter((c.base, c.plate) for c in fleet if c.plate)
    for card in fleet:
        if card.vin:
            owners[card.vin].append(card)
        if card.vin and card.plate:
            vins_by_plate[card.plate].add(card.vin)
    conflicts = set()
    for vin, cards in owners.items():
        # A repeated canonical spelling is not necessarily a single car.
        if (len({c.base for c in cards}) != len(cards)
                or len({c.plate for c in cards}) != 1
                or any(plates[c.base, c.plate] != 1 or codes[c.base, c.code] != 1 for c in cards)):
            conflicts.add(vin)
        elif len(cards) > 1 and any(c.visual for c in cards):
            certificates = {c.certificate for c in cards}
            if len(certificates) != 1 or not all(certificates):
                conflicts.add(vin)
    return vins_by_plate, conflicts


def _cross_base_conflict(
    card: _Card, vins_by_plate: Mapping[str, set[str]], disputed_vins: set[str]
) -> bool:
    if not card.plate:
        return False
    known_vins = vins_by_plate.get(card.plate, set())
    if not card.vin:
        return len(known_vins) > 1
    return bool(known_vins - {card.vin} or card.vin in disputed_vins)


def _card_result(
    base: str,
    card: _Card,
    reason: str | None,
    drivematics: _Drivematics | None,
    stels: _Stels | None,
) -> dict:
    results = {}
    for name, source in (("drivematics", drivematics), ("stels", stels)):
        if source is None:
            results[name] = _result("unavailable", "source_unavailable")
        elif reason:
            status = "incomplete" if reason == "card_code_missing" else "review"
            results[name] = _result(status, reason)
        else:
            results[name] = source.match(card)
            if card.visual and results[name]["status"] == "matched":
                results[name].update(status="review", reason="visual_vin_only",
                                     method="visual_" + results[name]["method"])
    statuses = {result["status"] for result in results.values()}
    if "matched" in statuses:
        status = "covered"
    elif card.visual or statuses & {"review", "vin_only"} or (reason and reason != "card_code_missing"):
        status = "review"
    elif statuses & {"incomplete", "unavailable"} or reason:
        status = "incomplete"
    else:
        status = "no_match"

    identity = None
    if not reason and not card.visual:
        identity = f"{card.vin}:{card.plate}" if card.vin and card.plate else f"{base}:{card.code}"
    return {
        "code": card.code,
        "plate": card.plate,
        "vin": None if card.visual else card.vin,
        "visual_vin": card.visual,
        "identity": identity,
        "status": status,
        "reason": reason,
        **results,
    }


def reconcile_fleet(
    snapshot: Mapping,
    *,
    drivematics: Iterable[Mapping] | None,
    stels_objects: Iterable[StelsObject] | None,
    fleet_snapshots: Iterable[Mapping],
    allow_suffix: bool = True,
    drivematics_complete: bool = True,
) -> dict:
    """Return one base's coverage from saved snapshots without I/O.

    The same strict VIN and plate in different bases share an identity. Counts use
    cards in the requested base and methods from the supplied source snapshots.
    Pass None for an unavailable source, and disable suffix matching when
    the available fleet snapshots cannot establish fleet-wide uniqueness.
    """
    base = snapshot["base"]
    target = [_Card.from_row(base, row) for row in snapshot["vehicles"]]
    codes = Counter(card.code for card in target if card.code)
    plates = Counter(card.plate for card in target if card.plate)
    vins = Counter(card.vin for card in target if card.vin)
    fleet = list(target)
    snapshots = [snapshot]
    for peer in fleet_snapshots:
        if peer["base"] != base:
            snapshots.append(peer)
            fleet.extend(_Card.from_row(peer["base"], row) for row in peer["vehicles"])
    vins_by_plate, disputed_vins = _fleet_index(fleet)
    invalid_plates = {c.plate for c in fleet if c.plate and c.issue}
    strict_vins = {c.vin for c in fleet if c.vin and not c.visual}

    drive = _Drivematics(drivematics, complete=drivematics_complete) if drivematics is not None else None
    known_vins = {card.vin for card in fleet if card.vin}
    stels = None
    if stels_objects is not None:
        stels = _Stels(stels_objects, known_vins, check=check_suffixes(snapshots) if allow_suffix else None)
    vehicles = []
    for card in target:
        reason = None
        if not card.code:
            reason = "card_code_missing"
        elif card.issue:
            reason = "card_vin_invalid_length" if card.issue == "invalid_length" else "card_vin_invalid"
        elif codes[card.code] > 1 or plates[card.plate] > 1 or vins[card.vin] > 1:
            reason = "duplicate_card_identity"
        elif card.plate in invalid_plates or _cross_base_conflict(card, vins_by_plate, disputed_vins):
            reason = "cross_base_identity_conflict"
        result = _card_result(base, card, reason, drive, stels)
        result["visual_peer"] = bool(card.visual and card.plate and not reason and card.vin in strict_vins)
        vehicles.append(result)

    statuses = Counter(row["status"] for row in vehicles)
    drive_methods = Counter(row["drivematics"]["method"] for row in vehicles)
    stels_methods = Counter(row["stels"]["method"] for row in vehicles)
    both = sum(row["drivematics"]["status"] == row["stels"]["status"] == "matched" for row in vehicles)
    captured_at = snapshot.get("captured_at")
    return {
        "base": base,
        "captured_at": captured_at.isoformat() if isinstance(captured_at, datetime) else captured_at,
        "sources": {
            "drivematics": "unavailable" if drive is None else "available" if drivematics_complete else "partial",
            "stels": "available" if stels is not None else "unavailable",
        },
        "counts": {
            "cards": len(vehicles),
            "visual_vin": sum(card.visual for card in target),
            "visual_peer": sum(row["visual_peer"] for row in vehicles),
            "invalid_vin": sum(bool(card.issue) for card in target),
            **{name: statuses[name] for name in ("covered", "review", "incomplete", "no_match")},
            "both": both if drive is not None and stels is not None else None,
            "drivematics_exact": drive_methods["vin_and_plate"] if drive is not None else None,
            "drivematics_visual": drive_methods["visual_vin_and_plate"] if drive is not None else None,
            "drivematics_vin_only": drive_methods["vin_only"] if drive is not None else None,
            "stels_official": stels_methods["official"] if stels is not None else None,
            "stels_vin_suffix": stels_methods["vin_suffix"] if stels is not None else None,
            "stels_vin_suffix_candidates": stels_methods["vin_suffix_candidate"] if stels is not None else None,
            "stels_full_vin": stels_methods["full_vin"] if stels is not None else None,
        },
        "vehicles": vehicles,
    }
