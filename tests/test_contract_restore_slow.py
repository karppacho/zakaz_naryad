"""Exercise restoration after the return click using a controllable 1C redraw."""

import logging
import os
from types import SimpleNamespace

import pytest
import test_contract_baseline_regression as baseline
from test_contract_check_browser import _HOME, _JOURNAL, _ORDER, URL, SharedWorkspace

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

edge = baseline.edge
journal = baseline.journal


class RedrawingWorkspace(SharedWorkspace):
    def __init__(self, origin, outcome, clock):
        super().__init__(origin)
        self.outcome = outcome
        self.clock = clock

    def evaluate(self, script, request):
        if self.actions[-1:] == [("click", "origin")]:
            operation = request["operation"]
            if self.outcome == "lost-lease" and self.clock.now >= 4:
                return None
            ready = self.outcome == "restored" and self.clock.now >= 5
            if not ready:
                unsafe = self.clock.now >= 4
                if operation == "state":
                    if unsafe and self.outcome == "replacement":
                        return ["tab", _JOURNAL[1], self.origin[2], False]
                    if unsafe and self.outcome == "modal":
                        return ["loading", "", "", True]
                    if unsafe and self.outcome == "inexact-evidence":
                        return self.origin
                    return None
                if operation == "origin":
                    return False
                if operation == "origin_exists" and unsafe and self.outcome == "replacement":
                    return False
                if operation == "origin_transition":
                    return not (unsafe and self.outcome in ("operator", "modal"))
                if operation == "rejected_action" and unsafe and self.outcome == "operator":
                    return "keydown"
        return super().evaluate(script, request)

    def wait_for_timeout(self, milliseconds):
        self.clock.now += milliseconds / 1000


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: clock.now))
    return clock


def _show_journal(page, *, base="Beta"):
    lease = browser.preserve_contract_form(page, base=base, url=page.url)
    lease.perform(page.Tab(page, "journal", _JOURNAL), "click", expected=("tab", "Договоры"))
    lease.after_step()
    return lease


@pytest.mark.parametrize("base,origin", [("Beta", _ORDER), ("Gamma", _HOME)])
def test_slow_redraw_restores_the_original_form_with_one_click(base, origin, clock):
    page = RedrawingWorkspace(origin, "restored", clock)
    page.url = URL.replace("/Beta/", f"/{base}/")
    lease = _show_journal(page, base=base)

    lease.restore()
    lease.verify_origin()

    assert 5 <= clock.now < 5.1
    assert page.actions == [("click", "journal"), ("click", "origin")]
    assert not page.navigations


@pytest.mark.parametrize("outcome", ["replacement", "lost-lease", "operator", "modal", "stuck", "inexact-evidence"])
def test_slow_redraw_refuses_unsafe_or_unconfirmed_origin(outcome, clock, caplog):
    page = RedrawingWorkspace(_ORDER, outcome, clock)
    lease = _show_journal(page)
    caplog.set_level(logging.INFO, logger=browser.__name__)

    with pytest.raises(ContractSourceError):
        lease.restore()

    assert page.actions == [("click", "journal"), ("click", "origin")]
    assert not page.navigations
    if outcome in ("modal", "stuck", "inexact-evidence"):
        assert 16 <= clock.now < 16.1
        assert "stage=origin-timeout" in caplog.text
    else:
        assert 4 <= clock.now < 4.1
        assert "stage=wait-origin" in caplog.text
        assert "guard=interrupted" in caplog.text
    assert _ORDER[1] not in caplog.text and _ORDER[2] not in caplog.text


def test_operator_at_original_form_stops_automatic_restoration(clock):
    page = RedrawingWorkspace(_ORDER, "operator", clock)
    lease = _show_journal(page)
    page.active = page.origin
    page.manual = True

    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()

    assert page.actions == [("click", "journal")]
    assert clock.now == 0


def test_unfinished_previous_action_keeps_the_short_wait(clock):
    page = RedrawingWorkspace(_ORDER, "stuck", clock)
    lease = browser.preserve_contract_form(page, base="Beta", url=page.url)
    lease.perform(page.Tab(page, "journal", _JOURNAL, delayed=True), "click", expected=("tab", "Договоры"))

    with pytest.raises(ContractSourceError, match="Переход между формами"):
        lease.restore()

    assert 3 <= clock.now < 3.1
    assert page.actions == [("click", "journal")]


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_CONTRACT_EDGE") != "1", reason="Optional isolated headless Edge integration")
def test_slow_redraw_remounts_the_exact_original_journal_in_edge(journal):
    lease = baseline._lease(journal)
    baseline._show_contracts(journal, lease)
    journal.evaluate("""() => {
        window.returns = 0;
        const tab = document.querySelector('.openedItem[title="Заказ-наряд"]');
        tab.onclick = () => {
            window.returns++;
            show(tab, 'page31');
            const original = document.getElementById('page31');
            original.remove();
            setTimeout(() => document.body.append(original), 5000);
        };
    }""")

    lease.restore()
    lease.verify_origin()

    assert journal.evaluate("window.returns") == 1
    assert journal.locator("#page31").is_visible()
    assert journal.locator(baseline._SEARCH).input_value() == "TEST SEARCH"
    assert journal.locator(".trainItem").inner_text() == "Сегодня"
