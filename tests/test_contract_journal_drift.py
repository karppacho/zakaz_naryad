from datetime import datetime, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_grid_position import FIRST, NEXT, STEP, WINDOW, ContractJournal, export

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractGridCollector, ContractSourceError


class RedrawingJournal(ContractJournal):
    def __init__(self):
        super().__init__()
        self.rows = tuple(
            (f"Synthetic-{n}", "01.01.2019 10:11:12", "Действующий", "А001АА000",
             "Синтетический Водитель", "01.01.2019", "10.01.2019")
            for n in range(WINDOW + 2 * STEP)
        )
        self.walk = 1
        self.drift_walk = 2
        self.drift_position = STEP
        self.reverse = False
        self.redraws = 0
        self.substitute = ("Foreign-test-row", *self.rows[0][1:])
        self.injected = 0
        self.opened = []

    def turn(self, grid_id, label):
        if label == FIRST:
            self.walk += 1
        return super().turn(grid_id, label)

    def evaluate(self, script, fields, *, timeout):
        value = super().evaluate(script, fields, timeout=timeout)
        value["values"] = self.visible_rows()
        if self.walk == self.drift_walk and self.position == self.drift_position and self.redraws:
            self.injected += 1
            if self.redraws > 0:
                self.redraws -= 1
            rows = value["values"]
            value["values"] = (*rows[:1], self.substitute, *rows[2:])
        return value

    def visible_rows(self):
        offset = len(self.rows) - WINDOW - self.position if self.reverse else self.position
        return self.rows[offset:offset + WINDOW]


@pytest.fixture
def journal(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    return RedrawingJournal()


def read_cards(journal):
    def search_grid(prefix, search):
        assert prefix == "form1" and not search
        return journal

    def filters(kind, prefix):
        assert kind == "contracts" and prefix == "form1"

    def open_row(grid, prefix, indices, identity):
        assert grid is journal and prefix == "form1" and indices == journal.indices
        assert journal.visible_rows().count(identity) == 1
        journal.opened.append(identity[0])

    def opened_card(target):
        yield
        return "card2"

    def read_card(target, prefix):
        assert prefix == "card2"
        yield

    def tab(title):
        assert title == browser._CONTRACT_TITLE
        yield

    def reset_search(*, require_other_row):
        assert require_other_row
        yield

    form = browser._ContractPage(journal, "Beta", "https://one-c.example.invalid:8443/Beta/ru/")
    form._workspace = lambda: True
    form._list = lambda title: journal
    form._assert_filters = filters
    form._edge = journal.edge
    form._turn_list = journal.turn
    form._reset_own_search = reset_search
    form._contract_search_grid = search_grid
    form._opened_card = opened_card
    form._tab = tab
    form._lease = SimpleNamespace(native_turn=None, open_contract_row=open_row)

    collector = ContractGridCollector("contracts")
    pages = [journal.rows[offset:offset + WINDOW] for offset in range(0, 3 * STEP, STEP)]
    if journal.reverse:
        pages.reverse()
    for i, rows in enumerate(pages):
        collector.add_page(browser.CONTRACT_COLUMNS, rows, at_start=i == 0, at_end=i == 2)
    primary = browser.BrowserContractExport(export(journal.rows), collector.finish(), datetime.now(timezone.utc))
    targets = tuple(browser._CardTarget.from_grid(page[2]) for page in pages)
    steps = form._collect_unfiltered_cards(targets, primary, read_card)
    for _ in range(200):
        try:
            next(steps)
        except StopIteration:
            return [target.number for target in targets]
    pytest.fail("The synthetic journal did not finish")


@pytest.mark.parametrize("drift_walk", [1, 2])
@pytest.mark.parametrize("position", [0, STEP, STEP * 2], ids=["start", "middle", "end"])
def test_transient_foreign_row_is_reread_without_repeating_turns_or_cards(journal, drift_walk, position):
    journal.drift_walk = drift_walk
    journal.drift_position = position
    journal.redraws = 6

    assert read_cards(journal) == journal.opened

    assert journal.injected == 6
    assert journal.moves == [NEXT, NEXT, FIRST, NEXT, NEXT]


def test_transient_foreign_row_preserves_the_prepend_traversal(journal):
    journal.reverse = True
    journal.redraws = 6

    assert read_cards(journal) == journal.opened

    assert journal.injected == 6
    assert journal.moves == [NEXT, NEXT, FIRST, NEXT, NEXT]


@pytest.mark.parametrize(("drift_walk", "stage"), [
    (1, "проверка полного журнала"),
    (2, "чтение карточек"),
])
@pytest.mark.parametrize("use_existing_row", [False, True])
def test_persistent_mismatch_stops_before_turning_or_opening_the_mismatched_page(
    journal, drift_walk, stage, use_existing_row,
):
    journal.drift_walk = drift_walk
    journal.redraws = -1
    if use_existing_row:
        journal.substitute = journal.rows[-2]

    with pytest.raises(ContractSourceError, match=rf"{stage}.*страница 2") as failure:
        read_cards(journal)

    assert journal.substitute[0] not in str(failure.value)
    assert 4 < journal.injected < 15
    assert journal.moves == ([NEXT] if drift_walk == 1 else [NEXT, NEXT, FIRST, NEXT])
    assert journal.opened == ([] if drift_walk == 1 else [journal.rows[2][0]])
