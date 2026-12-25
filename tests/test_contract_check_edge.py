"""Isolated optional Edge run against synthetic forms routed inside Playwright."""

import asyncio
import json
import os
import threading
import time
from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from zakaz import contract_check_browser as contract_browser
from zakaz.contract_check_source import (
    CONTRACT_COLUMNS,
    NATIVE_CONTRACT_COLUMNS,
    NATIVE_STATUS_COLUMNS,
    STATUS_COLUMNS,
    ContractSourceError,
)
from zakaz.one_c_worker import (
    OneCReadError,
    OneCReadWorker,
    OneCUnavailableError,
    _BrowserSession,
    _load_helpers,
)

pytestmark = pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_CONTRACT_EDGE") != "1",
    reason="Optional isolated headless Edge integration",
)

ROOT = Path(__file__).resolve().parents[1]
EDGE = Path("C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe")
ORIGIN = "https://one-c.example.invalid:8443"
ALPHA = f"{ORIGIN}/Alpha/ru/"
Beta = f"{ORIGIN}/Beta/ru/"
GAMMA = f"{ORIGIN}/Gamma/ru/"
_STATUSES_TITLE = "Статусы ТС: Автомобили"
_FIXTURE = ROOT / "tests/fixtures/contract_check/edge-contract-forms.html"


def _order_grid(name, headings, row):
    def line(items):
        boxes = "".join(
            '<div class="gridBox"><div class="gridBoxTitle">'
            f'<div class="gridBoxText">{value}</div></div></div>' for value in items
        )
        return f'<div class="gridLine">{boxes}</div>'

    return (
        f'<div class="grid" id="form7_{name}"><div class="gridContent">'
        f'<div class="gridHead">{line(headings)}</div><div class="gridBody">{line(row)}</div>'
        '</div></div>'
    )


def _order_html():
    fields = {
        "ТС1": "А123ВС799 - 1234567890", "Пробег": "123456", "Контрагент": "Тестовый контрагент",
        "ПричинаОбращения": "Не трогать открытый заказ", "Склад": "Тестовый склад",
    }
    inputs = "".join(f'<input id="form7_{name}_i0" value="{value}">' for name, value in fields.items())
    works = _order_grid("НеисправностиИРаботы",
                        ("Работа", "Количество факт", "Цена", "Сумма"), ("Работа А", "1", "100", "100"))
    materials = _order_grid("ЗапчастиИМатериалыСобственные",
                            ("Номенклатура", "Артикул", "Единица измерения", "Количество факт"),
                            ("Материал А", "TEST-1", "шт", "2"))
    return f"""
        <section id="page7" hidden>
        <h1 class="toplineBoxTitle" id="VW_page7headerTopLine_title"
            title="Заказ-наряд TEST-001 от 01.02.2026 12:00:00">Заказ-наряд TEST-001 от 01.02.2026 12:00:00</h1>
        <div id="form7_container"><div id="form7_Страницы">
        <button onclick="openTab('general')">Общие данные</button>
        <button onclick="openTab('works')">Автоработы (1)</button>
        <button onclick="openTab('materials')">Материалы заказчика (1)</button>
        <button onclick="window.saved = true">Записать</button>
        <div class="panel" id="general" hidden>{inputs}</div>
        <div class="panel" id="works" hidden>{works}</div>
        <div class="panel" id="materials">{materials}</div>
        </div></div></section>
        <script>
        window.saved = false;
        window.visited = [];
        function openTab(name) {{
            window.visited.push(name);
            for (const panel of document.querySelectorAll('.panel')) panel.hidden = panel.id !== name;
        }}
        </script>
    """


class _EdgeSession(_BrowserSession):
    def __init__(
        self, directory, *, include_gamma=False, direct_failure=None,
        report_title="Текстовый документ", focused_report=None, journal_windows=None,
    ):
        super().__init__(directory / "edge-profile", ROOT / "tools/windows_1c", ALPHA)
        self.include_gamma = include_gamma
        self.direct_failure = direct_failure
        self.report_title = report_title
        self.focused_report = focused_report
        self.journal_windows = journal_windows or {}
        self.report_requested = threading.Event()
        self.report_available = threading.Event()
        self.alpha_requested = threading.Event()
        self.alpha_available = threading.Event()
        self.alpha_available.set()
        self.manual_states = []
        self.order_started = []
        self.added_pages = []
        self.documents_served = []
        self.blocked = []
        self.page_errors = []
        self.beta_trusted_input = None
        self.contract_outcomes = {}
        self.serving_login = False

    def start(self):
        from playwright.sync_api import sync_playwright

        self.owner_thread = threading.get_ident()
        self.document, self.launcher = _load_helpers(self.helpers_dir)
        self.playwright = sync_playwright().start()
        self.context = self.playwright.chromium.launch_persistent_context(
            str(self.profile_dir), executable_path=str(EDGE), headless=True,
            chromium_sandbox=True, service_workers="block",
            args=["--disable-background-networking", "--disable-component-update",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9"],
        )
        self.context.route("**/*", self._serve)
        self.context.set_default_timeout(5000)
        self.manual = self.context.pages[0]
        self.manual.goto(ALPHA + "#existing-order")
        self.original_order = self._order_state(self.manual)
        self.beta = self.context.new_page()
        self.beta.on("pageerror", lambda error: self.page_errors.append(str(error)))
        self.beta.goto(Beta)
        if self.include_gamma:
            self.gamma = self.context.new_page()
            self.gamma.on("pageerror", lambda error: self.page_errors.append(str(error)))
            self.gamma.goto(GAMMA)
        self.beta.evaluate("""() => {
            window.fixtureTrustedInput = [];
            for (const type of ['pointerdown', 'keydown', 'beforeinput']) {
                document.addEventListener(type, event => {
                    if (event.isTrusted) fixtureTrustedInput.push(type);
                }, true);
            }
        }""")
        # A previous login screen can still be open beside the authenticated client.
        self.serving_login = True
        self.context.new_page().goto(ALPHA)
        self.serving_login = False
        self.context.on("page", lambda page: self.added_pages.append(page))

    def _serve(self, route):
        url = route.request.url
        if url in (Beta + "fixture-report-ready", ALPHA + "fixture-menu-ready"):
            if url.startswith(Beta):
                requested, available = self.report_requested, self.report_available
            else:
                requested, available = self.alpha_requested, self.alpha_available
            requested.set()
            route.fulfill(json=available.is_set())
        elif url in (Beta, ALPHA) or (self.include_gamma and url == GAMMA):
            self.documents_served.append((url, self.serving_login))
            fixture = ROOT / "tests/fixtures/contract_check/edge-contract-forms.html"
            body = fixture.read_text(encoding="utf-8").replace(
                "<!-- order form -->", _order_html() if url == ALPHA else "",
            )
            base = url.removeprefix(ORIGIN).split("/")[1]
            count, offset = self.journal_windows.get(base, ("total", 0))
            config = json.dumps({
                "failure": self.direct_failure,
                "reportTitle": self.report_title,
                "focusedReport": self.focused_report,
                "statusColumns": NATIVE_STATUS_COLUMNS[base],
                "contractColumns": NATIVE_CONTRACT_COLUMNS,
                "journalCount": count,
                "journalOffset": offset,
            })
            body = f"<script>window.fixtureDirectConfig = {config};</script>" + body
            if self.serving_login:
                body = '<div id="authWindow"><input type="password"></div>'
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=body)
        else:
            self.blocked.append(url)
            route.abort()

    @staticmethod
    def _order_state(page):
        return page.evaluate("""() => ({
            address: location.href,
            heading: document.querySelector('#page7 h1').textContent,
            inputs: [...document.querySelectorAll('#page7 input')].map(e => e.value),
            active: document.querySelector('#page7 .panel:not([hidden])').id,
            orderVisible: !document.querySelector('#page7').hidden,
            saved: window.saved || counters.saved > 0
        })""")

    def read_current(self, plate, cancelled):
        self.order_started.append(time.monotonic())
        assert self._page() is self.manual
        before = self._order_state(self.manual)
        result = super().read_current(plate, cancelled)
        self.manual_states.append((before, self._order_state(self.manual)))
        return result

    def collect_contract_base(self, base):
        try:
            return (yield from super().collect_contract_base(base))
        finally:
            if base == "Beta":
                self.beta_trusted_input = self.beta.evaluate("fixtureTrustedInput")
            if self.include_gamma or self.direct_failure or self.focused_report:
                page = {"Alpha": self.manual, "Beta": self.beta, "Gamma": getattr(self, "gamma", None)}[base]
                self.contract_outcomes[base] = page.evaluate("""() => ({
                    active, opens: window.fixtureContractOpens, events: window.fixtureContractEvents,
                    closed: window.closedTools, remaining: [...opened.children].map(tab => tab.title),
                    saved: counters.saved, search: counters.search, cancellations: counters.cancellations,
                    pageTurns: counters.pageTurns, exports: counters.exports, checkedAll: counters.checkedAll,
                    documentReads: counters.documentReads, reportTitles: counters.reportTitles,
                    reportAutofocus: counters.reportAutofocus, trustedReportInput: counters.trustedReportInput,
                    statusRefocused: counters.statusRefocused, journalWindows: counters.journalWindows,
                    statuses, contracts,
                })""")


async def test_real_edge_collects_in_existing_sessions_and_restores_order(tmp_path):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _EdgeSession(tmp_path)
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    collection = None
    requested = None
    try:
        await worker.start()
        started = time.monotonic()
        baseline = await worker.read_current("А123ВС799")
        baseline_seconds = time.monotonic() - started
        assert baseline.document.number == "TEST-001"
        collection = asyncio.create_task(worker.collect_contract_base("Beta"))
        requested = asyncio.create_task(asyncio.to_thread(backend.report_requested.wait, 60))
        done, _ = await asyncio.wait((collection, requested), return_when=asyncio.FIRST_COMPLETED)
        if collection in done:
            await collection
        assert requested in done and requested.result(), backend.page_errors
        started = time.monotonic()
        manual = await asyncio.wait_for(worker.read_current("А123ВС799"), 10)
        manual_seconds = time.monotonic() - started
        manual_wait = backend.order_started[-1] - started
        assert not collection.done()
        assert not backend.report_available.is_set()
        assert manual.document.number == "TEST-001"
        assert manual.plate == "А123ВС799" and manual.mileage == 123456
        assert manual.works[0].price == 100
        assert manual.materials[0].quantity_actual == 2
        backend.report_available.set()

        beta = await asyncio.wait_for(collection, 120)
        assert beta.lists.base == "Beta"
        assert beta.lists.statuses.witness.row_count == 3
        assert beta.lists.contracts.witness.row_count == 32
        assert "В333АА799" in beta.lists.statuses.raw.decode("utf-8")
        assert "03-12-504" in beta.lists.contracts.raw.decode("utf-8")
        assert beta.cards == []
        assert backend.beta_trusted_input == []

        alpha = await asyncio.wait_for(worker.collect_contract_base("Alpha"), 120)
        assert alpha.lists.base == "Alpha"
        assert alpha.cards == []
        repeat = await worker.read_current("А123ВС799")
        assert repeat.document.number == "TEST-001"

        backend.alpha_requested.clear()
        backend.alpha_available.clear()
        collection = asyncio.create_task(worker.collect_contract_base("Alpha"))
        requested = asyncio.create_task(asyncio.to_thread(backend.alpha_requested.wait, 60))
        done, _ = await asyncio.wait((collection, requested), return_when=asyncio.FIRST_COMPLETED)
        if collection in done:
            await collection
        assert requested in done and requested.result(), backend.page_errors
        started = time.monotonic()
        repeat = await asyncio.wait_for(worker.read_current("А123ВС799"), 10)
        shared_seconds = time.monotonic() - started
        shared_wait = backend.order_started[-1] - started
        assert repeat.document.number == "TEST-001"
        with pytest.raises(OneCReadError, match="отложена"):
            await collection
        assert not backend.alpha_available.is_set()
        assert backend.documents_served == [(ALPHA, False), (Beta, False), (ALPHA, True)]
        assert not backend.added_pages
        for before, after in backend.manual_states:
            assert before == after == backend.original_order
            assert after["address"] == ALPHA + "#existing-order"
            assert after["saved"] is False
            assert after["orderVisible"] is True
        print(f"Order queue wait Beta={manual_wait:.3f}s Alpha (including restore)={shared_wait:.3f}s")
        print(f"Order read in {baseline_seconds:.3f} s before collection")
        print(f"Order read in {manual_seconds:.3f} s while the synthetic Beta report was pending")
        print(f"Order restored and read in the same Alpha session in {shared_seconds:.3f} s")
    finally:
        backend.report_available.set()
        backend.report_requested.set()
        backend.alpha_available.set()
        backend.alpha_requested.set()
        if requested is not None:
            await requested
        if collection is not None and not collection.done():
            collection.cancel()
            await asyncio.gather(collection, return_exceptions=True)
        await worker.close()


async def test_three_automatic_reports_from_six_direct_exports(tmp_path, monkeypatch):
    """Run the actual pilot against three routed HTML forms, never a live base."""
    from zakaz.contract_check_delivery import _body
    from zakaz.contract_check_history import ContractCheckHistory
    from zakaz.contract_check_pilot import _today, request_contract_pilot, run_requested_pilot
    from zakaz.contract_check_source import BASES

    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")

    def forbidden(*args, **kwargs):
        raise AssertionError("The direct path may not walk grids, search, or open contract cards")

    for method in ("_collect_grid", "_turn_list", "_scroll_list", "_submit_contract_search", "_open_card"):
        monkeypatch.setattr(contract_browser._ContractPage, method, forbidden)
    backend = _EdgeSession(
        tmp_path, include_gamma=True, report_title="Список", focused_report="native",
        journal_windows={"Alpha": ("missing", 7), "Beta": ("window", 0), "Gamma": ("changed", 0)},
    )
    validate = contract_browser._direct_witness
    valid_parses = []

    def observe_validation(*args, **kwargs):
        assert threading.get_ident() != backend.owner_thread
        witness = validate(*args, **kwargs)
        valid_parses.append((kwargs["base"], args[0]))
        return witness

    monkeypatch.setattr(contract_browser, "_direct_witness", observe_validation)

    def project_rows(rows, header, fields):
        indices = [header.index(field) for field in fields]
        return [[row[index] for index in indices] for row in rows]
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    day = _today().date()
    pilot = tmp_path / "pilot"
    output = request_contract_pilot(pilot, day, once=True)
    try:
        await worker.start()
        complete = await asyncio.wait_for(run_requested_pilot(worker, pilot, day), timeout=180)
        states = {
            base: json.loads((output / base / "state.json").read_text(encoding="utf-8")) for base in BASES
        }
        assert complete, {base: state.get("detail", state["status"]) for base, state in states.items()}
        assert (output / "started-once").is_file()
        assert not await run_requested_pilot(worker, pilot, day)
        digest = _body(pilot, day)
        assert not (output / "delivery.json").exists()
        history = ContractCheckHistory(pilot / "history.sqlite3")
        for base in BASES:
            assert f"{base} · {day}" in digest
            directory = output / base
            state = states[base]
            report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
            manifest = json.loads((directory / state["package"] / "manifest.json").read_text(encoding="utf-8"))
            assert state["status"] == "complete" and report["complete"]
            assert report["base"] == manifest["base"] == base
            assert report["as_of"] == day.isoformat()
            assert state["run_id"] == report["run_id"] == manifest["run_id"]
            assert (report["vehicles_checked"], report["contracts_read"]) == (3, 32)
            assert manifest["version"] == 2 and manifest["cards"] == []
            contract_proof = manifest["exports"]["contracts"]["proof"]
            assert contract_proof["method"] == "journal_export" and contract_proof["row_count"] == 32
            assert contract_proof["expected_count"] is None and contract_proof["count_source"] is None
            status_proof = manifest["exports"]["statuses"]["proof"]
            assert status_proof["expected_count"] == 3 and status_proof["count_source"] == "document_total"
            assert report["outcomes"] == {"ok": 1, "no_contract": 1, "ambiguous": 1}
            saved = history.get_run(base, report["run_id"])["result"]
            assert saved["deadline_source"] == "journal"
            checked = {v["plate"]: v for v in saved["vehicles"]}
            assert checked["А123ВС799"]["selected_contract"]["driver"] == f"Водитель {base} Первый"
            assert checked["В222АА799"]["reasons"] == ["no_current_contract"]
            assert checked["В333АА799"]["reasons"] == ["driver_name_incomplete"]
            outcome = backend.contract_outcomes[base]
            package = directory / state["package"]
            status_text = (package / "statuses.tsv").read_text(encoding="utf-8")
            contract_text = (package / "contracts.tsv").read_text(encoding="utf-8")
            status_header, *status_rows, footer = [line.split("\t") for line in status_text.splitlines()]
            contract_header, *contract_rows = [line.split("\t") for line in contract_text.splitlines()]
            assert tuple(status_header) == NATIVE_STATUS_COLUMNS[base]
            assert tuple(contract_header) == NATIVE_CONTRACT_COLUMNS
            assert project_rows(status_rows, status_header, STATUS_COLUMNS) == outcome["statuses"]
            assert project_rows(contract_rows, contract_header, CONTRACT_COLUMNS) == outcome["contracts"]
            assert project_rows(contract_rows, contract_header, ("Договор-основание",)) == [
                [""], ["03-12-504"], *([[""]] * 30),
            ]
            assert len(footer) == len(status_header) and [value for value in footer if value] == ["3"]
            assert outcome["statuses"][0][3] == f"Водитель {base} Первый"
            assert outcome["active"] == ("order" if base == "Alpha" else "home")
            assert outcome["closed"] == ["report", "statuses", "report", "contracts"]
            assert outcome["remaining"] == ([backend.original_order["heading"]] if base == "Alpha" else [])
            assert outcome["search"] == "" and outcome["saved"] == 0
            assert outcome["exports"] == ["statuses", "contracts"] and outcome["checkedAll"] == 2
            assert outcome["reportTitles"] == [["Список", "Список"]] * 2
            assert outcome["reportAutofocus"] == [True, True] and outcome["trustedReportInput"] == 0
            assert outcome["statusRefocused"]
            assert not outcome["opens"] and not outcome["events"] and not outcome["pageTurns"]
            expected_windows = {
                # [first visible number, visible rows, ARIA count, first ARIA position, ARIA header role]
                "Alpha": {("History-7", 25, None, None, None)},
                "Beta": {("03-12-504", 25, "26", "2", "columnheader")},
                "Gamma": {("03-12-504", 25, "33", "2", "columnheader"),
                           ("03-12-504", 25, "34", "2", "columnheader")},
            }
            assert set(map(tuple, outcome["journalWindows"])) == expected_windows[base]
        assert valid_parses == [(base, kind) for base in BASES for kind in ("statuses", "contracts")]
        assert not backend.page_errors
    finally:
        await worker.close()


@pytest.mark.parametrize(("failure", "message", "exports", "closed"), [
    ("missing_middle", "не совпала с видимыми строками", ["statuses", "contracts"],
     ["report", "statuses", "report", "contracts"]),
    ("changed_window", "изменились видимые строки", ["statuses", "contracts"],
     ["report", "statuses", "report", "contracts"]),
    ("window_mismatch", "не совпала с видимыми строками", ["statuses", "contracts"],
     ["report", "statuses", "report", "contracts"]),
    ("missing_columns", "столбц|колон", ["statuses", "contracts"],
     ["report", "statuses", "report", "contracts"]),
    ("bad_status_total", "итоговый счётчик", ["statuses"], ["report", "statuses"]),
    ("status_window_mismatch", "не совпала с видимыми строками статусов", ["statuses"], ["report", "statuses"]),
    ("selection_active", "только выделенных", [], ["statuses"]),
    ("status_search", "не подтверждён пустой поиск", [], ["statuses"]),
    ("journal_search", "не подтверждены пустой поиск", ["statuses"], ["report", "statuses", "contracts"]),
    ("journal_filter", "не подтверждены пустой поиск", ["statuses"], ["report", "statuses", "contracts"]),
    ("old_report", "Новый текстовый документ текущего списка", ["statuses"], ["statuses"]),
])
async def test_real_edge_rejects_incomplete_direct_capture_and_restores_home(
    tmp_path, monkeypatch, failure, message, exports, closed,
):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    # Only malformed documents need the shortened stability deadline. Other
    # cases must first read a valid status report, even under heavy CPU load.
    if failure in {
        "missing_middle", "window_mismatch", "missing_columns", "bad_status_total",
        "status_window_mismatch", "old_report",
    }:
        monkeypatch.setattr(contract_browser, "_REPORT_SECONDS", 9.0)
    report_title = "Список" if failure == "old_report" else "Текстовый документ"
    backend = _EdgeSession(
        tmp_path, direct_failure=failure, report_title=report_title, journal_windows={"Beta": ("missing", 7)},
    )
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    try:
        await worker.start()
        with pytest.raises(ContractSourceError, match=message) as refused:
            await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
        if failure in {"bad_status_total", "status_window_mismatch"}:
            assert not isinstance(refused.value, contract_browser.ContractJournalError)
        elif "contracts" in exports or failure in {"journal_search", "journal_filter"}:
            assert isinstance(refused.value, contract_browser.ContractJournalError)
            assert refused.value.statuses.witness.row_count == 3
            assert refused.value.statuses.witness.count_source == "document_total"
        outcome = backend.contract_outcomes["Beta"]
        assert outcome["active"] == "home"
        assert outcome["exports"] == exports and outcome["closed"] == closed
        assert outcome["cancellations"] == (1 if failure == "selection_active" else 0)
        assert outcome["remaining"] == ([report_title] if failure == "old_report" else [])
        assert not outcome["documentReads"] and not outcome["opens"] and not outcome["events"]
        assert not outcome["pageTurns"] and not outcome["saved"]
        assert not backend.page_errors
    finally:
        await worker.close()


@pytest.mark.parametrize(("failure", "remaining", "reads"), [
    ("foreign_report_title", ["Статусы ТС: Автомобили", "Текстовый документ"], 0),
    ("foreign_report_extra_tab", ["Статусы ТС: Автомобили", "Список", "Список"], 0),
    ("old_report_body", ["Статусы ТС: Автомобили", "Список"], 0),
    ("dirty_report", ["Статусы ТС: Автомобили", "Список"], 0),
    ("replaced_source_grid_after_ok", ["Статусы ТС: Автомобили", "Список"], 0),
    ("report_relabel_during_read", ["Статусы ТС: Автомобили", "Текстовый документ"], 1),
])
async def test_real_edge_rejects_unproven_report_without_closing_or_repeating_ok(
    tmp_path, failure, remaining, reads, caplog,
):
    caplog.set_level("INFO", logger="zakaz.contract_check_browser")
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _EdgeSession(tmp_path, direct_failure=failure, report_title="Список")
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    try:
        await worker.start()
        with pytest.raises(OneCUnavailableError, match="Верните исходную форму Beta"):
            await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
        outcome = backend.contract_outcomes["Beta"]
        assert outcome["active"] == "report"
        assert outcome["remaining"] == remaining
        assert outcome["exports"] == ["statuses"]
        assert outcome["documentReads"] == reads and not outcome["closed"]
        denial = {
            "old_report_body": "report-binding",
            "dirty_report": "report-dirty",
            "replaced_source_grid_after_ok": "report-source",
            "report_relabel_during_read": "report-caption",
        }.get(failure)
        if denial:
            assert f"reason={denial} " in caplog.text
        assert not backend.page_errors
    finally:
        await worker.close()


@pytest.mark.parametrize("interference", ["other_editor", "changed", "replaced", "operator"])
async def test_real_edge_refuses_untrusted_status_focus_after_report(tmp_path, monkeypatch, interference):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _EdgeSession(tmp_path, report_title="Список", focused_report="native")
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    original = contract_browser.ContractFormLease.close_tool
    modified = False

    def close_tool(lease):
        nonlocal modified
        if not modified and lease.page.evaluate("active === 'statuses' && counters.statusRefocused"):
            modified = True
            if interference == "operator":
                lease.page.keyboard.insert_text("Другой статус")
            else:
                lease.page.evaluate("""problem => {
                    const input = document.activeElement;
                    if (problem === 'other_editor') input.parentElement.querySelector('input').focus();
                    if (problem === 'changed') input.value = 'Другой статус';
                    if (problem === 'replaced') {
                        const clone = input.cloneNode(true);
                        input.replaceWith(clone);
                        clone.focus();
                    }
                }""", interference)
        return (yield from original(lease))

    monkeypatch.setattr(contract_browser.ContractFormLease, "close_tool", close_tool)
    try:
        await worker.start()
        with pytest.raises(OneCUnavailableError, match="Верните исходную форму Beta"):
            await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
        result = backend.contract_outcomes["Beta"]
        assert modified and result["statusRefocused"]
        assert result["active"] == "statuses" and result["closed"] == ["report"]
        assert result["exports"] == ["statuses"] and not result["saved"]
    finally:
        await worker.close()


@pytest.mark.parametrize("interference", [None, "typed_before_read", "foreign_focus", "changed_before_close"])
async def test_real_edge_guards_editable_autofocused_report(tmp_path, monkeypatch, interference):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")
    backend = _EdgeSession(tmp_path, report_title="Список", focused_report="copy")
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    edited = False
    reads_before_close = None
    original_read = contract_browser.ContractFormLease.read_owned_report
    original_close = contract_browser.ContractFormLease.close_tool

    def read_report(lease):
        nonlocal edited
        if not edited and interference == "typed_before_read":
            # Device input exercises Chromium's trusted beforeinput/input, unlike setting .value.
            lease.page.keyboard.insert_text("Ручное изменение")
            edited = True
        if not edited and interference == "foreign_focus":
            lease.page.evaluate("""() => {
                const other = document.createElement('input');
                document.body.append(other);
                other.focus();
            }""")
            edited = True
        return original_read(lease)

    def close_tool(lease):
        nonlocal edited, reads_before_close
        if not edited and interference == "changed_before_close":
            report = lease.page.locator("textarea.textDoc:focus")
            if report.count() == 1:
                reads_before_close = lease.page.evaluate("counters.documentReads")
                report.evaluate("field => { field.value += '\\nНесогласованное изменение'; }")
                edited = True
        return (yield from original_close(lease))

    monkeypatch.setattr(contract_browser.ContractFormLease, "read_owned_report", read_report)
    monkeypatch.setattr(contract_browser.ContractFormLease, "close_tool", close_tool)
    try:
        await worker.start()
        if interference:
            with pytest.raises(OneCUnavailableError, match="Верните исходную форму Beta"):
                await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
        else:
            result = await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
            assert result.lists.statuses.witness.row_count == 3
            assert result.lists.contracts.witness.row_count == 32

        outcome = backend.contract_outcomes["Beta"]
        assert not backend.page_errors and not outcome["saved"] and not outcome["pageTurns"]
        assert outcome["trustedReportInput"] == (1 if interference == "typed_before_read" else 0)
        if interference:
            assert edited and outcome["reportAutofocus"] == [True]
            assert outcome["active"] == "report"
            assert outcome["remaining"] == ["Статусы ТС: Автомобили", "Список"]
            assert outcome["exports"] == ["statuses"] and not outcome["closed"]
            if interference == "changed_before_close":
                assert reads_before_close >= 2
            else:
                assert outcome["documentReads"] == 0
        else:
            assert outcome["reportAutofocus"] == [True, True]
            assert outcome["statusRefocused"]
            assert outcome["active"] == "home"
            assert outcome["exports"] == ["statuses", "contracts"]
            assert outcome["closed"] == ["report", "statuses", "report", "contracts"]
    finally:
        await worker.close()


async def test_real_edge_does_not_submit_after_source_grid_is_replaced(tmp_path):
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    pytest.importorskip("playwright.sync_api")

    class ReplacedSourceSession(_EdgeSession):
        def start(self):
            super().start()
            self.beta.evaluate("""() => {
                document.addEventListener('pointerdown', event => {
                    if (event.target.id !== 'form50_Ok') return;
                    const grid = document.getElementById(prefixes.statuses + '_Список');
                    grid.replaceWith(grid.cloneNode(true));
                });
            }""")

    backend = ReplacedSourceSession(tmp_path, direct_failure="replaced_source_grid")
    backend.report_available.set()
    worker = OneCReadWorker(tmp_path, backend.helpers_dir, ALPHA, _backend_factory=lambda: backend)
    try:
        await worker.start()
        with pytest.raises(ContractSourceError, match="Действие сверки в 1С прервано"):
            await asyncio.wait_for(worker.collect_contract_base("Beta"), 35)
        outcome = backend.contract_outcomes["Beta"]
        assert outcome["active"] == "home" and not outcome["remaining"]
        assert outcome["exports"] == [] and outcome["cancellations"] == 1
        assert outcome["closed"] == ["statuses"] and not outcome["reportTitles"]
        assert not backend.page_errors
    finally:
        await worker.close()


@pytest.fixture
def native_status_page():
    if not EDGE.is_file():
        pytest.skip("Edge executable unavailable")
    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            executable_path=str(EDGE), headless=True, chromium_sandbox=True,
            args=["--disable-background-networking", "--disable-component-update",
                  "--host-resolver-rules=MAP * ~NOTFOUND", "--proxy-server=127.0.0.1:9"],
        )
        try:
            context = browser.new_context(service_workers="block")
            body = _FIXTURE.read_text(encoding="utf-8")
            context.route("**/*", lambda route: route.fulfill(
                status=200, content_type="text/html; charset=utf-8", body=body,
            ) if route.request.url == Beta else route.abort())
            page = context.new_page()
            page.goto(Beta + "#native-status")
            yield page
        finally:
            browser.close()


def test_active_report_samples_visible_ids_without_waiting_on_a_detached_textarea(native_status_page, monkeypatch):
    page = native_status_page
    source = contract_browser._ContractPage(page, "Beta", Beta)
    page.set_content('<span class="toplineBoxTitle" title="Список">Список</span>')
    assert source._active_report() is None
    page.evaluate("() => document.body.insertAdjacentHTML('beforeend', '<textarea id=form51_TextDocument></textarea>')")
    locator = page.locator(contract_browser._REPORT)
    count = locator.count

    def detach_after_count():
        # Simulate the transient Beta redraw between two Playwright calls.
        total = count()
        page.evaluate("() => document.querySelector('textarea').remove()")
        return total

    original = page.locator
    monkeypatch.setattr(locator, "count", detach_after_count)
    monkeypatch.setattr(page, "locator", lambda selector: locator if selector == contract_browser._REPORT
                        else original(selector))
    assert source._active_report() == ("form51_TextDocument", ("Список",))
    page.set_content('<textarea id="form52_TextDocument"></textarea><textarea id="form53_TextDocument"></textarea>')
    assert source._active_report() is None
    page.set_content('<textarea id="foreign_TextDocument"></textarea>')
    with pytest.raises(ContractSourceError, match="Текстовая форма"):
        source._active_report()


def _leased_step(lease, steps):
    lease.before_step()
    try:
        return next(steps)
    finally:
        lease.after_step()


def _drain_contract_steps(lease, steps):
    with closing(steps):
        while True:
            try:
                _leased_step(lease, steps)
            except StopIteration as finished:
                return finished.value
            lease.page.wait_for_timeout(35)


def _open_contract_fixture(page, fragment, *, before_lease=None):
    page.goto(Beta + fragment)
    page.reload()
    if before_lease:
        before_lease(page)
    lease = contract_browser.preserve_contract_form(page, base="Beta", url=Beta)
    source = contract_browser._ContractPage(page, "Beta", Beta)
    _drain_contract_steps(lease, source._menu("Водители", "Договоры", "Договоры"))
    fields = ("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on")
    row = dict(zip(fields, page.evaluate("contracts[0]"), strict=True), base="Beta")
    return lease, source, row


@pytest.mark.parametrize("changed", [False, True])
def test_real_edge_waits_for_exact_home_after_card_session(native_status_page, monkeypatch, changed):
    page = native_status_page
    lease, _, _ = _open_contract_fixture(page, "#contract-journal-fallback")
    page.evaluate("""changed => {
        const home = document.getElementById('openedCell_cmd_HOME');
        const activate = home.onclick;
        window.homeReturns = 0;
        home.onclick = () => {
            window.homeReturns++;
            activate();
            const stale = document.createElement('h1');
            stale.className = 'toplineBoxTitle';
            stale.id = 'redrawing';
            stale.innerText = 'Договоры';
            document.body.append(stale);
            if (changed) home.setAttribute('aria-label', 'Другая вкладка');
        };
    }""", changed)
    wait = page.wait_for_timeout

    def redraw(ms):
        page.evaluate("document.getElementById('redrawing')?.remove()")
        wait(ms)

    monkeypatch.setattr(page, "wait_for_timeout", redraw)
    if changed:
        with pytest.raises(ContractSourceError):
            lease.restore()
    else:
        lease.restore()
        lease.verify_origin()
        assert page.evaluate("active") == "home"
    assert page.evaluate("window.homeReturns") == 1


def _shorten_unproven_search_timeout(source, monkeypatch):
    await_probe = source._await

    def short_search_probe(probe, message, **kwargs):
        if message == "По номеру не подтверждён единственный договор":
            kwargs["seconds"] = 1
        return await_probe(probe, message, **kwargs)

    monkeypatch.setattr(source, "_await", short_search_probe)


def _collect_fallback_journal(lease, source):
    title = "Договоры"
    grid = source._list(title)
    prefix = contract_browser._form_prefix(grid)
    witness = _drain_contract_steps(lease, source._collect_grid(
        "contracts", title, prefix, contract_browser.CONTRACT_COLUMNS,
    ))
    journal = _drain_contract_steps(lease, source._export("contracts", title, prefix, witness))
    _drain_contract_steps(lease, source._tab(title))
    return journal


@pytest.mark.parametrize(("fragment", "proof", "unfiltered_count"), [
    ("#native-contract", "highlighted", 1),
    ("#native-contract-no-highlight", "bounded-result-changed", 2),
    ("#native-contract-last-window", "bounded-result-changed", 25),
])
def test_real_edge_waits_for_active_contract_search_and_clears_its_filter(
    native_status_page, fragment, proof, unfiltered_count, caplog,
):
    page = native_status_page
    lease, source, row = _open_contract_fixture(page, fragment)
    cells = page.locator('.gridBody > .gridLine > [colindex="0"]')
    original_numbers = cells.all_text_contents()
    assert len(original_numbers) == unfiltered_count
    if unfiltered_count == 25:
        assert row["number"] not in original_numbers
    with caplog.at_level("INFO"):
        cards = _drain_contract_steps(lease, source.collect_cards([row]))
    assert [card["number"] for card in cards] == [row["number"]]
    assert cards[0]["extension_dates"] == ["2040-12-08"]
    assert page.evaluate("window.cardCloses") == [row["number"]]
    assert page.locator("#openedCell_cont [data-card]").count() == 0
    assert f"applied={proof}" in caplog.text
    assert page.evaluate("window.fixtureContractEvents") == [
        ["input", False, True], ["Enter", False, True],
        ["input", False, True], ["Enter", False, True],
    ]
    assert cells.all_text_contents() == original_numbers
    assert page.evaluate("counters.search === '' && counters.saved === 0")
    assert page.locator('[id*="СтрокаПоиска"]').evaluate("(el) => document.activeElement !== el")
    lease.restore()
    lease.verify_origin()


@pytest.mark.parametrize(("fragment", "visible_count", "diagnostics"), [
    ("#native-contract-no-submit", 1, ("rows_total=1", "exact_number=True", "reason=search_not_proven")),
    ("#native-contract-last-window-browser-enter", 25, ("rows_total=None", "exact_number=False", "start=False",
                                                        "next_disabled=True", "end=True", "rows_changed=False",
                                                        "reason=edges_unconfirmed")),
])
def test_real_edge_never_opens_an_unchanged_window_if_search_not_applied(
    native_status_page, monkeypatch, caplog, fragment, visible_count, diagnostics,
):
    page = native_status_page
    lease, source, row = _open_contract_fixture(page, fragment)
    cells = page.locator('.gridBody > .gridLine > [colindex="0"]')
    original_numbers = cells.all_text_contents()
    assert len(original_numbers) == visible_count
    _shorten_unproven_search_timeout(source, monkeypatch)
    with caplog.at_level("INFO"), pytest.raises(ContractSourceError, match="единственный договор"):
        _drain_contract_steps(lease, source.collect_cards([row]))
    assert f"confirmed=False applied=unconfirmed rows_visible={visible_count}" in caplog.text
    assert all(value in caplog.text for value in diagnostics)
    assert cells.all_text_contents() == original_numbers
    assert page.evaluate("window.fixtureContractEvents") == [["input", False, True], ["Enter", False, False]]
    assert page.evaluate("counters.cards === 0 && counters.search === ''")
    lease.restore()
    lease.verify_origin()


def test_real_edge_falls_back_to_complete_unfiltered_journal_and_reads_multiple_cards(
    native_status_page, monkeypatch,
):
    page = native_status_page
    lease, source, first = _open_contract_fixture(page, "#contract-journal-fallback")
    second = first | {"number": "03-12-822", "plate": "В222АА799", "driver": "Васильев Василий"}
    journal = _collect_fallback_journal(lease, source)
    _shorten_unproven_search_timeout(source, monkeypatch)

    cells = page.locator('.gridBody > .gridLine > [colindex="0"]')
    original_numbers = cells.all_text_contents()
    assert journal.witness.row_count == 71 and len(original_numbers) == 25
    assert first["number"] not in original_numbers and second["number"] not in original_numbers
    before_turns = page.evaluate("counters.pageTurns")

    cards = _drain_contract_steps(lease, source.collect_cards([first, second], journal=journal))

    assert {card["number"]: card["extension_dates"] for card in cards} == {
        first["number"]: ["2040-12-08"], second["number"]: [],
    }
    assert all(card["extension_table_complete"] for card in cards)
    assert page.evaluate("window.fixtureContractOpens") == [first["number"], second["number"]]
    assert page.evaluate("window.cardCloses") == [first["number"], second["number"]]
    assert page.evaluate("window.maxOpenCards") == 1
    assert page.locator("#openedCell_cont [data-card]").count() == 0
    assert page.evaluate("counters.pageTurns") >= before_turns + 3
    assert page.evaluate("window.fixtureContractEvents") == [
        ["input", False, True], ["Enter", False, False],
        ["input", False, True], ["Enter", False, True],
    ]
    assert page.locator('[id*="СтрокаПоиска"]').input_value() == ""
    assert page.evaluate("counters.search === '' && counters.saved === 0")
    lease.restore()
    lease.verify_origin()


def test_real_edge_rechecks_journal_after_redraw_and_waits_for_late_extension(
    native_status_page, monkeypatch, caplog,
):
    page = native_status_page
    lease, source, target = _open_contract_fixture(page, "#contract-journal-fallback")
    journal = _collect_fallback_journal(lease, source)
    # Keep the actual search budget here. Two hidden observations plus recovery
    # and a stable journal must fit even when several Edge instances run together.
    read = contract_browser._read_grid
    observed = {"journal": 0, "extension": 0}

    def redraw(grid, fields, *, search=None, **options):
        # Hide actual DOM rows for two observations. Keep both the header and
        # the grid body mounted, with no assertion that the table is empty.
        kind = None
        if fields == contract_browser._EXTENSION_FIELDS:
            kind = "extension"
        elif search and page.locator('[id*="СтрокаПоиска"]').input_value() == search:
            kind = "journal"
        if kind is None or observed[kind] >= 2:
            return read(grid, fields, search=search, **options)
        grid.evaluate("el => el.querySelector('.gridBody').style.display = 'none'")
        try:
            result = read(grid, fields, search=search, **options)
            assert result and not result.rows and not result.empty_marker
            observed[kind] += 1
            return result
        finally:
            grid.evaluate("el => el.querySelector('.gridBody').style.display = ''")

    monkeypatch.setattr(contract_browser, "_read_grid", redraw)
    with caplog.at_level("INFO"):
        cards = _drain_contract_steps(lease, source.collect_cards([target], journal=journal))
    assert observed == {"journal": 2, "extension": 2}
    assert "any_change=True conflicting=False fallback_eligible=True" in caplog.text
    assert len(cards) == 1 and cards[0]["extension_dates"] == ["2040-12-08"]
    assert page.evaluate("window.fixtureContractOpens") == [target["number"]]
    assert page.evaluate("counters.search === '' && counters.saved === 0")
    lease.restore()
    lease.verify_origin()
    assert page.evaluate("active") == "home"


@pytest.mark.parametrize("problem", [
    "unproven-journal", "changed-journal", "duplicate-number", "operator-search", "row-changes-at-click",
])
def test_real_edge_never_opens_fallback_card_without_unchanged_unique_journal(
    native_status_page, monkeypatch, problem,
):
    page = native_status_page
    lease, source, target = _open_contract_fixture(page, "#contract-journal-fallback")
    if problem == "duplicate-number":
        page.evaluate("() => { contracts[38][0] = contracts[0][0]; contracts[38][1] = '02.01.2020 10:11:12'; }")
    journal = _collect_fallback_journal(lease, source)
    if problem == "unproven-journal":
        journal = replace(journal, witness=replace(journal.witness, method="manual"))
    if problem == "changed-journal":
        page.evaluate("() => { contracts[38][4] = 'Изменившийся водитель'; openList('contracts'); }")
    if problem == "row-changes-at-click":
        page.evaluate("""() => {
            document.addEventListener('mouseup', event => {
                const row = event.target.closest('.gridBody > .gridLine');
                if (row?.children[0].textContent === contracts[0][0]) {
                    row.children[1].textContent = '02.01.2020 10:11:12';
                    window.fixtureChangedOpeningRow = true;
                }
            });
        }""")
    _shorten_unproven_search_timeout(source, monkeypatch)

    with pytest.raises(ContractSourceError):
        steps = source.collect_cards([target], journal=journal)
        with closing(steps):
            if problem == "operator-search":
                for _ in range(100):
                    if page.evaluate("window.fixtureContractEvents.some(event => event[0] === 'Enter')"):
                        break
                    _leased_step(lease, steps)
                    page.wait_for_timeout(35)
                else:
                    pytest.fail("The fixture never observed the automated Enter")
                page.locator('[id*="СтрокаПоиска"]').fill("Ручной поиск")
            _drain_contract_steps(lease, steps)

    assert page.evaluate("window.fixtureContractOpens") == []
    assert page.evaluate("counters.saved") == 0
    if problem == "operator-search":
        with pytest.raises(ContractSourceError):
            lease.restore()
        assert page.locator('[id*="СтрокаПоиска"]').input_value() == "Ручной поиск"
        return
    if problem == "row-changes-at-click":
        assert page.evaluate("window.fixtureChangedOpeningRow")
    lease.restore()
    lease.verify_origin()


def test_real_edge_refuses_a_second_walk_with_a_broken_seam_after_reading_one_card(
    native_status_page, monkeypatch,
):
    page = native_status_page
    lease, source, first = _open_contract_fixture(page, "#contract-journal-fallback")
    last = first | {"number": "Fallback-69", "plate": "В111ВВ799", "driver": "Другая запись"}
    journal = _collect_fallback_journal(lease, source)
    _shorten_unproven_search_timeout(source, monkeypatch)

    with pytest.raises(ContractSourceError):
        with closing(source.collect_cards([first, last], journal=journal)) as steps:
            while True:
                _leased_step(lease, steps)
                page.evaluate("() => { window.fixtureBreakContractSeam = counters.cards > 0; }")
                page.wait_for_timeout(35)

    assert page.evaluate("window.fixtureContractOpens") == [first["number"]]
    assert page.evaluate("counters.saved") == 0
    lease.restore()
    lease.verify_origin()


def test_real_edge_browser_enter_can_filter_and_clear_the_same_last_window(native_status_page):
    # This fixture deliberately ignores synthetic Enter; it is not evidence that 1C checks isTrusted.
    page = native_status_page
    page.goto(Beta + "#native-contract-last-window-browser-enter")
    page.reload()
    page.evaluate("openList('contracts')")
    target_number = page.evaluate("contracts[0][0]")
    search = page.locator('[id*="СтрокаПоиска"]')
    cells = page.locator('.gridBody > .gridLine > [colindex="0"]')
    original_numbers = cells.all_text_contents()
    assert len(original_numbers) == 25 and target_number not in original_numbers

    search.press_sequentially(target_number)
    page.wait_for_function("performance.now() - contractInputAt >= 700")
    search.press("Enter")
    assert cells.all_text_contents() == [target_number]
    assert page.evaluate("window.fixtureContractEvents.at(-1)") == ["Enter", True, True]

    search.fill("")
    page.wait_for_function("performance.now() - contractInputAt >= 700")
    search.press("Enter")
    assert search.input_value() == ""
    assert cells.all_text_contents() == original_numbers
    assert page.evaluate("counters.search === '' && counters.cards === 0 && counters.saved === 0")


@pytest.mark.parametrize("foreign_editor", [False, True])
def test_real_edge_contract_search_releases_only_its_own_dom_focus(native_status_page, foreign_editor):
    page = native_status_page
    lease, source, row = _open_contract_fixture(page, "#native-contract")
    if foreign_editor:
        page.evaluate("""() => {
            const manual = document.createElement('input');
            manual.id = 'fixture-other-editor';
            manual.value = 'ручной ввод';
            document.querySelector('#view').append(manual);
            manual.focus();
        }""")
        with pytest.raises(ContractSourceError, match="Действие сверки в 1С прервано"):
            _drain_contract_steps(lease, source.collect_cards([row]))
        assert page.evaluate("document.activeElement.id === 'fixture-other-editor'")
        assert page.locator("#fixture-other-editor").input_value() == "ручной ввод"
        assert page.evaluate("window.fixtureContractEvents") == []
    else:
        with closing(source.collect_cards([row])) as steps:
            _leased_step(lease, steps)
            assert page.locator('[id*="СтрокаПоиска"]').evaluate("(el) => document.activeElement === el")
        assert page.locator('[id*="СтрокаПоиска"]').evaluate("(el) => document.activeElement !== el")
        assert page.evaluate("window.fixtureContractEvents") == [["input", False, True]]
        lease.restore()
        lease.verify_origin()
    assert page.evaluate("counters.cards === 0 && counters.saved === 0")


def _open_status_filter(page, *, displayed=""):
    lease = contract_browser.preserve_contract_form(page, base="Beta", url=Beta)
    source = contract_browser._ContractPage(page, "Beta", Beta)
    with closing(source._menu("Автопарк", "Статусы", _STATUSES_TITLE)) as menu:
        while True:
            try:
                _leased_step(lease, menu)
            except StopIteration:
                break
    prefix = contract_browser._form_prefix(source._list(_STATUSES_TITLE))
    control = page.get_by_role("combobox")
    assert control.input_value() == displayed
    return lease, source._line_filter(prefix)


def test_real_edge_background_status_popup_commits_the_previous_input(native_status_page):
    page = native_status_page
    lease, filtering = _open_status_filter(page)
    with closing(filtering) as steps:
        _leased_step(lease, steps)  # disable the previous division filter
        _leased_step(lease, steps)  # Fill / End
        assert page.locator(".eddText:visible").count() == 1
        assert page.locator(".eddText").evaluate("(el) => !document.querySelector('[role=combobox]').contains(el)")
        lease.before_step()
        next(steps)  # option click, before the next guard probe
        events = page.evaluate("window.fixtureStatusEvents")
        down = events.index(["pointerdown", "popup_option", False])
        change = events.index(["change", "status_value", False])
        click = events.index(["click", "popup_option", False])
        assert ["input", "status_value", False] in events[:down]
        assert down < change < click
        assert page.get_by_role("combobox").evaluate("(el) => document.activeElement !== el")
        assert not any(event[1] == "manual_input" for event in events)
        assert lease._run("origin_exists")
        interrupted = page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].interrupted")
        print(f"Native status event path: {events}; guard_interrupted={interrupted}")
        assert not interrupted
        assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].statusCommit === null")
        lease.after_step()
        while True:
            try:
                _leased_step(lease, steps)
            except StopIteration:
                break
    lease.restore()
    lease.verify_origin()


def test_real_edge_selects_native_dropdown_before_enabling_blank_status(native_status_page):
    page = native_status_page
    page.goto(Beta + "#native-dropdown")
    page.reload()
    lease, filtering = _open_status_filter(page)
    assert page.locator('[id$="Элемент1Использование"].select').is_visible()
    assert page.locator(".gridLineEmpty:visible").is_visible()

    with closing(filtering) as steps:
        while True:
            try:
                _leased_step(lease, steps)
            except StopIteration:
                break

    assert page.evaluate("window.statusFilterEvents") == ["disabled", "dropdown", "selected", "enabled"]
    assert page.get_by_role("combobox").input_value() == "На линии"
    assert page.locator(".gridBody > .gridLine:visible").count() == 2
    assert not any(
        event[0] in ("input", "keydown", "change")
        for event in page.evaluate("window.fixtureStatusEvents")
    )
    lease.restore()
    lease.verify_origin()


def test_real_edge_reselects_stale_displayed_status_after_grid_loads(native_status_page, monkeypatch):
    page = native_status_page
    page.goto(Beta + "#native-stale-status")
    page.reload()
    lease, filtering = _open_status_filter(page, displayed="На линии")
    assert page.locator(".gridLineEmpty:visible").count() == 1
    original = contract_browser._read_grid
    attempts = 0

    def wait_for_native_placeholder(grid, fields):
        nonlocal attempts
        attempts += 1
        return None if attempts == 1 else original(grid, fields)

    monkeypatch.setattr(contract_browser, "_read_grid", wait_for_native_placeholder)
    with closing(filtering) as steps:
        while True:
            try:
                _leased_step(lease, steps)
            except StopIteration:
                break

    assert page.locator(".gridBody > .gridLine:visible").count() == 2
    assert page.locator(".gridLineEmpty:visible").count() == 0
    events = page.evaluate("window.fixtureStatusEvents")
    focused = events.index(["focusin", "status_value", True])
    selected = events.index(["click", "popup_option", False])
    assert focused < selected
    lease.restore()
    lease.verify_origin()


def test_real_edge_cancellation_leaves_status_editor_unfocused_in_original_list(native_status_page):
    page = native_status_page
    page.evaluate('() => openList("statuses")')
    lease = contract_browser.preserve_contract_form(page, base="Beta", url=Beta)
    source = contract_browser._ContractPage(page, "Beta", Beta)
    prefix = contract_browser._form_prefix(source._list(_STATUSES_TITLE))
    control = page.get_by_role("combobox")
    assert control.evaluate("(el) => document.activeElement !== el")

    with closing(source._line_filter(prefix)) as steps:
        _leased_step(lease, steps)  # disable the previous division filter
        _leased_step(lease, steps)  # open the status suggestions, then cancel
        assert control.evaluate("(el) => document.activeElement === el")
    lease.restore()
    lease.verify_origin()

    assert page.get_by_role("heading", name=_STATUSES_TITLE).is_visible()
    assert control.evaluate("(el) => document.activeElement !== el")


def test_real_edge_background_grid_turn_targets_moving_control(native_status_page):
    page = native_status_page
    lease, filtering = _open_status_filter(page)
    try:
        with closing(filtering) as steps:
            while True:
                try:
                    _leased_step(lease, steps)
                except StopIteration:
                    break
        page.evaluate("""() => {
            window.fixtureTurnClicks = [];
            document.addEventListener('pointerdown', event => {
                const turn = event.target.closest('.turn.turnDown');
                if (turn) turn.style.transform = 'translateX(300px)';
            }, true);
            document.addEventListener('mousedown', event => {
                const turn = event.target.closest('.turn.turnDown');
                if (turn) turn.dataset.pressed = 'true';
            }, true);
            document.addEventListener('click', event => {
                const turn = event.target.closest('.turn.turnDown');
                if (turn) fixtureTurnClicks.push([event.isTrusted, turn.dataset.pressed]);
            }, true);
        }""")
        forms = contract_browser._ContractPage(page, "Beta", Beta)
        with closing(forms._collect_grid(
            "statuses", _STATUSES_TITLE, "form12", contract_browser.STATUS_COLUMNS,
        )) as steps:
            while True:
                try:
                    _leased_step(lease, steps)
                except StopIteration as finished:
                    assert finished.value.row_count == 3
                    break
        assert page.evaluate("counters.pageTurns") == 1
        assert page.evaluate("fixtureTurnClicks") == [[False, "true"]]
        assert page.evaluate("() => window[Symbol.for('zakaz.contractFormLease')].allowed === null")
        page.evaluate("""() => {
            document.body.insertAdjacentHTML('beforeend', '<div id="modalSurface">Other dialog</div>');
        }""")
        try:
            assert not forms._nav("form12_Список", "В начало").evaluate(
                contract_browser._LIST_TURN,
                {"gridId": "form12_Список", "title": "В начало", "token": lease._token, "active": lease._current},
            )
            assert page.evaluate("counters.pageTurns") == 1
        finally:
            page.locator("#modalSurface").evaluate("node => node.remove()")
    finally:
        lease.restore()
        lease.verify_origin()


def test_real_edge_manual_status_input_blocks_the_pending_popup_action(native_status_page):
    page = native_status_page
    lease, filtering = _open_status_filter(page)
    with closing(filtering) as steps:
        _leased_step(lease, steps)
        _leased_step(lease, steps)
        page.locator("#fixture-manual-input").click()
        page.locator("#fixture-manual-input").press_sequentially("ручной тест")
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            _leased_step(lease, steps)
    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()
    assert page.get_by_role("heading", name=_STATUSES_TITLE).is_visible()
    assert page.locator("#fixture-manual-input").input_value() == "ручной тест"
    events = page.evaluate("window.fixtureStatusEvents")
    assert ["pointerdown", "manual_input", True] in events
    assert not any(event[:2] == ["click", "popup_option"] for event in events)


def test_real_edge_lost_original_form_blocks_the_pending_popup_action(native_status_page):
    page = native_status_page
    lease, filtering = _open_status_filter(page)
    with closing(filtering) as steps:
        _leased_step(lease, steps)
        _leased_step(lease, steps)
        page.locator("#openedCell_cmd_HOME").evaluate("el => el.replaceWith(el.cloneNode(true))")
        assert not lease._run("origin_exists")
        with pytest.raises(ContractSourceError, match="вне подтверждённого"):
            _leased_step(lease, steps)
    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()
    assert page.get_by_role("heading", name=_STATUSES_TITLE).is_visible()
    assert not any(event[:2] == ["click", "popup_option"] for event in page.evaluate("window.fixtureStatusEvents"))


@pytest.mark.parametrize("change", ["different_value", "replacement_input"])
def test_real_edge_popup_rejects_replaced_or_changed_status_input(native_status_page, change):
    page = native_status_page
    lease, filtering = _open_status_filter(page)
    with closing(filtering) as steps:
        _leased_step(lease, steps)
        _leased_step(lease, steps)
        control = page.get_by_role("combobox")
        if change == "different_value":
            control.evaluate("el => el.value = 'Свободен'")
        else:
            control.evaluate("el => el.replaceWith(el.cloneNode(true))")
        with pytest.raises(ContractSourceError, match="прервано|вне подтверждённого"):
            _leased_step(lease, steps)
    assert not any(event[:2] == ["click", "popup_option"] for event in page.evaluate("window.fixtureStatusEvents"))
    with pytest.raises(ContractSourceError, match="вне подтверждённого"):
        lease.restore()
    assert page.get_by_role("heading", name=_STATUSES_TITLE).is_visible()
