from datetime import datetime

import pytest

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

BASE = "Beta"
URL = f"https://one-c.example.invalid:8443/{BASE}/ru/"


class Workspace:
    def __init__(self, *, visible=True, login=False):
        self.url = URL
        self.visible = visible
        self.login = login
        self.navigations = []

    def is_closed(self):
        return False

    def locator(self, selector):
        return self.Match(self.visible if selector == browser._WORKSPACE else self.login)

    def goto(self, *args, **kwargs):
        self.navigations.append((args, kwargs))

    class Match:
        def __init__(self, visible):
            self.visible = visible

        def count(self):
            return int(self.visible)


def finish(steps):
    for _ in range(100):
        try:
            next(steps)
        except StopIteration as done:
            return done.value
    raise AssertionError("Сбор не завершился за ожидаемое количество шагов")


@pytest.mark.parametrize("foreign", [
    "https://example.invalid:8443/Beta/ru/",
    "https://one-c.example.invalid:8443/Gamma/ru/",
    "https://one-c.example.invalid:8443/Beta/ru/auth",
    "https://one-c.example.invalid:8443/Beta/ru/?redirect=elsewhere",
])
def test_list_collection_rejects_foreign_or_login_path_before_actions(foreign):
    page = Workspace()
    page.url = foreign
    with pytest.raises(ContractSourceError, match="адрес"):
        finish(browser.collect_contract_lists(page, base=BASE, url=URL))
    assert not page.navigations


def test_login_is_reported_without_reading_forms():
    page = Workspace(login=True)
    source = browser._ContractPage(page, BASE, URL)
    with pytest.raises(ContractSourceError, match="Войдите"):
        source._workspace()


def test_poll_rechecks_database_when_resumed():
    page = Workspace()
    source = browser._ContractPage(page, BASE, URL)
    work = source._await(lambda: None, "test")
    next(work)
    page.url = URL.replace(BASE, "Gamma")
    with pytest.raises(ContractSourceError, match="адрес"):
        next(work)


def test_grid_witness_is_checked_against_native_text():
    columns = browser.STATUS_COLUMNS
    rows = [("А111АА000", "Тест", "На линии", "Сотрудник А"),
            ("А222АА000", "Тест", "На линии", "Сотрудник Б")]
    raw = "\t".join(columns) + "\n" + "\n".join("\t".join(row) for row in rows)
    grid = browser.ContractGridCollector("statuses")
    grid.add_page(columns, rows, at_start=True, at_end=True)
    capture = browser._matched_export("statuses", raw.encode(), grid.finish())
    assert capture.raw == raw.encode()
    assert capture.witness.method == "grid"
    assert isinstance(capture.captured_at, datetime) and capture.captured_at.utcoffset() is not None
    altered = raw.replace("А222АА000", "А333АА000")
    with pytest.raises(ContractSourceError, match="выгрузка"):
        browser._matched_export("statuses", altered.encode(), grid.finish())


_ORDER = ["tab", "openedCell_cmd_00000000-0000-0000-0000-000000000001",
          "Заказ-наряд Т-1 от 07.12.2026 10:11:12", False]
_HOME = ["tab", "openedCell_start", "Начальная страница", False]
_STOCK_HOME = ["tab", "openedCell_cmd_HOME", "Начальная страница", False]
_JOURNAL = ["tab", "openedCell_cmd_00000000-0000-0000-0000-000000000003", "Договоры", False]
_EXPORT_DIALOG = ["dialog", "form50_DocumentTypeElement_i0", "", True]
_REPORT = ["report", "openedCell_cmd_00000000-0000-0000-0000-000000000004", "form51_TextDocument", False]


class SharedWorkspace(Workspace):
    def __init__(self, origin):
        super().__init__()
        self.origin = self.active = origin
        self.origin_exists = True
        self.manual = False
        self.delayed_screen = None
        self.actions = []

    def evaluate(self, script, request):
        assert script == browser._FORM_LEASE_JS
        operation = request["operation"]
        if operation == "begin":
            return self.origin
        if operation == "state":
            return None if self.manual else self.active
        if operation == "origin":
            return self.origin_exists and self.active == self.origin
        if operation == "origin_exists":
            return self.origin_exists
        if operation == "tool_finish":
            return "existing"
        return True

    def locator(self, selector):
        if self.origin == _STOCK_HOME:
            if selector == (
                "#mainSurface.fullSize.IWeb #openedCell.openedHor.panelsBorder "
                "#openedCell_cmd_HOME.openedItem.openedHome:visible"
            ):
                return self.Tab(self, "origin", self.origin)
        elif self.origin and selector == f'#openedCell_cont [id="{self.origin[1]}"]:visible':
            return self.Tab(self, "origin", self.origin)
        return super().locator(selector)

    def wait_for_timeout(self, _milliseconds):
        if self.delayed_screen:
            self.actions.append(("settled", self.delayed_screen[1]))
            self.active, self.delayed_screen = self.delayed_screen, None

    class Tab:
        def __init__(self, workspace, name, destination, *, delayed=False):
            self.workspace = workspace
            self.name = name
            self.destination = destination
            self.delayed = delayed

        def count(self):
            return 1

        def evaluate(self, script, request, *, timeout):
            assert script == browser._FORM_LEASE_ACTION and timeout == browser._CLICK_MS
            assert request["action"] == "click"
            if self.workspace.manual or request["active"] != self.workspace.active:
                return False
            self.workspace.actions.append(("click", self.name))
            if self.delayed:
                self.workspace.delayed_screen = self.destination
            else:
                self.workspace.active = self.destination
            return True


@pytest.mark.parametrize("origin", [_ORDER, _HOME, _STOCK_HOME])
def test_shared_tab_lease_restores_exact_native_identity(origin):
    page = SharedWorkspace(origin)
    lease = browser.preserve_contract_form(page, base=BASE, url=URL)
    assert browser.contract_tab_signed_in(page, base=BASE)
    lease.before_step()
    lease.perform(page.Tab(page, "journal", _JOURNAL), "click", expected=("tab", "Договоры"))
    lease.after_step()
    lease.restore()
    lease.verify_origin()
    assert page.actions == [("click", "journal"), ("click", "origin")]
    assert page.active == origin and not page.navigations


def test_shared_tab_waits_for_a_late_native_transition_before_restoring():
    page = SharedWorkspace(_ORDER)
    lease = browser.preserve_contract_form(page, base=BASE, url=URL)
    lease.perform(page.Tab(page, "journal", _JOURNAL, delayed=True), "click", expected=("tab", "Договоры"))
    lease.after_step()
    assert page.active == _ORDER
    with pytest.raises(ContractSourceError, match="Переход между формами"):
        lease.verify_origin()
    lease.restore()
    lease.verify_origin()
    assert page.actions == [("click", "journal"), ("settled", _JOURNAL[1]), ("click", "origin")]


@pytest.mark.parametrize("same_tab", [True, False])
def test_shared_tab_report_may_temporarily_return_only_to_its_confirmed_caller(same_tab):
    page = SharedWorkspace(_ORDER)
    lease = browser.preserve_contract_form(page, base=BASE, url=URL)
    lease.perform(page.Tab(page, "journal", _JOURNAL), "click", expected=("tab", "Договоры"))
    lease.after_step()
    lease.perform(page.Tab(page, "dialog", _EXPORT_DIALOG), "click", expected=("dialog", ""))
    lease.after_step()
    interim = _JOURNAL if same_tab else [
        "tab", "openedCell_cmd_00000000-0000-0000-0000-000000000009", "Договоры", False,
    ]
    lease.perform(page.Tab(page, "submit", interim), "click", expected=("report", ""))
    page.delayed_screen = _REPORT

    if same_tab:
        lease.after_step()
        lease.restore()
        lease.verify_origin()
        assert page.actions[-2:] == [("settled", _REPORT[1]), ("click", "origin")]
    else:
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            lease.restore()
        assert ("click", "origin") not in page.actions


@pytest.mark.parametrize("interruption", ["operator", "missing_origin", "same_caption", "other_base"])
def test_shared_tab_never_restores_by_click_after_takeover_or_lost_identity(interruption):
    page = SharedWorkspace(_ORDER)
    lease = browser.preserve_contract_form(page, base=BASE, url=URL)
    lease.perform(page.Tab(page, "journal", _JOURNAL), "click", expected=("tab", "Договоры"))
    lease.after_step()
    if interruption == "operator":
        page.manual = True
    elif interruption == "missing_origin":
        page.origin_exists = False
    elif interruption == "other_base":
        page.url = URL.replace(BASE, "Gamma")
    else:
        page.active = ["tab", "openedCell_cmd_00000000-0000-0000-0000-000000000009", _ORDER[2], False]
    with pytest.raises(ContractSourceError):
        lease.restore()
    assert page.actions == [("click", "journal")]


def test_shared_tab_rejects_unverified_initial_form_without_actions():
    page = SharedWorkspace(None)
    with pytest.raises(ContractSourceError, match="Исходная форма"):
        browser.preserve_contract_form(page, base=BASE, url=URL)
    assert not page.actions
