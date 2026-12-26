from itertools import count
from types import SimpleNamespace

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import (
    ContractGridCollector,
    ContractGridSeamError,
    ContractSourceError,
)

GRID_ID = "form1_Список"
NEXT = "Следующая страница"
FIRST = "В начало"
LAST = "В конец"
WINDOW = 25
STEP = WINDOW - 1
PAGE_COUNT = 102
ROWS = tuple(
    (f"Т-{number}", "01.01.2019 10:11:12", "Расторгнут", "А001АА000",
     "Тестов Иван", "01.01.2019", "10.01.2019")
    for number in range(WINDOW + STEP * (PAGE_COUNT - 1))
)


class ContractJournal:
    def __init__(self):
        self.rows = ROWS
        self.indices = tuple(map(str, range(len(browser.CONTRACT_COLUMNS))))
        self.position = 0
        self.moves = []
        self.after_page_100 = None
        self.start_samples = 0
        self.show_initial_rows = False
        self.contradict_end = False

    def get_attribute(self, name, *, timeout):
        assert name == "id"
        return GRID_ID

    def evaluate(self, script, fields, *, timeout):
        assert script == browser._GRID_READ and fields == browser.CONTRACT_COLUMNS
        self.start = self.position == 0 or self.start_samples != 0
        position = 0 if self.show_initial_rows and self.start_samples else self.position
        if self.start_samples > 0:
            self.start_samples -= 1
        return {
            "indices": self.indices,
            "values": self.rows[position:position + WINDOW],
            "clipped": False,
        }

    def edge(self, grid_id, label):
        assert grid_id == GRID_ID
        if label == FIRST:
            return self.start
        assert label in (NEXT, LAST)
        return self.position + WINDOW == len(self.rows) and (not self.contradict_end or label == LAST)

    def advance(self, move):
        self.moves.append(move)
        self.position = min(self.position + STEP, len(self.rows) - WINDOW)
        if self.position == STEP * 100 and self.after_page_100:
            self.after_page_100()

    def turn(self, grid_id, label):
        assert grid_id == GRID_ID
        if label == FIRST:
            self.moves.append(FIRST)
            if self.position == 0:
                raise ContractSourceError("Не подтверждена команда перелистывания списка 1С")
            self.position = 0
        else:
            assert label == NEXT
            self.advance(NEXT)

    def scroll(self, grid, grid_id):
        assert grid is self and grid_id == GRID_ID
        self.advance("wheel")


@pytest.fixture
def journal(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    return ContractJournal()


def collect(journal, *, traversal=None, visit=None):
    form = browser._ContractPage(journal, "Alpha", "https://one-c.example.invalid:8443/Alpha/ru/")
    form._workspace = lambda: True
    form._list = lambda title: journal
    form._assert_filters = lambda kind, prefix: None
    form._edge = journal.edge
    form._turn_list = journal.turn
    form._scroll_list = journal.scroll
    steps = form._collect_grid(
        "contracts", browser._CONTRACT_TITLE, "form1", browser.CONTRACT_COLUMNS,
        traversal=traversal, visit=visit,
    )
    for _ in range(1200):
        try:
            next(steps)
        except StopIteration as finished:
            return finished.value
    pytest.fail("The synthetic journal did not finish")


def export(rows):
    return ("\n".join("\t".join(row) for row in (browser.CONTRACT_COLUMNS, *rows)) + "\n").encode()


@pytest.mark.parametrize("show_initial_rows", [False, True])
def test_waits_with_no_extra_turn_after_false_start_on_page_101(journal, show_initial_rows):
    journal.show_initial_rows = show_initial_rows
    journal.after_page_100 = lambda: setattr(journal, "start_samples", 3)
    witness = collect(journal)
    assert journal.moves == [NEXT] * (PAGE_COUNT - 1)
    assert browser._matched_export("contracts", export(ROWS), witness).witness.row_count == len(ROWS)


def test_one_confirmed_reset_restarts_from_the_proven_beginning(journal):
    def reset_once():
        journal.position = 0
        journal.after_page_100 = None

    journal.after_page_100 = reset_once
    traversal = browser._GridTraversal()
    witness = collect(journal, traversal=traversal)
    assert traversal.incremental
    assert journal.moves == [NEXT] * 100 + ["wheel"] * (PAGE_COUNT - 1)
    assert browser._matched_export("contracts", export(ROWS), witness).witness.row_count == len(ROWS)
    changed_order = (*ROWS[:420], ROWS[421], ROWS[420], *ROWS[422:])
    with pytest.raises(ContractSourceError, match="расходится с полным списком 1С"):
        browser._matched_export("contracts", export(changed_order), witness)


@pytest.mark.parametrize("changed", ["boundary", "rows", "indices"])
def test_unproven_reset_stops_without_a_recovery_turn(journal, changed):
    def change_start():
        if changed == "boundary":
            journal.start_samples = -1
            return
        journal.position = 0
        if changed == "rows":
            journal.rows = (("Новый номер", *ROWS[0][1:]), *ROWS[1:])
        else:
            journal.indices = journal.indices[::-1]

    journal.after_page_100 = change_start
    with pytest.raises(ContractSourceError, match="Следующая страница списка 1С не открылась"):
        collect(journal)
    assert journal.moves == [NEXT] * 100


def test_repeated_reset_during_recovery_stops(journal):
    journal.after_page_100 = lambda: setattr(journal, "position", 0)
    with pytest.raises(ContractSourceError, match="вернулся к подтверждённому началу"):
        collect(journal)
    assert journal.moves == [NEXT] * 100 + ["wheel"] * 100


def test_reset_during_card_walk_does_not_repeat_visited_pages(journal):
    visited = []

    def visit(page):
        visited.append(page.rows)
        yield

    journal.after_page_100 = lambda: setattr(journal, "position", 0)
    with pytest.raises(ContractSourceError, match="вернулся к подтверждённому началу"):
        collect(journal, visit=visit)
    assert visited == [ROWS[step:step + WINDOW] for step in range(0, STEP * 100, STEP)]
    assert journal.moves == [NEXT] * 100


def test_false_start_does_not_hide_unproven_end(journal):
    journal.after_page_100 = lambda: setattr(journal, "start_samples", 3)
    journal.contradict_end = True
    with pytest.raises(ContractSourceError, match="Граница последней страницы 1С не подтверждена"):
        collect(journal)
    assert journal.moves == [NEXT] * (PAGE_COUNT - 1)


def test_false_start_does_not_hide_gap_between_pages(journal):
    def skip_overlap():
        journal.position += 1
        journal.start_samples = 3

    journal.after_page_100 = skip_overlap
    with pytest.raises(ContractGridSeamError, match="разрыв или неоднозначность"):
        collect(journal)
    assert journal.moves == [NEXT] * 100 + [FIRST] + ["wheel"] * 100


@pytest.mark.parametrize("changed", [False, True])
def test_seam_recovery_checks_beginning_if_already_at_start(journal, monkeypatch, changed):
    def skip_overlap_once():
        journal.position += 1
        journal.after_page_100 = None

    original_add_page = ContractGridCollector.add_page

    def add_page_with_reset(collector, *args, **kwargs):
        try:
            original_add_page(collector, *args, **kwargs)
        except ContractGridSeamError:
            journal.position = 0
            if changed:
                journal.rows = (("Новый номер", *ROWS[0][1:]), *ROWS[1:])
            raise

    journal.after_page_100 = skip_overlap_once
    monkeypatch.setattr(ContractGridCollector, "add_page", add_page_with_reset)
    if changed:
        with pytest.raises(ContractSourceError, match="Начало списка 1С изменилось"):
            collect(journal)
        assert journal.moves == [NEXT] * 100
    else:
        witness = collect(journal)
        assert browser._matched_export("contracts", export(ROWS), witness).witness.row_count == len(ROWS)
        assert journal.moves == [NEXT] * 100 + ["wheel"] * (PAGE_COUNT - 1)
