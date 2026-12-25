"""The durable evidence produced by one native Save attempt."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

STATUS_ISSUES = ("response_status_mismatch", "readback_status_mismatch", "readback_status_unconfirmed")
UNCONFIRMED_FIELDS = (*STATUS_ISSUES, "maintenance_unconfirmed")
HELD_MILEAGE_WAIT_EXPIRED = "held_mileage_wait_expired"


def is_completed_status(value: str | None) -> bool:
    value = re.sub(r"\s+\([0-9 ]+\)$", "", (value or "").strip())
    return " ".join(value.casefold().replace("ё", "е").split()) == "ремонт завершен"


@dataclass(frozen=True)
class SaveEvidence:
    planned_mileage: int | None
    before_click_mileage: int | None = None
    response_mileage: int | None = None
    readback_mileage: int | None = None
    document_date: str | None = None
    before_click_document_date: str | None = None
    register_before_complete: bool = False
    issue: str | None = None
    window_step: str | None = None
    window_text: str | None = None
    candidate_number: str | None = None
    before_click_status: str | None = None
    response_status: str | None = None
    readback_status: str | None = None
    failure_stage: str | None = None
    open_order_number: str | None = None
    status_after_selection: str | None = None
    status_after_fill: str | None = None
    closing_order_number: str | None = None
    closed_order_number: str | None = None
    closing_order_date: str | None = None
    closing_order_certificate: str | None = None
    closing_order_model: str | None = None
    closed_order_verified_only: bool = False
    mileage_rejected: bool = False
    one_c_mileage: int | None = None
    original_document_mileage: int | None = None
    mileage_corrected: bool = False
    mileage_question_message_id: int | None = None
    held_form_token: str | None = None
    recheck_count: int = 0
    recheck_pending: bool = False
    repair_started: bool = False
    recheck_manual: bool = False
    automatic_mileage_minimum: int | None = None

    @property
    def actual_mileage(self) -> int | None:
        return self.readback_mileage if self.readback_mileage is not None else self.response_mileage

    @property
    def mileage_discrepancy(self) -> bool:
        return (self.document_date is not None and self.actual_mileage is not None
                and self.planned_mileage is not None and self.actual_mileage != self.planned_mileage)

    @property
    def saved_status_confirmed(self) -> bool:
        return (is_completed_status(self.before_click_status) and is_completed_status(self.readback_status)
                and (self.response_status is None or is_completed_status(self.response_status)))


@dataclass(frozen=True)
class SavedReadback:
    mileage: int | None
    status: str | None


_Result = TypeVar("_Result")


@dataclass(frozen=True)
class SaveControl(Generic[_Result]):
    """Keep the old zero-argument permit callable available to existing adapters."""

    permit: Callable[[SaveEvidence | None], _Result]
    checkpoint: Callable[[SaveEvidence, str | None], _Result]
    prior_evidence: SaveEvidence | None = None
    retain_mileage_form: bool = False

    def __call__(self) -> _Result:
        return self.permit(None)


def observed_mileage(value: str | None) -> int | None:
    """Record an explicitly displayed zero, not an empty or malformed field."""
    digits = "".join((value or "").split())
    return int(digits) if digits.isascii() and digits.isdigit() and len(digits) <= 10 else None
