"""Read-only history navigation against a synthetic 1C list in real Chrome."""

import os
import shutil
import sys
import threading
import time
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from zakaz import one_c_list
from zakaz.one_c_list import find_orders, find_plates, open_order
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError, OrderVehicleReadError, _BrowserSession, _load_helpers

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                                reason="Opt-in real Chromium integration")

PLATE = "А123ВС799"
HTML = """
<!doctype html><meta charset="utf-8">
<style>
  .gridLine { display:flex; min-height:21px }
  .gridBox { min-width:100px }
  .gridBody { min-height:24px }
</style>
<div id="openedCell_cont"><button class="openedItem dots" id="openedCell_cmd_list">Заказ-наряд</button></div>
<section id="document">Открытая карточка</section>
<section id="list" hidden>
  <h1>Заказ-наряд</h1>
  <input id="form6_ФормаКоманднаяПанельСписокСтрокаПоиска_i0" type="text">
  <button onclick="window.writes++">Записать</button>
  <div id="form6_Список" class="grid"><div class="gridContent">
    <div class="gridHead"></div><div class="gridBody"></div>
  </div></div>
</section>
<script>
const grid = document.querySelector('.grid');
const body = grid.querySelector('.gridBody');
const input = document.querySelector('input');
const list = document.getElementById('list');
const card = document.getElementById('document');
window.writes = 0; window.opened = []; window.queries = []; window.closedFilters = []; window.delay = 120;
function addFilter(name, prefix='form6') {
    const id=prefix+'_СписокСостояниеПросмотра';
    const filters=document.getElementById(id) || document.createElement('div');
    filters.id=id; list.append(filters);
    const item=document.createElement('div'); item.className='trainItem';
    item.textContent=name; filters.append(item);
    const close=document.createElement('button'); close.className='trainClose'; close.title='Закрыть';
    close.onclick=()=>{ window.closedFilters.push(name); item.remove(); }; item.append(close);
}
const rowA = ['Т-001','15.11.2026 14:01:00','А123ВС799 - машина','100 000','замена фильтра','1 234,50'];
const rowB = ['Т-002','16.11.2026 14:01:00','A123BC799','100 095','осмотр','700,00'];
const other = ['ЧУЖОЙ','17.11.2026 14:01:00','А123ВС77','12','другая машина','100'];
window.items = [rowA, rowB, other];
function line(values) {
    const row=document.createElement('div'); row.className='gridLine';
    for (const value of values) {
        const cell=document.createElement('div'); cell.className='gridBox';
        const title=document.createElement('div'); title.className='gridBoxTitle';
        const text=document.createElement('div'); text.className='gridBoxText'; text.textContent=value;
        title.append(text); cell.append(title); row.append(cell);
    }
    return row;
}
function render(values) { body.replaceChildren(...values.map(line)); }
grid.querySelector('.gridHead').append(line(['Номер','Дата','ТС','Пробег','Работы','Сумма']));
render([['СТАРЫЙ',...rowA.slice(1)]]);
document.querySelector('#openedCell_cmd_list').onclick = () => { card.hidden=true; list.hidden=false; };
input.onkeydown = event => {
    if (event.key !== 'Enter') return;
    window.queries.push(input.value);
    grid.setAttribute('aria-busy','true');
    if (window.clearWhileLoading) render([]);
    setTimeout(() => {
        render(window.items);
        grid.setAttribute('aria-busy','false');
    },window.delay);
};
body.ondblclick = event => {
    const number=event.target.closest('.gridLine').firstChild.textContent;
    window.opened.push(number);
    list.hidden=true; card.hidden=false;
    if (number === rowB[0]) showDocument();
};
function showDocument() {
    card.innerHTML='<h1>Заказ-наряд Т-002 от 16.11.2026 14:01:00</h1><div id="form7_container">' +
        '<div id="form7_Страницы"><button>Общие данные</button><button>Автоработы (1)</button>' +
        '<button>Материалы заказчика (1)</button><div class="section"></div>' +
        '<div class="section" hidden></div><div class="section" hidden></div></div></div>';
    const panels=[...card.querySelectorAll('.section')];
    card.querySelectorAll('button').forEach((b,i)=>b.onclick=()=>panels.forEach((p,n)=>p.hidden=n!==i));
    const fields={'ТС1':'А123ВС799 - тест','Пробег':'100095','ПричинаОбращения':'Тест','Склад':'Тест'};
    for (const [key,value] of Object.entries(fields)) {
        const field=document.createElement('input'); field.id='form7_'+key+'_i0'; field.value=value; panels[0].append(field);
    }
    function addGrid(panel, id, captions, values) {
        panel.innerHTML='<div class="grid" id="form7_'+id+'"><div class="gridContent">' +
            '<div class="gridHead"></div><div class="gridBody"></div></div></div>';
        panel.querySelector('.gridHead').append(line(captions));
        panel.querySelector('.gridBody').append(line(values));
    }
    addGrid(panels[1],'НеисправностиИРаботы',['Работа','Количество факт','Цена','Сумма'],['Осмотр','1','700','700']);
    addGrid(panels[2],'ЗапчастиИМатериалыСобственные',['Номенклатура','Единица измерения','Количество факт'],
            ['Расходник','шт','1']);
}
</script>
"""

NATIVE_PAGING = """() => {
    // The real 1C toolbar communicates end-of-list with .disabled on its .turn controls.
    const title = list.querySelector('h1');
    title.className = 'toplineBoxTitle'; title.title = 'Заказ-наряд';
    title.textContent = ''; title.style.minHeight = '20px';
    grid.querySelector('.gridHead').replaceChildren(
        line(['Номер','Дата заказ-наряда','Гос. номер','Пробег','Работы','Сумма ремонта итого'])
    );
    const frame = document.createElement('div'); frame.className='frameGrid';
    grid.before(frame); frame.append(grid);
    const nav = document.createElement('div'); nav.id='vertButtonScroll_form6_Список'; frame.append(nav);
    const labels = ['В начало','Предыдущая страница','Следующая страница','В конец'];
    window.turns = [];
    let active = 0;
    for (const [index,label] of labels.entries()) {
        const turn=document.createElement('div'); turn.className='turn'; turn.title=label;
        turn.textContent=String(index); nav.append(turn);
        turn.onclick=() => {
            if (turn.classList.contains('disabled')) return;
            window.turns.push(label);
            showPage([0,active-1,active+1,window.dataPages.length-1][index]);
        };
    }
    const extra=(number,day)=>[number,day+'.11.2026 12:00:00',rowA[2],...rowA.slice(3)];
    const overlap=extra('Т-003','17');
    window.dataPages=[[extra('Т-005','19'),extra('Т-004','18'),overlap],[overlap,rowB,rowA]];
    function showPage(pageIndex) {
        active = pageIndex;
        grid.setAttribute('aria-busy','true');
        setTimeout(() => {
            render(window.dataPages[pageIndex]);
            for (const cell of body.querySelectorAll('.gridBoxText')) {
                const value = cell.textContent;
                const start = value.indexOf(input.value);
                if (start < 0) continue;
                const mark = document.createElement('b');
                const highlight = document.createElement('span');
                highlight.textContent = input.value;
                mark.append(highlight);
                cell.replaceChildren(value.slice(0,start),mark,value.slice(start+input.value.length));
            }
            [...nav.children].forEach((turn,i)=>turn.classList.toggle(
                'disabled', i<2 ? pageIndex===0 : pageIndex===window.dataPages.length-1));
            grid.setAttribute('aria-busy','false');
        },window.delay);
    }
    input.onkeydown=e=>{ if (e.key==='Enter') { window.queries.push(input.value); showPage(0); } };
    [...nav.children].forEach((turn,i)=>turn.classList.toggle('disabled',i<2));
}"""


@pytest.fixture(scope="module")
def chromium():
    playwright = pytest.importorskip("playwright.sync_api")
    root = Path(__file__).resolve().parents[1]
    _, launcher = _load_helpers(root / "tools/windows_1c")
    executable = launcher.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    if not executable:
        pytest.skip("Needs installed Chrome or Chromium")
    with playwright.sync_playwright() as driver:
        browser = driver.chromium.launch(executable_path=str(executable), headless=True, chromium_sandbox=True)
        try:
            yield browser, launcher
        finally:
            browser.close()


@pytest.fixture
def order_list(chromium):
    browser, launcher = chromium
    context = browser.new_context(service_workers="block")
    context.route("**/*", lambda route: route.fulfill(status=200, content_type="text/html; charset=utf-8", body=HTML)
                  if route.request.url == launcher.ONE_C_URL else route.abort())
    page = context.new_page()
    try:
        page.goto(launcher.ONE_C_URL)
        yield page, launcher, threading.Event()
    finally:
        context.close()


@pytest.fixture
def session(order_list, tmp_path):
    page, launcher, _ = order_list
    kit = Path(__file__).resolve().parents[1] / "tools/windows_1c"
    reader = _BrowserSession(tmp_path, kit, launcher.ONE_C_URL)
    reader.document, reader.launcher = _load_helpers(kit)
    reader.context = page.context
    return reader


@pytest.mark.parametrize("scenario", ["ok", "duplicate", "other_plate", "other_second", "other_mileage",
                                      "no_mileage", "second_page", "wrong_form"])
def test_plate_timeout_falls_back_to_one_complete_native_number_search(order_list, session, monkeypatch, scenario):
    page, _, stop = order_list
    order = OrderCandidate("25122880011", "28.12.2025 09:11:12", PLATE, mileage=12300)
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""({number,date,plate,scenario}) => {
        const target = [number,date,plate,'12 300','',''];
        const similar = [number+'9',date,'Х321ВА799','12 300','',''];
        const foreign = ['77777777777',date,'Х321ВА799','12 300','Ссылка '+number,''];
        window.dataPages = [[similar, foreign, target]];
        if (scenario==='duplicate') window.dataPages[0].push([...target]);
        if (scenario==='other_plate') target[2]='А123ВС77';
        if (scenario==='other_second') target[1]=date.slice(0,-2)+'13';
        if (scenario==='other_mileage') target[3]='12 301';
        if (scenario==='no_mileage') target[3]='';
        if (scenario==='second_page') window.dataPages.push([similar]);
        body.ondblclick = e => {
            const opened = e.target.closest('.gridLine').firstChild.textContent;
            window.opened.push(opened);
            list.hidden = true; card.hidden = false;
            card.innerHTML = '<h1></h1><input id="form7_ТС1_i0"><input id="form7_Пробег_i0">';
            card.querySelector('h1').textContent = 'Заказ-наряд '+opened+' от '+date;
            card.querySelector('#form7_ТС1_i0').value = (scenario==='wrong_form'?'А123ВС77':plate)+' - 0123456789';
            card.querySelector('#form7_Пробег_i0').value = '12 300';
        };
    }""", {"number": order.number, "date": order.date, "plate": PLATE, "scenario": scenario})
    def timeout(*_args):
        raise TimeoutError("plate search unavailable")
    monkeypatch.setattr("zakaz.one_c_list.find_orders", timeout)
    if scenario == "ok":
        snapshot = session.check_order_vehicle(PLATE, order, stop)
        assert snapshot.source_identity_verified and snapshot.vehicle_display == f"{PLATE} - 0123456789"
    else:
        with pytest.raises(OrderVehicleReadError) as error:
            session.check_order_vehicle(PLATE, order, stop)
        assert error.value.stage == ("form" if scenario == "wrong_form" else "number_search")
        kind = {"second_page": "IncompleteOrderNumberResult", "duplicate": "NonUniqueOrderNumber",
                "wrong_form": "OneCReadError"}.get(scenario, "OrderNumberRowMismatch")
        assert error.value.error_type == kind
    assert page.evaluate("window.queries") == [order.number]
    assert page.evaluate("window.turns") == []
    assert page.evaluate("window.opened") == ([order.number] if scenario in {"ok", "wrong_form"} else [])
    assert page.evaluate("window.writes") == 0


def test_home_opens_order_list_via_service_section(order_list):
    page, launcher, stop = order_list
    page.evaluate("""() => {
        const existing = document.querySelector('#openedCell_cmd_list');
        existing.hidden = true;
        document.body.insertAdjacentHTML('beforeend',
            '<button>История</button><div id="themesCellLimiter"><div class="themeBox">'
            + '<span class="themeBoxName">Автосервис</span></div></div>');
        document.querySelector('.themeBoxName').onclick = () => setTimeout(() => {
            document.body.insertAdjacentHTML('beforeend',
                '<div class="functionItem"><span class="functionItemBox">Заказ-наряд</span></div>');
            document.querySelector('.functionItemBox').onclick = existing.onclick;
        }, 200);
    }""")
    history = find_orders(page, launcher, PLATE, stop)
    assert history.complete and [row.number for row in history.candidates] == ["Т-001", "Т-002"]
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize(("headings", "expected"), [
    (["VIN", "Примечание"], "WVWZZZ1JZXW000001"),
    (["VIN", "VIN"], None),
    (["Номер кузова", "Примечание"], None),
])
def test_order_list_reads_vin_only_from_one_explicit_column(order_list, headings, expected):
    page, launcher, stop = order_list
    page.evaluate("""headings => {
        grid.querySelector('.gridHead .gridLine').append(...line(headings).children);
        for (const item of window.items) item.push('wvwzzz1jzxw000001', 'WVWZZZ1JZXW000099');
    }""", headings)
    choices = find_orders(page, launcher, PLATE, stop)
    assert choices.complete
    assert [row.vin for row in choices.candidates] == [expected, expected]


def test_search_from_card_waits_for_results_and_opens_only_selected_row(order_list):
    page, launcher, stop = order_list
    choices = find_orders(page, launcher, "A123BC799", stop)
    assert choices.complete
    assert [row.number for row in choices.candidates] == ["Т-001", "Т-002"]
    assert choices.candidates[0].plate == PLATE
    assert choices.candidates[0].mileage == 100000
    assert choices.candidates[0].total == Decimal("1234.50")
    assert choices.candidates[0].reason is None and choices.candidates[0].works == ("замена фильтра",)
    assert page.evaluate("window.queries") == [PLATE]
    # Real list redraws may reorder cells before the user chooses the document.
    page.evaluate("render([other,rowB,rowA])")
    open_order(page, launcher, choices.candidates[1], stop, expected_choices=choices)
    assert page.evaluate("window.opened") == ["Т-002"]
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("headers", [
    ["Причина обращения"],
    ["Причина обращения (неисправности)"],
    ["Причина обращения", "Причина обращения (неисправности)"],
])
def test_history_reason_uses_only_a_unique_visible_reason_column(order_list, headers):
    page, launcher, stop = order_list
    page.evaluate("""labels => {
        const head = grid.querySelector('.gridHead .gridLine');
        head.append(...line(labels).children);
        for (const row of items) row.push(...labels.map(() => row === rowA ? '  Шум   при торможении  ' : ''));
    }""", headers)
    choices = find_orders(page, launcher, PLATE, stop)
    assert choices.complete
    first, second = choices.candidates
    assert (first.works, second.works) == (("замена фильтра",), ("осмотр",))
    assert (first.reason, second.reason) == (("Шум при торможении", "") if len(headers) == 1 else (None, None))


@pytest.mark.parametrize("change", [
    "render([rowA,rowA,other])",
    "render([rowA,[rowB[0],rowB[1],rowB[2],'777',...rowB.slice(4)]])",
    "body.style.cssText='overflow-y:auto;max-height:24px'",
])
def test_open_rechecks_duplicate_changed_or_partial_results(order_list, change):
    page, launcher, stop = order_list
    choices = find_orders(page, launcher, PLATE, stop)
    assert choices.complete
    page.evaluate(change)
    with pytest.raises(OneCReadError):
        open_order(page, launcher, choices.candidates[0], stop, expected_choices=choices)
    assert page.evaluate("window.opened") == []
    assert page.evaluate("window.writes") == 0


def test_search_with_no_matching_rows_returns_complete_empty_result(order_list):
    page, launcher, stop = order_list
    page.evaluate("window.items = []")
    choices = find_orders(page, launcher, PLATE, stop)
    assert choices.complete and not choices.candidates
    assert page.evaluate("window.opened") == []


@pytest.mark.parametrize(("query", "expected"), [
    ("501", ["К501АР77", "М501ОТ77", "М501ОТ797"]),
    ("м501от", ["М501ОТ77", "М501ОТ797"]),
    ("501ОТ79", ["М501ОТ797"]),
    ("М501ОТ77", ["М501ОТ77"]),
])
def test_partial_search_follows_all_pages_and_matches_only_registration_column(order_list, query, expected):
    page, launcher, stop = order_list
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""() => {
        const row=(n,plate,description='осмотр')=>[
            String(n),'15.11.2026 12:00:00',plate,'12345',description,'50,00'];
        window.dataPages = [
            [row(1,'М501ОТ797'),row(2,'М501ОТ797')],
            [row(3,'А123ВС501'),row(4,'А123ВС77','номер узла 501')],
            [row(5,'А123ВС501'),row(6,'А123ВС77','номер узла 501')],
            [row(7,'К501АР77'),row(8,'M-501-OT 797')],
            [row(8,'M-501-OT 797'),row(9,'М501ОТ77')],
        ];
    }""")
    assert find_plates(page, launcher, query, stop) == tuple(expected)
    assert page.evaluate("window.queries") == ["501"]
    assert page.evaluate("window.turns") == ["Следующая страница"] * 4
    assert not page.evaluate("window.opened") and not page.evaluate("window.writes")


def test_partial_search_distinguishes_no_matches_from_incomplete_list(order_list):
    page, launcher, stop = order_list
    page.evaluate("window.items=[['501','15.11.2026 12:00:00','А123ВС501','501','код 501','501']]")
    assert find_plates(page, launcher, "501", stop) == ()
    page.evaluate("body.style.cssText='overflow-y:auto;max-height:5px;min-height:0px'")
    with pytest.raises(OneCReadError, match="весь список"):
        find_plates(page, launcher, "501", stop)
    assert not page.evaluate("window.opened") and not page.evaluate("window.writes")


def test_unrelated_list_with_identical_search_field_is_untouched(order_list):
    page, launcher, stop = order_list
    page.evaluate("""() => {
        document.querySelector('#openedCell_cmd_list').click();
        list.querySelector('h1').textContent='Счета';
        addFilter('Сегодня');
    }""")
    with pytest.raises(OneCReadError):
        find_orders(page, launcher, PLATE, stop)
    assert page.evaluate("input.value") == ""
    assert page.evaluate("window.queries") == []
    assert page.evaluate("window.closedFilters") == []
    assert page.evaluate("window.writes") == 0


def test_filter_waits_through_intermediate_empty_grid(order_list):
    page, launcher, stop = order_list
    page.evaluate("window.delay=1150; window.clearWhileLoading=true")
    choices = find_orders(page, launcher, PLATE, stop)
    assert choices.complete and len(choices.candidates) == 2


@pytest.mark.parametrize("case", ["unchanged", "changed", "missing_clear", "stale_clear", "stale_markup", "stale_reapply"])
def test_fresh_identical_native_search_requires_an_applied_clear_and_reapplies_the_filter(order_list, monkeypatch, case):
    page, launcher, stop = order_list
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""caseName => {
        const submit = input.onkeydown;
        let applied = null;
        window.refreshEvents = [];
        input.onkeydown = event => {
            if (event.key !== 'Enter') return;
            const query = input.value;
            window.refreshEvents.push('enter');
            // Clearing the text field while typing does not clear the server's view.
            if (applied === query || (applied === '' && caseName === 'stale_reapply')) return;
            applied = query;
            submit(event);
        };
        if (caseName === 'missing_clear') return;
        const clear = document.createElement('button');
        clear.id = input.id.replace(/_i0$/, '_CLR');
        clear.textContent = 'Очистить';
        clear.onclick = () => {
            window.refreshEvents.push('clear');
            input.value = '';
            if (caseName === 'stale_clear') {
                // A new DOM node alone is insufficient: this is still the filtered grid.
                body.replaceChildren(...[...body.children].map(row => row.cloneNode(true)));
                return;
            }
            if (caseName === 'stale_markup') {
                // Removing highlights without changing the displayed rows is cosmetic.
                for (const cell of body.querySelectorAll('.gridBoxText')) cell.textContent = cell.textContent;
                return;
            }
            grid.setAttribute('aria-busy', 'true');
            setTimeout(() => {
                applied = '';
                render([other, rowB, rowA]);
                grid.setAttribute('aria-busy', 'false');
                window.refreshEvents.push('cleared-grid');
            }, 200);
        };
        input.after(clear);
    }""", case)

    before = find_orders(page, launcher, PLATE, stop, refresh=True)
    assert before.complete_for(PLATE)
    assert {row.number for row in before.candidates} == {"Т-001", "Т-002", "Т-003", "Т-004", "Т-005"}
    if case == "changed":
        page.evaluate("window.dataPages[0].unshift(['Т-006','20.11.2026 12:00:00',...rowA.slice(2)])")

    if case in {"unchanged", "changed"}:
        after = find_orders(page, launcher, PLATE, stop, refresh=True)
        assert after.complete_for(PLATE)
        expected = {row.number for row in before.candidates}
        if case == "changed":
            expected.add("Т-006")
        assert {row.number for row in after.candidates} == expected
    else:
        # Accelerate failure deadlines without changing browser event scheduling.
        monkeypatch.setattr(one_c_list, "time", SimpleNamespace(monotonic=lambda: time.monotonic() * 5))
        message = "не подтвердила загрузку истории" if case == "stale_reapply" else "не подтвердила снятие"
        with pytest.raises(OneCReadError, match=message):
            find_orders(page, launcher, PLATE, stop, refresh=True)

    events = ["enter"]
    if case != "missing_clear":
        events.append("clear")
    if case in {"unchanged", "changed", "stale_reapply"}:
        events.extend(("cleared-grid", "enter"))
    assert page.evaluate("window.refreshEvents") == events
    assert page.evaluate("window.queries") == [PLATE] * (2 if case in {"unchanged", "changed"} else 1)
    assert page.evaluate("window.writes") == 0


def test_history_worker_reads_the_selected_document_and_its_tables(order_list, session):
    page, _, stop = order_list
    orders = session.read_history(PLATE, None, stop)
    assert [row.number for row in orders] == ["Т-002", "Т-001"]
    snapshot = session.read_history(PLATE, orders[0], stop)
    assert snapshot.document.number == "Т-002"
    assert snapshot.plate == PLATE and snapshot.mileage == 100095
    assert [row.name for row in snapshot.works] == ["Осмотр"]
    assert [row.name for row in snapshot.materials] == ["Расходник"]
    assert page.evaluate("window.opened") == ["Т-002"]
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("tab_time", ["00:00:00", "00:00:01"])
def test_select_midnight_order_reconciles_native_title_with_selected_tab(order_list, session, tab_time):
    page, _, stop = order_list
    page.evaluate("""tabTime => {
        rowB[1] = '16.11.2026 0:00:00';
        const buildCard = showDocument;
        showDocument = () => {
            buildCard();
            const header = card.querySelector('h1');
            header.id = 'VW_page2headerTopLine_title';
            header.className = 'toplineBoxTitle';
            const prefix = 'Заказ-наряд Т-002 от 16.11.2026 ';
            header.title = prefix + '0:00:00';
            header.textContent = prefix + '00:00:00';
            const tab = document.createElement('div');
            tab.id = 'openedCell_cmd_11111111-2222-3333-4444-555555555555';
            tab.className = 'openedItem dots select';
            tab.title = prefix + tabTime;
            tab.textContent = prefix + tabTime;
            document.getElementById('openedCell_cont').append(tab);
        };
    }""", tab_time)
    order = session.read_history(PLATE, None, stop)[0]
    assert order.date == "16.11.2026 0:00:00"
    if tab_time == "00:00:00":
        snapshot = session.read_history(PLATE, order, stop)
        assert order.matches_snapshot(snapshot)
        assert snapshot.document.date == "16.11.2026 00:00:00"
        assert snapshot.source_identity_verified
    else:
        with pytest.raises(OneCReadError):
            session.read_history(PLATE, order, stop)
    assert page.evaluate("window.opened") == ["Т-002"]
    assert page.evaluate("window.writes") == 0


def test_native_paging_reads_overlapping_pages_and_opens_on_later_page(order_list, session):
    page, _, stop = order_list
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""() => {
        const head = grid.querySelector('.gridHead .gridLine');
        head.append(...line(['Причина обращения']).children);
        for (const row of new Set(dataPages.flat())) row.push('Шум ' + row[0] + ' Х'.repeat(500));
    }""")
    page.evaluate("addFilter('Сегодня')")
    orders = session.read_history(PLATE, None, stop)
    assert [row.number for row in orders] == ["Т-005", "Т-004", "Т-003", "Т-002", "Т-001"]
    assert orders[0].total == Decimal("1234.50")
    assert all(row.reason.startswith(f"Шум {row.number} ") and len(row.reason) == 512 for row in orders)
    snapshot = session.read_history(PLATE, replace(orders[3], reason="Из карточки"), stop)
    assert snapshot.document.number == "Т-002" and snapshot.plate == PLATE
    assert "Следующая страница" in page.evaluate("window.turns")
    assert page.evaluate("window.opened") == ["Т-002"]
    assert page.evaluate("window.closedFilters") == ["Сегодня"]
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("state", ["confirmed", "no_nav", "hidden_filter", "hidden_empty"])
def test_number_result_needs_a_rendered_unfiltered_empty_list(order_list, session, state):
    page, _, stop = order_list
    order = OrderCandidate("25122880011", "28.12.2025 09:11:12", PLATE)
    page.evaluate(NATIVE_PAGING)
    page.evaluate("""state => {
        if (state === 'no_nav') document.querySelector('[id^="vertButtonScroll_"]').remove();
        if (state === 'hidden_filter') {
            const group=document.createElement('div');
            group.id='form6_СписокСостояниеПросмотра';
            group.innerHTML='<span class="trainItem" hidden>Сегодня</span>';
            list.append(group);
        }
        input.onkeydown=e=>{
            if (e.key!=='Enter') return;
            document.querySelectorAll('.turn').forEach(t=>t.classList.add('disabled'));
            body.innerHTML='<div class="gridLine gridLineEmpty">Нет данных</div>';
            if (state === 'hidden_empty') body.firstChild.hidden=true;
        };
    }""", state)
    if state == "confirmed":
        assert session.verify_register_order(order, stop) is False
    else:
        with pytest.raises(OneCReadError):
            session.verify_register_order(order, stop)
    assert page.evaluate("window.opened") == []
