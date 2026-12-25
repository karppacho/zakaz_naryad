"""Identify STELS objects whose registration field carries VIN evidence."""

import hashlib
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from zakaz.oil_store import card_code
from zakaz.one_c_search import validated_plate
from zakaz.order_vin import normalize_order_vin
from zakaz.stels import StelsObject
from zakaz.vehicle_catalog_match import visual_vin

_PLATE_LETTER = "[ABEKMHOPCTYXАВЕКМНОРСТУХ]"
_NAME_PLATE = re.compile(
    rf"(?<![а-яa-z0-9]){_PLATE_LETTER}[\s-]*[0-9]{{3}}[\s-]*"
    rf"{_PLATE_LETTER}[\s-]*{_PLATE_LETTER}[\s-]*[0-9]{{2,3}}(?![а-яa-z0-9])",
    re.IGNORECASE,
)
_VIN_MARKER_TEXT = r"(?<![^\W_])(?:VIN|ВИН)"
_VIN_MARKER = re.compile(rf"{_VIN_MARKER_TEXT}(?=[A-HJ-NPR-Z0-9])", re.IGNORECASE)
_FULL_VIN = re.compile(r"(?<![^\W_])[A-HJ-NPR-Z0-9]{17}(?![^\W_])", re.IGNORECASE)
_TAIL_TEXT = r"[A-HJ-NPR-Z]*[0-9]{6,8}"
_BARE_VIN_TAIL = re.compile(_TAIL_TEXT, re.IGNORECASE)
_MARKED_VIN_TAIL = re.compile(
    rf"{_VIN_MARKER_TEXT}[\s:№#=.-]*((?:[A-HJ-NPR-Z]\s+)?{_TAIL_TEXT})(?![^\W_])",
    re.IGNORECASE,
)

type _VinOwners = Mapping[str, Mapping[str, frozenset[str]]]


def label_plates(value: str) -> set[str]:
    return {plate for token in _NAME_PLATE.findall(value) if (plate := validated_plate(token))}


def _full_vins(value: str) -> set[str]:
    without_prefix = _VIN_MARKER.sub(" ", value)
    return {
        vin for token in _FULL_VIN.findall(without_prefix) if (vin := normalize_order_vin(token))
    }


def _vin_tails(value: str) -> set[str]:
    marked = set(_MARKED_VIN_TAIL.findall(value))
    unmarked = _NAME_PLATE.sub(" ", value).strip(" \t\r\n,;:()-/")
    if _BARE_VIN_TAIL.fullmatch(unmarked):
        marked.add(unmarked)
    return {tail.upper() for value in marked if (tail := "".join(value.split())).isascii()}


@dataclass
class _TrackerFields:
    direct_plates: set[str] = field(default_factory=set)
    name_plates: set[str] = field(default_factory=set)
    custom_name_plates: set[str] = field(default_factory=set)
    gosnumber_plates: set[str] = field(default_factory=set)
    full_vins: set[str] = field(default_factory=set)
    label_vins: set[str] = field(default_factory=set)
    vin_tails: set[str] = field(default_factory=set)

    @property
    def all_plates(self) -> set[str]:
        return (
            self.direct_plates | self.name_plates | self.custom_name_plates | self.gosnumber_plates
        )


@dataclass(frozen=True)
class StelsIdentityProfile:
    uid: str
    direct_plates: frozenset[str]
    name_plates: frozenset[str]
    custom_name_plates: frozenset[str]
    gosnumber_plates: frozenset[str]
    full_vins: frozenset[str]
    label_vins: frozenset[str]
    vin_tails: frozenset[str]
    owners: Mapping[str, frozenset[str]]
    vin_owners: _VinOwners = field(repr=False, compare=False)

    @property
    def label_plates(self) -> frozenset[str]:
        return self.name_plates | self.custom_name_plates

    @property
    def all_plates(self) -> frozenset[str]:
        return self.direct_plates | self.label_plates | self.gosnumber_plates

    @property
    def vin_suffixes(self) -> frozenset[str]:
        return frozenset(tail.lstrip("ABCDEFGHIJKLMNOPQRSTUVWXYZ") for tail in self.vin_tails)

    @property
    def candidate_plate(self) -> str | None:
        if self.direct_plates or len(self.label_plates) != 1 or len(self.all_plates) != 1:
            return None
        plate = next(iter(self.label_plates))
        if self.owners[plate] != {self.uid}:
            return None
        all_vins = self.full_vins | self.label_vins
        if len(all_vins) > 1 or (all_vins and not self.vin_agrees(next(iter(all_vins)))):
            return None
        return plate if self.full_vins or len(self.vin_suffixes) == 1 else None

    @property
    def fingerprint(self) -> str:
        compatible_peers = {
            hint: sorted(uids - {self.uid})
            for own_hint in self.full_vins | self.label_vins | self.vin_tails
            for hint, uids in self.vin_owners.get(own_hint[-6:], {}).items()
            if (own_hint.endswith(hint) or hint.endswith(own_hint)) and uids - {self.uid}
        }
        fields = [
            self.uid, sorted(self.direct_plates), sorted(self.name_plates),
            sorted(self.custom_name_plates), sorted(self.gosnumber_plates),
            sorted(self.full_vins), sorted(self.label_vins), sorted(self.vin_tails),
            {plate: sorted(owners) for plate, owners in self.owners.items()},
            compatible_peers,
        ]
        return hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()

    def vin_agrees(self, vin: str) -> bool:
        all_vins = self.full_vins | self.label_vins
        return (not all_vins or all_vins == {vin}) and all(
            vin.endswith(tail) for tail in self.vin_tails
        )

    def vin_claimed_by_other(self, vin: str) -> bool:
        return any(
            vin.endswith(hint) and uids - {self.uid}
            for hint, uids in self.vin_owners.get(vin[-6:], {}).items()
        )


def build_identity_profiles(objects: Iterable[StelsObject]) -> dict[str, StelsIdentityProfile]:
    """Collect per-field evidence for every UID and global ownership for its plate tokens."""
    fields = defaultdict(_TrackerFields)
    for obj in objects:
        item = fields[obj.uid]
        item.name_plates.update(label_plates(obj.name))
        item.custom_name_plates.update(label_plates(obj.custom_name))
        item.label_vins.update(_full_vins(obj.name) | _full_vins(obj.custom_name))
        direct = validated_plate(obj.plate)
        if direct:
            item.direct_plates.add(direct)
            continue
        item.gosnumber_plates.update(label_plates(obj.plate))
        item.full_vins.update(_full_vins(obj.plate))
        item.vin_tails.update(_vin_tails(obj.plate))

    ownership = defaultdict(set)
    vin_ownership = defaultdict(lambda: defaultdict(set))
    for uid, item in fields.items():
        for plate in item.all_plates:
            ownership[plate].add(uid)
        for hint in item.full_vins | item.label_vins | item.vin_tails:
            vin_ownership[hint[-6:]][hint].add(uid)
    owners = {plate: frozenset(uids) for plate, uids in ownership.items()}
    vin_owners: _VinOwners = MappingProxyType({
        suffix: MappingProxyType({hint: frozenset(uids) for hint, uids in hints.items()})
        for suffix, hints in vin_ownership.items()
    })
    return {
        uid: StelsIdentityProfile(
            uid=uid,
            direct_plates=frozenset(item.direct_plates),
            name_plates=frozenset(item.name_plates),
            custom_name_plates=frozenset(item.custom_name_plates),
            gosnumber_plates=frozenset(item.gosnumber_plates),
            full_vins=frozenset(item.full_vins),
            label_vins=frozenset(item.label_vins),
            vin_tails=frozenset(item.vin_tails),
            owners=MappingProxyType({plate: owners[plate] for plate in item.all_plates}),
            vin_owners=vin_owners,
        )
        for uid, item in fields.items()
    }


@dataclass(frozen=True)
class IdentityCatalogCard:
    plate: str | None
    car_code: str
    vin: str | None = None


@dataclass(frozen=True)
class IdentityOrder:
    plate: str
    vin: str | None
    vin_conflict: bool = False
    car_code: str | None = None
    evidence: Mapping[str, object] | None = None


@dataclass(frozen=True)
class StelsIdentityMatch:
    uid: str
    plate: str
    car_code: str
    vin: str
    source: str


def build_catalog_index(
    cards: Iterable[IdentityCatalogCard],
) -> dict[str, tuple[IdentityCatalogCard, ...]]:
    by_plate = defaultdict(list)
    for card in cards:
        if plate := validated_plate(card.plate):
            by_plate[plate].append(card)
    return {plate: tuple(entries) for plate, entries in by_plate.items()}


def _card_agrees(card: IdentityCatalogCard, vin: str) -> bool:
    return bool(card_code(card.car_code)) and (
        card.vin is None or normalize_order_vin(card.vin) == vin
    )


def cached_identity_is_current(
    match: StelsIdentityMatch,
    profile: StelsIdentityProfile | None,
    fingerprint: str,
    catalog: Mapping[str, tuple[IdentityCatalogCard, ...]],
) -> bool:
    """Check current STELS and catalog evidence using the saved history decision."""
    cards = catalog.get(match.plate, ())
    return bool(
        profile and profile.uid == match.uid and profile.candidate_plate == match.plate
        and profile.fingerprint == fingerprint and profile.vin_agrees(match.vin)
        and not profile.vin_claimed_by_other(match.vin) and len(cards) == 1
        and card_code(cards[0].car_code) == card_code(match.car_code)
        and _card_agrees(cards[0], match.vin)
    )


def official_identity_agrees(
    match: StelsIdentityMatch, profile: StelsIdentityProfile | None,
) -> bool:
    """Check a previously inferred link when STELS now supplies a standard registration."""
    return bool(
        profile and profile.uid == match.uid and profile.direct_plates == {match.plate}
        and profile.label_plates == profile.all_plates == {match.plate}
        and profile.owners[match.plate] == {match.uid} and profile.vin_agrees(match.vin)
        and not profile.vin_claimed_by_other(match.vin)
    )


@dataclass
class _PlateHistory:
    order_vins: set[str] = field(default_factory=set)
    evidence_vins: set[str] = field(default_factory=set)
    car_codes: set[str] = field(default_factory=set)
    conflict: bool = False


def _index_orders(
    orders: Iterable[IdentityOrder],
) -> tuple[dict[str, _PlateHistory], dict[str, set[str]], set[str]]:
    histories = defaultdict(_PlateHistory)
    codes_by_vin = defaultdict(set)
    all_vins = set()
    for order in orders:
        vin = normalize_order_vin(order.vin)
        evidence = order.evidence or {}
        evidence_vins = {
            value for field_name in ("master_vin", "raw_vin", "printed_vin")
            if (value := visual_vin(evidence.get(field_name)))
        }
        code = card_code(order.car_code or "")
        known_vins = evidence_vins | ({vin} if vin else set())
        all_vins.update(known_vins)
        if code:
            for known_vin in known_vins:
                codes_by_vin[known_vin].add(code)
        if plate := validated_plate(order.plate):
            history = histories[plate]
            if vin:
                history.order_vins.add(vin)
            if code:
                history.car_codes.add(code)
            history.evidence_vins.update(evidence_vins)
            history.conflict |= (
                order.vin_conflict or evidence.get("status") == "revoked"
                or evidence.get("unique_vin_for_plate") is False
            )
    return histories, codes_by_vin, all_vins


def propose_identity_matches(
    profiles: Mapping[str, StelsIdentityProfile],
    catalog: Iterable[IdentityCatalogCard],
    orders: Iterable[IdentityOrder],
) -> dict[str, StelsIdentityMatch]:
    """Use one uncontradicted order VIN and one current card to propose each link."""
    cards = tuple(catalog)
    catalog_by_plate = build_catalog_index(cards)
    history, codes_by_vin, all_vins = _index_orders(orders)
    for card in cards:
        if vin := normalize_order_vin(card.vin):
            all_vins.add(vin)
            if code := card_code(card.car_code):
                codes_by_vin[vin].add(code)
    vins_by_suffix = defaultdict(set)
    for vin in all_vins:
        for length in (6, 7, 8):
            suffix = vin[-length:]
            if suffix.isdigit():
                vins_by_suffix[suffix].add(vin)

    current_plates_by_vin = defaultdict(set)
    for plate in catalog_by_plate.keys() & history.keys():
        evidence = history[plate]
        for vin in evidence.order_vins | evidence.evidence_vins:
            current_plates_by_vin[vin].add(plate)

    matches = {}
    for uid, profile in sorted(profiles.items()):
        plate = profile.candidate_plate
        if plate is None or len(cards_for_plate := catalog_by_plate.get(plate, ())) != 1:
            continue
        orders_for_plate = history.get(plate)
        if (
            orders_for_plate is None or orders_for_plate.conflict
            or len(orders_for_plate.order_vins) != 1
        ):
            continue
        vin = next(iter(orders_for_plate.order_vins))
        card = cards_for_plate[0]
        code = card_code(card.car_code)
        known_codes = codes_by_vin.get(vin, set())
        if (
            not _card_agrees(card, vin) or not profile.vin_agrees(vin)
            or profile.vin_claimed_by_other(vin) or orders_for_plate.evidence_vins - {vin}
            or (orders_for_plate.car_codes | known_codes) - {code}
            or (len(current_plates_by_vin[vin]) > 1 and known_codes != {code})
        ):
            continue
        source = "stels_full_vin"
        if not profile.full_vins:
            suffix = next(iter(profile.vin_suffixes))
            if vins_by_suffix[suffix] != {vin}:
                continue
            source = "stels_vin_suffix"
        matches[uid] = StelsIdentityMatch(uid, plate, card.car_code, vin, source)

    counts = Counter(match.vin for match in matches.values())
    return {uid: match for uid, match in matches.items() if counts[match.vin] == 1}
