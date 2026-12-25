"""Large synthetic 1C lists in memory. No browser, network, or production directory."""

from datetime import datetime, timedelta
from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_check_browser_flow import FixturePage

from zakaz import contract_check_browser as browser
from zakaz.contract_check import MOSCOW, check_contract_package, publish_contract_package
from zakaz.contract_check_collection import _extension_candidates


def drain(steps):
    for _ in range(50_000):
        try:
            next(steps)
        except StopIteration as finished:
            return finished.value
    pytest.fail("The synthetic journal did not finish")


class JournalWindow:
    """Replace only the controls of the small fixture with a scrolling 25-row list."""

    def __init__(self, base, vehicles, rows, cards):
        self.page = page = FixturePage()
        page.url = f"https://one-c.example.invalid:8443/{base}/ru/"
        self.form = browser._ContractPage(page, base, page.url)
        page.window_size = 25
        page.ignore_search_enter = True
        self.opened = []
        self.rewinds = []
        self.today = datetime.now(MOSCOW).date()
        statuses = [
            (f"А{i + 1:03d}АА777", f"Колонна {i % 5 + 1}", "На линии", "Тестов Иван")
            for i in range(vehicles)
        ]
        yesterday = (self.today - timedelta(days=1)).isoformat()
        contracts = [
            (f"Т-{i}", "01.01.2019 10:11:12", "Расторгнут", statuses[i % vehicles][0],
             "Тестов Иван", "01.01.2019", yesterday)
            for i in range(rows)
        ]
        self.expected = {}
        # Include the first and last pages as well as a target on a page overlap.
        positions = [0] + [24 + i * (rows - 25) // (cards - 2) for i in range(cards - 1)]
        for i, index in enumerate(positions):
            number, stamp, _, _, driver, start, end = contracts[index]
            contracts[index] = (number, stamp, "Действующий", statuses[i % vehicles][0], driver, start, end)
            self.expected[number] = [self.today.isoformat()] if i < vehicles and i % 2 == 0 else []
        assert len(self.expected) == cards
        page.list_rows = dict(statuses=statuses, contracts=contracts)
        page.position = {key: len(rows) - page.window_size for key, rows in page.list_rows.items()}
        self.form._edge = self.edge
        self.form._turn_list = self.turn

    def edge(self, grid_id, label):
        page = self.page
        index = page.position[page.form]
        return index == 0 if label == "В начало" else index + page.window_size == len(page.list_rows[page.form])

    def turn(self, grid_id, label):
        page = self.page
        if label == "В начало":
            self.rewinds.append(page.form)
            page.position[page.form] = 0
        else:
            assert label == "Следующая страница"
            page.position[page.form] = min(
                page.position[page.form] + page.window_size - 1,
                len(page.list_rows[page.form]) - page.window_size,
            )

    def open_row(self, grid, prefix, indices, identity):
        page = self.page
        assert page.form == "contracts" and not page.search and not page.applied_search
        start = page.position[page.form]
        assert page.list_rows[page.form][start:start + page.window_size].count(identity) == 1
        self.opened.append(identity[0])
        page.card_number = identity[0]
        page.form = "card"
        page.extensions = [("1", day) for day in self.expected[identity[0]]]

    @staticmethod
    def perform(target, action, *args, **kwargs):
        getattr(target, action)(*args, timeout=browser._action_timeout(action))


@pytest.mark.parametrize(("base", "vehicles", "rows", "cards"), [
    ("Alpha", 505, 10_000, 40),
    ("Beta", 186, 2_025, 66),
    ("Gamma", 146, 1_146, 304),
])
def test_large_list_and_unfiltered_card_walk_produce_a_verified_package(
    base, vehicles, rows, cards, tmp_path, monkeypatch,
):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    window = JournalWindow(base, vehicles, rows, cards)
    lists = drain(window.form.collect_lists(diagnostic_grid=True))
    targets = _extension_candidates(lists, datetime.now(MOSCOW))
    assert len(targets) == cards
    window.form._lease = SimpleNamespace(
        native_turn=None, open_contract_row=window.open_row, perform=window.perform,
        bind_card=lambda prefix: None, close_card=lambda prefix: False,
        _run=lambda op: op in ("release_search_focus", "card_returned"),
    )
    observations = drain(window.form.collect_cards(targets, journal=lists.contracts))
    assert len(window.opened) == cards and set(window.opened) == set(window.expected)
    assert {card["number"]: card["extension_dates"] for card in observations} == window.expected
    assert window.rewinds == ["statuses", "contracts", "contracts", "contracts"]
    assert window.page.form == "contracts" and not window.page.search
    assert len(window.page.exports) == 2

    # Historical v1 package: the daily browser publisher accepts only direct pairs.
    manifest = publish_contract_package(
        tmp_path, base=base, now=datetime.now(MOSCOW), observations=observations,
        entries={kind: (item.captured_at, item.raw, item.witness)
                 for kind, item in (("statuses", lists.statuses), ("contracts", lists.contracts))},
    )
    report = check_contract_package(
        manifest, base=base, history=tmp_path / "history.sqlite3", now=datetime.now(MOSCOW),
    )
    assert report["complete"] and report["as_of"] == window.today.isoformat() and report["base"] == base
    assert report["vehicles_checked"] == vehicles and report["contracts_read"] == rows
    matched = min(vehicles, cards)
    expected = {"ok": (matched + 1) // 2, "expired": matched // 2}
    if matched < vehicles:
        expected["no_contract"] = vehicles - matched
    assert report["outcomes"] == expected
