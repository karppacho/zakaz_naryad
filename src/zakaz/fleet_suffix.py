"""Per-vehicle, negative-first checks for STELS registrations containing VIN tails."""

from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from zakaz.contract_check_source import BASES
from zakaz.one_c_search import validated_plate
from zakaz.order_vin import normalize_order_vin


@dataclass(frozen=True)
class SuffixCheck:
    ready: bool
    eligible_vins: frozenset[str]
    blocked_plates: frozenset[str]
    tail_owners: Mapping[str, str | None]

    def contradicts(self, plate: str, suffix: str) -> bool:
        # A cached VIN can be missing from today's directory. A missing value
        # is not evidence against it; another owner or disputed tail is.
        return plate in self.blocked_plates or self.tail_owners.get(suffix[-6:], plate) != plate


def check_suffixes(snapshots: Iterable[Mapping], *, at: datetime | None = None) -> SuffixCheck:
    """Require fresh directories, not perfect spelling on every unrelated car.

    Only strict VINs can win. A visual spelling, rejected ending, duplicate,
    or unidentified owner can veto a candidate. The cache doesn't know whether
    STELS supplied 6, 7 or 8 digits, so always test the shortest possible tail.
    """
    ready = True
    bases = set()
    blocked = set()
    unproved = set()
    owners = defaultdict(set)
    vins = defaultdict(set)
    rejected_tails = set()
    for snapshot in snapshots:
        base = snapshot["base"]
        if base in bases:
            ready = False
        bases.add(base)
        if at is not None:
            try:
                stamp = datetime.fromisoformat(snapshot["captured_at"])
                if stamp.utcoffset() is None or not at - timedelta(hours=26) <= stamp <= at:
                    ready = False
            except (KeyError, TypeError, ValueError):
                ready = False
        rows = snapshot["vehicles"]
        codes = Counter("".join((r.get("code") or "").split()) for r in rows)
        seen = set()
        has_values = False
        for row in rows:
            plate = validated_plate(row.get("plate", row.get("registration")))
            code = "".join((row.get("code") or "").split())
            raw = row.get("vin")
            vin = normalize_order_vin(raw)
            visual = normalize_order_vin(row.get("vin_visual"))
            issue = row.get("vin_issue")
            if plate:
                if not code or codes[code] != 1 or plate in seen or visual or issue:
                    blocked.add(plate)
                if not vin:
                    unproved.add(plate)
                seen.add(plate)
            if raw == "" and not visual and not issue:
                continue
            if not vin and not visual and not issue:
                # Missing column / old snapshot: no record of what was read.
                ready = False
                continue
            if issue:
                if hint := row.get("vin_tail_hint"):
                    rejected_tails.add(hint)
                elif not plate:
                    ready = False
                continue
            key = vin or visual
            has_values = True
            tail = key[-6:]
            if tail.isdigit():
                owners[tail].add((key, plate))
                if visual:
                    rejected_tails.add(tail)
            if vin and plate:
                vins[plate].add(vin)
        if not has_values:
            ready = False

    ready = ready and bases == set(BASES)
    eligible = set()
    for plate, values in vins.items():
        if len(values) != 1:
            blocked.add(plate)
            continue
        vin = next(iter(values))
        tail = vin[-6:]
        if tail in rejected_tails or owners.get(tail) != {(vin, plate)}:
            blocked.add(plate)
        elif ready and plate not in blocked and plate not in unproved:
            eligible.add(vin)
    tail_owners = {tail: next(iter(claims))[1] if len(claims) == 1 else None
                   for tail, claims in owners.items()}
    tail_owners.update(dict.fromkeys(rejected_tails))
    return SuffixCheck(ready, frozenset(eligible), frozenset(blocked), tail_owners)
