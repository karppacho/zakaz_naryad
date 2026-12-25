"""Only repeat observations of a known card, never its opening or a navigation action."""

import logging
from datetime import datetime
from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_check_browser import _HOME, _JOURNAL, BASE, URL, SharedWorkspace
from test_contract_check_browser_flow import CARD, FixtureLocator, FixturePage
from test_contract_large_journal import JournalWindow, drain

from zakaz import contract_check_browser as browser
from zakaz.contract_check import MOSCOW
from zakaz.contract_check_collection import _extension_candidates
from zakaz.contract_check_source import ContractSourceError


@pytest.fixture
def journal(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    window = JournalWindow(BASE, 32, 90, 4)
    lists = drain(window.form.collect_lists(diagnostic_grid=True))
    targets = _extension_candidates(lists, datetime.now(MOSCOW))
    window.form._lease = SimpleNamespace(
        native_turn=None, open_contract_row=window.open_row, perform=window.perform,
        bind_card=lambda prefix: None, close_card=lambda prefix: False,
        _run=lambda op: op in ("release_search_focus", "card_returned"),
    )
    return window, window.form.collect_cards(targets, journal=lists.contracts)


@pytest.mark.parametrize("stage", ["number", "extensions", "confirm", "back_to_journal"])
def test_delayed_card_read_does_not_repeat_an_action(journal, stage, monkeypatch, caplog):
    timeout_error = pytest.importorskip("playwright.sync_api").TimeoutError
    window, steps = journal
    caplog.set_level(logging.INFO, logger=browser.__name__)
    original = FixtureLocator.input_value
    evaluate = FixtureLocator.evaluate
    times = []

    def delay():
        if len(window.opened) == 2 and not times:
            times.append(1)
            raise timeout_error("private-contract-and-driver")

    def input_value(locator, *, timeout):
        if stage == "number" and locator.kind == "card_input" and "Номер" in locator.value:
            delay()
        return original(locator, timeout=timeout)

    def evaluate_grid(locator, script, fields, *, timeout):
        if stage == "extensions" and locator.kind == "extension":
            delay()
        if stage == "back_to_journal" and locator.kind == "grid" and not window.page.search:
            delay()
        return evaluate(locator, script, fields, timeout=timeout)

    confirm = window.form._card_values

    def card_values(prefix, target, *, wait_for_fields=False):
        if stage == "confirm" and not wait_for_fields:
            delay()
        return confirm(prefix, target, wait_for_fields=wait_for_fields)

    monkeypatch.setattr(FixtureLocator, "input_value", input_value)
    monkeypatch.setattr(FixtureLocator, "evaluate", evaluate_grid)
    monkeypatch.setattr(window.form, "_card_values", card_values)
    cards = drain(steps)
    assert times == [1]
    assert len(window.opened) == len(window.expected) == len(cards)
    assert {card["number"]: card["extension_dates"] for card in cards} == window.expected
    assert "private-contract-and-driver" not in caplog.text
    assert "locator" in caplog.text and window.page.form == "contracts"


@pytest.mark.parametrize("failure", ["persistent", "different_driver", "open_action"])
def test_unconfirmed_card_never_replayed_or_returned(journal, failure, monkeypatch):
    timeout_error = pytest.importorskip("playwright.sync_api").TimeoutError
    window, steps = journal
    evaluate = FixtureLocator.evaluate
    reads = []

    def read(locator, script, fields, *, timeout):
        if locator.kind == "extension":
            reads.append(1)
            if failure == "different_driver":
                window.page.wrong_card = True
            raise timeout_error("transient read")
        return evaluate(locator, script, fields, timeout=timeout)

    def open_once(*args):
        window.open_row(*args)
        raise timeout_error("ambiguous action")

    if failure == "open_action":
        monkeypatch.setattr(window.form._lease, "open_contract_row", open_once)
        with pytest.raises(timeout_error):
            drain(steps)
    else:
        monkeypatch.setattr(FixtureLocator, "evaluate", read)
        match = "расходятся" if failure == "different_driver" else "состояние таблицы"
        with pytest.raises(ContractSourceError, match=match):
            drain(steps)
        if failure == "different_driver":
            assert len(reads) == 1
        else:
            assert 1 < len(reads) < 200
    assert len(window.opened) == 1


@pytest.mark.parametrize("read_number", [1, 2])
def test_search_read_timeout_after_all_cards_never_reopens_a_card(journal, monkeypatch, read_number):
    timeout_error = pytest.importorskip("playwright.sync_api").TimeoutError
    window, steps = journal
    original = FixtureLocator.input_value
    reset = window.form._reset_own_search
    final = False
    reads = []

    def monitor(**kwargs):
        nonlocal final
        final = len(window.opened) == len(window.expected)
        yield from reset(**kwargs)

    def delayed(locator, *, timeout):
        if final and locator.kind == "search":
            reads.append(1)
            if len(reads) == read_number:
                raise timeout_error("final read")
        return original(locator, timeout=timeout)

    monkeypatch.setattr(window.form, "_reset_own_search", monitor)
    monkeypatch.setattr(FixtureLocator, "input_value", delayed)
    cards = drain(steps)
    assert len(reads) > read_number
    assert len(cards) == len(window.expected) == len(window.opened)
    assert not window.page.search and not window.page.applied_search


def test_changed_extension_during_final_read_cannot_publish_stale_dates(journal, monkeypatch):
    timeout_error = pytest.importorskip("playwright.sync_api").TimeoutError
    window, steps = journal
    original = window.form._card_values
    waits = []

    def card_values(prefix, target, *, wait_for_fields=False):
        if not wait_for_fields and not waits:
            waits.append(1)
            window.page.extensions = [("1", "31.12.2040")]
            raise timeout_error("delayed confirmation")
        return original(prefix, target, wait_for_fields=wait_for_fields)

    monkeypatch.setattr(window.form, "_card_values", card_values)
    with pytest.raises(ContractSourceError, match="таблиц.*продлен"):
        drain(steps)
    assert waits == [1] and len(window.opened) == 1


def test_timed_out_open_is_logged_once_without_document_data(monkeypatch, caplog):
    timeout_error = pytest.importorskip("playwright.sync_api").TimeoutError
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    page = FixturePage()
    page.form = "contracts"
    original = FixtureLocator.dblclick

    def opened_but_timed_out(locator, *, timeout):
        original(locator, timeout=timeout)
        raise timeout_error("private-contract-and-driver")

    monkeypatch.setattr(FixtureLocator, "dblclick", opened_but_timed_out)
    with caplog.at_level(logging.INFO), pytest.raises(ContractSourceError, match="Чтение карточки") as caught:
        drain(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    assert sum(kind == "card" for kind, _ in page.actions) == 1
    assert "card operation failed" in caplog.text and "_open_card:" in caplog.text
    assert "private-contract-and-driver" not in caplog.text + str(caught.value)


@pytest.mark.parametrize("condition", ["settles", "stuck", "operator", "missing"])
def test_return_waits_only_for_the_identified_origin_without_reclicking(monkeypatch, condition):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))

    class DelayedHome(SharedWorkspace):
        def evaluate(self, script, request):
            if self.actions and self.actions[-1] == ("click", "origin"):
                if request["operation"] == "state":
                    return None
                if request["operation"] == "origin":
                    return False
                if request["operation"] == "origin_transition":
                    return condition not in ("operator", "missing")
            return super().evaluate(script, request)

        def wait_for_timeout(self, _milliseconds):
            if condition == "settles":
                self.actions.append(("settled", "origin"))

    page = DelayedHome(_HOME)
    lease = browser.preserve_contract_form(page, base=BASE, url=URL)
    lease.perform(page.Tab(page, "journal", _JOURNAL), "click", expected=("tab", "Договоры"))
    lease.after_step()
    if condition == "settles":
        lease.restore()
        lease.verify_origin()
        assert page.active == _HOME
    else:
        with pytest.raises(ContractSourceError):
            lease.restore()
    assert page.actions.count(("click", "origin")) == 1
