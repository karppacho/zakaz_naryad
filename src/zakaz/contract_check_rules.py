"""Reconcile the current driver and the contract register from one 1C database."""

import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from zakaz.contract_check_source import (
    ContractSourceError,
    _document_date,
    normalize_contract_plate,
)
from zakaz.contract_check_source import _day as _source_day
from zakaz.domain import normalize_plate

_ACTIVE_STATUSES = {"действующий", "active"}
_INACTIVE_STATUSES = {"расторгнут", "окончание срока действия", "terminated", "inactive"}
_SUPPLEMENT_STATUSES = {"дополнительное соглашение", "допсоглашение", "supplemental"}
_PRIMARY_KINDS = {"", "primary", "основной", "договор", "договор аренды"}
_TECHNICAL_STATES = {
    "extension_unverified", "invalid_extension", "invalid_contract_dates",
    "contract_status_unknown", "contract_kind_unknown", "contract_number_missing",
}
_DATE_FIELDS = ("document_date", "starts_on", "ends_on", "extended_to", "effective_ends_on")
_CONTRACT_COLUMNS = {
    "number": ("Номер",),
    "driver": ("Водитель", "ФИО"),
    "status": ("Статус",),
    "kind": ("Вид", "Вид договора", "Вид документа"),
    "contract_id": ("Ссылка",),
    "parent_contract_id": (),
    "parent_contract_number": ("Договор-основание",),
    "parent_contract_date": (),
    "parent_contract_reference": ("Договор-основание",),
    "document_date": ("Дата",),
    "starts_on": ("Начало действия",),
    "ends_on": ("Окончание действия",),
    "extended_to": ("Продлен до", "Продлён до"),
}
Row = Mapping[str, object]
Evidence = dict[str, Any]


class ContractCheckInputError(ValueError):
    """The inputs cannot serve as a unique snapshot of the requested database."""


def _column(row: Row, name: str, *aliases: str) -> object:
    for key in (name, *aliases):
        if key in row:
            return row[key]
    return None


def _text(value: object) -> str:
    return "" if value is None else " ".join(unicodedata.normalize("NFC", str(value)).split())


def _key(value: object) -> str:
    return _text(value).casefold().replace("ё", "е")


def _driver_tag(word: str) -> bool:
    """Only a standalone trailing registration or a short 1C annotation."""
    if not any(ch.isdigit() for ch in word):
        return False
    if re.fullmatch(r"[0-9]{3}|[а-яa-z][0-9]", word):
        return True
    if len(word) == 6 and re.fullmatch(r"[АВЕКМНОРСТУХ][0-9]{3}[АВЕКМНОРСТУХ]{2}", normalize_plate(word)):
        return True
    return bool(normalize_contract_plate(word))


def _name(value: object) -> str:
    parts = _key(value).split()
    # Vehicle identity comes from the actual plate fields, not the name tag.
    if len(parts) >= 3 and _driver_tag(parts[-1]):
        parts.pop()
    if len(parts) < 2:
        return ""
    for part in parts:
        pieces = re.split("[-'’]", part)
        if len(part) < 2 or not all(piece.isalpha() for piece in pieces):
            return ""
    return " ".join(parts)


def _driver_comparison(value: object) -> str:
    # Preserve differences between invalid names rather than merging all of them.
    return _name(value) or _key(value)


def _day(value: object, *, strict: bool = False) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = _text(value)
    if not raw:
        return None
    if strict:
        try:
            parsed = _source_day(raw)
        except ContractSourceError:
            return None
        return date.fromisoformat(parsed) if parsed else None
    try:
        return datetime.fromisoformat(raw).date()
    except ValueError:
        try:
            return datetime.strptime(raw.split(" ", 1)[0], "%d.%m.%Y").date()
        except ValueError:
            return None


def _verified(value: object) -> bool:
    return value is True or _key(value) in {"true", "1", "да"}


def _validate_base(row: Row, base: str) -> None:
    row_base = _text(_column(row, "base", "База"))
    if row_base and _key(row_base) != _key(base):
        raise ContractCheckInputError(f"Expected database {base}, got {row_base}")


def _contract_state(row: Evidence, as_of: date, *, journal: bool) -> tuple[str, date | None]:
    status = _key(row["status"])
    starts, ends = (_day(row[key], strict=journal) for key in ("starts_on", "ends_on"))
    kind = _key(row["kind"])
    supplement = status in _SUPPLEMENT_STATUSES or kind in _SUPPLEMENT_STATUSES
    future = starts is not None and starts > as_of
    if future and (not journal or supplement):
        return "future", ends
    if supplement:
        if status in _INACTIVE_STATUSES or (ends and ends != date.min and ends < as_of):
            return "inactive_supplement", ends
        return "supplement_pending", ends
    if status in _INACTIVE_STATUSES:
        return "inactive", ends
    if status not in _ACTIVE_STATUSES:
        return "contract_status_unknown", ends
    if kind not in _PRIMARY_KINDS:
        return "contract_kind_unknown", ends
    if not row["number"]:
        return "contract_number_missing", ends
    if not starts or not ends or date.min in (starts, ends) or ends < starts:
        return "invalid_contract_dates", ends
    if future:
        return "future", ends
    if journal:
        return ("current" if as_of <= ends else "expired"), ends

    if ends < as_of and not row["card_checked"]:
        return "extension_unverified", None
    extension = _day(row["extended_to"])
    if row["card_checked"] and row["extended_to"] and extension is None:
        return "invalid_extension", None
    effective_end = max(ends, extension or ends) if row["card_checked"] else ends
    return ("current" if as_of <= effective_end else "expired"), effective_end


def _read_contract(row: Row, base: str, as_of: date, source: str, *, journal: bool) -> Evidence:
    vehicle = _text(_column(row, "vehicle", "ТС", "Автомобиль"))
    raw_plate = _text(_column(row, "plate", "Гос. номер", "Госномер", "ГРЗ")) or vehicle
    evidence: Evidence = {
        key: _text(_column(row, key, *aliases)) for key, aliases in _CONTRACT_COLUMNS.items()
    }
    evidence.update(
        base=base, source=_text(row.get("source")) or source, vehicle=vehicle,
        plate=normalize_contract_plate(raw_plate), plate_raw=raw_plate,
        card_checked=_verified(_column(row, "card_checked", "Карточка проверена")),
    )
    if journal:
        # The export already accounts for extensions; do not attach card-only dates.
        evidence["extended_to"] = None
    evidence["state"], effective = _contract_state(evidence, as_of, journal=journal)
    # The card lookup needs the exact document moment, including the time of day.
    evidence["document_date"] = evidence["document_date"] or None
    for key in ("starts_on", "ends_on", "extended_to"):
        parsed = _day(evidence[key], strict=journal)
        evidence[key] = parsed.isoformat() if parsed else evidence[key] or None
    evidence["effective_ends_on"] = effective.isoformat() if effective else None
    return evidence


def _link_supplements(contracts: list[Evidence]) -> None:
    """Amendments document a primary contract and cannot create an independent match."""
    for supplement in contracts:
        if supplement["state"] != "supplement_pending":
            continue
        parent_id = supplement["parent_contract_id"]
        parent_number = supplement["parent_contract_number"]
        parent_date = supplement["parent_contract_date"]
        driver_key = _name(supplement["driver"])
        if supplement["parent_contract_reference"] and not (parent_id or parent_number):
            supplement["state"] = "supplement_unresolved"
            continue
        parents = [
            row for row in contracts
            if row["state"] == "current" and driver_key and _name(row["driver"]) == driver_key
            and (not parent_id or _key(parent_id) == _key(row["contract_id"]))
            and (not parent_number or _key(parent_number) == _key(row["number"]))
            and (not parent_date or parent_date == row["document_date"])
        ]
        if len(parents) == 1:
            supplement["state"] = "supplement_linked" if parent_id or parent_number else "supplement_unlinked"
        else:
            supplement["state"] = "supplement_unresolved"


def _resolve(
    driver: str, contracts: list[Evidence], *, journal: bool,
) -> tuple[str, list[str], list[Evidence], list[Evidence]]:
    driver_key = _name(driver)
    current = [row for row in contracts if row["state"] == "current"]
    if not driver_key:
        if driver:
            return "ambiguous", ["driver_name_incomplete"], current, []
        return "missing_driver", ["driver_missing"], current, []

    same = [row for row in contracts if _name(row["driver"]) == driver_key]
    own_current = [row for row in same if row["state"] == "current"]
    own_expired = [row for row in same if row["state"] == "expired"]
    own_addons = [row for row in same if row["state"] == "supplement_unresolved"]
    registry = [row for row in same if row["state"] in {"expired", "supplement_unlinked"}]
    if len(own_current) > 1:
        return "ambiguous", ["multiple_current_contracts"], own_current, registry

    # A full different name cannot compete with a current exact match.
    relevant = [row for row in contracts if _name(row["driver"]) in {"", driver_key}]
    if not own_current:
        relevant = contracts
    pending = [row for row in relevant if row["state"] in _TECHNICAL_STATES]
    if pending:
        reasons = sorted({row["state"] for row in pending})
        if journal and reasons == ["invalid_contract_dates"]:
            return "ambiguous", reasons, pending, registry
        return "unverified", reasons, pending, registry
    if own_addons:
        return "ambiguous", ["supplement_without_unique_parent"], own_addons + own_current, registry
    unknown_driver = [row for row in current if not _name(row["driver"])]
    if own_current:
        if unknown_driver:
            return "ambiguous", ["contract_driver_name_incomplete"], own_current + unknown_driver, registry
        return "ok", [], own_current, registry

    unlinked = [row for row in contracts if row["state"] == "supplement_unresolved"]
    if len(current) > 1:
        outcome, reason, competing = "ambiguous", "multiple_current_contracts", current
    elif unknown_driver:
        outcome, reason, competing = "ambiguous", "contract_driver_name_incomplete", current
    elif unlinked:
        outcome, reason, competing = "ambiguous", "supplement_without_unique_parent", unlinked + current
    elif current:
        outcome, reason, competing = "driver_mismatch", "other_driver_current_contract", current
    else:
        outcome, reason, competing = "no_contract", "no_current_contract", []

    if own_expired:
        reasons = ["active_status_expired", reason] if competing else ["active_status_expired"]
        return "expired", reasons, own_expired + competing, []
    return outcome, [reason], competing, []


def _findings(outcome: str, reasons: list[str], contracts: list[Evidence]) -> list[Evidence]:
    if outcome == "expired" and len(reasons) > 1:
        primary, secondary = reasons
        return [
            {"outcome": "expired", "reasons": [primary],
             "contracts": [row for row in contracts if row["state"] == "expired"]},
            {"outcome": "driver_mismatch" if secondary == "other_driver_current_contract" else "ambiguous",
             "reasons": [secondary],
             "contracts": [row for row in contracts if row["state"] != "expired"]},
        ]
    return [{"outcome": outcome, "reasons": reasons, "contracts": contracts}]


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _digest(value: object) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _contract_comparison(row: Evidence) -> dict[str, str]:
    return {
        key: _driver_comparison(row[key]) if key == "driver" else _key(row[key]) for key in (
            "number", "driver", "status", "kind", "state", "contract_id",
            "parent_contract_id", "parent_contract_number", "parent_contract_date",
            "parent_contract_reference", *_DATE_FIELDS,
        )
    }


def _business_contract_comparison(row: Evidence) -> dict[str, str]:
    # A legacy card and the new journal can record the same end date differently.
    # Keep the effective date and document identity, not display text or form IDs.
    result = {
        key: _driver_comparison(row.get(key)) if key == "driver" else _key(row.get(key)) for key in (
            "number", "driver", "status", "kind", "state", "starts_on", "parent_contract_number",
        )
    }
    effective_end = None if row.get("state") == "invalid_contract_dates" else row.get("effective_ends_on")
    result["ends_on"] = _key(effective_end or row.get("ends_on"))
    for key in ("document_date", "parent_contract_date"):
        raw = _text(row.get(key))
        if raw:
            try:
                raw = _document_date(raw)
            except ContractSourceError:
                pass
        result[key] = raw
    if row.get("state") == "supplement_unresolved" and not row.get("parent_contract_number"):
        result["unresolved_parent"] = _key(row.get("parent_contract_reference") or row.get("parent_contract_id"))
    return result


def _comparison_rows(rows: list[Evidence], *, journal: bool) -> list[dict[str, str]]:
    compare = _business_contract_comparison if journal else _contract_comparison
    return sorted(map(compare, rows), key=_json)


def journal_case_comparison(vehicle: Evidence, *, registry: bool = False) -> list:
    """Compare persisted evidence without reclassifying the legacy snapshot."""
    division = _key(vehicle["division"])
    if registry:
        return [division, _comparison_rows(vehicle.get("registry_contracts", []), journal=True)]
    if "findings" not in vehicle:
        # Older callers could archive a fingerprint without the deciding evidence.
        return [division, vehicle["fingerprint"], vehicle["outcome"]]
    deciding = [row for finding in vehicle["findings"] for row in finding["contracts"]]
    return [
        division, _driver_comparison(vehicle["driver"]), vehicle["outcome"], vehicle["reasons"],
        _comparison_rows(deciding, journal=True),
    ]


def reconcile_contracts(
    *,
    base: str,
    as_of: date,
    status_rows: Iterable[Row],
    contract_rows: Iterable[Row],
    source: str = "",
    limitations: Iterable[str] = (),
    deadline_source: str = "cards",
) -> Evidence:
    """Resolve all on-line vehicles from a pair of freshly read, same-base lists.

    Consumers must keep prior results when `complete` is false. Technical issues contain the
    contract evidence needed for a reread. Source labels and dates of runs are kept out of
    per-vehicle fingerprints so daily comparisons only surface changed evidence.

    Verified cards can extend a legacy deadline. In direct packages, the journal end
    already includes any extension and is the only authority for the deadline.
    """
    base = _text(base)
    if not base:
        raise ContractCheckInputError("The snapshot must specify a database")
    if not isinstance(as_of, date) or isinstance(as_of, datetime):
        raise ContractCheckInputError("The snapshot must specify a date")
    if deadline_source not in ("cards", "journal"):
        raise ContractCheckInputError("Unknown source of contract deadlines")
    journal = deadline_source == "journal"
    vehicles = {}
    for row in status_rows:
        _validate_base(row, base)
        status = _text(_column(row, "status", "Статус"))
        if not status:
            raise ContractCheckInputError("Missing vehicle status")
        if _key(status) not in {"на линии", "on_line"}:
            continue
        plate_raw = _text(_column(row, "plate", "Гос. номер", "Госномер", "ГРЗ"))
        plate = normalize_contract_plate(plate_raw)
        if not plate:
            raise ContractCheckInputError(f"Invalid on-line vehicle plate: {plate_raw!r}")
        if plate in vehicles:
            raise ContractCheckInputError(f"Duplicate on-line vehicle plate: {plate}")
        vehicles[plate] = {
            "base": base, "source": _text(row.get("source")) or source,
            "plate": plate, "plate_raw": plate_raw, "status": status,
            "driver": _text(_column(row, "driver", "Водитель", "ФИО")),
            "division": _text(_column(row, "division", "Подразделение")),
        }

    by_plate: dict[str, list[Evidence]] = defaultdict(list)
    unlinked_contracts = []
    for row in contract_rows:
        _validate_base(row, base)
        contract = _read_contract(row, base, as_of, source, journal=journal)
        if contract["plate"]:
            by_plate[contract["plate"]].append(contract)
        else:
            unlinked_contracts.append(contract)
    unlinked_contracts.sort(key=_json)
    # Unmatched documents are reported separately, never assigned by driver name.
    # Only failures verifying an on-line vehicle block its database's snapshot.
    issues = []
    result_vehicles = []
    for plate, vehicle in sorted(vehicles.items()):
        contracts = by_plate[plate]
        _link_supplements(contracts)
        contracts.sort(key=_json)
        outcome, reasons, deciding, registry = _resolve(vehicle["driver"], contracts, journal=journal)
        if outcome == "unverified":
            issues.extend(
                {"plate": plate, "reason": reason,
                 "contracts": [row for row in deciding if row["state"] == reason]}
                for reason in reasons
            )
        case_key = f"{_key(base)}:{plate}"
        vehicle.update(
            case_key=case_key, outcome=outcome, reasons=reasons, contracts=contracts,
            findings=_findings(outcome, reasons, deciding),
            selected_contract=deciding[0] if len(deciding) == 1
            and outcome in {"ok", "expired", "driver_mismatch"} else None,
            registry_contracts=registry,
            registry_fingerprint=_digest(_comparison_rows(registry, journal=journal)) if registry else None,
            fingerprint=_digest([
                case_key, _key(vehicle["division"]), _driver_comparison(vehicle["driver"]), outcome,
                reasons, _comparison_rows(deciding, journal=journal),
            ]),
        )
        result_vehicles.append(vehicle)
    result = {
        "base": base, "as_of": as_of.isoformat(), "source": source, "limitations": list(limitations),
        "complete": not issues, "issues": issues, "vehicles": result_vehicles,
        "unlinked_contracts": unlinked_contracts,
    }
    if journal:
        result["deadline_source"] = deadline_source
    return result
