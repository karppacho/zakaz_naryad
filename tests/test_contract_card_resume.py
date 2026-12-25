"""One observation after the shared 1C worker resumes, never another action."""
import logging
from types import SimpleNamespace

import pytest
from test_contract_check_browser import BASE, URL, Workspace

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError


@pytest.mark.parametrize("outcome", ["ready", "pending", "wrong-base"])
def test_card_read_resumes_after_slow_worker_operation(monkeypatch, caplog, outcome):
    page = Workspace()
    form = browser._ContractPage(page, BASE, URL)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: clock.now))
    calls = []

    def observe():
        calls.append(clock.now)
        return len(calls) == 2 and outcome == "ready"

    caplog.set_level(logging.INFO, logger=browser.__name__)
    steps = form._await(observe, "private data", card_step="open")
    next(steps)
    clock.now += 45
    if outcome == "wrong-base":
        page.url = URL.replace(BASE, "Gamma")
        with pytest.raises(ContractSourceError, match="адрес"):
            next(steps)
        assert calls == [0]
    elif outcome == "ready":
        with pytest.raises(StopIteration) as done:
            next(steps)
        assert done.value.value is True
        assert calls == [0, 45]
    else:
        with pytest.raises(ContractSourceError, match="private data"):
            next(steps)
        assert calls == [0, 45]
        assert "stage=open" in caplog.text
    assert "private data" not in caplog.text


def test_regular_polling_does_not_extend_card_wait(monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: clock.now))
    source = browser._ContractPage(Workspace(), BASE, URL)
    steps = source._await(lambda: None, "expired", seconds=0.5, card_step="extensions")
    with pytest.raises(ContractSourceError, match="expired"):
        for _ in steps:
            clock.now += 0.125
            assert clock.now <= 0.5
