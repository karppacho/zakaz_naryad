"""A reconciliation can read an existing card or repair it once, never create a second card."""
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zakaz import one_c_recheck as rc
from zakaz.one_c_fill import FillHeader, FillPlan
from zakaz.one_c_fill_evidence import SaveControl, SavedReadback, SaveEvidence
from zakaz.one_c_search import OrderCandidate, OrderChoices
from zakaz.one_c_worker import OneCReadError

DATE = "15.12.2026 10:54:36"
NUMBER = "26121580003"
PLATE = "А123ВС000"
ORDER = OrderCandidate(NUMBER, DATE, PLATE)
OBSERVED = SavedReadback(276967, "Ремонт завершен")


@pytest.fixture
def flow(monkeypatch):
    header = FillHeader(rc.timestamp(DATE).date(), PLATE, None, "Kia Rio", 276967, "проверка", False,
                        recovered_plate_certificate="1234567890")
    plan = FillPlan(header, (), (), (), payable_total=0, supplier_pdf=True, write_requested=True)
    evidence = SaveEvidence(276967, before_click_mileage=276967, response_mileage=276967,
                            document_date=DATE, before_click_document_date=DATE,
                            register_before_complete=True, issue="readback_unconfirmed",
                            before_click_status=OBSERVED.status, response_status=OBSERVED.status)
    browser = Mock()
    browser._page.return_value.frames = []
    read = Mock(return_value=(OBSERVED, False))
    monkeypatch.setattr(rc, "_inspect", read)
    permit = Mock(return_value=True)
    stop = threading.Event()

    def run(number=NUMBER, **changes):
        control = SaveControl(permit, Mock(), replace(evidence, **changes))
        return rc.recheck_order(browser, plan, number, control, stop)

    yield SimpleNamespace(run=run, browser=browser, read=read, permit=permit, stop=stop)
    browser.save_test_order.assert_not_called()


def test_auto_read_only(flow):
    result = flow.run()
    assert result.saved_number == NUMBER and result.save_evidence.readback_mileage == 276967
    assert result.save_evidence.saved_status_confirmed and result.save_evidence.issue is None
    assert flow.read.call_count == 1 and flow.read.call_args.args[-1] is None
    flow.permit.assert_not_called()


def test_repair_requires_fresh_read_and_single_permission(flow):
    def inspect(*args):
        authorize = args[-1]
        if authorize:
            assert authorize() and not authorize()
            return OBSERVED, True
        return OBSERVED, False
    flow.read.side_effect = inspect
    result = flow.run(recheck_manual=True)
    assert result.saved_number == NUMBER and result.save_evidence.repair_started
    assert flow.read.call_count == 2 and flow.permit.call_count == 1
    assert flow.permit.call_args.args[0].candidate_number == NUMBER


def test_repair_started_on_prior_run_can_only_read(flow):
    flow.run(repair_started=True, recheck_manual=True)
    assert flow.read.call_args.args[-1] is None


def test_wrong_day_must_not_generate_a_pdf_for_the_planned_day(flow):
    wrong = "14.12.2026 10:54:36"
    with pytest.raises(OneCReadError, match="Дата документа"):
        flow.run(document_date=wrong, before_click_document_date=wrong, recheck_manual=True)
    flow.read.assert_not_called()
    flow.permit.assert_not_called()


@pytest.mark.parametrize("reason", ["missing", "ambiguous", "conflict", "date", "cancelled", "other", "partial"])
def test_never_creates_a_replacement(flow, monkeypatch, reason):
    number = NUMBER
    changes = {}
    if reason in {"ambiguous", "other", "partial"}:
        number = None
        changes["document_date"] = None
        choices = OrderChoices((ORDER, ORDER) if reason == "ambiguous" else (ORDER,), reason != "partial")
        monkeypatch.setattr(rc, "find_orders", Mock(return_value=choices))
        if reason == "other":
            changes["candidate_number"] = "26121580004"
    if reason == "missing":
        flow.read.side_effect = OneCReadError("Пустой журнал")
    if reason == "conflict":
        changes["candidate_number"] = "26121580004"
    if reason == "date":
        changes["document_date"] = "15.12.2026"
    if reason == "cancelled":
        flow.stop.set()
    with pytest.raises(OneCReadError):
        flow.run(number, **changes)
    flow.permit.assert_not_called()
    if reason != "missing":
        flow.read.assert_not_called()


def test_unconfirmed_number_is_a_lead_not_a_repair_permit(flow, monkeypatch):
    monkeypatch.setattr(rc, "find_orders", Mock(return_value=OrderChoices((ORDER,), True)))
    result = flow.run(None, document_date=None, candidate_number=NUMBER, recheck_manual=True)
    assert result.saved_number == NUMBER and flow.read.call_args.args[-1] is None
    flow.permit.assert_not_called()


@pytest.mark.parametrize("observed", [SavedReadback(276966, "Ремонт завершен"), SavedReadback(276967, "Открыта")])
def test_bad_readback_cannot_produce_a_receipt(flow, observed):
    flow.read.return_value = observed, False
    with pytest.raises(OneCReadError):
        flow.run()


@pytest.mark.parametrize("reason", ["confirmed", "unknown", "possible", "partial", "number", "same_mileage"])
def test_fresh_entry_requires_proven_unsent_and_a_complete_duplicate_check(monkeypatch, reason):
    browser = Mock()
    browser._page.return_value.frames = []
    header = FillHeader(rc.timestamp(DATE).date(), PLATE, None, "Kia Rio", 276967, "масло", False,
                        recovered_plate_certificate="1234567890")
    plan = FillPlan(header, (), (), (), payable_total=0, supplier_pdf=True, write_requested=True)
    evidence = SaveEvidence(276967, before_click_document_date=DATE, issue="save_not_sent")
    if reason == "number":
        evidence = replace(evidence, candidate_number=NUMBER)
    if reason == "unknown":
        evidence = replace(evidence, issue="readback_unconfirmed")
    older = replace(ORDER, date="14.12.2026 10:54:36", mileage=276967 if reason == "same_mileage" else 260000)
    choices = OrderChoices((ORDER if reason == "possible" else older,), reason != "partial")
    monkeypatch.setattr(rc, "find_orders", Mock(return_value=choices))
    if reason == "confirmed":
        assert rc.confirm_unsent_retry(browser, plan, evidence, threading.Event()) == {NUMBER}
    else:
        with pytest.raises(OneCReadError):
            rc.confirm_unsent_retry(browser, plan, evidence, threading.Event())
