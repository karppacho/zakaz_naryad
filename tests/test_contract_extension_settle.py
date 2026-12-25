"""Read and reconcile a synthetic contract while its extension grid renders."""

from datetime import datetime, timezone
from itertools import count
from types import SimpleNamespace

import pytest
from test_contract_check_browser_flow import (
    BASE,
    CARD,
    CONTRACT_ROWS,
    STATUS_ROWS,
    URL,
    FixtureLocator,
    FixturePage,
    collect,
    tsv,
)

from zakaz import contract_check_browser as browser
from zakaz.contract_check import check_contract_package, publish_contract_package
from zakaz.contract_check_source import ContractSourceError, contract_export_witness

NOW = datetime(2026, 8, 15, 9, tzinfo=timezone.utc)
EXTENSION = (("1", "01.09.2026"),)
DRIVER = "Иванов Иван Иванович"
CONTRACT_ROW = (*CONTRACT_ROWS[0][:4], DRIVER, *CONTRACT_ROWS[0][5:])
EVIDENCE = CARD | {"driver": DRIVER}


@pytest.fixture
def page(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    monkeypatch.setattr(browser, "datetime", SimpleNamespace(now=lambda tz: NOW.astimezone(tz)))
    page = FixturePage()
    page.form = "contracts"
    page.list_rows["contracts"] = (CONTRACT_ROW, *CONTRACT_ROWS[1:])
    return page


def extension_samples(monkeypatch, sample):
    original = FixtureLocator.evaluate
    reads = count(1)

    def evaluate(locator, script, fields, *, timeout):
        value = original(locator, script, fields, timeout=timeout)
        if locator.kind == "extension":
            return sample(locator.page, next(reads), value)
        return value

    monkeypatch.setattr(FixtureLocator, "evaluate", evaluate)


def report_for_card(page, directory):
    cards = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))
    entries = {}
    for kind, columns, rows in (
        ("statuses", browser.STATUS_COLUMNS, [(*STATUS_ROWS[0][:3], DRIVER)]),
        ("contracts", browser.CONTRACT_COLUMNS, [CONTRACT_ROW]),
    ):
        raw = tsv(columns, rows).encode()
        entries[kind] = NOW, raw, contract_export_witness(kind, raw)
    manifest = publish_contract_package(directory, base=BASE, entries=entries, observations=cards, now=NOW)
    return cards[0], check_contract_package(manifest, base=BASE, history=directory / "history.sqlite3", now=NOW)


@pytest.mark.parametrize("empty_reads", [1, 2])
def test_empty_grid_frame_cannot_turn_a_delayed_extension_into_an_expired_contract(
    page, monkeypatch, tmp_path, empty_reads,
):
    extension_samples(monkeypatch, lambda page, read, value:
                      value | {"values": [], "empty_marker": False} if read <= empty_reads else value)

    card, report = report_for_card(page, tmp_path)

    assert card["extension_dates"] == ["2026-09-01"]
    assert report["complete"] and report["outcomes"] == {"ok": 1}


def test_explicit_empty_grid_with_blank_1c_row_confirms_expiry(page, monkeypatch, tmp_path):
    extension_samples(monkeypatch, lambda page, read, value:
                      value | {"values": [("", "")], "empty_marker": True})

    card, report = report_for_card(page, tmp_path)

    assert card["extension_dates"] == []
    assert report["complete"] and report["outcomes"] == {"expired": 1}


@pytest.mark.parametrize("sample", [
    pytest.param(lambda page, read, value: value | {"values": [], "empty_marker": False}, id="unmarked-empty"),
    pytest.param(lambda page, read, value: value | {"empty_marker": True}, id="rows-with-empty-marker"),
    pytest.param(lambda page, read, value: value | {
        "values": EXTENSION if read % 2 else (("1", "02.09.2026"),),
    }, id="alternating-rows"),
])
def test_unconfirmed_extension_table_never_produces_a_card(page, monkeypatch, sample):
    extension_samples(monkeypatch, sample)

    with pytest.raises(ContractSourceError, match="продлени"):
        collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))


def test_table_settles_on_later_filled_value(page, monkeypatch):
    def sample(page, read, value):
        if read == 1:
            return value | {"values": [("1", "20.08.2026")]}
        if read == 2:
            return None
        return value

    extension_samples(monkeypatch, sample)
    card, = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))

    assert card["extension_table_complete"]
    assert card["extension_dates"] == ["2026-09-01"]


def test_table_waits_until_extension_row_has_date(page, monkeypatch):
    extension_samples(monkeypatch, lambda page, read, value:
                      value | {"values": [("1", "")]} if read <= 2 else value)

    card, = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))

    assert card["extension_dates"] == ["2026-09-01"]


@pytest.mark.parametrize("partial", [
    pytest.param({"indices": [None, None], "values": [], "empty_marker": True}, id="missing-columns"),
    pytest.param({"values": [("1", None)], "empty_marker": True}, id="missing-cell"),
    pytest.param({"values": [("1",)]}, id="short-row"),
])
@pytest.mark.parametrize("eventually_complete", [True, False])
def test_extension_table_requires_all_columns_and_cells(page, monkeypatch, partial, eventually_complete):
    def sample(page, read, value):
        return value if eventually_complete and read > 2 else value | partial

    extension_samples(monkeypatch, sample)
    steps = browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE])
    if not eventually_complete:
        with pytest.raises(ContractSourceError, match="стабильное состояние таблицы продлений"):
            collect(steps)
        return
    card, = collect(steps)
    assert card["extension_dates"] == ["2026-09-01"]


def test_malformed_extension_cell_still_fails_immediately(page, monkeypatch):
    def sample(page, read, value):
        assert read == 1
        return value | {"indices": ["1", None], "values": [("1", 20260901)]}

    extension_samples(monkeypatch, sample)
    with pytest.raises(ContractSourceError, match="Ячейка списка 1С прочитана не полностью"):
        collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))


def test_verified_card_can_wait_for_required_fields_and_extension_table(page, monkeypatch):
    original = FixtureLocator.input_value
    reads = count(1)

    def input_value(locator, *, timeout):
        if locator.value == "form3_Водитель_i0" and next(reads) <= 2:
            return ""
        return original(locator, timeout=timeout)

    monkeypatch.setattr(FixtureLocator, "input_value", input_value)
    page.target_delays["extension"] = 2

    card, = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))

    assert card["extension_dates"] == ["2026-09-01"]


@pytest.mark.parametrize(("case", "valid"), [
    ("ordinary-end", True), ("broken-seam", False), ("shortened-suffix", True),
    ("shortened-prefix", False), ("unproven-direction", False), ("one-terminal-edge", False),
])
def test_paged_extensions_confirm_boundaries_and_stable_rows(page, monkeypatch, case, valid):
    first = (("1", "01.09.2026"), ("2", "02.09.2026"))
    last = (("2", "02.09.2026"), ("3", "03.09.2026"))
    pages = {
        "ordinary-end": (first, last),
        "broken-seam": (first, (("3", "03.09.2026"), ("4", "04.09.2026"))),
        "shortened-suffix": (first, last, last[-1:]),
        "shortened-prefix": (first, last, last[:1]),
        "unproven-direction": (first, first[-1:]),
        "one-terminal-edge": (first, last, last[-1:]),
    }[case]
    location = len(pages) - 1
    transitions = []
    samples = count()
    form_class = browser._ContractPage
    scrollbar, edge, turn_list = form_class._scrollbar, form_class._edge, form_class._turn_list
    extension_grid = "form3_ПродлениеДоговоры"

    def paged_scrollbar(form, grid_id):
        return FixtureLocator(page, "extension") if grid_id == extension_grid else scrollbar(form, grid_id)

    def paged_edge(form, grid_id, title):
        if grid_id != extension_grid:
            return edge(form, grid_id, title)
        if case == "one-terminal-edge" and title == "В конец":
            return False
        return location == (0 if title == "В начало" else len(pages) - 1)

    def paged_turn(form, grid_id, title):
        nonlocal location
        if grid_id != extension_grid:
            return turn_list(form, grid_id, title)
        transitions.append(title)
        location = 0 if title == "В начало" else location + 1

    def sample(page, read, value):
        if location == 1 and len(transitions) == 2 and next(samples) == 0:
            return value | {"values": (("2", "02.09.2026"), ("3", "09.09.2026"))}
        return value | {"values": pages[location]}

    monkeypatch.setattr(form_class, "_scrollbar", paged_scrollbar)
    monkeypatch.setattr(form_class, "_edge", paged_edge)
    monkeypatch.setattr(form_class, "_turn_list", paged_turn)
    extension_samples(monkeypatch, sample)
    steps = browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE])
    if valid:
        card, = collect(steps)
        assert card["extension_dates"] == ["2026-09-01", "2026-09-02", "2026-09-03"]
    else:
        with pytest.raises(ContractSourceError, match="между страницами продлений"):
            collect(steps)
    assert transitions == ["В начало", *["Следующая страница"] * (len(pages) - 1)]


@pytest.mark.parametrize("interruption", ["another-card", "closed"])
def test_card_identity_must_survive_grid_settling(page, monkeypatch, interruption):
    def sample(page, read, value):
        if read == 1:
            if interruption == "another-card":
                page.card_number = CONTRACT_ROWS[1][0]
            else:
                page.form = "contracts"
        return value

    extension_samples(monkeypatch, sample)
    with pytest.raises(ContractSourceError, match="карточк"):
        collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[EVIDENCE]))
