"""Exercise the official vehicle directory, its native output and targeted list helpers."""

import asyncio
import shutil
import sys
import threading
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from zakaz.one_c_fleet import _fleet_field, _wait_chunk, fleet_vehicles
from zakaz.one_c_list import _list_field
from zakaz.one_c_search import FleetVehicle, OrderCandidate, OrderChoices
from zakaz.one_c_worker import (
    FleetReadEvidence,
    FleetSessionUnavailable,
    OneCReadError,
    OneCReadWorker,
    OrderVehicleReadError,
    _BrowserSession,
    _load_helpers,
)

HTML = r"""<!doctype html><html><head><meta charset="utf-8">
<style>.gridBox,.turn {display:inline-block;width:90px;min-height:10px}.gridLine{font-size:0}.gridBox,.gridLineEmpty{font-size:14px}</style></head><body>
<main id="mainSurface" class="fullSize IWeb">
<div id="themesCellLimiter"><div class="themeBox"><button class="themeBoxName" id="theme">Автопарк</button></div></div>
<div class="functionItem" hidden><button class="functionItemBox">Автомобили</button></div>
<div id="openedCell_cont"><button class="openedItem dots" id="openedCell_cmd_orders">Заказ-наряд</button></div>
<section id="orders"><h1>Заказ-наряд</h1>
<input type="text" id="form7_ФормаКоманднаяПанельСписокСтрокаПоиска_i0">
<div class="grid" id="form7_Список"><div class="gridContent"><div class="gridHead"><div class="gridLine">
<span class="gridBox">Номер</span><span class="gridBox">Дата</span><span class="gridBox">Гос. номер</span>
</div></div><div class="gridBody" style="min-height:12px"></div></div></div></section>
<section id="fleet" hidden><div class="toplineBoxTitle" title="Автомобили">Автомобили</div>
<input type="text" id="form6_ФормаКоманднаяПанельСписокСтрокаПоиска_i0">
<button id="form6_allActionsФормаКоманднаяПанель" class="press pressCommand pressMore" onclick="showExportMenu(this)">Ещё</button>
<div id="form6_СписокСостояниеПросмотра"></div>
<div><div class="grid" id="form6_Список"><div class="gridContent">
<div class="gridHead"><div class="gridLine"><span class="gridBox">Гос номер</span><span class="gridBox">Модель</span>
<span class="gridBox">СТС</span><span class="gridBox">Код</span></div></div><div class="gridBody"></div>
</div></div><div id="vertButtonScroll_form6_Список">
<button class="turn" title="В начало">⏮</button><button class="turn" title="Следующая страница">⏭</button>
<button class="turn" title="В конец">Конец</button>
</div></div><div class="grid" id="form6_ДругаяТаблица">Дополнительная таблица автомобиля</div></section>
</main>
<script>
const theme=document.querySelector('#theme'), link=document.querySelector('.functionItemBox');
theme.onclick=()=>{link.parentElement.hidden=!link.parentElement.hidden};
const fleetTabId='openedCell_cmd_00000000-0000-0000-0000-000000000006';
function showFleet() {
    let bar=document.getElementById('openedCell_cont');
    if (!bar) {
        bar=document.createElement('div'); bar.id='openedCell_cont';
        document.getElementById('mainSurface').append(bar);
    }
    bar.hidden=false;
    let tab=document.getElementById(fleetTabId);
    if (!tab) {
        tab=document.createElement('button'); tab.id=fleetTabId; tab.className='openedItem dots';
        tab.title='Автомобили'; tab.innerHTML='<span class="openedItemTitle">Автомобили</span>';
        bar.append(tab); tab.onclick=showFleet;
    }
    for (const other of document.querySelectorAll('.openedItem')) other.classList.toggle('select', other===tab);
    orders.hidden=true; fleet.hidden=false;
    if (link.parentElement) link.parentElement.hidden=true;
}
link.onclick=showFleet;
document.querySelector('#openedCell_cmd_orders').onclick=()=>{
    document.getElementById(fleetTabId)?.classList.remove('select');fleet.hidden=true;orders.hidden=false;
};
const body=document.querySelector('#form6_Список .gridBody'), turns=[...document.querySelectorAll('.turn')];
window.pages=[
  [['X123AB00','Первая','unused','00001'],['','Вторая','unused','00002']],
  [['','Вторая','unused','00002'],['2019','Третья','unused','00003'],['X123AB00','Четвёртая','unused','00004']]
];
let current=0;
function render(i) {
  current=i; body.replaceChildren();
  for(const values of window.pages[i]){
    const row=document.createElement('div'); row.className='gridLine';
    for(const value of values) { const cell=document.createElement('span'); cell.className='gridBox';
      cell.textContent=value; row.append(cell) }
    body.append(row);
  }
  if(!window.pages[i].length){
    const empty=document.createElement('div'); empty.className='gridLine gridLineEmpty'; empty.textContent='Нет данных'; body.append(empty);
  }
  turns[0].classList.toggle('disabled',i===0);
  turns[1].classList.toggle('disabled',i===window.pages.length-1);
  turns[2].classList.toggle('disabled',i===window.pages.length-1);
}
window.nav=[];
turns[0].onclick=()=>{nav.push('first');render(0)};
turns[1].onclick=()=>{nav.push('next');render(current+1)};
turns[2].onclick=()=>{nav.push('last');render(pages.length-1)};
window.outputActions = [];
function showExportMenu(button) {
    outputActions.push('more');
    const prefix = button.id.split('_')[0];
    fleet.insertAdjacentHTML('beforeend', '<div id="' + button.id + '_submenu"><div id="' + prefix
        + '_popup_ФормаВывестиСписок" class="submenuBlock"><button class="submenuName" onclick="showExport(this)">'
        + 'Вывести список...</button></div></div>');
}
function showExport(item) {
    item.closest('[id$="_submenu"]')?.remove();
    outputActions.push('command');
    const selection = window.outputFault === 'onlySelected' ? ' select' : '';
    document.getElementById('mainSurface').insertAdjacentHTML('beforeend',
        '<div id="modalSurface" class="surface surfaceBlack" style="min-height:1px"></div>'
        + '<div id="fixture-output" class="cloud panelsBorder panelsShade" style="position:fixed;top:3em;left:2em;background:white;z-index:10">'
        + '<div class="fullSize IWeb"><div class="frameTopline"><div class="toplineBox">Вывести список</div></div>'
        + '<div class="absolute"><div class="IWeb" id="form50_container">'
        + '<label id="form50_DocumentTypeElement"><input class="editInput" id="form50_DocumentTypeElement_i0" value="Табличный документ">'
        + '<div class="btn zoomI iDLB" id="form50_DocumentTypeElement_DLB" onclick="selectOutputFormat()">Формат</div></label>'
        + '<div class="press pressCommand" id="form50_CheckAll" onclick="outputActions.push(\'all\')">Все колонки</div>'
        + '<div class="checkbox zoomI' + selection + '" id="form50_OnlySelectedElement">Только выделенные</div>'
        + '<div class="press pressCommand pressDefault" id="form50_Ok" onclick="showOutput()">ОК</div>'
        + '<div class="press pressCommand" id="form50_Cancel" onclick="finishOutputDialog();outputActions.push(\'cancel\')">Отмена</div>'
        + '</div></div></div></div>');
}
function selectOutputFormat() {
    document.getElementById('fixture-output').insertAdjacentHTML('beforeend',
        '<div id="editDropDown"><ol class="eddList"><li listindex="0">'
        + '<span class="eddText" onclick="useTextFormat()">Текстовый документ</span></li></ol></div>');
}
function useTextFormat() {
    document.getElementById('editDropDown').remove();
    document.getElementById('form50_DocumentTypeElement_i0').value = 'Текстовый документ';
    outputActions.push('format');
}
function finishOutputDialog() {
    document.getElementById('fixture-output').remove();
    document.getElementById('modalSurface').remove();
}
function outputText() {
    if (window.nativeText !== undefined) return nativeText;
    const headings = [...fleet.querySelectorAll('.gridHead .gridBox')].map(e => e.innerText.trim());
    headings.push('VIN');
    const rows = new Map();
    for (const row of pages.flat()) {
        const exported = [...row, ''];
        if (rows.has(row[3]) && JSON.stringify(rows.get(row[3])) !== JSON.stringify(exported)) {
            return [headings, rows.get(row[3]), exported].map(line => line.join('\t')).join('\n');
        }
        rows.set(row[3], exported);
    }
    const total = [...headings].fill('');
    total[0] = String(window.outputFault === 'badTotal' ? rows.size + 1 : rows.size);
    const result = [headings, ...rows.values(), total];
    if (window.outputFault === 'missingFirst') result.splice(1, 1);
    return result.map(line => line.join('\t')).join('\n');
}
function showOutput() {
    outputActions.push('ok');
    const value = outputText();
    finishOutputDialog();
    if (window.outputFault === 'pending') {
        cancelRead();
        return;
    }
    fleet.hidden = true;
    const caller = document.getElementById(fleetTabId);
    caller.classList.remove('select');
    const tab = document.createElement('div');
    tab.id = 'openedCell_cmd_00000000-0000-0000-0000-000000000051';
    tab.className = 'openedItem dots select';
    tab.title = 'Текстовый документ';
    tab.innerHTML = '<span class="openedItemTitle">Текстовый документ</span><button class="ico iHoverRound openedClose" title="Закрыть"></button>';
    openedCell_cont.append(tab);
    document.getElementById('mainSurface').insertAdjacentHTML('beforeend',
        '<section id="page21"><div class="toplineBoxTitle" id="VW_page21headerTopLine_title" title="Текстовый документ">'
        + 'Текстовый документ</div><textarea class="textDoc" id="form51_TextDocument"></textarea></section>');
    const report = document.getElementById('page21');
    const text = report.querySelector('textarea');
    text.value = window.partialOutput ?? value;
    if (window.partialOutput !== undefined) setTimeout(() => { text.value = value; }, 300);
    tab.querySelector('.openedClose').onclick = () => {
        outputActions.push('close');
        tab.remove();
        report.remove();
        window.beforeReportReturn?.();
        showFleet();
    };
    if (window.outputFault === 'cancel') cancelRead();
}
render(0);
</script></body></html>"""


@pytest.fixture(autouse=True)
def export_timeout(monkeypatch):
    from zakaz import contract_check_browser

    monkeypatch.setattr(contract_check_browser, "_REPORT_SECONDS", 8)
    monkeypatch.setattr(contract_check_browser, "_JOURNAL_SETTLE_SECONDS", 0.45)


@pytest.fixture
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    _, launcher = _load_helpers(Path(__file__).resolve().parents[1] / "tools/windows_1c")
    executable = launcher.find_chrome() if sys.platform == "win32" else shutil.which("chromium")
    if not executable:
        pytest.skip("Needs installed Chrome or Chromium")
    with playwright.sync_playwright() as driver:
        chrome = driver.chromium.launch(executable_path=str(executable), headless=True, chromium_sandbox=True)
        try:
            yield chrome, launcher
        finally:
            chrome.close()


@pytest.fixture
def directory(browser):
    chrome, launcher = browser
    context = chrome.new_context(service_workers="block")
    context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
                  if route.request.url == launcher.ONE_C_URL else route.abort())
    try:
        page = context.new_page()
        page.goto(launcher.ONE_C_URL)
        yield page, launcher, threading.Event()
    finally:
        context.close()


@pytest.mark.parametrize(("base", "label"), [
    ("Beta", "Не загружать штрафы"),
    ("Gamma", "Не выгружать штрафы"),
])
@pytest.mark.chrome
def test_auxiliary_catalogue_reads_only_selected_base_without_native_input(browser, monkeypatch, base, label):
    from playwright.sync_api import ElementHandle, Locator

    chrome, launcher = browser
    with chrome.new_context(service_workers="block") as context:
        origin = urlsplit(launcher.ONE_C_URL)
        urls = {name: f"{origin.scheme}://{origin.netloc}/{name}/ru/" for name in ("Alpha", "Beta", "Gamma")}
        context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
                      if route.request.url in urls.values() else route.abort())
        tabs = {name: context.new_page() for name in urls}
        for name, tab in tabs.items():
            tab.goto(urls[name])
            _current_fleet_fixture(tab, label=label)
        target = tabs[base]
        tabs["Alpha"].bring_to_front()

        def unexpected(*args, **kwargs):
            pytest.fail("Background fleet reading used native mouse input")

        monkeypatch.setattr(Locator, "click", unexpected)
        monkeypatch.setattr(ElementHandle, "click", unexpected)
        session = _BrowserSession.__new__(_BrowserSession)
        session.context = context
        session.launcher = launcher
        session._use_native_contract_pager = False
        rows = session.current_fleet_vehicles(threading.Event(), base=base)

        assert [row.code for row in rows] == ["9 003", "9059"]
        assert target.locator('input[id$="Значение_i0"]').input_value() == "Нет"
        assert target.locator('button.check.select').count() == 1
        for name in urls.keys() - {base}:
            assert tabs[name].locator('input[id$="Значение_i0"]').input_value() == "Да"
            assert tabs[name].locator('button.check.select').count() == 0
        target.evaluate("""() => {
            const modal = document.createElement('div');
            modal.id = 'modalSurface';
            modal.style = 'position:fixed;inset:0;z-index:1999;background:white';
            document.body.append(modal);
        }""")
        with pytest.raises(OneCReadError, match="открыто окно"):
            session.current_fleet_vehicles(threading.Event(), base=base)


@pytest.fixture
def background_directory(browser, tmp_path):
    """Intercept all requests and require a full pointer gesture in the target tab."""
    chrome, launcher = browser
    with chrome.new_context(service_workers="block") as context:
        origin = urlsplit(launcher.ONE_C_URL)
        urls = {name: f"{origin.scheme}://{origin.netloc}/{name}/ru/" for name in ("Alpha", "Beta", "Gamma")}
        context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
                      if route.request.url in urls.values() else route.abort())
        tabs = {name: context.new_page() for name in urls}
        for name, tab in tabs.items():
            tab.goto(urls[name])
            _current_fleet_fixture(tab)
            tab.evaluate("""() => {
                fleet.querySelector('input[id$="Значение_i0"]').value = 'Нет';
                fleet.querySelector('button.check').click();
                window.actions = [];
                window.showPage = render;
                window.advance = i => setTimeout(() => render(i), 250);
                for (const [i, turn] of turns.slice(0, 2).entries()) {
                    turn.onclick = null;
                    for (const type of ['pointerdown','mousedown','pointerup','mouseup','click']) {
                        turn.addEventListener(type, event => {
                            actions.push([i, type, event.isTrusted]);
                            if (type === 'pointerdown') turn.style.transform = 'translateY(3px)';
                            if (type === 'click' && actions.slice(-5).map(a => a[1]).join() ===
                                'pointerdown,mousedown,pointerup,mouseup,click') advance(i ? current+1 : 0);
                        });
                    }
                }
                render(1);
            }""")
        tabs["Alpha"].bring_to_front()
        session = _BrowserSession(tmp_path / "profile", tmp_path, launcher.ONE_C_URL)
        session.context = context
        session.launcher = launcher
        yield session, tabs, threading.Event()


def _navigation_fixture(page, origin, fault=""):
    _current_fleet_fixture(page)
    page.evaluate("""({origin, fault}) => {
        const initialFleet = document.getElementById(fleetTabId);
        fleet.querySelector('input[id$="Значение_i0"]').value = 'Нет';
        fleet.querySelector('button.check').click();
        window.pages = [window.pages[0]]; render(0);
        window.navigationActions = [];
        const select = tab => {
            for (const other of document.querySelectorAll('.openedItem')) other.classList.toggle('select', other===tab);
        };
        const original = document.querySelector('#openedCell_cmd_orders');
        original.id = 'openedCell_cmd_00000000-0000-0000-0000-000000000007';
        const originLabel = origin === 'orders' ? 'Заказ-наряд' : 'Договоры';
        original.title = originLabel;
        original.innerHTML = '<span class="openedItemTitle">' + originLabel + '</span>';
        const heading = orders.querySelector('h1');
        heading.className = 'toplineBoxTitle'; heading.title = heading.innerText = originLabel;
        const showOriginal = () => {
            select(original); fleet.hidden = true; orders.hidden = origin === 'home';
        };
        if (origin === 'home') {
            original.className = 'openedItem openedHome'; original.id = 'openedCell_cmd_HOME';
            original.innerHTML = '<span class="openedHomeTitle">Начальная страница</span>';
            openedCell_cont.before(original);
        }
        original.onclick = () => {
            navigationActions.push('restore');
            if (fault !== 'refused restore') showOriginal();
        };
        initialFleet.onclick = () => { navigationActions.push('existing'); showFleet(); };
        theme.onclick = () => {
            navigationActions.push('theme');
            if (fault === 'delayed open') setTimeout(() => { link.parentElement.hidden = false; }, 160);
            else link.parentElement.hidden = false;
            if (fault === 'modal after menu') showModal();
        };
        link.onclick = () => {
            navigationActions.push('menu');
            if (fault === 'delayed open') setTimeout(showFleet, 160);
            else if (fault !== 'unconfirmed') showFleet();
        };
        const showModal = () => {
            const modal = document.createElement('div'); modal.id = 'modalSurface';
            modal.style = 'position:fixed;inset:0;z-index:1999;background:white';
            document.body.append(modal);
        };
        if (origin !== 'fleet') showOriginal();
        if (!['existing','fleet'].includes(origin)) initialFleet.remove();
        if (['direct theme', 'absent bar'].includes(fault)) {
            const box = theme.parentElement;
            box.id = 'themesCell_theme_2'; box.textContent = 'Автопарк';
            box.onclick = theme.onclick;
            if (fault === 'direct theme') openedCell_cont.hidden = true;
            else openedCell_cont.remove();
        }
        if (fault === 'press handles') {
            for (const control of [theme, link, original]) {
                control.onmousedown = control.onclick;
                control.onclick = () => navigationActions.push('duplicate click');
                control.onmouseup = () => navigationActions.push('duplicate release');
            }
        }
        if (fault === 'menu already open') link.parentElement.hidden = false;
        if (fault === 'modal') showModal();
        if (fault === 'card') {
            original.title = heading.title = original.innerText = heading.innerText = 'Автомобиль';
            const editor = document.createElement('input'); editor.id = 'form9_Номер_i0';
            orders.append(editor);
        }
        if (fault === 'duplicate command') link.after(link.cloneNode(true));
        if (fault === 'operator after press') {
            theme.onpointerdown = () => {
                navigationActions.push('press');
                select(initialFleet);
            };
        }
    }""", {"origin": origin, "fault": fault})


@pytest.mark.parametrize(("base", "origin", "fault", "actions", "active"), [
    ("Beta", "home", "", ["theme", "menu", "restore"], "Начальная страница"),
    ("Gamma", "journal", "", ["theme", "menu", "restore"], "Договоры"),
    ("Beta", "orders", "", ["theme", "menu", "restore"], "Заказ-наряд"),
    ("Gamma", "home", "delayed open", ["theme", "menu", "restore"], "Начальная страница"),
    ("Beta", "home", "direct theme", ["theme", "menu", "restore"], "Начальная страница"),
    ("Gamma", "home", "absent bar", ["theme", "menu", "restore"], "Начальная страница"),
    ("Beta", "home", "press handles", ["theme", "menu", "restore"], "Начальная страница"),
    ("Beta", "home", "menu already open", ["menu", "restore"], "Начальная страница"),
    ("Gamma", "existing", "", ["existing", "restore"], "Договоры"),
    ("Beta", "fleet", "", [], "Автомобили"),
])
@pytest.mark.chrome
def test_background_fleet_opens_own_view_and_returns_to_safe_form(background_directory, monkeypatch,
                                                            base, origin, fault, actions, active):
    from playwright.sync_api import ElementHandle, Locator, Page

    session, tabs, stop = background_directory
    target = tabs[base]
    target.reload()
    _navigation_fixture(target, origin, fault)

    def unexpected(*args, **kwargs):
        pytest.fail("Background fleet navigation used browser input or activated another browser tab")

    monkeypatch.setattr(Locator, "click", unexpected)
    monkeypatch.setattr(ElementHandle, "click", unexpected)
    monkeypatch.setattr(Page, "bring_to_front", unexpected)
    before = len(session.context.pages)

    rows = session.current_fleet_vehicles(stop, base=base)

    assert [row.code for row in rows] == ["9 003"]
    assert target.evaluate("navigationActions") == actions
    assert target.locator(".openedItem.select").inner_text() == active
    assert target.locator('.openedItem[title="Автомобили"]').count() == 1
    assert len(session.context.pages) == before
    assert tabs["Alpha"].evaluate("actions") == []


@pytest.mark.chrome
def test_loading_auxiliary_tab_does_not_navigate_until_same_workspace_is_ready(background_directory):
    session, tabs, stop = background_directory
    target = tabs["Beta"]
    target.reload()
    _navigation_fixture(target, "home")
    target.locator("#themesCellLimiter").evaluate("el => el.style.display = 'none'")
    with pytest.raises(FleetSessionUnavailable) as failure:
        session.current_fleet_vehicles(stop, base="Beta")
    assert failure.value.reason == "workspace_loading"
    assert failure.value.loading_tab() is target
    assert target.evaluate("navigationActions") == []
    target.locator("#themesCellLimiter").evaluate("el => el.style.removeProperty('display')")
    evidence = FleetReadEvidence(expected_tab=failure.value.loading_tab)
    rows = session.current_fleet_vehicles(stop, base="Beta", evidence=evidence)
    assert [row.code for row in rows] == ["9 003"]
    assert target.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert tabs["Alpha"].evaluate("actions") == []
    assert tabs["Gamma"].evaluate("actions") == []


@pytest.mark.parametrize(("fault", "actions"), [
    ("card", []),
    ("modal", []),
    ("modal after menu", ["theme"]),
    ("duplicate command", ["theme"]),
    ("operator after press", ["press"]),
    ("unconfirmed", ["theme", "menu"]),
])
@pytest.mark.chrome
def test_background_fleet_leaves_ambiguous_or_interrupted_navigation_alone(background_directory, monkeypatch,
                                                                      fault, actions):
    from zakaz import one_c_fleet

    session, tabs, stop = background_directory
    target = tabs["Beta"]
    target.reload()
    _navigation_fixture(target, "journal", fault)
    monkeypatch.setattr(one_c_fleet, "_NAVIGATION_SECONDS", 0.3)

    with pytest.raises(OneCReadError, match="сесси|Сеанс|безопасно"):
        session.current_fleet_vehicles(stop, base="Beta")

    assert target.evaluate("navigationActions") == actions
    assert target.locator('.openedItem[title="Автомобили"]').count() == 0


@pytest.mark.chrome
def test_background_fleet_stops_for_trusted_operator_input_before_return(background_directory, monkeypatch):
    from zakaz import one_c_fleet

    session, tabs, stop = background_directory
    target = tabs["Gamma"]
    target.reload()
    _navigation_fixture(target, "journal")
    read = one_c_fleet._read_fleet

    def read_then_intervene(*args, **kwargs):
        result = read(*args, **kwargs)
        target.keyboard.press("Escape")
        return result

    monkeypatch.setattr(one_c_fleet, "_read_fleet", read_then_intervene)

    with pytest.raises(OneCReadError, match="изменилась во время фонового чтения"):
        session.current_fleet_vehicles(stop, base="Gamma")

    assert target.evaluate("navigationActions") == ["theme", "menu"]
    assert target.locator(".openedItem.select").inner_text() == "Автомобили"


@pytest.mark.chrome
def test_background_fleet_never_retries_unconfirmed_return(background_directory, monkeypatch):
    from zakaz import one_c_fleet

    session, tabs, stop = background_directory
    target = tabs["Beta"]
    target.reload()
    _navigation_fixture(target, "journal", "refused restore")
    monkeypatch.setattr(one_c_fleet, "_NAVIGATION_SECONDS", 0.4)

    with pytest.raises(OneCReadError, match="не удалось подтвердить возврат|Не удалось подтвердить возврат"):
        session.current_fleet_vehicles(stop, base="Beta")

    assert target.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert target.locator(".openedItem.select").inner_text() == "Автомобили"


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
@pytest.mark.chrome
def test_background_fleet_direct_text_does_not_turn_the_verified_grid(background_directory, base, monkeypatch):
    from playwright.sync_api import ElementHandle, Locator, Page

    session, tabs, stop = background_directory

    def unexpected(*args, **kwargs):
        pytest.fail("Used native input or activated another tab")

    monkeypatch.setattr(Locator, "click", unexpected)
    monkeypatch.setattr(ElementHandle, "click", unexpected)
    monkeypatch.setattr(Page, "bring_to_front", unexpected)
    monkeypatch.setattr(session, "_native_contract_turn", unexpected)
    rows = session.current_fleet_vehicles(stop, base=base)
    assert [row.code for row in rows] == ["9 003", "9059"]
    assert tabs[base].evaluate("outputActions") == ["more", "command", "format", "all", "ok", "close"]
    assert all(tab.evaluate("actions") == [] for tab in tabs.values())
    assert all(tab.evaluate("outputActions") == [] for key, tab in tabs.items() if key != base)
    assert all(tab.evaluate("current") == 1 for tab in tabs.values())


def _fleet_menu_without_output(page, *, fault=""):
    """Same command IDs as the three vehicle forms, without any real 1C data."""
    page.evaluate("""fault => {
        window.showExportMenu = button => {
            const id = button.id + '_submenu';
            const open = document.getElementById(id);
            if (open) {
                outputActions.push('dismiss');
                if (fault !== 'stuck') {
                    open.remove();
                    button.classList.remove('pressChecked');
                }
                return;
            }
            outputActions.push('more');
            button.classList.add('pressChecked');
            const menu = document.createElement('div');
            menu.id = id;
            menu.className = 'cloud panelsBorder panelsShadow jumpsV zoom100';
            const frame = document.createElement('div');
            frame.className = 'frameSubmenu';
            menu.append(frame);
            const sections = [
                ['Изменить','Обновить','ПоискПоТекущемуЗначению','Найти','ОтменитьПоиск','ПолучитьНавигационнуюСсылку'],
                ['НастройкаСписка','ЗагрузитьНастройкиДинамическогоСписка',
                 'СохранитьНастройкиДинамическогоСписка','СтандартныеНастройкиДинамическогоСписка'],
                ['КарточкаТС_all_sub','ИзменитьСтатусАктивности','УдалитьВыделенные','СоздатьОбновитьВАгрегаторе',
                 'ЗагрузитьДанныеФГИСТакси','РегистрСведенийПробегиТСПробегиТС','ОплатитьЗадолженностьЦКАД',
                 'ОплатитьЗадолженностьВТК','ОплатитьЗадолженностьМ7М5','ОплатитьЗадолженностьСМХ',
                 'КоманднаяПанельСписокУправлениеПоиском_all_sub','ИзменитьФорму','Справка'],
            ];
            if (fault === 'partial') sections[2].pop();
            if (fault === 'missing-middle') sections[1].splice(1,1);
            if (fault === 'repeated') sections[2][4] = sections[2][5];
            if (fault === 'renamed') sections[2][1] = 'ДругаяКоманда';
            for (const commands of sections) {
                const section = document.createElement('div');
                section.className = 'submenu';
                frame.append(section);
                for (const command of commands) {
                    const item = document.createElement('div');
                    item.className = 'submenuBlock';
                    item.id = 'form6_' + (command.endsWith('_all_sub') ? '' : 'popup_') + 'Форма' + command;
                    item.innerHTML = '<button class="submenuName">' + command + '</button>';
                    item.onclick = () => outputActions.push('unexpected');
                    section.append(item);
                }
            }
            const last = frame.lastChild;
            if (fault === 'foreign-group') last.firstChild.id = 'form7_ФормаКарточкаТС_all_sub';
            if (fault === 'foreign') last.lastChild.id = 'form7_popup_ФормаСправка';
            if (fault === 'unknown-output') last.lastChild.firstChild.innerText = 'Вывести список...';
            if (['hidden-output', 'hidden-title', 'hidden-aria-label', 'decoration'].includes(fault)) {
                const child = document.createElement('div');
                child.hidden = true;
                child.className = 'submenuBlock';
                child.id = fault === 'hidden-output' ? 'form6_popup_ФормаВывестиСписок' : '';
                if (fault === 'hidden-title' || fault === 'hidden-aria-label') {
                    child.id = 'form6_ФормаПечатьПеречня';
                    const control = document.createElement('button');
                    control.setAttribute(fault === 'hidden-title' ? 'title' : 'aria-label', 'Вывести список…');
                    child.append(control);
                }
                last.firstChild.append(child);
            }
            if (fault === 'busy') frame.setAttribute('aria-busy', 'true');
            if (fault === 'unchecked') button.classList.remove('pressChecked');
            if (fault === 'no-id') last.lastChild.removeAttribute('id');
            const arrow = document.createElement('div');
            arrow.className = 'jump jumpFwrd';
            menu.append(arrow);
            fleet.append(menu);
        };
    }""", fault)


@pytest.mark.chrome
def test_missing_fleet_export_is_not_an_export_timeout(directory):
    page, launcher, stop = directory
    _fleet_menu_without_output(page)
    with pytest.raises(OneCReadError, match="нет команды «Вывести список»"):
        fleet_vehicles(page, launcher, stop)
    assert page.evaluate("outputActions") == ["more", "dismiss"]
    assert page.evaluate("nav") == []


@pytest.mark.parametrize("mode", ["no-more", "late", "normal"])
@pytest.mark.chrome
def test_current_directory_direct_toolbar_output_without_paging(background_directory, mode):
    session, tabs, stop = background_directory
    page = tabs["Alpha"]
    _fleet_menu_without_output(page)
    page.evaluate("""mode => {
        const command = document.createElement('button');
        command.id = 'form6_ФормаВывестиСписок';
        command.className = 'press pressCommand';
        command.innerText = 'Вывести список...';
        command.onclick = () => showExport(command);
        const more = fleet.querySelector('.pressMore');
        if (mode === 'no-more') more.remove();
        if (mode === 'late') {
            more.addEventListener('click', () => {
                if (!more.classList.contains('pressChecked')) fleet.prepend(command);
            });
        } else fleet.prepend(command);
    }""", mode)
    rows = session.current_fleet_vehicles(stop)
    assert [row.code for row in rows] == ["9 003", "9059"]
    before = ["more", "dismiss"] if mode == "late" else []
    assert page.evaluate("outputActions") == [*before, "command", "format", "all", "ok", "close"]
    assert page.evaluate("actions") == []


@pytest.mark.parametrize("fault", [
    "partial", "foreign", "foreign-group", "unknown-output", "stuck", "preexisting", "renamed",
    "missing-middle", "repeated", "hidden-output", "hidden-title", "hidden-aria-label",
    "busy", "unchecked", "no-id", "unexpected-check",
])
@pytest.mark.chrome
def test_inconclusive_menu_does_not_authorize_paging(background_directory, fault, monkeypatch, caplog):
    from zakaz import contract_check_browser

    session, tabs, stop = background_directory
    page = tabs["Gamma"]
    _paged_current_fixture(page, menu_fault=fault)
    if fault == "preexisting":
        page.evaluate("fleet.querySelector('.pressMore').click()")
    monkeypatch.setattr(contract_check_browser, "_RESTORE_SECONDS", 0.3)
    monkeypatch.setattr(contract_check_browser, "_FORM_SECONDS", 1.2)
    if fault == "unexpected-check":
        monkeypatch.setattr(contract_check_browser, "_FLEET_MENU", "() => 'synthetic-unapproved-value'")
    caplog.set_level("INFO", logger=contract_check_browser.__name__)
    with pytest.raises(OneCReadError):
        session.current_fleet_vehicles(stop, base="Gamma")
    if fault not in ("stuck", "preexisting"):
        prefix = "1C fleet menu not confirmed, check="
        checks = [record for record in caplog.records if record.getMessage().startswith(prefix)]
        assert len(checks) == 1 and checks[0].levelname == "INFO"
        if fault in ("unknown-output", "hidden-output", "hidden-title", "hidden-aria-label"):
            assert checks[0].getMessage() == f"{prefix}possible-output"
        if fault == "unexpected-check":
            assert checks[0].getMessage() == f"{prefix}unknown"
        assert "form6_" not in caplog.text
        assert "synthetic-unapproved-value" not in caplog.text
    assert page.evaluate("actions") == []
    assert page.evaluate("outputActions") == (["more", "dismiss"] if fault == "stuck" else ["more"])


def _paged_current_fixture(page, *, menu_fault=""):
    _fleet_menu_without_output(page, fault=menu_fault)
    page.evaluate("""() => {
        fleet.querySelector('.gridHead .gridLine').insertAdjacentHTML(
            'beforeend', '<span class="gridBox">VIN</span>');
        const a = ['А111ВС00', 'First', '9999999999', '0001', 'XTA210990Y1234567'];
        const b = ['', 'Blank plate', '9999999998', '0002', ''];
        const c = ['А111ВС00', 'Other', '9999999997', '0003', 'XTA210990Y1234568'];
        const d = ['В222ВС00', 'Last', '9999999996', '0004', 'XTA210990Y1234569'];
        window.pages = [[a, b], [b, c], [c, d]];
        render(1);
    }""")


@pytest.mark.chrome
def test_confirmed_menu_ignores_nested_empty_decoration_not_a_command(background_directory):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    _paged_current_fixture(page, menu_fault="decoration")
    assert len(session.current_fleet_vehicles(stop, base="Beta")) == 4
    assert page.evaluate("outputActions") == ["more", "dismiss"]


@pytest.mark.parametrize("base", ["Alpha", "Beta", "Gamma"])
@pytest.mark.chrome
def test_current_directory_without_output_uses_one_verified_pass(background_directory, base, monkeypatch):
    from playwright.sync_api import ElementHandle, Locator, Page

    session, tabs, stop = background_directory
    page = tabs[base]
    _paged_current_fixture(page)

    def unexpected(*args, **kwargs):
        pytest.fail("The directory must not activate a window or use OS input")

    monkeypatch.setattr(Locator, "click", unexpected)
    monkeypatch.setattr(ElementHandle, "click", unexpected)
    monkeypatch.setattr(Page, "bring_to_front", unexpected)
    rows = session.current_fleet_vehicles(stop, base=base)
    assert [row.code for row in rows] == ["0001", "0002", "0003", "0004"]
    assert rows[0].registration == rows[2].registration
    assert rows[1].registration == rows[1].vin == ""
    assert rows[3].vin == "XTA210990Y1234569"
    assert page.evaluate("outputActions") == ["more", "dismiss"]
    assert page.evaluate("actions.filter(a => a[1] === 'click').map(a => a[0])") == [0, 1, 1]
    assert all(tab.evaluate("actions.length + outputActions.length") == 0
               for other, tab in tabs.items() if other != base)


@pytest.mark.parametrize(("base", "origin"), [("Alpha", "orders"), ("Beta", "home"), ("Gamma", "journal")])
@pytest.mark.chrome
def test_one_pass_restores_original_tab_and_never_opens_a_card(background_directory, base, origin):
    session, tabs, stop = background_directory
    page = tabs[base]
    page.reload()
    _navigation_fixture(page, origin)
    _paged_current_fixture(page)
    original = page.locator(".openedItem.select").get_attribute("id")
    rows = session.current_fleet_vehicles(stop, base=base)
    assert len(rows) == 4
    assert page.evaluate("nav") == ["first", "next", "next"]
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert page.locator(".openedItem.select").get_attribute("id") == original


@pytest.mark.parametrize("fault", ["gap", "duplicate", "changed", "cancel", "missing-vin", "filter"])
@pytest.mark.chrome
def test_one_pass_does_not_publish_or_retry_on_fault(background_directory, fault):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.expose_function("cancelRead", stop.set)
    _paged_current_fixture(page)
    page.evaluate("""fault => {
        render(0);
        window.advance = i => {
            if (fault === 'gap') pages[i].shift();
            if (fault === 'duplicate') pages[i][1] = [...pages[0][0]];
            if (fault === 'changed') pages[i][0] = ['','Changed','9999999998','0002',''];
            if (fault === 'cancel') { cancelRead(); return; }
            render(i);
            if (fault === 'missing-vin') body.lastChild.lastChild.style.visibility = 'hidden';
            if (fault === 'filter') fleet.querySelector('button.check').classList.remove('select');
        };
    }""", fault)
    with pytest.raises(OneCReadError):
        session.current_fleet_vehicles(stop, base="Beta")
    assert page.evaluate("outputActions") == ["more", "dismiss"]
    assert page.evaluate("actions.filter(a => a[1] === 'click').length") == 1


def _read_paging_path(session, base, page, cancelled):
    from zakaz.one_c_fleet import _background_fleet_field, _fleet_access, _verified_chunks
    from zakaz.one_c_worker import _FleetReadScope

    scope = _FleetReadScope(page, base, session.launcher.login_url)
    options = dict(current=True, background=True)
    with (_background_fleet_field(page, scope, cancelled) as field,
          _fleet_access(page, scope, field, cancelled, **options)):
        return tuple(row for _, rows in _verified_chunks(
            page, scope, field, cancelled, include_division=False, **options,
        ) for row in rows)


@pytest.mark.chrome
def test_background_paging_does_not_click_after_in_place_turn_on_mousedown(background_directory):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.evaluate("""() => {
        const [a, b] = pages[1];
        const c = ['А111ВС00', 'Test', '9999999999', '9060'];
        const d = ['В111ВС00', 'Test', '9999999998', '9061'];
        window.pages = [[a, b], [b, c], [c, d]];
        render(0);
        turns[1].onmousedown = () => {
            current++;
            turns[0].classList.remove('disabled');
            for (const turn of turns.slice(1)) turn.classList.toggle('disabled', current === 2);
            pages[current].forEach((row, i) => row.forEach((value, j) => {
                body.children[i].children[j].textContent = value;
            }));
        };
        window.advance = () => { window.duplicate = true; };
    }""")
    rows = _read_paging_path(session, "Beta", page, stop)
    assert [row.code for row in rows] == ["9 003", "9059", "9060", "9061"]
    assert not page.evaluate("window.duplicate")
    assert page.evaluate("actions.filter(a => a[1] === 'mousedown').length") == 2


@pytest.mark.parametrize("failure, message", [
    ("modal", "открыто окно"), ("filter", "Не загружать штрафы"), ("skip", "изменились или повторяются"),
    ("changed", "изменились или повторяются"), ("wrong-grid", "полный список"), ("overlay", "полный список"),
])
@pytest.mark.chrome
def test_background_paging_aborts_without_retry_or_partial_result(background_directory, failure, message):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.evaluate("""failure => {
        render(0);
        if (failure === 'overlay') {
            const blocker = document.createElement('div');
            blocker.style.cssText = 'position:fixed;inset:0;z-index:1000';
            document.body.append(blocker);
        }
        window.advance = i => {
            if (failure === 'skip') window.pages[1].shift();
            if (failure === 'changed') window.pages[1][0][2] = '9000000000';
            render(i);
            if (failure === 'filter') fleet.querySelector('button.check').classList.remove('select');
            if (failure === 'modal') {
                const modal = document.createElement('div');
                modal.id = 'modalSurface';
                modal.innerText = 'Диалог';
                document.body.append(modal);
            }
            if (failure === 'wrong-grid') {
                for (const el of fleet.querySelectorAll('[id]')) el.id = el.id.replace('form6_', 'form9_');
            }
        };
    }""", failure)
    with pytest.raises(OneCReadError, match=message):
        _read_paging_path(session, "Beta", page, stop)
    assert len(page.evaluate("actions")) == (0 if failure == "overlay" else 5)


@pytest.mark.parametrize("reason", ["cancel", "operator", "unconfirmed-end"])
@pytest.mark.chrome
def test_background_paging_does_not_click_filters_after_interruption(background_directory, reason):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.expose_function("cancelRead", stop.set)
    page.evaluate("""reason => {
        fleet.querySelector('button.check').click();
        fleet.querySelector('input[id$="Значение_i0"]').value = 'Да';
        render(0);
        window.advance = i => {
            window.clicksAfterTurn = 0;
            document.addEventListener('click', () => clicksAfterTurn++, true);
            if (reason === 'cancel') { cancelRead(); return; }
            render(i);
            if (reason === 'operator') fleet.querySelector('button.check').classList.remove('select');
            if (reason === 'unconfirmed-end') turns[2].classList.remove('disabled');
        };
    }""", reason)
    with pytest.raises(OneCReadError, match="отменено|Не загружать штрафы|переход между страницами"):
        _read_paging_path(session, "Beta", page, stop)
    assert page.evaluate("window.clicksAfterTurn") == 0
    assert len(page.evaluate("actions")) == 5
    assert page.locator('input[id$="Значение_i0"]').input_value() == "Нет"
    assert page.locator("button.check.select").count() == (0 if reason == "operator" else 1)


def _current_fleet_fixture(page, *, lag=0, label="Не загружать штрафы"):
    page.evaluate("""({lag, label}) => {
        showFleet();
        const base = 'form6_СписокПользовательскиеНастройкиЭлемент1';
        const toolbar = document.createElement('div');
        toolbar.innerHTML = '<label id="' + base + 'Использование#title_text">' + label + ':</label>'
            + '<button id="' + base + 'Использование" class="check">☑</button>'
            + '<input id="' + base + 'Значение_i0" readonly value="Да">'
            + '<button id="' + base + 'Значение_DLB">▼</button>';
        fleet.prepend(toolbar);
        const check = document.getElementById(base + 'Использование');
        const value = document.getElementById(base + 'Значение_i0');
        const full = [[
            ['Р507АТ000','Volkswagen Polo','9000000101','901'],
            ['Р507АТ000','Volkswagen Polo','9000000102','9 003'],
        ], [
            ['Р507АТ000','Volkswagen Polo','9000000102','9 003'],
            ['Р507АТ000','Volkswagen Polo','9000000103','9 002'],
        ]];
        function populate() {
            if (check.classList.contains('select')) {
                window.pages = value.value === 'Нет'
                    ? [[full[0][1]], [full[0][1], ['А510ХС000','BELGEE X50','9000000501','9059']]]
                    : [[full[0][0], full[1][1]]];
            } else {
                window.pages = full;
            }
            render(0);
        }
        check.onclick = () => {
            check.classList.toggle('select');
            if (lag) setTimeout(populate, lag);
            else populate();
        };
        document.getElementById(base + 'Значение_DLB').onclick = () => {
            const menu = document.createElement('div');
            menu.id = 'editDropDown';
            menu.innerHTML = '<ol class="eddList"><li listindex="0"><button class="eddText">Да</button></li>'
                + '<li listindex="1"><button class="eddText">Нет</button></li></ol>';
            fleet.append(menu);
            menu.querySelectorAll('button').forEach(button => button.onclick = () => {
                value.value = button.innerText;
                menu.remove();
                populate();
            });
        };
        populate();
    }""", {"lag": lag, "label": label})


@pytest.mark.parametrize("lag", [0, 700])
@pytest.mark.parametrize("label", ["Не загружать штрафы", "Не выгружать штрафы"])
@pytest.mark.chrome
def test_current_and_historical_directory_use_separate_filters(directory, lag, label):
    page, launcher, stop = directory
    _current_fleet_fixture(page, lag=lag, label=label)
    registration = "Р507АТ000"
    check = page.locator('button.check')
    value = page.locator('input[id$="Значение_i0"]')
    assert check.get_attribute('class') == "check"
    assert value.input_value() == "Да"
    assert [row for row in fleet_vehicles(page, launcher, stop, current=True) if row.registration == registration] == [
        FleetVehicle("9 003", registration, "Volkswagen Polo", "9000000102", ""),
    ]
    assert check.get_attribute('class') == "check select"
    assert value.input_value() == "Нет"
    assert [row.code for row in fleet_vehicles(page, launcher, stop) if row.registration == registration] == [
        "901", "9 003", "9 002",
    ]
    assert check.get_attribute('class') == "check select"
    assert value.input_value() == "Нет"
    assert [row.code for row in fleet_vehicles(page, launcher, stop, current=True)
            if row.registration == registration] == ["9 003"]


@pytest.mark.parametrize("initially_active", [False, True])
@pytest.mark.chrome
def test_alpha_filter_uses_native_checkbox_class(directory, initially_active):
    page, launcher, stop = directory
    _current_fleet_fixture(page)
    page.evaluate("""initiallyActive => {
        const old = 'form6_СписокПользовательскиеНастройкиЭлемент1';
        const base = 'form1_КомпоновщикНастроекПользовательскиеНастройкиЭлемент0';
        const check = document.getElementById(old + 'Использование');
        const input = document.getElementById(old + 'Значение_i0');
        input.value = 'Нет';
        if (initiallyActive) check.click();
        check.classList.replace('check', 'checkbox');
        check.classList.add('zoomI');
        input.className = 'editInput';
        for (const element of fleet.querySelectorAll('[id]')) {
            element.id = element.id.replace(old, base).replace('form6_', 'form1_');
        }
    }""", initially_active)

    rows = fleet_vehicles(page, launcher, stop, current=True)

    assert [row for row in rows if row.registration == "Р507АТ000"] == [
        FleetVehicle("9 003", "Р507АТ000", "Volkswagen Polo", "9000000102", ""),
    ]
    assert page.locator(".checkbox.zoomI.select").count() == 1
    assert page.locator(".editInput").input_value() == "Нет"


@pytest.mark.parametrize("bad_state", [
    "missing", "foreign-search", "lost-on-return", "incomplete-output",
    "unknown-checkbox", "duplicate-checkbox", "duplicate-caption", "unknown-value",
])
@pytest.mark.chrome
def test_current_directory_rejects_unconfirmed_filter_instead_of_returning_partial_rows(directory, bad_state):
    page, launcher, stop = directory
    _current_fleet_fixture(page)
    page.evaluate("""kind => {
        const input = document.getElementById('form6_СписокПользовательскиеНастройкиЭлемент1Значение_i0');
        const check = document.querySelector('button.check');
        switch (kind) {
            case 'missing':
                input.remove();
                break;
            case 'unknown-checkbox':
                check.className = 'unknown zoomI select';
                input.value = 'Нет';
                break;
            case 'duplicate-checkbox':
                check.after(check.cloneNode(true));
                break;
            case 'duplicate-caption': {
                const toolbar = check.parentElement;
                const duplicate = toolbar.cloneNode(true);
                for (const element of duplicate.querySelectorAll('[id]')) {
                    element.id = element.id.replace('Элемент1', 'Элемент2');
                }
                duplicate.querySelector('label').innerText = 'Не выгружать штрафы:';
                toolbar.after(duplicate);
                break;
            }
            case 'unknown-value':
                check.className = 'checkbox zoomI select';
                input.value = 'Неизвестно';
                break;
            case 'foreign-search':
                document.querySelector('#form6_СписокСостояниеПросмотра').innerHTML = '<span class="trainItem">Х</span>';
                break;
            case 'lost-on-return':
                input.value = 'Нет';
                check.click();
                window.beforeReportReturn = () => check.classList.remove('select');
                break;
            case 'incomplete-output':
                input.value = 'Нет';
                check.click();
                window.pages.push([['С519УН000','BELGEE X50','9000000502','9057']]);
                window.outputFault = 'missingFirst';
        }
    }""", bad_state)
    with pytest.raises(OneCReadError, match="поиск|Не загружать штрафы|итоговое количество"):
        fleet_vehicles(page, launcher, stop, current=True)
    assert page.evaluate("nav") == []


@pytest.mark.parametrize("current", [True, False])
@pytest.mark.chrome
def test_failed_directory_read_restores_original_filter(directory, current):
    page, launcher, stop = directory
    _current_fleet_fixture(page)
    page.evaluate("""initiallyActive => {
        if (initiallyActive) {
            fleet.querySelector('input[id$="Значение_i0"]').value = 'Нет';
            fleet.querySelector('button.check').click();
        }
        window.outputFault = 'badTotal';
    }""", not current)

    with pytest.raises(OneCReadError, match="итоговое количество"):
        fleet_vehicles(page, launcher, stop, current=current)

    assert page.locator('button.check.select').count() == (0 if current else 1)
    assert page.locator('input[id$="Значение_i0"]').input_value() == ("Да" if current else "Нет")
    assert page.evaluate("nav") == []


@pytest.mark.chrome
def test_direct_directory_keeps_blank_foreign_and_reused_numbers_and_returns_to_orders(directory):
    page, launcher, stop = directory
    page.evaluate("render(1)")
    assert fleet_vehicles(page, launcher, stop) == (
        FleetVehicle("00001", "X123AB00", "Первая", "unused", ""), FleetVehicle("00002", "", "Вторая", "unused", ""),
        FleetVehicle("00003", "2019", "Третья", "unused", ""), FleetVehicle("00004", "X123AB00", "Четвёртая", "unused", ""),
    )
    assert page.evaluate("nav") == []
    assert _list_field(page, launcher, stop).get_attribute("id").startswith("form7_")


@pytest.mark.chrome
def test_colindex_binds_values_with_virtualized_or_reordered_columns(directory):
    page, launcher, stop = directory
    page.evaluate("""() => {
        window.pages=[window.pages[0]];render(0);
        const head=document.querySelector('#form6_Список .gridHead .gridLine');
        [...head.children].forEach((c,i)=>c.setAttribute('colindex',String(i)));
        for(let i=4;i<8;i++){
            const c=head.children[0].cloneNode();
            c.textContent='Доп. поле ' + i;
            c.setAttribute('colindex',String(i));
            head.append(c);
        }
        for(const row of body.children){
            [...row.children].forEach((c,i)=>c.setAttribute('colindex',String(i)));
            row.prepend(row.lastElementChild);row.children[3].remove();
        }
        window.nativeText = [[...[...head.children].map(c=>c.textContent),'VIN'],
            ...pages[0].map(row=>[...row,'','','','',''])].map(row=>row.join(String.fromCharCode(9))).join(String.fromCharCode(10));
    }""")
    assert fleet_vehicles(page, launcher, stop) == (
        FleetVehicle("00001", "X123AB00", "Первая", "unused", ""), FleetVehicle("00002", "", "Вторая", "unused", ""),
    )


@pytest.mark.chrome
def test_native_identity_columns_preserve_raw_vin_and_distinguish_blank_from_unavailable(directory):
    page, launcher, stop = directory
    page.evaluate("""() => {
        window.pages = [window.pages[0]];
        render(0);
        const head = document.querySelector('#form6_Список .gridHead .gridLine');
        const vin = head.firstElementChild.cloneNode();
        vin.textContent = 'VIN';
        head.append(vin);
        [...head.children].forEach((cell, index) => cell.setAttribute('colindex', index));
        for (const [i, row] of [...body.children].entries()) {
            [...row.children].forEach((cell, index) => cell.setAttribute('colindex', index));
            const value = vin.cloneNode();
            value.textContent = i ? '' : 'ZZZAC2NHХLK000509';
            const sts = row.children[2];
            if (i) sts.remove();
            else sts.textContent = '0012345678';
            row.prepend(value);
        }
        window.nativeText = [['Гос номер','Модель','СТС','Код','VIN'],
            ['X123AB00','Первая','0012345678','00001','ZZZAC2NHХLK000509'],
            ['','Вторая','','00002','']].map(row=>row.join(String.fromCharCode(9))).join(String.fromCharCode(10));
    }""")
    field = _fleet_field(page, launcher, stop)
    assert _wait_chunk(page, launcher, field, stop)["rows"] == [
        ["00001", "X123AB00", "Первая"], ["00002", "", "Вторая"],
    ]
    assert fleet_vehicles(page, launcher, stop) == (
        FleetVehicle("00001", "X123AB00", "Первая", "0012345678", "ZZZAC2NHХLK000509"),
        FleetVehicle("00002", "", "Вторая", "", ""),
    )
    page.evaluate("""() => {
        const head = document.querySelector('#form6_Список .gridHead .gridLine');
        const duplicate = head.lastElementChild.cloneNode(true);
        duplicate.setAttribute('colindex', '8');
        head.append(duplicate);
        const row = body.firstElementChild;
        const sts = row.querySelector('[colindex="2"]');
        row.append(sts.cloneNode(true));
    }""")
    with pytest.raises(OneCReadError, match="обязательные столбцы|выгружены не все видимые столбцы"):
        fleet_vehicles(page, launcher, stop)


@pytest.mark.parametrize("fault", [
    "document.querySelector('#form6_СписокСостояниеПросмотра').innerHTML='<span class=trainItem>Архив</span>'",
    "document.querySelector('#form6_ФормаКоманднаяПанельСписокСтрокаПоиска_i0').value='123'",
    "document.querySelector('#form6_Список .gridHead .gridBox').textContent='Неизвестно'",
    "turns[1].remove()",
    "window.pages[1][0][1]='Изменено во время чтения'",
    "window.pages[1][2][3]='00001'",
])
@pytest.mark.chrome
def test_incomplete_or_changing_directory_is_not_returned(directory, fault):
    page, launcher, stop = directory
    page.evaluate(fault)
    with pytest.raises(OneCReadError):
        fleet_vehicles(page, launcher, stop)


@pytest.mark.chrome
def test_explicit_empty_directory_and_open_tab(directory):
    page, launcher, stop = directory
    page.evaluate("""() => {
        theme.disabled=true; link.disabled=true;
        showFleet();
        window.pages=[[]];render(0);
    }""")
    assert fleet_vehicles(page, launcher, stop) == ()


@pytest.mark.chrome
def test_cancellation_does_not_start_navigation(directory):
    page, launcher, stop = directory
    stop.set()
    with pytest.raises(OneCReadError):
        fleet_vehicles(page, launcher, stop)
    assert page.locator("#orders").is_visible()


@pytest.mark.chrome
def test_direct_export_rejects_only_selected_without_submitting(directory):
    page, launcher, stop = directory
    page.evaluate("window.outputFault = 'onlySelected'")

    with pytest.raises(OneCReadError, match="только выделенных"):
        fleet_vehicles(page, launcher, stop)

    assert page.evaluate("outputActions") == ["more", "command", "format", "all", "cancel"]
    assert page.evaluate("nav") == []
    assert page.locator(".openedItem.select").inner_text() == "Автомобили"


@pytest.mark.chrome
def test_direct_export_waits_for_document_growth_without_redispatching(directory):
    page, launcher, stop = directory
    page.evaluate("""() => {
        window.partialOutput = outputText().split(String.fromCharCode(10)).slice(0, 3).join(String.fromCharCode(10));
    }""")

    assert [row.code for row in fleet_vehicles(page, launcher, stop)] == ["00001", "00002", "00003", "00004"]

    assert page.evaluate("outputActions") == ["more", "command", "format", "all", "ok", "close"]
    assert page.evaluate("nav") == []


@pytest.mark.chrome
def test_cancelled_native_output_restores_auxiliary_origin_without_closing_foreign_tab(background_directory):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.reload()
    _navigation_fixture(page, "existing")
    page.expose_function("cancelRead", stop.set)
    page.evaluate("""() => {
        window.outputFault = 'cancel';
        openedCell_cont.insertAdjacentHTML('beforeend', '<div class="openedItem dots" title="Список" '
            + 'id="openedCell_cmd_00000000-0000-0000-0000-000000000057"><span>Список</span></div>');
    }""")

    with pytest.raises(OneCReadError, match="отменено"):
        session.current_fleet_vehicles(stop, base="Beta")

    assert page.evaluate("outputActions") == ["more", "command", "format", "all", "ok", "close"]
    assert page.evaluate("navigationActions") == ["existing", "restore"]
    assert page.locator(".openedItem.select").inner_text() == "Договоры"
    assert page.locator('.openedItem[title="Список"]').count() == 1
    assert page.locator('.openedItem[title="Автомобили"]').count() == 1
    assert page.evaluate("nav") == []


@pytest.mark.chrome
def test_unconfirmed_export_after_ok_does_not_navigate_away(background_directory, monkeypatch):
    from zakaz import contract_check_browser

    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.reload()
    _navigation_fixture(page, "existing")
    page.expose_function("cancelRead", stop.set)
    page.evaluate("window.outputFault = 'pending'")
    monkeypatch.setattr(contract_check_browser, "_FORM_SECONDS", 0.25)

    with pytest.raises(OneCReadError, match="Не подтверждён возврат к исходной форме"):
        session.current_fleet_vehicles(stop, base="Beta")

    assert page.evaluate("outputActions") == ["more", "command", "format", "all", "ok"]
    assert page.evaluate("navigationActions") == ["existing"]
    assert page.locator(".openedItem.select").inner_text() == "Автомобили"
    assert page.evaluate("nav") == []


@pytest.mark.chrome
def test_direct_export_reads_identity_and_division_even_if_not_rendered_in_grid(directory):
    page, launcher, stop = directory
    _current_fleet_fixture(page)
    page.evaluate("""() => {
        const headings = [...fleet.querySelectorAll('.gridHead .gridBox')];
        headings[2].style.display = 'none';
        for (const row of body.children) row.children[2].style.display = 'none';
        window.nativeText = [['Гос номер','Модель','СТС','Код','VIN','Подразделение ТС','Статус ТС'],
            ['Р507АТ000','Volkswagen Polo','9000000102','9 003','ZZZAC2NHХLK000509','ДЕМОСЕРВИС','На линии'],
            ['А510ХС000','BELGEE X50','9000000501','9059','','Резерв',''],
            ['2','','','','','','']].map(row=>row.join(String.fromCharCode(9))).join(String.fromCharCode(10));
        fleet.querySelector('input[id$="Значение_i0"]').value = 'Нет';
        fleet.querySelector('button.check').click();
        for (const row of body.children) row.children[2].style.display = 'none';
    }""")

    assert fleet_vehicles(page, launcher, stop, current=True, include_division=True) == (
        FleetVehicle("9 003", "Р507АТ000", "Volkswagen Polo", "9000000102", "ZZZAC2NHХLK000509", "ДЕМОСЕРВИС", "На линии"),
        FleetVehicle("9059", "А510ХС000", "BELGEE X50", "9000000501", "", "Резерв", ""),
    )
    assert page.evaluate("nav") == []


@pytest.mark.chrome
def test_current_direct_export_from_middle_matches_differently_spaced_sts(background_directory):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    page.evaluate("""() => {
        const [first, second] = pages[1];
        const third = ['Т001ТТ004','Третья','0033445566','000000003'];
        second[2] = '90 0000 0501';
        window.pages = [[first], [second], [third]];
        const headers = fleet.querySelectorAll('.gridHead .gridBox');
        headers[0].textContent = 'Гос. номер';
        headers[2].textContent = 'Свидетельство о регистрации ТС';
        render(1);
        window.nativeText = [['Гос. номер','Модель','Свидетельство о регистрации ТС','Код','Идентификационный номер (VIN)'],
            [...first,''], [second[0],second[1],'9000000501',second[3],'ZZZAC2NHХLK000509'], [...third,''],
            ['3','','','','']].map(row=>row.join(String.fromCharCode(9))).join(String.fromCharCode(10));
    }""")

    rows = session.current_fleet_vehicles(stop, base="Beta")

    assert [row.code for row in rows] == ["9 003", "9059", "000000003"]
    assert rows[1].registration_certificate == "9000000501"
    assert rows[1].vin == "ZZZAC2NHХLK000509"
    assert page.locator('input[id$="Значение_i0"]').input_value() == "Нет"
    assert page.locator('button.check.select').count() == 1
    assert page.evaluate("current") == 1
    assert page.evaluate("actions") == []


@pytest.mark.parametrize(("already_open", "number", "expected_closes"), [
    (False, "TEST001", 1), (True, "TEST001", 0), (False, "OTHER", 0),
])
@pytest.mark.parametrize("mode", ["prefetch_pdf", "receipt_pdf", "vehicle", "vehicle_error"])
@pytest.mark.chrome
def test_prefetch_closes_only_its_new_matching_order(directory, tmp_path, already_open, number, expected_closes, mode,
                                                     monkeypatch):
    page, launcher, stop = directory
    helpers = Path(__file__).resolve().parents[1] / "tools/windows_1c"
    session = _BrowserSession(tmp_path, helpers, launcher.ONE_C_URL)
    session.document, session.launcher = _load_helpers(helpers)
    session.context = page.context
    row = OrderCandidate("TEST001", "15.11.2026" if mode == "prefetch_pdf" else "15.11.2026 12:00:00", "Т321ТТ00",
                         mileage=32100)
    page.evaluate("""n => {
        const title = 'Заказ-наряд '+n+' от 15.11.2026 12:00:00';
        window.closes=0;
        window.openCard=()=>{
            if(document.querySelector('#VW_page9headerTopLine_title'))return;
            orders.hidden=true;
            const card=document.createElement('div');
            card.innerHTML='<div class="toplineBoxTitle" style="height:20px" id="VW_page9headerTopLine_title"></div>'
                +'<input id="form9_ТС1_i0" value="Т321ТТ00 - 0000123456"><input id="form9_Пробег_i0" value="32 100">';
            document.body.append(card); card.firstChild.title=title;
            const tab=document.createElement('div'); tab.id='openedCell_cmd_11111111-2222-3333-4444-555555555555';
            tab.className='openedItem dots select';tab.title=title;
            tab.innerHTML='<div class="openedItemTitle dots"></div><div class="openedItemNumber dots"></div>'
                +'<button class="ico iHoverRound openedClose"></button>';
            tab.children[0].textContent=title;tab.children[1].textContent=n;
            tab.lastChild.onclick=()=>{window.closes++;tab.remove();card.remove()};openedCell_cont.append(tab);
        };
    }""", number)
    if already_open:
        page.evaluate("openCard()")

    def read(*_, **kwargs):
        page.evaluate("openCard()")
        if mode == "vehicle_error":
            raise TimeoutError("sensitive exception details")
        return "result"

    if mode == "prefetch_pdf":
        session.read_history_order_with_pdf = read
        assert session.prefetch_history_order(row.plate, row, stop) == "result"
    elif mode == "receipt_pdf":
        session._read_history_order_pdf = read
        assert session.read_history_order_with_pdf(row.plate, row, stop, saved_order=True) == "result"
    else:
        # Summary columns can change without altering the exact vehicle/order identity.
        current = replace(row, works=("updated works",))
        monkeypatch.setattr("zakaz.one_c_list.find_orders", lambda *_: OrderChoices((current,), True))
        monkeypatch.setattr("zakaz.one_c_list.open_order", read)
        session.read_history = lambda *_: pytest.fail("A vehicle check requested a composition")
        session.read_history_order_with_pdf = lambda *_: pytest.fail("A vehicle check requested a printout")
        if mode == "vehicle_error" or number != row.number:
            with pytest.raises(OrderVehicleReadError) as error:
                session.check_order_vehicle(row.plate, row, stop)
            stage, kind = ("open", "TimeoutError") if mode == "vehicle_error" else ("form", "OneCReadError")
            assert (error.value.stage, error.value.error_type) == (stage, kind)
            assert "sensitive" not in str(error.value)
        else:
            snapshot = session.check_order_vehicle(row.plate, row, stop)
            assert snapshot.source_identity_verified and snapshot.vehicle_display == "Т321ТТ00 - 0000123456"
            assert snapshot.mileage == 32100 and snapshot.works == snapshot.materials == []
    assert page.evaluate("window.closes") == expected_closes


@pytest.mark.parametrize("operation", ["fleet_vehicles", "current_fleet_vehicles"])
async def test_directory_queue_uses_its_own_timeout_and_discards_cancelled_job(tmp_path, operation):
    class Backend:
        def __init__(self):
            self.stopped = threading.Event()

        def start(self):
            pass

        def close(self):
            pass

        def pump(self):
            self.stopped.wait(0.005)

        def fleet_vehicles(self, cancelled):
            if cancelled.wait(2):
                self.stopped.set()
            return (FleetVehicle("001", "О123ОО00"),)

        current_fleet_vehicles = fleet_vehicles

    backend = Backend()
    reader = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=lambda: backend, _fleet_timeout=0.1)
    try:
        with pytest.raises(OneCReadError, match="не ответила вовремя"):
            await getattr(reader, operation)()
        assert await asyncio.to_thread(backend.stopped.wait, 1)
    finally:
        await reader.close()
