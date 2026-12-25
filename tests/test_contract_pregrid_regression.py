import logging
from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_check_browser_flow import BASE, URL, FixtureLocator, FixturePage, collect

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError


@pytest.fixture
def locator_timeout(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    return pytest.importorskip("playwright.sync_api").TimeoutError


def test_delay_in_reading_filter_does_not_repeat_navigation(monkeypatch, locator_timeout):
    page = FixturePage()
    original = FixtureLocator.input_value
    timeouts = []

    def once(locator, *, timeout):
        if locator.kind == "filter_value" and not timeouts:
            timeouts.append(True)
            raise locator_timeout("fixture-private-row")
        return original(locator, timeout=timeout)

    monkeypatch.setattr(FixtureLocator, "input_value", once)
    result = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert timeouts == [True]
    assert page.actions.count(("section", "Автопарк")) == 1
    assert page.actions.count(("section_items", "Статусы")) == 1
    assert result.statuses.witness.row_count == 3


def test_persistent_read_timeout_stops_before_changing_filters(monkeypatch, locator_timeout, caplog):
    page = FixturePage()
    original = FixtureLocator.input_value
    timeouts = []

    def blocked(locator, *, timeout):
        if locator.kind == "filter_value":
            timeouts.append(True)
            raise locator_timeout("fixture-private-row")
        return original(locator, timeout=timeout)

    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(FixtureLocator, "input_value", blocked)
    with caplog.at_level(logging.INFO), pytest.raises(ContractSourceError, match="Поля отбора статусов"):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert 1 < len(timeouts) <= 16
    assert page.actions == [("section", "Автопарк"), ("section_items", "Статусы")]
    assert caplog.text.count("waiting for list locator") == 1
    assert "_status_controls:" in caplog.text and "fixture-private-row" not in caplog.text


def test_locator_timeout_invalidates_first_grid_stability_sample(monkeypatch, locator_timeout):
    page = FixturePage()
    page.form = "statuses"
    page.filters = [True, False]
    page.status = "На линии"
    page.position["statuses"] = 0
    original = FixtureLocator.evaluate
    observed = []

    def replacing_grid(locator, script, fields, *, timeout):
        if locator.kind == "grid" and page.position["statuses"] == 0:
            observed.append(len(observed) + 1)
            if len(observed) == 2:
                raise locator_timeout("fixture-private-row")
        return original(locator, script, fields, timeout=timeout)

    monkeypatch.setattr(FixtureLocator, "evaluate", replacing_grid)
    form = browser._ContractPage(page, BASE, URL)
    witness = collect(form._collect_grid("statuses", browser._STATUS_TITLE, "form1", browser.STATUS_COLUMNS))
    assert observed == [1, 2, 3, 4]
    assert witness.row_count == 3


def test_navigation_timeout_has_safe_breadcrumb_without_retry(monkeypatch, locator_timeout, caplog):
    page = FixturePage()
    original = FixtureLocator.click
    attempts = []

    def rejected(locator, *, timeout):
        if locator.kind == "section":
            attempts.append(True)
            raise locator_timeout("fixture-private-row")
        return original(locator, timeout=timeout)

    monkeypatch.setattr(FixtureLocator, "click", rejected)
    with caplog.at_level(logging.INFO), pytest.raises(ContractSourceError, match="Сбор списков") as failure:
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert attempts == [True]
    assert "_menu:" in caplog.text and "_act:" in caplog.text
    assert "fixture-private-row" not in caplog.text + str(failure.value)
    assert failure.value.__suppress_context__
