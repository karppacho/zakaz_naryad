"""A restored viewport is only permission to reverify the journal, never to click a row."""

from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_check_browser_flow import (
    BASE,
    CARD,
    CONTRACT_ROWS,
    URL,
    FixtureLocator,
    FixturePage,
    collect,
)

from zakaz import contract_check_browser as browser


@pytest.mark.parametrize(("transition", "eligible"), [
    ("unchanged", True),
    ("loading", True),
    ("skeleton", True),
    ("partial", True),
    ("partial-with-visible-number", True),
    ("reordered", False),
    ("repeated", False),
    ("changed", False),
    ("highlight", False),
    ("bounded-empty", False),
    ("bounded-multiple", False),
    ("changed-indices", False),
    ("unstable", False),
    ("not-restored", False),
])
def test_unconfirmed_search_requires_a_stable_original_window_without_positive_search_evidence(
    monkeypatch, caplog, transition, eligible,
):
    page = FixturePage()
    page.form = "contracts"
    page.window_size = 25
    page.list_rows["contracts"] = (CONTRACT_ROWS[0],) + tuple(
        (f"Другой-{i:02d}", *CONTRACT_ROWS[1][1:]) for i in range(25)
    )
    if transition == "partial-with-visible-number":
        page.position["contracts"] = 0
    page.ignore_search_enter = True
    source = browser._ContractPage(page, BASE, URL)
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    monkeypatch.setattr(source, "_edge", lambda grid, label: (
        label != "В начало" or (transition.startswith("bounded-") and samples == 2)
    ))
    samples = 0
    evaluate = FixtureLocator.evaluate

    def snapshot(locator, script, fields, *, timeout):
        nonlocal samples
        data = evaluate(locator, script, fields, timeout=timeout)
        if locator.kind != "grid" or not page.search:
            return data
        samples += 1
        if transition == "changed-indices":
            data["indices"] = list(reversed(data["indices"]))
        if (transition == "unstable" and samples % 2 == 0) or transition == "not-restored":
            data["values"] = data["values"][1:]
        if samples == 2:
            if transition == "loading":
                return None
            if transition in ("skeleton", "bounded-empty"):
                data.update(values=(), empty_marker=transition == "bounded-empty")
            if transition in ("partial", "bounded-multiple"):
                data["values"] = data["values"][1:]
            if transition == "partial-with-visible-number":
                data["values"] = data["values"][:-1]
                assert data["values"][0][0] == CARD["number"]
            if transition == "reordered":
                data["values"] = data["values"][::-1]
            if transition == "repeated":
                data["values"] = (data["values"][0], *data["values"])
            if transition == "changed":
                data["values"] = (CONTRACT_ROWS[0], *data["values"][1:])
            if transition == "highlight":
                data["search_marked"] = True
        return data

    monkeypatch.setattr(FixtureLocator, "evaluate", snapshot)
    target = browser._CardTarget.from_evidence(CARD, BASE)
    with caplog.at_level("INFO"), pytest.raises(browser.ContractSourceError) as error:
        collect(source._open_card(target))
    assert samples > 3
    assert type(error.value) is (browser._SearchUnapplied if eligible else browser._SearchResultTimeout)
    assert not any(action == "card" for action, _ in page.actions)
    assert f"fallback_eligible={eligible}" in caplog.text
    assert all(value not in caplog.text for value in (target.number, target.driver, target.plate))
