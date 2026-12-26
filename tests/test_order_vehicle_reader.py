import os
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from zakaz.one_c_order_vehicle import read_order_vehicle
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import OneCReadError, _load_helpers

PLATE = "А123ВС00"
VIN = "XWEA241BYM0000123"
CARD_TAB = "#openedCell_cmd_71fbf120-3686-4424-9c2a-0e3783d35c2e"
SEARCH_FIELD = 'input[id$="СписокСтрокаПоиска_i0"]'

HTML = r"""<!doctype html><html lang="ru"><head><meta charset="utf-8">
<style>
.gridBox,.turn {display:inline-block;width:110px;min-height:20px}
.toplineBoxTitle {padding:4px}
.openedItem {display:inline-block;padding:6px;cursor:pointer}
.select {background:#ddf}
</style></head><body>
<div id="themesCellLimiter"><div class="themeBox"><button class="themeBoxName">Автопарк</button></div></div>
<div class="functionItem" hidden><button class="functionItemBox">Автомобили</button></div>
<div id="openedCell_cont">
<div class="openedItem dots select" id="openedCell_cmd_orders" title="Заказ-наряд">Заказ-наряд</div>
<div class="openedItem dots" id="openedCell_cmd_fleet" title="Автомобили">Автомобили</div>
</div>
<section id="order"><div class="toplineBoxTitle" title="Заказ-наряд">Заказ-наряд</div>
<input id="unchanged" value="Проверка продолжается"></section>
<section id="fleet" hidden><div class="toplineBoxTitle" title="Автомобили">Автомобили</div>
<input type="text" id="form6_ФормаКоманднаяПанельСписокСтрокаПоиска_i0">
<button id="form6_ФормаКоманднаяПанельСписокСтрокаПоиска_CLR" title="Очистить поиск" hidden>×</button>
<div id="form6_СписокСостояниеПросмотра"></div>
<div id="fines" hidden><label id="form6_ПользовательскиеНастройкиЭлемент1Использование#title_text">
Не загружать штрафы:</label><button class="check select" id="form6_ПользовательскиеНастройкиЭлемент1Использование">
Отбор</button><input id="form6_ПользовательскиеНастройкиЭлемент1Значение_i0" value="Нет"></div>
<div><div class="grid" id="form6_Список"><div class="gridContent">
<div class="gridHead"><div class="gridLine"></div></div><div class="gridBody"></div>
</div></div><div id="vertButtonScroll_form6_Список">
<button class="turn" title="В начало">Начало</button><button class="turn" title="Следующая страница">Далее</button>
<button class="turn" title="В конец">Конец</button>
</div></div></section>
<section id="card" hidden></section>
<script>
const $ = selector => document.querySelector(selector);
const nav = $('#openedCell_cont'), orderTab = $('#openedCell_cmd_orders'), fleetTab = $('#openedCell_cmd_fleet');
const order = $('#order'), fleet = $('#fleet'), card = $('#card'), fines = $('#fines');
const filter = fines.querySelector('button');
const search = $('input[id$="СтрокаПоиска_i0"]'), clearSearch = $('button[id$="СтрокаПоиска_CLR"]');
const grid = $('#form6_Список');
const body = $('.gridBody'), head = $('.gridHead .gridLine'), turns = [...document.querySelectorAll('.turn')];
let current = 0, appliedSearch = '', config;
window.actions = [];
window.searches = [];
function show(tab, pane) {
    nav.querySelector('.select').classList.remove('select');
    tab.classList.add('select');
    [order, fleet, card].forEach(section => { section.hidden = section !== pane; });
}
orderTab.onclick = () => show(orderTab, order);
fleetTab.onclick = () => show(fleetTab, fleet);
$('.themeBoxName').onclick = () => { $('.functionItem').hidden = false; };
$('.functionItemBox').onclick = () => {
    if (!fleetTab.isConnected) nav.append(fleetTab);
    $('.functionItem').hidden = true;
    show(fleetTab, fleet);
};
function box(value, col, highlighted = false) {
    const node = document.createElement('span');
    node.className = 'gridBox';
    node.setAttribute('colindex', String(col));
    const text = document.createElement('span');
    text.className = 'gridBoxText';
    if (highlighted) {
        const bold = document.createElement('b');
        const match = document.createElement('span');
        match.textContent = value;
        bold.append(match);
        text.append(bold);
    } else {
        text.textContent = value;
    }
    node.append(text);
    return node;
}
function openCard(registration, code) {
    actions.push('open-' + code);
    const tab = document.createElement('div');
    tab.className = 'openedItem dots';
    tab.id = 'openedCell_cmd_71fbf120-3686-4424-9c2a-0e3783d35c2e';
    tab.title = 'Автомобиль (Список ТС)';
    tab.textContent = 'Автомобиль';
    const close = document.createElement('button');
    close.className = 'openedClose';
    close.title = 'Закрыть';
    close.textContent = '×';
    close.onclick = () => {
        actions.push('close-' + code);
        show(fleetTab, fleet);
        tab.remove();
        if (config.replacementSearch) {
            setOperatorSearch(config.replacementSearch);
            search.dispatchEvent(new Event('input'));
        }
    };
    tab.append(close);
    nav.append(tab);
    card.innerHTML = '<div class="toplineBoxTitle" title="Автомобиль">Автомобиль</div>'
        + '<button id="thpage_form12_ГруппаФайлы">Файлы</button>';
    field('Код', 'Код', config.cardCode ?? code);
    field('ГосНомер', 'Гос. номер', config.cardPlate ?? registration);
    field('МодельТС', 'Модель', 'Kia Rio');
    field('ДокументСТС', 'СТС', '0012345678');
    if (config.cardVin !== false) field('ВИН', 'VIN', 'XWEA241BYM0000123');
    if (config.cardDivision !== false) {
        field(config.technicalDivisionId || 'ТекущееМесто', 'Подразделение ТС', config.divisionValue ?? 'ДЕМОСЕРВИС',
            Boolean(config.technicalDivisionId));
    }
    if (config.cardStatus !== false) {
        field(config.technicalStatusId || 'ТекущееСостояние', config.cardStatusCaption || 'Статус ТС',
            config.cardStatus ?? 'На линии', Boolean(config.compactStatus));
    }
    if (config.otherStatuses) {
        field('ПодстатусТС', 'Подстатус ТС', 'Служебная поездка');
        field('СтатусЗагрузкиШтрафов', 'Статус загрузки штрафов', 'Служебная поездка');
    }
    if (config.wrongLabel) field('ПодразделениеСклада', 'Подразделение склада', 'Чужое');
    show(tab, card);
}
function field(name, title, value, compact = false) {
    const id = 'form12_' + name;
    const label = document.createElement('label');
    label.id = id + '#title_text';
    label.textContent = title + ':';
    const input = document.createElement('input');
    input.id = id + '_i0';
    input.value = value;
    input.onchange = () => actions.push('change-card');
    if (compact) {
        const container = document.createElement('div');
        container.id = id + '_container';
        container.style.cssText = 'width:0;height:0;position:relative';
        input.style.position = 'absolute';
        label.hidden = true;
        container.append(label, input);
        card.append(container);
    } else {
        card.append(label, input);
    }
}
function visiblePages() {
    const pages = config.filteredPages && filter.classList.contains('select') ? config.filteredPages : config.pages;
    if (!appliedSearch) return pages;
    const matches = pages.map(rows => rows.filter(([plate]) => plate.includes(appliedSearch)));
    if (!config.splitSearchPages) return [matches.flat()];
    const nonempty = matches.filter(rows => rows.length);
    return nonempty.length ? nonempty : [[]];
}
function render(i) {
    current = i;
    body.replaceChildren();
    const pages = visiblePages();
    const valuesOnPage = pages[i] ?? [];
    for (const values of valuesOnPage) {
        const [registration, code] = values;
        const row = document.createElement('div');
        row.className = 'gridLine';
        for (const col of config.rowOrder ?? values.keys()) {
            const value = values[col];
            if (value == null) continue;
            const cell = box(value, col, col === (config.highlightColumn ?? 0) && Boolean(appliedSearch));
            if (col === 1) cell.ondblclick = () => openCard(registration, code);
            row.append(cell);
        }
        body.append(row);
    }
    if (!valuesOnPage.length) {
        const empty = document.createElement('div');
        empty.className = 'gridLineEmpty';
        empty.textContent = 'Нет данных';
        body.append(empty);
    }
    turns[0].classList.toggle('disabled', i === 0);
    turns[1].classList.toggle('disabled', i === pages.length - 1);
    turns[2].classList.toggle('disabled', i === pages.length - 1);
}
function setOperatorSearch(query) {
    search.value = query;
    appliedSearch = query;
    clearSearch.hidden = !query;
    render(query ? config.searchStart ?? 0 : 0);
}
function submitSearch(query) {
    searches.push(query);
    grid.setAttribute('aria-busy', 'true');
    setTimeout(() => {
        setOperatorSearch(query);
        grid.removeAttribute('aria-busy');
    }, 80);
}
search.onkeydown = event => {
    if (event.key === 'Enter' && search.value.trim()) submitSearch(search.value);
};
// The web client requires a real button gesture rather than element.click().
clearSearch.onclick = event => { if (event.isTrusted) submitSearch(''); };
turns[0].onclick = () => { actions.push('first'); render(0); };
turns[1].onclick = () => { actions.push('next'); render(current + 1); };
turns[2].onclick = () => { actions.push('last'); render(visiblePages().length - 1); };
filter.onclick = () => { actions.push('filter'); filter.classList.toggle('select'); render(0); };
window.changeCardDivision = division => { config.divisionValue = division; };
window.replacePages = pages => { config.pages = pages; };
window.configure = options => {
    config = options;
    head.replaceChildren();
    const captions = ['Гос номер', 'Код', 'Модель', 'СТС', 'VIN', options.divisionCaption ?? 'Подразделение',
        'Статус ТС', 'Подстатус ТС', 'Статус загрузки штрафов'];
    for (const i of options.headerOrder ?? captions.keys()) {
        if (!(i === 4 && options.hideVin || i === 5 && options.hideDivision || i === 6 && options.hideStatus))
            head.append(box(captions[i], i));
    }
    if (options.clipRight) {
        $('.gridContent').style.cssText = 'width:330px;overflow-x:clip;white-space:nowrap';
    }
    fines.hidden = !config.filteredPages;
    if (config.newFleet) fleetTab.remove();
    if (config.dirtyOrder) $('.toplineBoxTitle').title += ' *';
    if (config.foreignCard) {
        const other = document.createElement('div');
        other.className = 'openedItem dots';
        other.id = 'openedCell_cmd_foreign';
        other.title = 'Другой автомобиль (Список ТС) *';
        other.textContent = 'Чужая карточка';
        other.onclick = () => actions.push('foreign-card');
        nav.append(other);
    }
    if (config.incomplete) {
        body.style.height = '12px';
        body.style.overflowY = 'scroll';
    }
    setOperatorSearch(config.foreignSearch ?? '');
};
</script></body></html>"""


@pytest.fixture(scope="module")
def isolated_chrome():
    playwright = pytest.importorskip("playwright.sync_api")
    _, launcher = _load_helpers(Path(__file__).resolve().parents[1] / "tools/windows_1c")
    executable = launcher.find_chrome() if os.name == "nt" else shutil.which("chromium")
    if not executable:
        pytest.skip("Needs installed Chrome or Chromium")
    with playwright.sync_playwright() as driver:
        chrome = driver.chromium.launch(executable_path=str(executable), headless=True, chromium_sandbox=True)
        try:
            yield chrome
        finally:
            chrome.close()


@pytest.fixture
def catalogue(isolated_chrome):
    with isolated_chrome.new_context(service_workers="block") as context:
        origin = "https://order-reader.invalid/"
        routes = {f"{origin}{base}/ru/" for base in ("Alpha", "Beta")}
        context.route("**/*", lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=HTML)
                      if route.request.url in routes else route.abort())
        page = context.new_page()

        def configure(base, pages, **flags):
            target = f"{origin}{base}/ru/"
            page.goto(target)
            page.evaluate("window.configure", {"pages": pages, **flags})
            launcher = SimpleNamespace(allowed_url=lambda url: url == target, login_url=lambda url: False,
                                       collect_report=lambda active: None)
            return SimpleNamespace(base=base, launcher=launcher, _page=lambda: page), page

        yield configure


def _row(plate=PLATE, code="001", *, certificate="0012345678", vin=VIN, division="ДЕМОСЕРВИС",
         vehicle_status="На линии", other_statuses=None):
    return [plate, code, "Kia Rio", certificate, vin, division, vehicle_status, other_statuses, other_statuses]


def _assert_searches_cleared(page, *plates):
    assert page.evaluate("window.searches") == [entry for plate in plates for entry in (plate[1:4], "")]
    assert page.locator(SEARCH_FIELD).input_value() == ""


@pytest.mark.parametrize("division_caption", ("Подразделение", "Подразделение ТС"))
@pytest.mark.chrome
def test_alpha_searches_full_plate_without_status_filter(catalogue, division_caption):
    other = _row("А123ВС001", "002")
    vehicle = _row("a 123 bc 00")
    browser, page = catalogue("Alpha", [[other], [vehicle]], divisionCaption=division_caption,
                              filteredPages=[[other]])
    result = read_order_vehicle(browser, "a 123 bc 00", threading.Event())
    assert result == FleetVehicle("001", "a 123 bc 00", "Kia Rio", "0012345678", VIN, "ДЕМОСЕРВИС", "На линии")
    _assert_searches_cleared(page, PLATE)
    assert page.evaluate("actions") == ["filter", "filter"]
    assert page.locator("#fines .check.select").count() == 1
    assert page.locator("#openedCell_cmd_orders").evaluate("tab => tab.classList.contains('select')")
    assert page.locator("#unchanged").input_value() == "Проверка продолжается"


@pytest.mark.parametrize(("base", "division"), (("Alpha", "ДЕМОСЕРВИС"), ("Beta", None)))
@pytest.mark.chrome
def test_missing_columns_use_new_native_card_by_exact_code(catalogue, base, division):
    browser, page = catalogue(base, [[_row("А123ВС001", "002")], [_row()]], hideDivision=True, hideVin=True,
                              cardDivision=bool(division), newFleet=True)
    result = read_order_vehicle(browser, PLATE, threading.Event())
    assert result == FleetVehicle("001", PLATE, "Kia Rio", "0012345678", VIN, division, "На линии")
    _assert_searches_cleared(page, PLATE)
    assert page.evaluate("actions") == ["open-001", "close-001"]
    assert page.locator(CARD_TAB).count() == 0
    assert page.locator("#openedCell_cmd_orders").evaluate("tab => tab.classList.contains('select')")


@pytest.mark.parametrize(("card_vin", "expected"), ((True, VIN), (False, "")))
@pytest.mark.chrome
def test_beta_checks_native_card_for_vin_when_list_cell_is_empty(catalogue, card_vin, expected):
    browser, page = catalogue("Beta", [[_row(vin="")]], hideDivision=True, cardVin=card_vin)
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert vehicle.vin == expected
    assert page.evaluate("actions") == ["open-001", "close-001"]


@pytest.mark.parametrize("technical_division_id", ("Подразделение", "ПодразделениеТС"))
@pytest.mark.chrome
def test_native_guid_and_grouped_code_with_compact_division_control(catalogue, technical_division_id):
    browser, page = catalogue("Alpha", [[_row(code="9 031")]], hideDivision=True, cardCode="9031",
                              technicalDivisionId=technical_division_id)
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.code, vehicle.division) == ("9 031", "ДЕМОСЕРВИС")
    assert page.evaluate("actions") == ["open-9 031", "close-9 031"]
    assert page.locator(CARD_TAB).count() == 0


@pytest.mark.chrome
def test_native_colindex_reads_status_to_the_right_of_viewport_after_reordering(catalogue):
    browser, page = catalogue(
        "Alpha", [[_row(vehicle_status="Служебная поездка", other_statuses="На линии")]], clipRight=True,
        headerOrder=[1, 0, 2, 4, 5, 3, 8, 7, 6], rowOrder=[1, 0, 2, 8, 7, 3, 4, 5, 6],
    )
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert vehicle.vehicle_status == "Служебная поездка"
    assert page.evaluate("actions") == []
    page.locator("#openedCell_cmd_fleet").click()
    assert page.locator('.gridHead [colindex="6"]').evaluate(
        "cell => cell.getBoundingClientRect().left > cell.closest('.gridContent').getBoundingClientRect().right"
    )


@pytest.mark.parametrize(("division", "status", "flags"), [
    (None, "Служебная поездка", {"hideDivision": True}),
    ("Филиал Б", None, {"hideStatus": True}),
])
@pytest.mark.chrome
def test_alpha_accepts_one_confirmed_trigger_when_other_field_is_unavailable(catalogue, division, status, flags):
    browser, page = catalogue("Alpha", [[_row(division=division, vehicle_status=status)]], **flags)
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == (division, status)
    assert page.evaluate("actions") == []


@pytest.mark.parametrize("compact", (False, True))
@pytest.mark.chrome
def test_alpha_checks_exact_status_in_native_card_when_column_is_missing(catalogue, compact):
    browser, page = catalogue(
        "Alpha", [[_row(division=None, other_statuses="На линии")]], hideStatus=True, hideDivision=True,
        cardStatus="Служебная поездка", cardDivision=False, otherStatuses=True,
        technicalStatusId="СтатусТС" if compact else None, compactStatus=compact,
    )
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == (None, "Служебная поездка")
    assert page.evaluate("actions") == ["open-001", "close-001"]


@pytest.mark.chrome
def test_alpha_reads_division_from_card_without_status(catalogue):
    browser, page = catalogue(
        "Alpha", [[_row()]], hideDivision=True, hideStatus=True, divisionValue="Филиал Б", cardStatus=False,
    )
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == ("Филиал Б", None)
    assert page.evaluate("actions") == ["open-001", "close-001"]


@pytest.mark.parametrize("caption", ("Подстатус ТС", "Статус загрузки штрафов"))
@pytest.mark.chrome
def test_neighbor_statuses_in_list_and_card_do_not_prove_vehicle_status(catalogue, caption):
    browser, page = catalogue(
        "Alpha", [[_row(other_statuses="Служебная поездка")]], hideStatus=True,
        cardStatus="Служебная поездка", cardStatusCaption=caption, technicalStatusId="СтатусТС",
        otherStatuses=True,
    )
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == ("ДЕМОСЕРВИС", None)
    assert page.evaluate("actions") == ["open-001", "close-001"]


@pytest.mark.chrome
def test_beta_does_not_require_routing_fields(catalogue):
    browser, page = catalogue("Beta", [[_row()]], hideDivision=True, hideStatus=True)
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == (None, None)
    assert page.evaluate("actions") == []


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.chrome
def test_every_lookup_searches_native_field_without_paging(catalogue, base):
    other = "А123ВС001"
    browser, page = catalogue(base, [[_row()], [_row(other, "002")]])
    assert read_order_vehicle(browser, PLATE, threading.Event()).code == "001"
    assert read_order_vehicle(browser, other, threading.Event()).code == "002"
    assert read_order_vehicle(browser, PLATE, threading.Event()).code == "001"
    _assert_searches_cleared(page, PLATE, other, PLATE)
    assert page.evaluate("actions") == []


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.chrome
def test_next_lookup_reads_changed_certificate_from_source(catalogue, base):
    browser, page = catalogue(base, [[_row()]])
    assert read_order_vehicle(browser, PLATE, threading.Event()).registration_certificate == "0012345678"
    page.evaluate("window.replacePages", [[_row(certificate="1012345678")]])
    assert read_order_vehicle(browser, PLATE, threading.Event()).registration_certificate == "1012345678"
    _assert_searches_cleared(page, PLATE, PLATE)
    assert page.evaluate("actions") == []


@pytest.mark.chrome
def test_alpha_reads_changed_card_division_on_next_lookup(catalogue):
    browser, page = catalogue("Alpha", [[_row()]], hideDivision=True)
    assert read_order_vehicle(browser, PLATE, threading.Event()).division == "ДЕМОСЕРВИС"
    page.evaluate("window.changeCardDivision", "Филиал Б")
    assert read_order_vehicle(browser, PLATE, threading.Event()).division == "Филиал Б"
    _assert_searches_cleared(page, PLATE, PLATE)
    assert page.evaluate("actions") == ["open-001", "close-001", "open-001", "close-001"]


@pytest.mark.parametrize(("field", "original", "changed"), [
    ("division", "ДЕМОСЕРВИС", "Филиал Б"),
    ("vehicle_status", "На линии", "Служебная поездка"),
])
@pytest.mark.chrome
def test_alpha_reads_changed_routing_field_on_next_lookup(catalogue, field, original, changed):
    browser, page = catalogue("Alpha", [[_row()]])
    assert getattr(read_order_vehicle(browser, PLATE, threading.Event()), field) == original
    page.evaluate("window.replacePages", [[_row(**{field: changed})]])
    assert getattr(read_order_vehicle(browser, PLATE, threading.Event()), field) == changed
    _assert_searches_cleared(page, PLATE, PLATE)
    assert page.evaluate("actions") == []


@pytest.mark.chrome
def test_card_lookup_searches_beyond_current_directory_page_without_paging(catalogue):
    other, last = "А123ВС001", "А123ВС09"
    pages = [[_row()], [_row(other, "002", division="")], [_row(last, "003")]]
    browser, page = catalogue("Alpha", pages)

    page.locator("#openedCell_cmd_fleet").click()
    page.get_by_title("В конец").click()
    page.evaluate("actions.length = 0")
    assert read_order_vehicle(browser, other, threading.Event()).division == "ДЕМОСЕРВИС"
    _assert_searches_cleared(page, other)
    assert page.evaluate("actions") == ["open-002", "close-002"]


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.chrome
def test_missing_plate_clears_own_search_without_scanning_or_opening_cards(catalogue, base):
    other, last = "А123ВС001", "А123ВС09"
    browser, page = catalogue(base, [[_row(other, "002")], [_row(last, "003")]],
                              filteredPages=[[_row(other, "002")]])
    with pytest.raises(OneCReadError, match="нет единственной карточки"):
        read_order_vehicle(browser, PLATE, threading.Event())
    _assert_searches_cleared(page, PLATE)
    assert page.evaluate("actions") == ["filter", "filter"]
    assert page.locator("#fines .check.select").count() == 1
    assert page.locator('.gridBody [colindex="0"]').text_content() == other


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.parametrize("split_pages", (False, True), ids=("same-page", "multiple-pages"))
@pytest.mark.chrome
def test_duplicate_plate_clears_own_search_without_opening_cards(catalogue, base, split_pages):
    browser, page = catalogue(base, [[_row()], [_row("a 123 bc 00", "002")]], hideVin=True,
                              splitSearchPages=split_pages)
    with pytest.raises(OneCReadError, match="нет единственной карточки"):
        read_order_vehicle(browser, PLATE, threading.Event())
    _assert_searches_cleared(page, PLATE)
    assert page.evaluate("actions") == (["next"] if split_pages else [])


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.parametrize("target_page", [0, 1, 2])
@pytest.mark.chrome
def test_only_filtered_pages_are_checked_before_opening_exact_card(catalogue, base, target_page):
    pages = [[_row("М123КМ00", "002")], [_row("А123ВС001", "003")]]
    pages.insert(target_page, [_row()])
    pages.insert(1, [_row("Е456КТ00", "004")])
    browser, page = catalogue(base, pages, splitSearchPages=True, hideVin=True, searchStart=1)
    assert read_order_vehicle(browser, PLATE, threading.Event()).code == "001"
    _assert_searches_cleared(page, PLATE)
    assert page.evaluate("actions") == (
        ["first", "next", "next"] + (["first"] + ["next"] * target_page if target_page < 2 else [])
        + ["open-001", "close-001"]
    )


@pytest.mark.chrome
def test_search_lost_during_paging_never_turns_unfiltered_directory(catalogue):
    pages = [[_row()], [_row("А123ВС001", "002")], [_row("М123КМ00", "003")]]
    browser, page = catalogue("Alpha", pages, splitSearchPages=True, hideVin=True)
    page.evaluate("""() => {
        turns[1].onclick = () => { actions.push('lost-search'); setOperatorSearch(''); };
    }""")
    with pytest.raises(OneCReadError):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("actions") == ["lost-search"]
    assert page.evaluate("window.searches") == ["123"]


@pytest.mark.parametrize("base", ("Alpha", "Beta"))
@pytest.mark.chrome
def test_existing_operator_search_is_left_in_place(catalogue, base):
    operator_plate = "А123ВС001"
    browser, page = catalogue(base, [[_row(), _row(operator_plate, "002")]], foreignSearch=operator_plate)
    with pytest.raises(OneCReadError, match="посторонний поиск"):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("window.searches") == []
    assert page.evaluate("actions") == []
    assert page.locator(SEARCH_FIELD).input_value() == operator_plate
    assert page.locator('.gridBody [colindex="0"] b span').text_content() == operator_plate


@pytest.mark.parametrize("operator_plate", ["А123ВС001", "123"])
@pytest.mark.chrome
def test_operator_search_replacing_own_query_is_left_in_place(catalogue, operator_plate):
    browser, page = catalogue("Alpha", [[_row(), _row("А123ВС001", "002")]], hideVin=True,
                              replacementSearch=operator_plate)
    with pytest.raises(OneCReadError):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("window.searches") == [PLATE[1:4]]
    assert page.evaluate("actions") == ["open-001", "close-001"]
    assert page.locator(SEARCH_FIELD).input_value() == operator_plate
    assert page.locator("#openedCell_cmd_fleet").evaluate("tab => tab.classList.contains('select')")


@pytest.mark.chrome
def test_search_changed_before_input_is_never_cleared(catalogue):
    browser, page = catalogue("Alpha", [[_row()]])
    page.locator(SEARCH_FIELD).evaluate("field => field.onfocus = () => setOperatorSearch('123')")
    with pytest.raises(OneCReadError):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("window.searches") == []
    assert page.locator(SEARCH_FIELD).input_value() == "123"
    assert page.locator("#openedCell_cmd_fleet").evaluate("tab => tab.classList.contains('select')")


@pytest.mark.chrome
def test_search_highlight_in_neighboring_column_does_not_confirm_plate_match(catalogue):
    browser, page = catalogue("Alpha", [[_row()]], hideVin=True, highlightColumn=1)
    with pytest.raises(OneCReadError, match="подтвердила поиск"):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("window.searches[0]") == PLATE[1:4]
    assert page.evaluate("actions") == []


@pytest.mark.parametrize(("pages", "flags", "match"), [
    ([[_row(), _row("А123ВС001", "002")]], {"incomplete": True}, "полный список"),
    ([[_row()]], {"dirtyOrder": True}, "несохранённые изменения"),
    ([[_row()]], {"hideDivision": True, "foreignCard": True}, "уже открыта карточка"),
])
@pytest.mark.chrome
def test_rejects_unconfirmed_reference_without_opening_a_card(catalogue, pages, flags, match):
    browser, page = catalogue("Alpha", pages, **flags)
    with pytest.raises(OneCReadError, match=match):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("actions") == []
    assert page.locator("#openedCell_cmd_foreign").count() == int(flags.get("foreignCard", False))


@pytest.mark.parametrize(("flags", "match", "actions"), [
    ({"cardCode": "002"}, "по коду", ["open-001"]),
    ({"cardPlate": "А123ВС001"}, "по коду", ["open-001", "close-001"]),
    ({"cardStatus": "Служебная поездка"}, "различаются", ["open-001", "close-001"]),
])
@pytest.mark.chrome
def test_card_must_confirm_exact_identity_and_consistent_status(catalogue, flags, match, actions):
    browser, page = catalogue("Alpha", [[_row()]], hideDivision=True, **flags)
    with pytest.raises(OneCReadError, match=match):
        read_order_vehicle(browser, PLATE, threading.Event())
    assert page.evaluate("actions") == actions


@pytest.mark.chrome
def test_related_card_label_does_not_supply_missing_division(catalogue):
    browser, page = catalogue("Alpha", [[_row()]], hideDivision=True, cardDivision=False, wrongLabel=True)
    vehicle = read_order_vehicle(browser, PLATE, threading.Event())
    assert (vehicle.division, vehicle.vehicle_status) == (None, "На линии")
    assert page.evaluate("actions") == ["open-001", "close-001"]


def test_rejects_partial_plate_without_accessing_browser():
    with pytest.raises(OneCReadError, match="полный госномер"):
        read_order_vehicle(None, "А123ВС", threading.Event())
