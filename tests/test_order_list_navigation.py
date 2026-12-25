"""Catalogue-to-order transitions on isolated, intercepted 1C pages."""

from decimal import Decimal

import pytest
from test_one_c_list import NATIVE_PAGING, PLATE
from test_one_c_list import chromium as chromium
from test_one_c_list import order_list as order_list
from test_one_c_list import pytestmark as pytestmark
from test_one_c_list import session as session
from test_one_c_register import register as register

from zakaz.one_c_fill_form import _NewForm
from zakaz.one_c_list import find_orders
from zakaz.one_c_register import order_register, register_failure_stage
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError


def _show_catalog(page, *, menu=False, fault=""):
    page.evaluate("""({menu,fault}) => {
        const orderTab = document.querySelector('#openedCell_cmd_list');
        const bar = orderTab.parentElement;
        const orderHeading = list.querySelector('h1');
        orderHeading.className = 'toplineBoxTitle';
        orderHeading.title = 'Заказ-наряд';
        orderTab.title = 'Заказ-наряд';
        orderTab.classList.remove('select');
        if (menu) orderTab.remove();
        card.hidden = list.hidden = true;
        document.body.insertAdjacentHTML('beforeend', '<section id="page16">' +
            '<div class="toplineBoxTitle" title="Номенклатура">Номенклатура</div>' +
            '<input type="text" id="form16_ФормаКоманднаяПанельСписокСтрокаПоиска_i0">' +
            '<div class="grid" id="form16_Список">Позиции каталога</div></section>');
        const catalog = document.querySelector('#page16');
        const catalogField = catalog.querySelector('input');
        const catalogTab = document.createElement('button');
        catalogTab.id = 'openedCell_cmd_00000000-0000-0000-0000-000000000016';
        catalogTab.className = 'openedItem dots select';
        catalogTab.title = catalogTab.textContent = 'Номенклатура';
        bar.append(catalogTab);
        window.journalNavigation = [];
        const mountedRows = [...body.children];
        body.replaceChildren();
        orderTab.onclick = () => {
            journalNavigation.push('orders');
            catalogTab.classList.remove('select');
            catalog.hidden = true;
            if (menu) bar.append(orderTab);
            orderTab.classList.add('select');
            list.hidden = false;
            grid.hidden = true;
            // The common search field appears first, then the table, then its rows.
            setTimeout(() => { grid.hidden = false; }, 250);
            setTimeout(() => {
                body.append(...mountedRows);
                journalNavigation.push('rows');
            }, 550);
        };
        if (menu) {
            document.body.insertAdjacentHTML('beforeend',
                '<div id="themesCellLimiter"><div class="themeBox">' +
                '<button class="themeBoxName">Автосервис</button></div></div>');
            document.querySelector('.themeBoxName').onclick = () => {
                journalNavigation.push('theme');
                setTimeout(() => {
                    document.body.insertAdjacentHTML('beforeend',
                        '<div class="functionItem"><button class="functionItemBox">Заказ-наряд</button></div>');
                    document.querySelector('.functionItemBox').onclick = orderTab.onclick;
                }, 200);
            };
        }
        if (fault === 'operator-search') catalogField.value = 'Личный поиск';
        if (fault === 'catalog-focus') catalogField.focus();
        if (fault === 'catalog-filter') catalog.insertAdjacentHTML('beforeend',
            '<div id="form16_ФильтрУслуги" class="checkbox select">Услуги</div>');
        if (fault.startsWith('foreign')) catalog.querySelector('.toplineBoxTitle').title = 'Счета';
        if (fault === 'foreign-no-search') catalogField.hidden = true;
        if (fault === 'modal') document.body.insertAdjacentHTML('beforeend',
            '<div id="modalSurface">Чужое окно</div>');
        if (fault === 'editing') catalog.insertAdjacentHTML('beforeend',
            '<div class="grid"><input value="Редактируется"></div>');
        if (fault === 'duplicate') {
            const duplicate = orderTab.cloneNode(true);
            duplicate.id = 'openedCell_cmd_other';
            duplicate.title = duplicate.textContent = 'Заказ-наряды';
            bar.append(duplicate);
        }
        if (fault === 'order-search') input.value = 'Личный поиск в заказах';
    }""", {"menu": menu, "fault": fault})


@pytest.mark.parametrize("menu", [False, True])
def test_catalog_transition_before_pdf_waits_for_the_real_order_table(order_list, session, monkeypatch, menu):
    page, _, stop = order_list
    _show_catalog(page, menu=menu)
    page.evaluate("""() => {
        const buildCard = showDocument;
        showDocument = () => {
            buildCard();
            const title = card.querySelector('h1');
            title.id = 'VW_page2headerTopLine_title';
            title.className = 'toplineBoxTitle';
            title.title = title.textContent;
            document.querySelector('#openedCell_cmd_list').classList.remove('select');
            const tab = document.createElement('div');
            tab.id = 'openedCell_cmd_11111111-2222-3333-4444-555555555555';
            tab.className = 'openedItem dots select';
            tab.title = tab.textContent = title.title;
            document.querySelector('#openedCell_cont').append(tab);
        };
    }""")
    selected = OrderCandidate("Т-002", "16.11.2026 14:01:00", PLATE, 100095, ("осмотр",), Decimal("700"))

    def fake_pdf(reader, order, cancelled):
        assert (reader, order, cancelled) == (session, selected, stop)
        assert page.evaluate("journalNavigation") == (["theme"] if menu else []) + ["orders", "rows"]
        return b"%PDF-test"

    monkeypatch.setattr("zakaz.one_c_pdf.export_history_pdf", fake_pdf)
    result = session.prefetch_history_order(PLATE, selected, stop)
    assert result.snapshot.document.number == "Т-002"
    assert result.pdf == b"%PDF-test"
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("menu", [False, True])
def test_catalog_transition_before_full_register_waits_for_the_real_order_table(register, menu):
    page, launcher, stop = register
    _show_catalog(page, menu=menu)
    orders = order_register(page, launcher, stop)
    assert {order.number for order in orders} == {"Т-001", "Т-002", "Т-003", "Т-004", "Т-005", "ЧУЖОЙ"}
    assert page.evaluate("journalNavigation") == (["theme"] if menu else []) + ["orders", "rows"]
    assert page.evaluate("window.turns") == []
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize(("fault", "stage"), [
    ("catalog-filter", "catalog_navigation"),
    ("order-search", "operator_search"),
])
def test_register_distinguishes_blocked_catalog_from_operator_search(register, fault, stage):
    page, launcher, stop = register
    _show_catalog(page, fault=fault)
    with pytest.raises(OneCReadError) as failed:
        order_register(page, launcher, stop)
    assert register_failure_stage(failed.value) == stage
    assert page.evaluate("window.writes") == 0


def test_order_creation_keeps_refusing_to_leave_the_catalog(order_list, session):
    page, _, stop = order_list
    _show_catalog(page)
    with pytest.raises(OneCReadError, match="перед созданием заказа"):
        _NewForm._prepare_create(session, stop)
    assert page.evaluate("journalNavigation") == []
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("fault", ["operator-search", "catalog-focus", "catalog-filter", "foreign",
                                  "foreign-no-search", "modal", "editing", "duplicate", "order-search"])
def test_catalog_transition_does_not_touch_operator_state(order_list, fault):
    page, launcher, stop = order_list
    _show_catalog(page, fault=fault)
    before = page.evaluate("document.querySelector('#page16 input').value")
    with pytest.raises(OneCReadError):
        find_orders(page, launcher, PLATE, stop)
    assert page.evaluate("document.querySelector('#page16 input').value") == before
    assert page.evaluate("window.queries") == []
    assert page.evaluate("window.writes") == 0
    if fault == "order-search":
        assert page.evaluate("journalNavigation") == ["orders", "rows"]
        assert page.evaluate("input.value") == "Личный поиск в заказах"
    else:
        assert page.evaluate("journalNavigation") == []


@pytest.mark.parametrize("interruption", ["cancel", "operator"])
@pytest.mark.parametrize("stage", ["theme", "orders"])
def test_catalog_transition_stops_after_interruption(order_list, monkeypatch, interruption, stage):
    page, launcher, stop = order_list
    _show_catalog(page, menu=True)
    original = launcher.collect_report
    interrupted = False

    def collect_report(source):
        nonlocal interrupted
        if not interrupted and source.evaluate("stage => journalNavigation.includes(stage)", stage):
            interrupted = True
            if interruption == "cancel":
                stop.set()
            else:
                # Trusted browser event, unlike the automation's synthetic tab click.
                source.keyboard.press("a")
        return original(source)

    monkeypatch.setattr(launcher, "collect_report", collect_report)
    with pytest.raises(OneCReadError):
        find_orders(page, launcher, PLATE, stop)
    assert interrupted
    assert page.evaluate("journalNavigation")[:2] == (["theme"] if stage == "theme" else ["theme", "orders"])
    assert page.evaluate("window.queries") == []


def test_operator_can_take_over_the_bot_search_even_with_the_same_value(order_list):
    page, launcher, stop = order_list
    assert find_orders(page, launcher, PLATE, stop).complete
    field = page.locator('input[id$="СписокСтрокаПоиска_i0"]')
    field.fill("Личный запрос")
    field.fill(PLATE)
    page.evaluate("addFilter('Сегодня')")
    with pytest.raises(OneCReadError, match="действующий поиск"):
        find_orders(page, launcher, PLATE, stop, refresh=True)
    assert field.input_value() == PLATE
    assert page.evaluate("window.queries") == [PLATE]
    assert page.evaluate("window.closedFilters") == []


@pytest.mark.parametrize("interruption", ["operator", "new-field", "cancel"])
def test_native_search_does_not_submit_after_interruption_in_debounce(order_list, monkeypatch, interruption):
    page, launcher, stop = order_list
    page.evaluate(NATIVE_PAGING)
    original = page.wait_for_timeout
    field = page.locator('input[id$="СписокСтрокаПоиска_i0"]')

    def wait(milliseconds):
        if milliseconds == 850:
            if interruption == "cancel":
                stop.set()
            elif interruption == "operator":
                field.fill("Личный запрос")
            else:
                page.evaluate("""() => {
                    const replacement = input.cloneNode(true);
                    replacement.value = 'Новое поле';
                    input.replaceWith(replacement);
                }""")
            return
        original(milliseconds)

    monkeypatch.setattr(page, "wait_for_timeout", wait)
    with pytest.raises(OneCReadError, match="отменено|Поле или текст"):
        find_orders(page, launcher, PLATE, stop)
    assert page.evaluate("window.queries") == []
    assert field.input_value() == {"operator": "Личный запрос", "new-field": "Новое поле", "cancel": PLATE}[interruption]
