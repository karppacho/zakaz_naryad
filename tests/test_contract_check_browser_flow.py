import re
from datetime import datetime
from itertools import count
from types import SimpleNamespace

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

BASE = "Beta"
URL = f"https://one-c.example.invalid:8443/{BASE}/ru/"
STATUS_ROWS = (
    ("А111АА000", "Колонна 1", "На линии", "Водитель А"),
    ("А222АА000", "Колонна 2", "На линии", "Водитель Б"),
    ("А333АА000", "Колонна 3", "На линии", "Водитель В"),
)
CONTRACT_ROWS = (
    ("Т-101", "01.07.2026 10:11:12", "Действующий", "А111АА000 - 1", "Водитель А",
     "01.07.2026", "01.08.2026"),
    ("Т-102", "01.07.2026 09:11:12", "Действующий", "А222АА000 - 2", "Водитель Б",
     "01.07.2026", "31.12.2026"),
    ("Т-103", "01.07.2026 08:11:12", "Действующий", "А333АА000 - 3", "Водитель В",
     "01.07.2026", "31.12.2026"),
)
CARD = dict(zip(("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on"),
                CONTRACT_ROWS[0], strict=True), base=BASE)
SECOND_CARD = dict(zip(("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on"),
                       CONTRACT_ROWS[1], strict=True), base=BASE)
FORM_TITLE = dict(
    home="Начальная страница", statuses=browser._STATUS_TITLE, contracts=browser._CONTRACT_TITLE,
    report="Текстовый документ", card="Договор аренды",
)


def tsv(fields, rows):
    return "\r\n".join("\t".join(row) for row in (fields, *rows)) + "\r\n"


class FixturePage:
    """Local model of the 1C states and the relevant Playwright locator operations."""

    url = URL

    def __init__(self):
        self.form = "home"
        self.section = ""
        self.position = {"statuses": 1, "contracts": 1}
        self.filters = [False, True]
        self.status = "В сервисе"
        self.status_draft = ""
        self.search = ""
        self.applied_search = ""
        self.ignore_search_enter = False
        self.search_highlights = True
        self.search_result = None
        self.search_clipped = False
        self.search_edges = {}
        self.reset_delay = 0
        self.reset_remaining = 0
        self.search_events = []
        self.window_size = 2
        self.status_search = ""
        self.contracts_filtered = False
        self.wrong_card = False
        self.card_number = ""
        self.only_selected = False
        self.extensions = [("1", "01.09.2026")]
        self.list_rows = dict(statuses=STATUS_ROWS, contracts=CONTRACT_ROWS)
        self.menu = False
        self.dialog = False
        self.dialog_prefix = "form5"
        self.doc_type = "Табличный документ"
        self.type_dropdown = False
        self.export_caption = "Вывести список..."
        self.text_caption = "Текстовый документ"
        self.format_delay = 0
        self.format_pending = False
        self.target_delays = {}
        self.ambiguous = set()
        self.export_all = False
        self.report_reads = 0
        self.exports = []
        self.actions = []

    def is_closed(self):
        return False

    def locator(self, selector):
        if selector == browser._WORKSPACE:
            return FixtureLocator(self, "workspace")
        if selector == ":visible":
            return FixtureLocator(self)
        if selector == browser._TITLE:
            return FixtureLocator(self, "title")
        if selector == browser._LIST_GRID and self.form in ("statuses", "contracts"):
            return FixtureLocator(self, "grid", 1 if self.form == "statuses" else 2)
        if selector == browser._DOC_TYPE and self.dialog:
            return FixtureLocator(self, "doc_type", f"{self.dialog_prefix}_DocumentTypeElement_i0")
        if selector == browser._REPORT and self.form == "report":
            return FixtureLocator(self, "report", "form6_TextDocument")
        if selector == browser._CARD_NUMBER and self.form == "card":
            return FixtureLocator(self, "card_input", "form3_Номер_i0")
        if "#openedCell_cont" in selector:
            return FixtureLocator(self, "tabs")
        if ".functionItem" in selector:
            return FixtureLocator(self, "section_items")
        if ".eddText" in selector and self.status_draft:
            return FixtureLocator(self, "status_option")
        if "Использование#title_text" in selector:
            return FixtureLocator(self, "filters", selector)
        if 'id="vertButtonScroll_form' in selector:
            if self.form == "card":
                return FixtureLocator(self)
            assert re.search(r'vertButtonScroll_form[12]_Список"', selector)
            return FixtureLocator(self, "scroll")
        if ".trainItem" in selector and self.form == "contracts" and self.contracts_filtered:
            return FixtureLocator(self, "chip")
        if "СтрокаПоиска" in selector:
            return FixtureLocator(self, "search") if self.form in ("statuses", "contracts") else FixtureLocator(self)
        if "ПользовательскиеНастройкиЭлемент" in selector:
            if "_DLB" in selector:
                return FixtureLocator(self)
            index = int(re.search(r"НастройкиЭлемент(\d)", selector)[1])
            return FixtureLocator(self, "check" if "Использование" in selector else "filter_value", index)
        if "_allActionsФормаКоманднаяПанель" in selector:
            return FixtureLocator(self, "more")
        if self.dialog and f'id="{self.dialog_prefix}_' in selector:
            field = selector.split(f"{self.dialog_prefix}_", 1)[1].split('"')[0]
            return FixtureLocator(self, "export_control", field)
        if self.form == "card" and 'id="form3_' in selector:
            field = selector.split('"')[1]
            return FixtureLocator(self, "extension" if "Продление" in field else "card_input", field)
        return FixtureLocator(self)

    def get_by_text(self, title, *, exact=False):
        if exact:
            kind = "text_option" if self.type_dropdown and title == self.text_caption else None
        else:
            assert isinstance(title, re.Pattern)
            kind = "export_entry" if self.menu and title.search(self.export_caption) else None
        return FixtureLocator(self, kind)


class FixtureLocator:
    def __init__(self, page, kind=None, value=None):
        self.page, self.kind, self.value = page, kind, value

    def count(self):
        if (self.kind is None or (self.kind == "doc_type" and not self.page.dialog)
                or (self.kind == "status_option" and not self.page.status_draft)):
            return 0
        key = self.value if self.kind == "export_control" else self.kind
        if self.page.target_delays.get(key, 0):
            self.page.target_delays[key] -= 1
            return 0
        return 2 if key in self.page.ambiguous else 1

    def get_by_text(self, title, *, exact=False):
        assert self.kind == "workspace" and exact
        return FixtureLocator(self.page, "section", title)

    def filter(self, *, has_text):
        known = (*FORM_TITLE.values(), "Статусы", "На линии", *(row[0] for row in CONTRACT_ROWS))
        value = next((name for name in known
                      if has_text.fullmatch(name)), None)
        assert value
        if self.kind == "section_items":
            assert (self.page.section, value) in (("Автопарк", "Статусы"), ("Водители", "Договоры"))
        return FixtureLocator(self.page, self.kind, value)

    def and_(self, selector):
        return self

    def locator(self, selector):
        if self.kind == "scroll":
            return FixtureLocator(self.page, "turn", selector.split('"')[1])
        assert self.kind == "grid" and 'colindex="1"' in selector
        return FixtureLocator(self.page, "number_cell")

    def evaluate_all(self, script):
        if self.kind in (None, "report"):
            assert "e.id" in script
            return [self.value] * self.count()
        if self.kind == "title":
            title = FORM_TITLE[self.page.form]
            return [title]
        assert self.kind == "filters"
        if self.page.form != "statuses":
            return []
        return [
            (f"form1_КомпоновщикПользовательскиеНастройкиЭлемент{index}Использование#title_text", field)
            for index, field in enumerate(("Статус:", "Подразделение:"))
        ]

    def evaluate(self, script, fields, *, timeout):
        page = self.page
        if self.kind == "turn":
            assert script == browser._LIST_TURN and fields["title"] == self.value
            self.click(timeout=timeout)
            return True
        if self.kind == "extension":
            assert fields == browser._EXTENSION_FIELDS
            rows = page.extensions
            search, applied = None, ""
        else:
            assert self.kind == "grid"
            search = fields.get("search") if isinstance(fields, dict) else None
            if isinstance(fields, dict):
                fields = fields["fields"]
            assert fields == (browser.STATUS_COLUMNS if page.form == "statuses" else browser.CONTRACT_COLUMNS)
            rows = page.list_rows[page.form]
            applied = page.applied_search if page.form == "contracts" else ""
            if page.form == "contracts" and page.reset_remaining:
                page.reset_remaining -= 1
                if not page.reset_remaining:
                    applied = page.applied_search = ""
                    page.search_events.append("full list returned")
            if page.form == "contracts" and applied:
                rows = (page.search_result if page.search_result is not None
                        else [row for row in rows if row[0] == applied])
            else:
                start = page.position[page.form]
                rows = rows[start:start + page.window_size]
        return {
            "indices": list(map(str, range(1, len(fields) + 1))),
            "values": rows,
            "clipped": bool(applied and page.search_clipped),
            "empty_marker": not rows,
            "search_marked": bool(
                search == applied and applied and page.search_highlights
                and any(row[0] == applied for row in rows)
            ),
        }

    def get_attribute(self, name, *, timeout):
        page = self.page
        if name == "id":
            if self.kind == "doc_type":
                return f"{page.dialog_prefix}_DocumentTypeElement_i0"
            if self.kind == "filter_value":
                return f"form1_КомпоновщикПользовательскиеНастройкиЭлемент{self.value}Значение_i0"
            return f"form{self.value}_Список" if self.kind == "grid" else self.value
        assert name == "class"
        if self.kind == "turn":
            if page.applied_search:
                return "turn disabled" if page.search_edges.get(self.value, True) else "turn"
            if len(page.list_rows[page.form]) <= 2 and page.position[page.form] == 0:
                return "turn disabled"
            edge_position = 0 if self.value == "В начало" else 1
            disabled = page.position[page.form] == edge_position
            return f"turn{' disabled' if disabled else ''}"
        if self.kind == "check":
            return f"checkbox{' select' if page.filters[self.value] else ''}"
        assert self.kind == "export_control" and self.value == "OnlySelectedElement"
        return "checkbox select" if page.only_selected else "checkbox"

    def input_value(self, *, timeout):
        page = self.page
        if self.kind == "search":
            return page.status_search if page.form == "statuses" else page.search
        if self.kind == "doc_type":
            if page.format_pending:
                if page.format_delay:
                    page.format_delay -= 1
                else:
                    page.doc_type, page.format_pending = "Текстовый документ", False
            return page.doc_type
        if self.kind == "filter_value":
            return page.status if self.value == 0 else "Колонна 1"
        if self.kind == "report":
            page.report_reads += 1
            return "" if page.report_reads == 1 else page.exports[-1]
        assert self.kind == "card_input"
        row = next(row for row in page.list_rows["contracts"] if row[0] == page.card_number)
        return {
            "Номер": row[0], "Дата": row[1], "ТС": row[3],
            "Водитель": "Чужой водитель" if page.wrong_card else row[4],
            "Статус": row[2], "НачалоДействия": row[5],
            "ОкончаниеДействияБезПродления": row[6],
        }[self.value.removesuffix("_i0").split("_", 1)[1]]

    def click(self, *, timeout):
        page = self.page
        page.actions.append((self.kind, self.value))
        if self.kind == "section":
            page.section = self.value
        elif self.kind == "section_items":
            page.form = "statuses" if self.value == "Статусы" else "contracts"
        elif self.kind == "tabs":
            page.form = next(form for form, title in FORM_TITLE.items() if title == self.value)
        elif self.kind == "check":
            page.filters[self.value] = not page.filters[self.value]
        elif self.kind == "status_option":
            page.status, page.status_draft = self.value, ""
        elif self.kind == "turn":
            page.position[page.form] = 0 if self.value == "В начало" else 1
        elif self.kind == "more":
            page.menu = True
        elif self.kind == "export_entry":
            page.menu, page.dialog, page.export_all = False, True, False
            page.doc_type = "Табличный документ"
        elif self.kind == "text_option":
            page.format_pending, page.type_dropdown = True, False
        elif self.kind == "export_control":
            if self.value == "CheckAll":
                page.export_all = True
            elif self.value == "DocumentTypeElement_DLB":
                page.type_dropdown = True
            else:
                assert self.value == "Ok" and page.export_all and not page.only_selected
                assert page.doc_type == "Текстовый документ"
                fields = browser.STATUS_COLUMNS if page.form == "statuses" else browser.CONTRACT_COLUMNS
                page.exports.append(tsv(fields, page.list_rows[page.form]))
                page.form, page.dialog, page.report_reads = "report", False, 0
        else:
            assert self.kind in ("search", "filter_value")

    def fill(self, content, *, timeout):
        if self.kind == "search":
            self.page.search = content
            if content:
                self.page.search_events.append(("searched", content))
            return
        assert self.kind == "filter_value" and self.value == 0
        self.page.status_draft = content

    def press(self, key, *, timeout):
        if self.kind == "filter_value":
            assert key == "End" and self.page.status_draft == "На линии"
            return
        assert self.kind == "search" and key == "Enter"
        if self.page.ignore_search_enter:
            return
        if not self.page.search and self.page.applied_search and self.page.reset_delay:
            self.page.reset_remaining = self.page.reset_delay
            self.page.search_events.append("reset requested")
        else:
            self.page.applied_search = self.page.search

    def dblclick(self, *, timeout):
        assert self.kind == "number_cell" and self.page.search == self.value
        self.page.actions.append(("card", self.value))
        self.page.card_number = self.value
        self.page.form = "card"


def collect(steps):
    for _ in range(250):
        try:
            next(steps)
        except StopIteration as result:
            return result.value
    raise AssertionError("Сбор не завершился за ожидаемое количество шагов")


@pytest.fixture(autouse=True)
def advancing_browser_clock(monkeypatch):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))


def test_grid_waits_for_stable_rows_after_turn(monkeypatch):
    page = FixturePage()
    page.form = "statuses"
    page.position["statuses"] = 0
    page.filters = [True, False]
    page.status = "На линии"
    transient_reads = []
    original = FixtureLocator.evaluate

    def evaluate(locator, script, fields, *, timeout):
        data = original(locator, script, fields, timeout=timeout)
        if locator.kind == "grid" and page.position["statuses"] == 1 and not transient_reads:
            transient_reads.append(True)
            data["values"] = (STATUS_ROWS[2],)
        return data

    monkeypatch.setattr(FixtureLocator, "evaluate", evaluate)
    form = browser._ContractPage(page, BASE, URL)
    witness = collect(form._collect_grid("statuses", browser._STATUS_TITLE, "form1", browser.STATUS_COLUMNS))
    assert transient_reads == [True]
    assert witness.row_count == 3
    assert page.actions.count(("turn", "Следующая страница")) == 1


def test_grid_stabilizes_on_content_even_when_viewport_height_changes(monkeypatch):
    page = FixturePage()
    page.form = "statuses"
    page.filters = [True, False]
    page.status = "На линии"
    original = FixtureLocator.evaluate
    samples = count()

    def evaluate(locator, script, fields, *, timeout):
        data = original(locator, script, fields, timeout=timeout)
        if locator.kind == "grid":
            data["clipped"] = next(samples) % 2 == 0
        return data

    monkeypatch.setattr(FixtureLocator, "evaluate", evaluate)
    form = browser._ContractPage(page, BASE, URL)
    witness = collect(form._collect_grid("statuses", browser._STATUS_TITLE, "form1", browser.STATUS_COLUMNS))
    assert witness.row_count == 3
    assert page.actions.count(("turn", "Следующая страница")) == 1


def test_full_lists_card_and_fresh_retry_reuse_the_same_ready_tab():
    page = FixturePage()
    lists = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert lists.base == BASE
    assert lists.statuses.raw == tsv(browser.STATUS_COLUMNS, STATUS_ROWS).encode()
    assert lists.contracts.raw == tsv(browser.CONTRACT_COLUMNS, CONTRACT_ROWS).encode()
    for item in (lists.statuses, lists.contracts):
        assert item.witness.row_count == 3
        assert item.witness.method == "grid"
        assert item.captured_at.utcoffset() is not None
    assert page.actions.count(("turn", "В начало")) == 2
    assert page.actions.count(("turn", "Следующая страница")) == 2
    assert page.filters == [True, False]
    assert page.status == "На линии" and not page.status_draft

    cards = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    assert len(cards) == 1
    assert cards[0]["ends_on"] == "2026-08-01"
    assert cards[0]["extension_dates"] == ["2026-09-01"]
    assert cards[0]["extension_table_complete"]
    assert cards[0]["plate"] == STATUS_ROWS[0][0]
    assert datetime.fromisoformat(cards[0]["captured_at"]).utcoffset() is not None
    assert page.form == "contracts" and not page.search

    page.list_rows["contracts"] = (*CONTRACT_ROWS[:2], (
        *CONTRACT_ROWS[2][:-1], "30.11.2026",
    ))
    second = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert second.contracts.raw != lists.contracts.raw
    assert second.contracts.witness.ordered_rows_sha256 != lists.contracts.witness.ordered_rows_sha256
    assert second.contracts.raw == tsv(browser.CONTRACT_COLUMNS, page.list_rows["contracts"]).encode()


def test_rejects_mismatched_open_card_and_accepts_a_verified_empty_extension_table():
    page = FixturePage()
    page.form = "contracts"
    page.wrong_card = True
    with pytest.raises(ContractSourceError, match="Реквизиты карточки"):
        collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    page.form = "contracts"
    page.search = ""
    page.applied_search = ""
    page.wrong_card = False
    page.extensions = []
    cards = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    assert cards[0]["extension_dates"] == []


def test_consecutive_cards_wait_for_the_previous_native_search_to_reset():
    page = FixturePage()
    page.form = "contracts"
    page.reset_delay = 3
    cards = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD, SECOND_CARD]))
    assert [card["number"] for card in cards] == ["Т-101", "Т-102"]
    assert page.search_events[:4] == [
        ("searched", "Т-101"), "reset requested", "full list returned", ("searched", "Т-102"),
    ]
    assert page.search_events[-2:] == ["reset requested", "full list returned"]
    assert not page.search and not page.applied_search


@pytest.mark.parametrize(("scenario", "expected"), [
    ("stale", ("applied=unconfirmed", "rows_total=1", "exact_number=True", "reason=search_not_proven")),
    ("unchanged last window", ("applied=unconfirmed", "rows_visible=25", "rows_total=None",
                                "exact_number=False", "start=False", "next_disabled=True", "end=True",
                                "rows_changed=False", "reason=edges_unconfirmed")),
    ("duplicate", ("rows_visible=2", "rows_total=2", "exact_number=True", "reason=not_unique")),
    ("empty", ("rows_visible=0", "rows_total=0", "exact_number=False", "reason=not_unique")),
    ("wrong number", ("applied=unconfirmed", "rows_total=1", "exact_number=False", "reason=number_mismatch")),
    ("wrong identity", ("applied=highlighted", "rows_total=1", "exact_number=True", "reason=identity_changed")),
    ("unknown end", ("rows_visible=1", "rows_total=None", "end=False", "reason=edges_unconfirmed")),
    ("clipped", ("rows_visible=1", "rows_total=None", "clipped=True", "reason=edges_unconfirmed")),
])
def test_card_search_rejects_unproven_results_with_nonidentifying_diagnostics(scenario, expected, caplog):
    page = FixturePage()
    page.form = "contracts"
    failure = "единственный договор"
    if scenario == "stale":
        page.position["contracts"] = 0
        page.list_rows["contracts"] = CONTRACT_ROWS[:1]
        page.ignore_search_enter = True
    elif scenario == "unchanged last window":
        page.window_size = 25
        page.list_rows["contracts"] = (CONTRACT_ROWS[0],) + tuple(
            (f"Другой-{i:02d}", *CONTRACT_ROWS[1][1:]) for i in range(25)
        )
        page.ignore_search_enter = True
    elif scenario == "duplicate":
        page.search_result = (CONTRACT_ROWS[0], CONTRACT_ROWS[0])
    elif scenario == "empty":
        page.search_result = ()
    elif scenario == "wrong number":
        page.search_result = (("Т-1010", *CONTRACT_ROWS[0][1:]),)
    elif scenario == "wrong identity":
        row = CONTRACT_ROWS[0]
        page.search_result = ((*row[:4], "Другой водитель", *row[5:]),)
        failure = "Реквизиты найденной строки"
    elif scenario == "unknown end":
        page.search_edges = {"В конец": False}
    elif scenario == "clipped":
        page.search_clipped = True

    with caplog.at_level("INFO"), pytest.raises(ContractSourceError, match=failure):
        collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    log = next(record.message for record in caplog.records if "card search" in record.message)
    assert "confirmed=False" in log
    assert all(value in log for value in expected)
    assert all(private not in log for private in (CARD["number"], CARD["driver"], CARD["plate"]))
    assert not any(action == "card" for action, _ in page.actions)


def test_bounded_changed_result_without_highlight_waits_for_unfiltered_rows_after_one_card(caplog):
    page = FixturePage()
    page.form = "contracts"
    page.search_highlights = False
    page.reset_delay = 3
    with caplog.at_level("INFO"):
        cards = collect(browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD]))
    assert [card["number"] for card in cards] == [CARD["number"]]
    assert "applied=bounded-result-changed" in caplog.text
    assert page.search_events[-2:] == ["reset requested", "full list returned"]
    assert not page.search and not page.applied_search


@pytest.mark.parametrize("interruption", ["database", "manual_search", "cancel"])
def test_reset_of_the_previous_card_search_never_advances_after_interruption(interruption):
    page = FixturePage()
    page.form = "contracts"
    page.reset_delay = 3
    steps = browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD, SECOND_CARD])
    for _ in range(120):
        next(steps)
        if page.reset_remaining == 2:
            break
    else:
        pytest.fail("Ожидание сброса поиска не началось")
    if interruption == "cancel":
        steps.close()
    else:
        if interruption == "database":
            page.url = URL.replace(BASE, "Gamma")
            failure = "изменился адрес базы"
        else:
            page.search = "Ручной поиск"
            failure = "сторонний поиск"
        with pytest.raises(ContractSourceError, match=failure):
            next(steps)
    if interruption == "manual_search":
        assert page.search == "Ручной поиск"
    assert ("searched", "Т-102") not in page.search_events
    assert ("card", "Т-102") not in page.actions


@pytest.mark.parametrize("surface", ["report", "search", "card"])
def test_cancelled_collection_recovers_only_its_observed_view(surface):
    page = FixturePage()
    if surface == "report":
        steps = browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True)

        def reached():
            return page.form == "report" and page.report_reads == 1
    else:
        page.form = "contracts"
        steps = browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD])

        def reached():
            own = browser._OWNED_UI[page]
            return own.card is not None if surface == "card" else bool(own.search)

    for _ in range(120):
        next(steps)
        if reached():
            break
    else:
        pytest.fail("Не достигнуто прерываемое состояние")
    steps.close()

    lists = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert lists.statuses.witness.row_count == lists.contracts.witness.row_count == 3
    assert page.form == "contracts" and not page.search


def test_cancelled_card_search_leaves_a_later_manual_search_intact():
    page = FixturePage()
    page.form = "contracts"
    steps = browser.collect_contract_cards(page, base=BASE, url=URL, rows=[CARD])
    next(steps)
    assert page.search == "Т-101"
    steps.close()
    page.search = "Ручной отбор"
    before = list(page.actions)
    with pytest.raises(ContractSourceError, match="сторонний поиск"):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert page.search == "Ручной отбор" and page.actions == before


@pytest.mark.parametrize("initial", ["report", "card"])
def test_foreign_active_form_is_left_untouched(initial):
    page = FixturePage()
    page.form = initial
    with pytest.raises(ContractSourceError, match="Откройте начальную страницу"):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert page.form == initial and page.actions == []


@pytest.mark.parametrize("kind", ["status_search", "contract_filter", "only_selected"])
def test_incomplete_scope_cannot_produce_a_verified_snapshot(kind):
    page = FixturePage()
    page.status_search = "Тест" if kind == "status_search" else ""
    page.contracts_filtered = kind == "contract_filter"
    page.only_selected = kind == "only_selected"
    expected_error = "выделенных" if kind == "only_selected" else "отборы"
    with pytest.raises(ContractSourceError, match=expected_error):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert len(page.exports) == int(kind == "contract_filter")


@pytest.mark.parametrize("target", [
    "more", "export_entry", "doc_type", "text_option", "DocumentTypeElement_DLB", "CheckAll",
    "OnlySelectedElement", "Ok",
])
def test_export_waits_for_the_exact_delayed_target(target):
    page = FixturePage()
    page.target_delays[target] = 2
    lists = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert lists.statuses.witness.row_count == lists.contracts.witness.row_count == 3
    assert page.target_delays[target] == 0


def test_export_waits_until_1c_applies_the_selected_format():
    page = FixturePage()
    page.format_delay = 3
    lists = collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert lists.contracts.witness.row_count == 3
    assert page.format_delay == 0


@pytest.mark.parametrize("target", ["export_entry", "text_option", "OnlySelectedElement", "Ok"])
def test_export_never_clicks_when_the_target_is_ambiguous(target):
    page = FixturePage()
    page.ambiguous.add(target)
    with pytest.raises(ContractSourceError, match="неоднознач|несколько"):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert ("export_control", "Ok") not in page.actions
    assert (target, None) not in page.actions
    assert not page.exports


@pytest.mark.parametrize(("caption", "different"), [
    ("export_caption", "Вывести список подразделений"),
    ("text_caption", "Текстовый документ для примера"),
])
def test_export_times_out_without_clicking_a_similar_label(monkeypatch, caption, different):
    page = FixturePage()
    setattr(page, caption, different)
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=count().__next__))
    with pytest.raises(ContractSourceError, match="не появилась цель"):
        collect(browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True))
    assert ("text_option", None) not in page.actions and not page.exports
    if caption == "export_caption":
        assert ("export_entry", None) not in page.actions


@pytest.mark.parametrize("interruption", ["dialog", "database", "cancel"])
def test_export_stops_if_the_destination_changes_while_waiting_for_format(interruption):
    page = FixturePage()
    page.target_delays["text_option"] = 2
    steps = browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True)
    for _ in range(120):
        next(steps)
        if page.target_delays["text_option"] == 1:
            break
    else:
        pytest.fail("Ожидание текстового формата не началось")
    if interruption == "cancel":
        steps.close()
    else:
        if interruption == "database":
            page.url = URL.replace(BASE, "Gamma")
            message = "изменился адрес базы"
        else:
            page.dialog_prefix = "form8"
            message = "Окно вывода списка 1С изменилось"
        with pytest.raises(ContractSourceError, match=message):
            next(steps)
    assert ("text_option", None) not in page.actions and not page.exports


def test_export_rechecks_selected_only_before_confirming_a_delayed_ok():
    page = FixturePage()
    page.target_delays["Ok"] = 2
    steps = browser.collect_contract_lists(page, base=BASE, url=URL, diagnostic_grid=True)
    for _ in range(120):
        next(steps)
        if page.target_delays["Ok"] == 1:
            break
    else:
        pytest.fail("Ожидание кнопки подтверждения не началось")
    page.only_selected = True
    with pytest.raises(ContractSourceError, match="только выделенных"):
        next(steps)
    assert ("export_control", "Ok") not in page.actions and not page.exports
