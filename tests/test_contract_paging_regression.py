import os
from itertools import count
from pathlib import Path
from types import SimpleNamespace

import pytest

from zakaz import contract_check_browser as browser
from zakaz import one_c_worker
from zakaz.contract_check_source import (
    ContractGridCollector,
    ContractGridSeamError,
    ContractSourceError,
)

GRID_ID = "form1_Список"
URL = "https://one-c.example.invalid:8443/Beta/ru/"
ROWS = tuple(
    (f"А{index:03d}АА777", "Колонна 1", "На линии", f"Тестовый водитель {index}")
    for index in range(1, 7)
)


def native_text(rows):
    return ("\n".join("\t".join(row) for row in (browser.STATUS_COLUMNS, *rows)) + "\n").encode()


class VirtualStatusList:
    def __init__(self, *, page_step=2, wheel_step=1, mutate_on_rewind=False):
        self.page_step = page_step
        self.wheel_step = wheel_step
        self.mutate_on_rewind = mutate_on_rewind
        self.position = 0
        self.moves = []
        self.rows = ROWS

    def get_attribute(self, name, *, timeout):
        assert name == "id"
        return GRID_ID

    def evaluate(self, script, fields, *, timeout):
        if script == browser._GRID_READ:
            assert fields == browser.STATUS_COLUMNS
            return {
                "indices": ["0", "1", "2", "3"],
                "values": self.rows[self.position:self.position + 2],
                "clipped": False,
            }
        assert script == browser._LIST_SCROLL and fields["gridId"] == GRID_ID
        self.moves.append("wheel")
        self.position = min(len(self.rows) - 2, self.position + self.wheel_step)
        return True

    def edge(self, grid_id, title):
        assert grid_id == GRID_ID
        return self.position == (0 if title == "В начало" else len(self.rows) - 2)

    def turn(self, grid_id, title):
        assert grid_id == GRID_ID
        self.moves.append(title)
        if title == "В начало":
            self.position = 0
            if self.mutate_on_rewind:
                self.rows = (*self.rows[1:], self.rows[0])
        else:
            assert title == "Следующая страница"
            self.position = min(len(self.rows) - 2, self.position + self.page_step)


def collect_grid(monkeypatch, grid):
    ticks = count()
    monkeypatch.setattr(browser, "time", SimpleNamespace(monotonic=lambda: next(ticks) / 10))
    form = browser._ContractPage(grid, "Beta", URL)
    form._workspace = lambda: True
    form._list = lambda title: grid
    form._assert_filters = lambda kind, prefix: None
    form._edge = grid.edge
    form._turn_list = grid.turn
    steps = form._collect_grid("statuses", browser._STATUS_TITLE, "form1", browser.STATUS_COLUMNS)
    for _ in range(160):
        try:
            next(steps)
        except StopIteration as result:
            return result.value
    raise AssertionError("Чтение не завершилось за ожидаемое количество шагов")


def test_native_page_seam_falls_back_to_overlapping_scroll(monkeypatch):
    grid = VirtualStatusList()
    witness = collect_grid(monkeypatch, grid)
    assert grid.moves == ["Следующая страница", "В начало"] + ["wheel"] * 4
    assert browser._matched_export("statuses", native_text(ROWS), witness).witness.row_count == len(ROWS)
    with pytest.raises(ContractSourceError, match="расходится с полным списком 1С"):
        browser._matched_export("statuses", native_text((*ROWS[:2], *ROWS[3:])), witness)


def test_fallback_does_not_accept_another_unproven_seam(monkeypatch):
    grid = VirtualStatusList(wheel_step=2)
    with pytest.raises(ContractSourceError, match="разрыв или неоднозначность"):
        collect_grid(monkeypatch, grid)
    assert grid.moves == ["Следующая страница", "В начало", "wheel"]


def test_fallback_does_not_mix_rows_if_beginning_changed(monkeypatch):
    grid = VirtualStatusList(mutate_on_rewind=True)
    with pytest.raises(ContractSourceError, match="Начало списка 1С изменилось"):
        collect_grid(monkeypatch, grid)
    assert grid.moves == ["Следующая страница", "В начало"]


def test_verified_native_pagination_remains_the_fast_path(monkeypatch):
    grid = VirtualStatusList(page_step=1)
    witness = collect_grid(monkeypatch, grid)
    assert grid.moves == ["Следующая страница"] * 4
    assert browser._matched_export("statuses", native_text(ROWS), witness).witness.row_count == len(ROWS)


def test_native_recovery_uses_the_confirmed_control_and_disarms_after_each_turn(monkeypatch):
    grid = VirtualStatusList()
    armed = []
    calls = []
    disarmed = []

    class Lease:
        _token = "fixture-lease"
        _current = ("tab", "statuses")

        def before_step(self):
            pass

        def native_turn(self, base, kind, grid_id, direction):
            assert armed[-1] == ("В начало" if direction == "first" else "Следующая страница")
            assert (base, kind, grid_id) == ("Beta", "statuses", GRID_ID)
            calls.append(direction)
            yield
            grid.position = 0 if direction == "first" else grid.position + 1

        def _run(self, operation):
            assert operation == "disallow_list_turn"
            disarmed.append(armed[-1])

    original_init = browser._ContractPage.__init__
    original_evaluate = grid.evaluate

    def attach(form, *args):
        original_init(form, *args)
        form._lease = Lease()
        form._nav = lambda grid_id, title: grid

    def evaluate(script, fields, *, timeout):
        if script == browser._LIST_TURN:
            assert fields["gridId"] == GRID_ID and fields["token"] == "fixture-lease" and fields["native"]
            armed.append(fields["title"])
            return True
        return original_evaluate(script, fields, timeout=timeout)

    monkeypatch.setattr(browser._ContractPage, "__init__", attach)
    monkeypatch.setattr(grid, "evaluate", evaluate)
    witness = collect_grid(monkeypatch, grid)
    assert calls == ["first"] + ["next"] * 4
    assert armed == disarmed
    assert grid.moves == ["Следующая страница"]
    assert browser._matched_export("statuses", native_text(ROWS), witness).witness.row_count == len(ROWS)


@pytest.mark.parametrize("prepend", [False, True])
def test_terminal_native_view_reuses_only_the_exact_observed_boundary(prepend):
    collector = ContractGridCollector("statuses")
    first, second = ROWS[:4], ROWS[3:]
    if prepend:
        first, second = second, first
    terminal = second[:-1] if prepend else second[1:]
    collector.add_page(browser.STATUS_COLUMNS, first, at_start=True, at_end=False)
    collector.add_page(browser.STATUS_COLUMNS, second, at_start=False, at_end=False)
    collector.add_page(browser.STATUS_COLUMNS, terminal, at_start=False, at_end=True)
    witness = collector.finish()
    assert browser._matched_export("statuses", native_text(ROWS), witness).witness.row_count == len(ROWS)
    with pytest.raises(ContractSourceError, match="расходится с полным списком 1С"):
        browser._matched_export("statuses", native_text((*ROWS[:3], *ROWS[4:])), witness)
    changed = (*ROWS[:3], (*ROWS[3][:3], "Другой водитель"), *ROWS[4:])
    with pytest.raises(ContractSourceError, match="расходится с полным списком 1С"):
        browser._matched_export("statuses", native_text(changed), witness)


@pytest.mark.parametrize(("wrong_side", "at_end"), [(True, True), (False, False)])
def test_nonterminal_or_wrong_side_view_does_not_close_the_witness(wrong_side, at_end):
    collector = ContractGridCollector("statuses")
    collector.add_page(browser.STATUS_COLUMNS, ROWS[:4], at_start=True, at_end=False)
    collector.add_page(browser.STATUS_COLUMNS, ROWS[3:], at_start=False, at_end=False)
    terminal = ROWS[3:5] if wrong_side else ROWS[4:]
    with pytest.raises(ContractGridSeamError):
        collector.add_page(browser.STATUS_COLUMNS, terminal, at_start=False, at_end=at_end)
    with pytest.raises(ContractSourceError, match="конец списка"):
        collector.finish()


def test_native_pager_subprocess_yields_and_is_killed_when_cancelled(tmp_path, monkeypatch):
    (tmp_path / "contract_pager.ps1").write_text("# fixture", encoding="utf-8")
    profile = tmp_path / "profile"
    worker = one_c_worker._BrowserSession(profile, tmp_path, URL)
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(one_c_worker.subprocess, "CREATE_NO_WINDOW", 0, raising=False)
    processes = []

    class Process:
        returncode = None

        def __init__(self, args, **kwargs):
            assert args[-8:] == ["-Base", "Beta", "-Form", "statuses", "-GridId", GRID_ID, "-Direction", "next"]
            assert kwargs["stdin"] == one_c_worker.subprocess.DEVNULL
            processes.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def poll(self):
            return self.returncode

        def communicate(self):
            return b"invoked\r\n", None

        def kill(self):
            self.returncode = 1

    monkeypatch.setattr(one_c_worker.subprocess, "Popen", Process)
    steps = worker._native_contract_turn("Beta", "statuses", GRID_ID, "next")
    assert next(steps) is None
    processes[0].returncode = 0
    with pytest.raises(StopIteration):
        next(steps)
    cancelled = worker._native_contract_turn("Beta", "statuses", GRID_ID, "next")
    assert next(cancelled) is None
    cancelled.close()
    assert processes[1].returncode == 1


@pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_CONTRACT_EDGE") != "1", reason="Optional isolated Edge")
def test_real_browser_dispatches_bounded_wheel_only_to_the_verified_grid():
    playwright = pytest.importorskip("playwright.sync_api")
    edge = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
    if not edge.is_file():
        pytest.skip("Headless Edge executable is unavailable")
    with playwright.sync_playwright() as session:
        instance = session.chromium.launch(
            executable_path=str(edge), headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--disable-component-update",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9"],
        )
        try:
            context = instance.new_context(service_workers="block")
            title = browser._STATUS_TITLE
            fixture = f"""
                <!doctype html><meta charset="utf-8">
                <nav id="themesCellLimiter">Автопарк</nav>
                <nav id="openedCell_cont">
                    <button class="openedItem dots select" title="{title}"
                            id="openedCell_cmd_00000000-0000-0000-0000-000000000001">{title}</button>
                </nav>
                <h1 class="toplineBoxTitle" title="{title}">{title}</h1>
                <div id="modalSurface" hidden>Модальное окно</div>
                <div class="grid" id="{GRID_ID}">
                    <div class="gridHead"></div>
                    <div class="gridBody" style="height:120px"></div>
                </div>
                <div id="vertButtonScroll_{GRID_ID}">
                    <button class="turn" title="В начало" onclick="move(0, 'start')">Начало</button>
                    <button class="turn" title="Следующая страница" onclick="move(offset+2, 'next')">Дальше</button>
                    <button class="turn" title="В конец">Конец</button>
                </div>
                """
            context.route("**/*", lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=fixture,
            ) if route.request.url == URL else route.abort())
            page = context.new_page()
            page.goto(URL)
            page.evaluate("""({headers, rows}) => {
                const line = cells => `<div class="gridLine">${cells.map((value, i) =>
                    `<div class="gridBox" colindex="${i}">${value}</div>`).join('')}</div>`;
                const body = document.querySelector('.gridBody');
                document.querySelector('.gridHead').innerHTML = line(headers);
                window.offset = 0;
                window.steps = [];
                window.move = (position, action) => {
                    offset = Math.min(rows.length - 2, position);
                    steps.push(action);
                    body.innerHTML = rows.slice(offset, offset + 2).map(line).join('');
                    const buttons = document.querySelectorAll('.turn');
                    buttons[0].classList.toggle('disabled', !offset);
                    for (const button of [...buttons].slice(1))
                        button.classList.toggle('disabled', offset === rows.length - 2);
                };
                body.addEventListener('wheel', event => {
                    if (event.deltaY !== 60 || event.deltaMode !== WheelEvent.DOM_DELTA_PIXEL)
                        throw new Error('Expected half the visible viewport');
                    move(offset + 1, 'wheel');
                });
                move(0, 'initial');
            }""", {"headers": browser.STATUS_COLUMNS, "rows": ROWS})
            grid = page.locator(f'[id="{GRID_ID}"]')
            lease = browser.preserve_contract_form(page, base="Beta", url=URL)
            form = browser._ContractPage(page, "Beta", URL)
            form._assert_filters = lambda kind, prefix: None
            steps = form._collect_grid("statuses", browser._STATUS_TITLE, "form1", browser.STATUS_COLUMNS)
            while True:
                try:
                    next(steps)
                except StopIteration as result:
                    witness = result.value
                    break
                page.wait_for_timeout(40)

            assert page.evaluate("steps") == ["initial", "next", "start"] + ["wheel"] * 4
            assert browser._matched_export("statuses", native_text(ROWS), witness).witness.row_count == len(ROWS)
            assert lease.at_origin()
            page.locator("#modalSurface").evaluate("modal => { modal.hidden = false; }")
            assert not grid.evaluate(browser._LIST_SCROLL, {"gridId": GRID_ID, "token": None})
            page.locator("#modalSurface").evaluate("modal => { modal.hidden = true; }")

            def invoke_verified_start(base, kind, grid_id, direction):
                assert (base, kind, grid_id, direction) == ("Beta", "statuses", GRID_ID, "first")
                assert page.evaluate("window[Symbol.for('zakaz.contractFormLease')].allowed.title") == "В начало"
                assert page.evaluate("offset") == len(ROWS) - 2
                yield
                page.get_by_title("В начало").evaluate("control => control.click()")

            assert list(form._turn_native_list("statuses", GRID_ID, "В начало", invoke_verified_start)) == [None]
            assert page.evaluate("offset") == 0
            assert page.evaluate("window[Symbol.for('zakaz.contractFormLease')].allowed === null")
            lease.restore()
            lease.verify_origin()
        finally:
            instance.close()
