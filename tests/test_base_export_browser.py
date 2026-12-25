"""Read-only Beta/Gamma exports in one headless process, with every URL intercepted."""

import asyncio
import json
import threading
from contextlib import ExitStack, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from openpyxl import load_workbook
from test_base_export import Form
from test_one_c_list import HTML, NATIVE_PAGING
from test_one_c_list import chromium as chromium
from test_one_c_list import pytestmark as browser_only
from test_one_c_pdf import printed_form
from test_one_c_register import REGISTER_COLUMNS, _install_native_register_dialog

from zakaz import base_export_browser, one_c_register
from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_audit import audit_packages
from zakaz.base_export_browser import _BrowserForm, fetch_browser_pdf, refresh_browser_register
from zakaz.base_export_forms import refresh_register
from zakaz.base_export_report import ReportSource, write_local_report
from zakaz.base_export_requests import request_collection, serve_exports
from zakaz.contract_check_browser import _HOST
from zakaz.fleet_sync import CachedHistoryReader
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCReadWorker, _BrowserSession, _load_helpers

PERIOD = Period(date(2026, 12, 21), date(2026, 12, 22))
PLATE = "А123ВС77"
NUMBER = "26122280001"
URL = f"https://{_HOST}"


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_adapter_refuses_before_browser_access_on_cancellation_or_wrong_base(tmp_path, base):
    event = threading.Event()
    event.set()
    backend = Mock()
    with pytest.raises(ExportError):
        refresh_browser_register(backend, ExportStore(tmp_path, base), PERIOD, event)
    with pytest.raises(ExportError):
        refresh_browser_register(backend, ExportStore(tmp_path, "Alpha"), PERIOD, threading.Event())
    assert not backend.mock_calls
    assert not list(tmp_path.rglob("register.json"))


@pytest.mark.parametrize("acknowledged", [False, True])
def test_slow_page_turn_uses_one_action_even_when_acknowledgement_is_lost(monkeypatch, acknowledged):
    form, button = Mock(), Mock()
    before, after = {"page": 1}, {"page": 2}
    form._pager.return_value = button
    button.count.return_value = 1
    button.get_attribute.return_value = "turn"
    form.cancelled = threading.Event()
    form._sample.return_value = after
    monkeypatch.setattr(base_export_browser, "_scan", lambda *args, **kwargs: before)

    def acknowledge(*, timeout):
        if timeout < 4000 or not acknowledged:
            raise TimeoutError

    button.click.side_effect = acknowledge
    if acknowledged:
        assert _BrowserForm._turn(form, before, "Следующая страница") == after
    else:
        with pytest.raises(TimeoutError):
            _BrowserForm._turn(form, before, "Следующая страница")
        form._sample.assert_not_called()
    button.click.assert_called_once()


def install_form(page, scenario="stock"):
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""({plate,number}) => {
        document.querySelector('#openedCell_cmd_list').click();
        window.delay=10;
        window.registerExtra = (number, heading) =>
           heading === 'Причина обращения (неисправности)' ? location.pathname.split('/')[1] : '';
        const row = (n, date) => [n, date+' 12:00:00', plate, '7100', '', '50'];
        const middle = row('26122180002','21.12.2026');
        window.dataPages = [[row(number,'22.12.2026'),middle],[middle,row('26122080003','20.12.2026')]];
        const headings=['VIN','Причина обращения (неисправности)'];
        grid.querySelector('.gridHead .gridLine').append(...line(headings).children);
    }""", {"plate": PLATE, "number": NUMBER})
    _install_native_register_dialog(page, scenario)
    page.evaluate("""() => {
        const nav = [...document.querySelectorAll('.turn')];
        const caller = document.querySelector('#openedCell_cont .select');
        const index = name => registerHeaders.indexOf(name);
        const first = () => {
            render(registerReportRows.slice(0,2));
            nav.forEach((turn,i)=>turn.classList.toggle('disabled',i<2));
        };
        first();
        nav[0].onclick = first;
        nav[2].onclick = nav[3].onclick = () => {
            render(registerReportRows.slice(1));
            nav.forEach((turn,i)=>turn.classList.toggle('disabled',i>=2));
        };
        const clear=document.createElement('button');
        clear.id=input.id.replace('_i0','_CLR'); clear.textContent='Очистить';
        clear.onclick=()=>{input.value='';first()};
        input.after(clear);
        input.onkeydown = event => {
            if (event.key !== 'Enter') return;
            window.queries.push(input.value);
            const rows = registerReportRows.filter(row=>row[index('Номер')]===input.value);
            render(rows);
            const cell = body.querySelector('.gridLine').children[index('Номер')].querySelector('.gridBoxText');
            cell.innerHTML = '<b><span>'+input.value+'</span></b>';
            nav.forEach(turn=>turn.classList.add('disabled'));
        };
        window.printCount=0;
        body.ondblclick = () => {
            window.opened.push(input.value);
            const date = registerReportRows.find(row=>row[index('Номер')]===input.value)[index('Дата заказ-наряда')];
            const title = 'Заказ-наряд №' + input.value + ' от ' + date;
            const tab = document.createElement('button');
            tab.id='openedCell_cmd_00000000-0000-0000-0000-000000000008';
            tab.className='openedItem dots select';tab.title=tab.textContent=title;
            const close = document.createElement('i');
            close.className='ico iHoverRound openedClose';
            close.style.cssText='display:inline-block;width:12px;height:12px';
            close.onclick = () => {tab.remove();card.hidden=true;card.replaceChildren();
                                  caller.classList.add('select');list.hidden=false};
            tab.append(close);caller.after(tab);caller.classList.remove('select');
            list.hidden=true;card.hidden=false;
            card.innerHTML='<h1 id="VW_page8headerTopLine_title" class="toplineBoxTitle"></h1>'+
                '<input id="form8_ТС1_i0" value="А123ВС77 - 1234567890">'+
                '<input id="form8_Пробег_i0" value="7100">'+
                '<button id="form8_ФормаПечать">Печать</button>'+
                '<button id="form8_ФормаДокументЗаявкиНаРемонтПечатьЗаказНаряда">Печать заказ-наряда</button>';
            card.firstElementChild.textContent=card.firstElementChild.title=title;
            if(window.wrongVehicle) document.querySelector('#form8_ТС1_i0').value='М501ОТ797 - 1234567890';
            card.lastElementChild.onclick=()=>{
                window.printCount++;
                const dialog=document.createElement('section');card.append(dialog);
                dialog.innerHTML='<div id="VW_page9headerTopLine_title" title="Заказ-наряд">Печать</div>'+
                    '<div id="VW_page9formContent"><div id="form9_SpreadsheetDocument" class="moxelContainer">PDF</div></div>'+
                    '<button id="VW_page9headerTopLine_cmd_MoreButton">Ещё</button>'+
                    '<button id="FileBand">Файл</button><button class="submenuBlock">Сохранить как...</button>'+
                    '<input id="form9_FileType_i0" value="Документ PDF (*.pdf)"><input id="form9_FileName_i0">'+
                    '<a id="form9_OK" download="order.pdf">OK</a>'+
                    '<button id="VW_page9headerTopLine_cmd_CloseButton" title="Закрыть">Закрыть</button>';
                const file=window.batchMode ? input.value+'.pdf' : 'order.pdf';
                dialog.querySelector('a').href=window.badDownload || location.pathname+file;
                dialog.lastElementChild.onclick=()=>dialog.remove();
            };
        };
    }""")


@pytest.fixture
def browser_forms(chromium, tmp_path):
    browser, _ = chromium
    with _intercepted_forms(browser, tmp_path) as forms:
        yield forms


@contextmanager
def _intercepted_forms(browser, tmp_path, *, scenario="stock"):
    context = browser.new_context(service_workers="block", accept_downloads=False)
    kit = Path(__file__).resolve().parents[1] / "tools/windows_1c"
    backend = _BrowserSession(tmp_path, kit, f"{URL}/Alpha/ru/")
    backend.document, backend.launcher = _load_helpers(kit)
    backend.context = context
    requests = []
    pages = {}
    bases = ("Alpha", "Beta", "Gamma")
    documents = {NUMBER: "22.12.2026", "26122180002": "21.12.2026", "26122080003": "20.12.2026"}

    def intercept(route):
        address = route.request.url
        requests.append(address)
        for base in bases:
            root = f"{URL}/{base}/ru/"
            if address == root:
                return route.fulfill(status=200, content_type="text/html; charset=utf-8", body=HTML)
            for number, day in documents.items():
                if address == root + number + ".pdf":
                    return route.fulfill(status=200, content_type="application/pdf", headers={
                        "Content-Disposition": f'attachment; filename="{number}.pdf"',
                    }, body=printed_form(f"ЗАКАЗ-НАРЯД № {number} от {day}", f"Гос. №: {PLATE}", base))
            if address == root + "order.pdf":
                return route.fulfill(status=200, content_type="application/pdf", headers={
                    "Content-Disposition": 'attachment; filename="order.pdf"',
                }, body=printed_form(f"ЗАКАЗ-НАРЯД № {NUMBER} от 22.12.2026", f"Гос. №: {PLATE}", base))
        return route.abort()

    context.route("**/*", intercept)
    try:
        for base in bases:
            page = context.new_page()
            page.goto(f"{URL}/{base}/ru/")
            install_form(page, scenario)
            pages[base] = page
        requests.clear()
        yield backend, pages, requests
    finally:
        context.close()


@browser_only
async def test_two_bases_share_real_worker_and_keep_distinct_pdf_and_workbook(tmp_path):
    """Only this worker owns Playwright. No live profile, portal or sheet."""
    import shutil
    import sys

    sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright
    kit = Path(__file__).resolve().parents[1] / "tools/windows_1c"
    _, launcher = _load_helpers(kit)
    executable = launcher.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    if not executable:
        pytest.skip("Needs installed Chrome or Chromium")
    final = {}

    class InterceptedSession(_BrowserSession):
        def start(self):
            self.stack = ExitStack()
            driver = self.stack.enter_context(sync_playwright())
            browser = driver.chromium.launch(
                executable_path=str(executable), headless=True, chromium_sandbox=True,
                args=["--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND",
                      "--proxy-server=127.0.0.1:9"],
            )
            self.stack.callback(browser.close)
            session, self.tabs, self.requests = self.stack.enter_context(_intercepted_forms(browser, tmp_path))
            self.context, self.document, self.launcher = session.context, session.document, session.launcher
            for page in self.tabs.values():
                page.evaluate("window.batchMode = true")

        def close(self):
            try:
                for base, page in self.tabs.items():
                    final[base] = page.evaluate("[input.value,window.printCount,window.writes]")
            finally:
                self.stack.close()

    session = InterceptedSession(tmp_path, kit, f"{URL}/Alpha/ru/")
    worker = OneCReadWorker(tmp_path, kit, session.url, _backend_factory=lambda: session)
    cached = CachedHistoryReader(Mock(), worker)
    period = Period(date(2026, 12, 1), date(2026, 12, 22))
    since = datetime.now(UTC)
    expected_requests = set()
    pdfs, reports = [], []
    try:
        await worker.start()
        for base in ("Beta", "Gamma"):
            store = ExportStore(tmp_path, base)
            for resume in (False, True):
                receipts = []

                async def tick(_):
                    if receipts:
                        raise asyncio.CancelledError
                    receipts.append(request_collection(tmp_path, base, period, resume=resume))

                with pytest.raises(asyncio.CancelledError):
                    await serve_exports(cached, tmp_path, sleep=tick)
                result = json.loads(receipts[0].read_bytes())
                assert result["state"] == "complete", result
                assert "3 из 3" in result["audit"] and PLATE not in result["audit"]
            snapshot = store.snapshot(require_current=True)
            assert snapshot.base == base and len(snapshot.rows) == 3 and not store.pending_pdfs()
            expected_requests.update(f"{URL}/{base}/ru/{row.number}.pdf" for row in snapshot.rows)
            paths = sorted((store.directory / "pdf").glob("*.pdf"))
            assert len(paths) == 3
            pdfs.extend(paths)
            report = write_local_report(
                store, period=period, since=since,
                fleet=ReportSource(base, snapshot.checked_at, True, (FleetVehicle("001", PLATE, base),)),
                archive=ReportSource(base, snapshot.checked_at, True, (), period=period),
            )
            reports.append(report.path)
            book = load_workbook(report.path)
            assert book.properties.subject == base
            assert book.active.max_row == 4 and book.active.max_column == 5
            book.close()
    finally:
        await worker.close()
    assert len(set(reports)) == 2 and len({path.read_bytes() for path in pdfs}) == 6
    audits = audit_packages(tmp_path, period)
    assert [(result.base, result.complete) for result in audits] == [("Beta", True), ("Gamma", True)]
    assert final == {"Alpha": ["", 0, 0], "Beta": ["", 3, 0], "Gamma": ["", 3, 0]}
    assert set(session.requests) == expected_requests


@browser_only
@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_existing_tab_native_register_period_and_pdf_return_to_origin(browser_forms, base, tmp_path):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, base), threading.Event()
    page = pages[base]
    snapshot = refresh_browser_register(backend, store, PERIOD, stop)
    assert len(snapshot.rows) == 2 and snapshot.rows[0].reason == base
    assert all(PERIOD.first <= row.sort_key()[0].date() <= PERIOD.last for row in snapshot.rows)
    job = next(item for item in store.pending_pdfs() if item.key.number == NUMBER)
    path = fetch_browser_pdf(backend, store, job, stop)
    assert path.is_file() and path.parent.parent == store.directory
    assert fetch_browser_pdf(backend, store, job, stop) == path
    assert requests and set(requests) == {f"{URL}/{base}/ru/order.pdf"}
    assert page.evaluate("[input.value,window.printCount,window.opened.length,window.writes]") == ["", 1, 1, 0]
    assert page.locator("#openedCell_cont .select").get_attribute("title") == "Заказ-наряд"
    for other in set(pages) - {base}:
        assert pages[other].evaluate("[input.value,window.printCount,window.queries,window.writes]") == ["", 0, [], 0]


@browser_only
@pytest.mark.parametrize("unsafe", ["duplicate", "modal", "search", "another_form", "end_changed"])
def test_refuse_unsafe_or_changed_register(browser_forms, tmp_path, unsafe):
    backend, pages, requests = browser_forms
    page = pages["Beta"]
    if unsafe == "duplicate":
        extra = backend.context.new_page()
        extra.goto(page.url)
        install_form(extra)
        requests.clear()
    else:
        page.evaluate({
            "modal": "list.insertAdjacentHTML('beforeend','<section id=modalSurface>STOP</section>')",
            "search": "input.value='Личный поиск'",
            "another_form": "document.querySelector('#openedCell_cont .select').title='Автомобили'",
            "end_changed": """() => {
                const next=document.querySelectorAll('.turn')[2], turn=next.onclick;
                next.onclick=()=>{turn();body.lastElementChild.children[1].querySelector('.gridBoxText').textContent='999';};
            }""",
        }[unsafe])
    store = ExportStore(tmp_path, "Beta")
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert not (store.directory / "register.json").exists() and not requests
    if unsafe == "search":
        assert page.evaluate("input.value") == "Личный поиск"
    assert page.evaluate("[window.queries,window.writes]") == [[], 0]


@browser_only
@pytest.mark.parametrize("fault", ["wrong_vehicle", "foreign_download"])
def test_document_or_download_from_wrong_source_never_saved(browser_forms, tmp_path, fault):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Gamma"), threading.Event()
    refresh_browser_register(backend, store, PERIOD, stop)
    page = pages[store.base]
    if fault == "wrong_vehicle":
        page.evaluate("window.wrongVehicle=true")
    else:
        page.evaluate("window.badDownload='/Beta/ru/order.pdf'")
    job = next(item for item in store.pending_pdfs() if item.key.number == NUMBER)
    with pytest.raises(ExportError):
        fetch_browser_pdf(backend, store, job, stop)
    assert not (store.directory / "pdf").exists() and job in store.pending_pdfs()
    if fault == "wrong_vehicle":
        assert page.evaluate("window.printCount") == 0 and not requests
    else:
        assert requests.count(f"{URL}/Beta/ru/order.pdf") <= 1  # no second fetch of an untrusted URL


@browser_only
@pytest.mark.parametrize("when", ["confirmed", "printing", "foreign", "replaced"])
def test_cancel_after_confirmed_open_restores_only_owned_order(browser_forms, tmp_path, monkeypatch, when):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Beta"), threading.Event()
    page = pages[store.base]
    row = ("22.12.2026 12:00:00", NUMBER, PLATE, "", "7100", "Beta", "50")
    refresh_register(store, Form(store.base, row), PERIOD)
    job, = store.pending_pdfs()
    confirmed = _BrowserForm._confirmed_order

    def interrupt(form, *args, **kwargs):
        tab_id = confirmed(form, *args, **kwargs)
        if not stop.is_set() and when != "printing":
            stop.set()
            if when == "foreign":
                page.evaluate("""() => {
                    document.querySelector('#openedCell_cont .select').classList.remove('select');
                    document.querySelector('#foreign-tab').classList.add('select');
                }""")
            if when == "replaced":
                page.evaluate("""() => {
                    const tab=document.querySelector('#openedCell_cont .select');
                    const other=tab.cloneNode(true);
                    other.querySelector('.openedClose').onclick=()=>window.writes++;
                    tab.replaceWith(other);
                }""")
        return tab_id

    monkeypatch.setattr(_BrowserForm, "_confirmed_order", interrupt)
    if when == "printing":
        locator_type = type(page.locator("body"))
        wait = locator_type.wait_for

        def cancel_print(locator, **kwargs):
            wait(locator, **kwargs)
            if "moxelContainer" in str(locator):
                stop.set()

        monkeypatch.setattr(locator_type, "wait_for", cancel_print)
    with pytest.raises(ExportError):
        fetch_browser_pdf(backend, store, job, stop)
    assert stop.is_set() and not requests and store.pending_pdfs() == (job,)
    assert not (store.directory / "pdf").exists()
    assert page.evaluate("window.writes") == 0
    assert page.evaluate("window.printCount") == int(when == "printing")
    if when in {"foreign", "replaced"}:
        assert page.evaluate("card.hidden") is False
    else:
        assert page.evaluate("[input.value, card.hidden, list.hidden]") == ["", True, False]
        assert page.locator("#openedCell_cont .select").get_attribute("title") == "Заказ-наряд"
        assert not page.locator(".moxelContainer").count()


def _intercept_register_text(monkeypatch, page):
    # Native export is exercised above. Here isolate page cancellation and date filtering.
    text = page.evaluate(r"""headers => {
        const idx=headers.map(name=>registerHeaders.indexOf(name));
        return [headers,...registerReportRows.map(row=>idx.map(i=>row[i]))]
            .map(row=>row.join('\t')+'\n').join('');
    }""", list(REGISTER_COLUMNS))
    monkeypatch.setattr(one_c_register, "export_native_text", lambda *args, **kwargs: kwargs["validate"](text))


@browser_only
@pytest.mark.parametrize("order", ["ascending", "descending", "unsorted", "no_previous"])
def test_native_period_checks_every_recent_row_not_years_of_history(browser_forms, tmp_path, monkeypatch, order):
    backend, pages, requests = browser_forms
    store = ExportStore(tmp_path, "Beta")
    page = pages[store.base]
    page.evaluate("""order => {
        const nav = [...document.querySelectorAll('.turn')];
        const days = [10,11,12,13,14,15,16,17,18,19,20,21,21,22,22,23];
        if (order === 'descending') days.reverse();
        if (order === 'unsorted') [days[4],days[12]] = [days[12],days[4]];
        const rows = days.map((d,i) => {
            const row = registerReportRows[0].slice();
            row[registerHeaders.indexOf('Номер')] = String(26120080000+i);
            row[registerHeaders.indexOf('Дата заказ-наряда')] = d+'.12.2026 12:00:00';
            return row;
        });
        window.registerReportRows = rows;
        let start = 0;
        const last = rows.length-3;
        function show(index) {
            start = Math.max(0, Math.min(last,index));
            render(rows.slice(start,start+3));
            nav.forEach((b,i)=>b.classList.toggle('disabled',i<2 ? !start : start===last));
        }
        nav.forEach((b,i)=>b.onclick=()=>{
            turns.push(b.title);
            show([0,start-2,start+2,last][i]);
        });
        if (order === 'no_previous') nav[1].remove();
        show(0);
    }""", order)
    _intercept_register_text(monkeypatch, page)
    result = refresh_browser_register(backend, store, PERIOD, threading.Event())
    assert sorted(row.sort_key()[0].day for row in result.rows) == [21, 21, 22, 22]
    turns = page.evaluate("turns")
    if order == "ascending":
        assert turns == ["В конец", "Предыдущая страница", "Предыдущая страница", "В начало"]
    elif order == "descending":
        assert turns == ["Следующая страница", "Следующая страница", "В конец", "В начало"]
    else:
        assert turns == ["Следующая страница"] * 7 + ["В начало"]
    assert not requests and page.evaluate("[input.value, window.writes]") == ["", 0]


@browser_only
def test_cancel_on_second_page_returns_to_first_without_advancing_snapshot(browser_forms, tmp_path, monkeypatch):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Gamma"), threading.Event()
    page = pages[store.base]
    _intercept_register_text(monkeypatch, page)
    saved = refresh_browser_register(backend, store, PERIOD, stop)
    sample = _BrowserForm._sample

    def interrupt(form, *, cleanup=False):
        if not cleanup and not page.evaluate("document.querySelector('.turn').classList.contains('disabled')"):
            stop.set()
        return sample(form, cleanup=cleanup)

    monkeypatch.setattr(_BrowserForm, "_sample", interrupt)
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, stop)
    assert stop.is_set() and not requests
    assert store.snapshot() == saved
    assert page.evaluate("document.querySelector('.turn').classList.contains('disabled')")
    assert page.evaluate("[input.value, window.printCount, window.writes]") == ["", 0, 0]


@browser_only
def test_proven_empty_period_is_distinct_from_incomplete_capture(browser_forms, tmp_path, monkeypatch):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Gamma"), threading.Event()
    page = pages[store.base]
    _intercept_register_text(monkeypatch, page)
    day = date(2026, 12, 19)
    period = Period(day, day)
    result = refresh_browser_register(backend, store, period, stop)
    assert result.rows == () and result.period == period and not store.pending_pdfs()
    page.evaluate("registerReportRows.pop()")
    _intercept_register_text(monkeypatch, page)
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, period, stop)
    assert store.snapshot() == result and not requests
    with pytest.raises(ExportError, match="register"):
        store.pending_pdfs()


@browser_only
@pytest.mark.parametrize("interruption", ["cancel", "lost_reply"])
def test_unconfirmed_card_requires_manual_return_before_same_base_can_run(
    browser_forms, tmp_path, monkeypatch, interruption,
):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Beta"), threading.Event()
    page = pages[store.base]
    row = ("22.12.2026 12:00:00", NUMBER, PLATE, "", "7100", "Beta", "50")
    refresh_register(store, Form(store.base, row), PERIOD)
    job, = store.pending_pdfs()
    original_open = base_export_browser.open_verified_row

    def interrupt(*args, **kwargs):
        original_open(*args, **kwargs)
        if interruption == "lost_reply":
            raise TimeoutError("after opening")
        stop.set()

    with monkeypatch.context() as patch:
        patch.setattr(base_export_browser, "open_verified_row", interrupt)
        with pytest.raises(ExportError, match="^restore$"):
            fetch_browser_pdf(backend, store, job, stop)
    assert set(backend._auxiliary_restore_pending) == {store.base}
    pending = backend._auxiliary_restore_pending[store.base]
    assert store.pending_pdfs() == (job,) and not requests
    assert page.evaluate("[card.hidden, list.hidden, window.printCount, window.writes]") == [False, True, 0, 0]
    stop.clear()
    with pytest.raises(ExportError, match="^restore$"):
        pending.verify_restored_origin()
    with pytest.raises(ExportError, match="^restore$"):
        fetch_browser_pdf(backend, store, job, stop)
    assert page.evaluate("[card.hidden, input.value, window.queries]") == [False, NUMBER, [NUMBER]]
    _intercept_register_text(monkeypatch, pages["Gamma"])
    assert refresh_browser_register(backend, ExportStore(tmp_path, "Gamma"), PERIOD, stop).rows
    assert backend._auxiliary_restore_pending[store.base] is pending

    # Only the operator returns both the card and the filter. Inspecting the
    # guard must not click either control, even if the remaining step is obvious.
    page.locator("#openedCell_cont .select .openedClose").click()
    with pytest.raises(ExportError, match="^restore$"):
        pending.verify_restored_origin()
    assert page.evaluate("input.value") == NUMBER
    page.locator('button[id$="_CLR"]').click()
    pending.verify_restored_origin()
    _intercept_register_text(monkeypatch, page)
    assert refresh_browser_register(backend, store, PERIOD, stop).rows
    assert not backend._auxiliary_restore_pending
    assert not requests and page.evaluate("[window.printCount, window.writes]") == [0, 0]


@browser_only
def test_error_before_open_does_not_block_an_unchanged_origin(browser_forms, tmp_path, monkeypatch):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Beta"), threading.Event()
    row = ("22.12.2026 12:00:00", NUMBER, PLATE, "", "7100", "Beta", "50")
    refresh_register(store, Form(store.base, row), PERIOD)
    job, = store.pending_pdfs()
    monkeypatch.setattr(base_export_browser, "find_single_order_number", Mock(side_effect=TimeoutError))
    with pytest.raises(ExportError, match="^search$"):
        fetch_browser_pdf(backend, store, job, stop)
    assert not getattr(backend, "_auxiliary_restore_pending", {})
    assert not requests and pages[store.base].evaluate("[input.value, window.queries, window.opened]") == ["", [], []]


@browser_only
def test_cancel_before_first_action_does_not_reverse_an_operator_page_turn(browser_forms, tmp_path, monkeypatch):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Gamma"), threading.Event()
    page = pages[store.base]
    original = _BrowserForm.open_register

    def interrupt(form, attempt_id, period):
        original(form, attempt_id, period)
        page.locator('.turn[title="Следующая страница"]').click()
        stop.set()

    monkeypatch.setattr(_BrowserForm, "open_register", interrupt)
    with pytest.raises(ExportError):
        refresh_browser_register(backend, store, PERIOD, stop)
    assert stop.is_set() and not requests and not getattr(backend, "_auxiliary_restore_pending", {})
    assert not page.evaluate("document.querySelector('.turn').classList.contains('disabled')")


@browser_only
def test_lost_register_route_requires_the_same_page_without_switching(browser_forms, tmp_path, monkeypatch):
    backend, pages, requests = browser_forms
    store, stop = ExportStore(tmp_path, "Gamma"), threading.Event()
    page = pages[store.base]
    original = page.url

    def lose_route(*args, **kwargs):
        page.evaluate("history.replaceState({}, '', '#different')")
        stop.set()
        raise TimeoutError

    monkeypatch.setattr(one_c_register, "export_native_text", lose_route)
    with pytest.raises(ExportError, match="^restore$"):
        refresh_browser_register(backend, store, PERIOD, stop)
    pending = backend._auxiliary_restore_pending[store.base]
    with pytest.raises(ExportError, match="^restore$"):
        pending.verify_restored_origin()
    assert page.url == original + "#different" and not requests
    page.evaluate("url => history.replaceState({}, '', url)", original)
    pending.verify_restored_origin()
    assert not (store.directory / "register.json").exists()
