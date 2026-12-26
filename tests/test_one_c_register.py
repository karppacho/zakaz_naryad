"""Native register source checks with isolated order-list fixtures."""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

import pytest
from test_one_c_list import NATIVE_PAGING, chromium, order_list  # noqa: F401

from zakaz import one_c_list
from zakaz import one_c_register as register_reader
from zakaz.one_c_register import order_register
from zakaz.one_c_worker import OneCReadError, OneCReadWorker

REGISTER_COLUMNS = (
    "Дата заказ-наряда", "Номер", "Гос. номер", "VIN", "Пробег",
    "Причина обращения (неисправности)", "Сумма ремонта итого",
)


@pytest.fixture
def register(request, monkeypatch):
    page, launcher, stop = request.getfixturevalue("order_list")
    page.evaluate(NATIVE_PAGING)
    page.evaluate(r"""() => {
        document.querySelector('#openedCell_cmd_list').click();
        window.delay=10;
        window.dataPages[0].unshift(['0000','01.01.2026','2019','0','','0']);
        window.dataPages[1].push(other);
        window.registerExtra = (number, heading) => {
            if (heading === 'VIN')
                return number === 'Т-001' ? 'WVWZZZ1JZXW00000O' : 'wvwzzz1jzxw000001';
            if (heading === 'Причина обращения (неисправности)')
                return number === 'Т-002' ? 'Диагностика\nПроверить фильтр' : 'ТО';
            return '';
        };
        const headings = ['VIN', 'Причина обращения (неисправности)'];
        grid.querySelector('.gridHead .gridLine').append(...line(headings).children);
        new MutationObserver(() => {
            for (const row of body.children) {
                if (row.children.length !== 6) continue;
                row.append(...line(headings.map(heading => registerExtra(row.children[0].innerText, heading))).children);
            }
        }).observe(body, {childList:true});
        input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'}));
    }""")
    page.locator("#form6_Список[aria-busy=false] .gridBody .gridLine").first.wait_for()

    def native_document(source, *, base, title, prefix, validate, check_source, selected_columns, **kwargs):
        assert source is page and (base, title, prefix) == ("Alpha", "Заказ-наряд", "form6")
        check_source()
        values = page.evaluate("""selected => {
            const columns = [...grid.querySelector('.gridHead .gridLine').children].map(node=>node.innerText);
            const indexes = selected.map(heading => columns.findIndex(c => c.toLowerCase() === heading));
            const exported = indexes.map(i => columns[i]);
            if (body.querySelector('.gridLineEmpty')) return [exported];
            const rows = [...dataPages[0], ...dataPages[1].slice(1)];
            return [exported, ...rows.map(row => indexes.map(i => row[i] ?? registerExtra(row[0], columns[i])))];
        }""", list(selected_columns))
        result = validate("".join("\t".join(row) + "\n" for row in values))
        check_source()
        return result

    monkeypatch.setattr(register_reader, "export_native_text", native_document)
    return page, launcher, stop


@pytest.mark.chrome
def test_read_native_report_and_skip_unsupported_plates_without_page_turns(register):
    page, launcher, stop = register
    rows = order_register(page, launcher, stop)
    assert {r.number for r in rows} == {"Т-001", "Т-002", "Т-003", "Т-004", "Т-005", "ЧУЖОЙ"}
    assert len(rows) == 6
    assert {r.plate for r in rows} == {"А123ВС000", "А123ВС00"}
    assert page.evaluate("turns") == []
    assert page.evaluate("window.writes") == 0
    assert page.evaluate("window.opened") == []


@pytest.mark.parametrize("change", [
    "input.value='Чужой поиск'",
    "addFilter('Мои ремонты')",
    "addFilter('Скрытый отбор'); document.querySelector('.trainItem').hidden=true",
    "window.dataPages[1][1][1]='без даты'",
    "window.dataPages[1].push(window.dataPages[0][1])",
    "grid.querySelector('.gridHead .gridLine').firstChild.remove()",
])
@pytest.mark.chrome
def test_refuses_incomplete_register(register, change):
    page, launcher, stop = register
    page.evaluate(change)
    with pytest.raises(OneCReadError):
        order_register(page, launcher, stop)
    assert page.evaluate("turns") == []


def _owned_search(page):
    page.evaluate("""() => {
        input.value='А123ВС000';
        input[Symbol.for('zakaz.orderListRead')]={plate:input.value,changed:true,grid,page:input.closest('[id^="page"]')};
        const clear=document.createElement('button');clear.textContent='Очистить';
        clear.id=input.id.replace('_i0','_CLR');list.append(clear);
        clear.onclick=()=>{input.value='';input.focus();input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'}))};
    }""")
    # A pending query alone is not ownership: install the real input listener.
    field = page.locator(one_c_list._SEARCH)
    assert one_c_list._scan(field, field.input_value(), "ownSearch")["state"] == "applied"


@pytest.mark.chrome
def test_clear_only_owned_search(register):
    page, launcher, stop = register
    _owned_search(page)
    assert len(order_register(page, launcher, stop)) == 6
    assert not page.evaluate("document.activeElement === input")


@pytest.mark.chrome
def test_register_does_not_blur_search_reclaimed_by_operator(register, monkeypatch):
    page, launcher, stop = register
    _owned_search(page)
    original = one_c_list._scan
    def interrupt(field, plate, mode, **kwargs):
        if mode == "searchCleared":
            page.locator(one_c_list._SEARCH).click()
        return original(field, plate, mode, **kwargs)

    monkeypatch.setattr(one_c_list, "_scan", interrupt)
    monkeypatch.setattr(register_reader, "export_native_text", lambda *a, **k: pytest.fail("unsafe export"))
    with pytest.raises(OneCReadError):
        order_register(page, launcher, stop)
    assert page.evaluate("document.activeElement === input")


@pytest.mark.chrome
def test_explicit_empty_register(register):
    page, launcher, stop = register
    page.evaluate("""() => {
        body.replaceChildren();const empty=document.createElement('div');
        empty.className='gridLine gridLineEmpty';empty.innerText='Нет данных';body.append(empty);
        document.querySelectorAll('.turn').forEach(t=>t.classList.add('disabled'));
    }""")
    assert order_register(page, launcher, stop) == ()


@pytest.mark.chrome
def test_native_column_indexes_can_omit_an_unrelated_cell(register):
    page, launcher, stop = register
    page.evaluate("""() => {
        const header=grid.querySelector('.gridHead .gridLine');
        header.append(...line(['Внутренняя колонка']).children);
        [...header.children].forEach((c,i)=>c.setAttribute('colindex',i));
        function tagRows() {
            for (const r of body.children)
                [...r.children].forEach((c,i)=>c.setAttribute('colindex',i));
        }
        tagRows();
        new MutationObserver(tagRows).observe(body,{childList:true});
    }""")
    assert len(order_register(page, launcher, stop)) == 6


@pytest.mark.chrome
def test_register_reads_only_verified_vin_cells_by_native_column_index(register):
    page, launcher, stop = register
    page.evaluate("""() => {
        const header = grid.querySelector('.gridHead .gridLine');
        header.append(...line(['Примечание']).children);
        [...header.children].forEach((cell, i) => cell.setAttribute('colindex', i));
        function addVinColumns() {
            for (const row of body.children) {
                const number = row.firstChild.textContent;
                [...row.children].forEach((cell, i) => cell.setAttribute('colindex', i));
                const vin = row.children[6];
                vin.remove();
                const note = line(['WVWZZZ1JZXW000099']).firstChild;
                note.setAttribute('colindex', 8);
                row.append(note);
                if (number !== 'Т-002') row.append(vin);
            }
        }
        addVinColumns();
        new MutationObserver(addVinColumns).observe(body, {childList:true});
    }""")
    rows = {r.number: r.vin for r in order_register(page, launcher, stop)}
    assert rows["Т-005"] == "WVWZZZ1JZXW000001"
    assert rows["Т-001"] is None
    assert rows["Т-002"] == "WVWZZZ1JZXW000001"


@pytest.mark.chrome
def test_waits_for_unfiltered_data_after_today_chip_is_removed(register):
    page, launcher, stop = register
    page.evaluate("""() => {
        addFilter('Сегодня');
        grid.parentElement.querySelectorAll('.turn').forEach(t=>t.classList.add('disabled'));
        const close=document.querySelector('.trainClose'), previous=close.onclick;
        close.onclick=() => {
            previous();
            setTimeout(()=>input.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'})), 500);
        };
    }""")
    assert len(order_register(page, launcher, stop)) == 6


def _retain_today_node(page, mode):
    page.evaluate("""mode => {
        addFilter('Сегодня');
        const chip = document.querySelector('.trainItem');
        const initial = dataPages[0];
        // 1C may leave a hidden chip in the form after refreshing the grid.
        if (mode !== 'same-view') render([initial[1]]);
        chip.querySelector('.trainClose').onclick = () => {
            chip.hidden = true;
            if (mode === 'late-removal') setTimeout(() => chip.remove(), 350);
            if (mode === 'clone') chip.replaceWith(chip.cloneNode(true));
            if (mode === 'different') chip.firstChild.textContent = 'Мои ремонты';
            if (mode === 'extra') {
                addFilter('Мои ремонты');
                document.querySelectorAll('.trainItem')[1].hidden = true;
            }
            if (mode === 'single-day') {
                for (const data of dataPages.flat()) data[1] = '1.2.2026 10:00:00';
                dataPages[1][1][1] = '01.02.2026 11:00:00';
            }
            if (mode === 'header-only' || mode === 'header-then-rows') {
                grid.querySelector('.gridHead').append(document.createTextNode(' '));
                if (mode === 'header-then-rows')
                    setTimeout(() => input.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter'})), 500);
                return;
            }
            input.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter'}));
        };
    }""", mode)


@pytest.mark.parametrize("mode", ["late-removal", "retained", "same-view", "header-then-rows"])
@pytest.mark.chrome
def test_removed_today_can_leave_its_own_inactive_node(register, mode):
    page, launcher, stop = register
    _retain_today_node(page, mode)
    assert len(order_register(page, launcher, stop)) == 6
    assert page.evaluate("turns") == []
    assert page.evaluate("window.writes") == 0
    if mode == "retained":
        # A previous invocation cannot vouch for a filter in a new run.
        with pytest.raises(OneCReadError):
            order_register(page, launcher, stop)


@pytest.mark.parametrize("mode", ["clone", "extra", "different", "header-only", "single-day"])
@pytest.mark.chrome
def test_retained_today_requires_ownership_refresh_and_multiple_days(register, mode, monkeypatch):
    page, launcher, stop = register
    _retain_today_node(page, mode)
    if mode != "single-day":
        monkeypatch.setattr(register_reader, "export_native_text", lambda *a, **k: pytest.fail("unsafe export"))
    reason = {"single-day": "не подтвердила снятие", "header-only": "не подтвердила обновление"}.get(
        mode, "скрытый отбор")
    with pytest.raises(OneCReadError, match=reason):
        order_register(page, launcher, stop)
    assert page.evaluate("turns") == []


@pytest.mark.chrome
def test_reactivated_today_invalidates_export(register, monkeypatch):
    page, launcher, stop = register
    _retain_today_node(page, "retained")
    native_document = register_reader.export_native_text

    def change_filter(*args, **kwargs):
        page.evaluate("document.querySelector('.trainItem').hidden=false")
        return native_document(*args, **kwargs)

    monkeypatch.setattr(register_reader, "export_native_text", change_filter)
    with pytest.raises(OneCReadError, match="Исходный список.*изменился"):
        order_register(page, launcher, stop)


def _old_order_list(page, fault=""):
    """A previous read left a hidden chip on the selected, otherwise idle 1C list."""
    page.evaluate("""fault => {
        window.recoveryActions = [];
        const bar = document.querySelector('#openedCell_cont'), tab = bar.firstElementChild;
        const main = document.createElement('main');
        main.id = 'mainSurface'; document.body.append(main); main.append(bar, list);
        list.id = 'page6';
        const title = list.querySelector('h1');
        title.className = 'toplineBoxTitle'; title.title = 'Заказ-наряд';
        tab.id = 'openedCell_cmd_00000000-0000-0000-0000-000000000006';
        tab.classList.add('select'); tab.title = 'Заказ-наряд';
        tab.innerHTML = '<span class="openedItemTitle dots">Заказ-наряд</span>' +
            '<span class="ico iHoverRound openedClose" title="Закрыть">x</span>';
        const home = document.createElement('button');
        home.id = 'openedCell_cmd_HOME'; home.className = 'openedItem openedHome';
        home.innerHTML = '<span class="openedHomeTitle">Начальная страница</span>'; bar.prepend(home);
        addFilter(fault === 'other' ? 'Период' : 'Сегодня');
        const chip = list.querySelector('.trainItem'); chip.hidden = true;
        if (fault !== 'unowned' && fault !== 'search-only')
            input[Symbol.for('zakaz.orderFilterRefresh')] = {
                attempt:'previous', chip, grid, page:list, changed:true
            };
        if (fault === 'dirty') list.classList.add('dirty');
        if (fault === 'foreign') bar.insertAdjacentHTML('beforeend', '<div class="openedItem">Другой заказ</div>');
        if (fault === 'extra') {addFilter('Другой'); list.querySelectorAll('.trainItem')[1].hidden = true;}
        if (fault === 'search') input.value = 'Оператор';
        if (fault === 'edit') input.focus();
        if (fault === 'ambiguous') bar.append(tab.cloneNode(true));
        if (fault === 'modified') tab.title += ' *';
        if (fault === 'card') tab.querySelector('.openedItemTitle').textContent = 'Заказ-наряд (создание)';
        const section = document.createElement('div');
        section.id = 'themesCellLimiter'; main.append(section);
        section.innerHTML = '<div class="themeBox"><span class="themeBoxName">Автосервис</span></div>';
        tab.querySelector('.openedClose').onclick = e => {
            e.stopPropagation(); recoveryActions.push('close'); tab.remove(); list.remove();
            home.classList.add('select');
            if (fault === 'modal') main.insertAdjacentHTML('beforeend', '<div id="modalSurface">Вопрос</div>');
        };
        section.querySelector('.themeBoxName').onclick = () => {
            recoveryActions.push('section');
            section.insertAdjacentHTML('beforeend',
                '<div class="functionItem"><span class="functionItemBox">Заказ-наряд</span></div>');
            section.querySelector('.functionItemBox').onclick = () => {
                recoveryActions.push('open');
                home.classList.remove('select');
                const newTab = tab.cloneNode(true);
                newTab.id = tab.id.slice(0,-1)+'7'; bar.append(newTab);
                if (fault === 'reused') {main.append(list); return;}
                const fresh = list.cloneNode(true);
                fresh.id = 'page7'; main.append(fresh);
                const filter = fresh.querySelector('.trainItem');
                if (fault === 'again') return;
                filter.hidden = false;
                if (fault === 'unexpected') filter.firstChild.textContent = 'Фильтр сотрудника';
                filter.querySelector('.trainClose').onclick = () => {
                    recoveryActions.push('today');
                    filter.hidden = true;
                    const rows = fresh.querySelector('.gridBody');
                    rows.replaceChildren(...[...rows.children].map(node => node.cloneNode(true)));
                };
            };
        };
    }""", fault)


@pytest.mark.parametrize("with_search", [False, True])
@pytest.mark.chrome
def test_register_reopens_stale_today_once_and_checks_the_new_list(register, with_search):
    page, launcher, stop = register
    _old_order_list(page, "search-only" if with_search else "")
    if with_search:
        _owned_search(page)
    assert len(order_register(page, launcher, stop)) == 6
    assert page.evaluate("recoveryActions") == ["close", "section", "open", "today"]
    assert page.evaluate("[writes, opened, turns]") == [0, [], []]


@pytest.mark.parametrize("fault", [
    "dirty", "foreign", "unowned",
    "other", "extra", "search", "edit", "ambiguous", "modified", "card", "modal", "reused", "again", "unexpected",
])
@pytest.mark.chrome
def test_register_recovery_cannot_accept_an_old_or_unsafe_list(register, monkeypatch, fault):
    page, launcher, stop = register
    _old_order_list(page, fault)
    monkeypatch.setattr(register_reader, "export_native_text", lambda *a, **k: pytest.fail("unsafe export"))
    with pytest.raises(OneCReadError):
        order_register(page, launcher, stop)
    expected = {"modal": ["close"], **dict.fromkeys(("reused", "again", "unexpected"), ["close", "section", "open"])}
    assert page.evaluate("recoveryActions") == expected.get(fault, [])
    assert page.evaluate("[writes, opened, turns, closedFilters]") == [0, [], [], []]


@pytest.mark.parametrize("change", ["cancel", "field", "tab"])
@pytest.mark.chrome
def test_reopened_list_rechecked_before_removing_today(register, monkeypatch, change):
    from zakaz import one_c_register_recovery as recovery

    page, launcher, stop = register
    _old_order_list(page)
    original = recovery._list_field

    def interrupt(*args, **kwargs):
        if change == "cancel":
            stop.set()
        else:
            page.evaluate("""selector => {
                const node = document.querySelector(selector);
                node.replaceWith(node.cloneNode(true));
            }""", "#page7 input" if change == "field" else ".openedItem.select")
        return original(*args, **kwargs)

    monkeypatch.setattr(recovery, "_list_field", interrupt)
    monkeypatch.setattr(register_reader, "export_native_text", lambda *a, **k: pytest.fail("unsafe export"))
    with pytest.raises(OneCReadError):
        order_register(page, launcher, stop)
    assert page.evaluate("recoveryActions") == ["close", "section", "open"]
    assert page.locator("#page7 .trainItem").is_visible()


@pytest.mark.chrome
def test_form_drift_stops_native_export_without_page_turns(register, monkeypatch):
    page, launcher, stop = register
    native_document = register_reader.export_native_text

    def change_form(*args, **kwargs):
        page.evaluate("addFilter('Личный отбор')")
        return native_document(*args, **kwargs)

    monkeypatch.setattr(register_reader, "export_native_text", change_form)
    with pytest.raises(OneCReadError, match="Исходный список.*изменился"):
        order_register(page, launcher, stop)
    assert page.evaluate("document.querySelector('.trainItem').textContent") == "Личный отбор"
    assert page.evaluate("turns") == []


@pytest.mark.chrome
def test_cancellation_prevents_reading_and_touching_the_source(register, monkeypatch):
    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", lambda *a, **k: pytest.fail("export started"))
    stop.set()
    with pytest.raises(OneCReadError, match="отменено"):
        order_register(page, launcher, stop)


@pytest.mark.chrome
def test_preexisting_modal_is_not_touched(register):
    page, launcher, stop = register
    page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div id=modalSurface>Чужое окно</div>')")
    with pytest.raises(OneCReadError, match="Закройте дополнительное окно"):
        order_register(page, launcher, stop)
    assert page.locator("#modalSurface").inner_text() == "Чужое окно"


def _install_virtual_export_columns(page, scenario):
    page.evaluate(r"""scenario => {
        const open = window.exportDialog;
        const columns = registerHeaders.map((name, index) => ({name, index, checked:index % 2 === 0}));
        if (scenario === 'missing') columns.splice(columns.findIndex(c => c.name === 'Пробег'), 1);
        if (scenario === 'substituted') columns.find(c => c.name === 'VIN').name = 'VIN автомобиля';
        window.registerColumnPages = [];
        window.registerSubmittedHeaders = [];
        window.projectRegisterReport = () => {
            const selected = columns.filter(column => column.checked);
            window.registerSubmittedHeaders = selected.map(column => column.name);
            return [registerSubmittedHeaders, ...registerReportRows.map(row => selected.map(c => row[c.index]))]
                .map(row => row.join('\t') + '\n').join('');
        };
        window.exportDialog = () => {
            open();
            // Stock 1C places the modal over the list, not below the orders.
            document.querySelector('#fixture-output').style.cssText = 'position:fixed;inset:0 auto auto 0';
            const all = document.querySelector('#form50_CheckAll');
            const onlySelected = document.querySelector('#form50_OnlySelectedElement');
            onlySelected.onclick = () => {
                fixtureExportActions.push('only selected');
                onlySelected.classList.toggle('select');
            };
            all.insertAdjacentHTML('afterend', `
                <div class="press pressCommand" id="form50_UnckeckAll">Снять все отметки</div>
                <div class="grid" id="form50_AvailableColumnsElement">
                    <div class="gridContent" id="grid_form50_AvailableColumnsElement">
                        <div class="gridBody"></div>
                    </div>
                    <div class="scroll scrollV" id="vertScroll_form50_AvailableColumnsElement">
                        <div class="scrollArrow scrollArrowBack"></div>
                        <div class="scrollBar">
                            <div class="scrollTrack" style="width:28px;height:20px"></div>
                            <div class="scrollSlider" style="width:28px;height:8px"></div>
                            <div class="scrollTrack" style="width:28px;height:20px"></div>
                        </div>
                        <div class="scrollArrow scrollArrowNext"></div>
                    </div>
                </div>`);
            const list = document.querySelector('#form50_AvailableColumnsElement');
            const rows = list.querySelector('.gridBody');
            // The stock selector remembers the scroll position. Its last page
            // can be shorter than the others (33–43 on open, 36–45 at end).
            const stock = scenario === 'stock' || scenario === 'early-press';
            const lastArrow = scenario.startsWith('last-arrow');
            const shiftNinth = lastArrow || scenario === 'shift-ninth' || scenario === 'shift-lost';
            const width = shiftNinth ? 5 : 11, stride = width - 1;
            const maxOffset = columns.length - (stock ? 10 : width);
            let offset = stock ? 32 : 0;
            const renderColumns = () => {
                rows.replaceChildren();
                for (const column of columns.slice(offset, offset + width)) {
                    rows.insertAdjacentHTML('beforeend', `
                        <div class="gridLine">
                            <div class="gridBox">
                                <span class="gridBoxImg">
                                    <span class="checkbox zoomI" style="display:inline-block;width:16px;height:16px"></span>
                                </span>
                                <div class="gridBoxText" style="display:inline-block"></div>
                            </div>
                        </div>`);
                    const row = rows.lastElementChild;
                    row.setAttribute('rowindex', column.index);
                    const label = row.querySelector('.gridBoxText');
                    label.textContent = column.name;
                    const box = row.querySelector('.checkbox');
                    if (scenario === 'nested-title' || scenario === 'stock') {
                        const title = document.createElement('div');
                        title.className = 'gridBoxTitle';
                        label.before(title);
                        if (scenario === 'nested-title') title.append(box.parentNode);
                        title.append(label);
                    }
                    if (scenario === 'plain-title') label.replaceWith(column.name);
                    if (scenario === 'split-cell') {
                        const separate = document.createElement('div');
                        separate.className = 'gridBox';
                        separate.append(label);
                        row.append(separate);
                    }
                    if (scenario === 'double-title') label.after(label.cloneNode(true));
                    if (scenario === 'blank-title') label.style.display = 'none';
                    if (scenario === 'invisible-title') label.style.opacity = '0';
                    box.classList.toggle('select', column.checked);
                    if (stock) box.innerHTML = '<span><img class="zoomI" alt="" width="16" height="16"></span>';
                    if (scenario === 'ambiguous-box') box.after(box.cloneNode(true));
                    if (scenario === 'covered' && column.index === 0) {
                        box.style.position = 'relative';
                        const overlay = document.createElement('button');
                        overlay.style.cssText = 'position:relative;margin-left:-16px;width:16px;height:16px;z-index:1';
                        overlay.onclick = () => fixtureExportActions.push('overlay');
                        box.after(overlay);
                    }
                    const toggle = event => {
                        if (scenario === 'stock' && !event.target.matches('img.zoomI')) return;
                        fixtureExportActions.push(['column', column.name]);
                        if (scenario === 'unchecked' && column.name === 'Причина обращения (неисправности)') return;
                        column.checked = !column.checked;
                        box.classList.toggle('select', column.checked);
                        if (shiftNinth && column.index === 8 && offset === 4 && column.checked) {
                            // 1C recentres the virtual window after selecting its last row.
                            // The selected ninth field stays visible, now in rows 6–10.
                            offset = 5;
                            if (scenario === 'shift-lost') columns[0].checked = false;
                            renderColumns();
                            window.afterNinth = [...rows.children].map(row => [
                                Number(row.getAttribute('rowindex')) + 1, !!row.querySelector('.checkbox.select'),
                            ]);
                        }
                        if (scenario === 'cancelled') window.cancelRegisterExport();
                    };
                    box.onclick = toggle;
                    if (scenario === 'early-press') box.onmousedown = toggle;
                }
                list.querySelector('.scrollArrowBack').classList.toggle('disabled', offset === 0);
                list.querySelector('.scrollArrowNext').classList.toggle('disabled', offset === maxOffset);
                registerColumnPages.push(offset);
            };
            const [back, next] = list.querySelectorAll('.scrollTrack');
            if (lastArrow) {
                const arrow = list.querySelector('.scrollArrow.scrollArrowBack');
                arrow.style.cssText = 'height:18px;width:28px';
                window.arrowClicks = [];
                arrow.onclick = () => {
                    arrowClicks.push(offset);
                    offset = Math.max(0, offset - 1);
                    renderColumns();
                };
            }
            back.onclick = () => setTimeout(() => {
                if (lastArrow && offset === stride) {
                    // The last full backward turn leaves just field 1 offscreen.
                    // There is no clickable track before the slider at this point.
                    offset = 1;
                    back.style.height = '0px';
                    if (scenario === 'last-arrow-lost') columns[0].checked = false;
                    if (scenario === 'last-arrow-covered') {
                        const arrow = list.querySelector('.scrollArrowBack');
                        const cover = document.createElement('button');
                        cover.style.cssText = 'display:block;position:relative;margin-top:-18px;' +
                            'width:28px;height:18px;z-index:5';
                        cover.onclick = () => fixtureExportActions.push('overlay');
                        arrow.after(cover);
                    }
                } else {
                    offset = Math.max(0, offset - stride);
                }
                if (scenario === 'late-loss' && offset === 0) columns.at(-1).checked = false;
                renderColumns();
            }, 40);
            next.onclick = () => setTimeout(() => { offset = Math.min(maxOffset, offset + stride); renderColumns(); }, 40);
            if (scenario === 'early-press') {
                back.onmousedown = () => { offset = Math.max(0, offset - 10); renderColumns(); };
                next.onmousedown = () => { offset = Math.min(maxOffset, offset + 10); renderColumns(); };
            }
            all.onclick = () => {
                fixtureExportActions.push('all');
                columns.forEach(column => column.checked = true);
                renderColumns();
            };
            document.querySelector('#form50_UnckeckAll').onclick = () => {
                fixtureExportActions.push('none');
                columns.forEach(column => column.checked = false);
                renderColumns();
            };
            renderColumns();
        };
    }""", scenario)


def _install_native_register_dialog(page, scenario):
    from test_contract_output_regression import _DIALOG, _NATIVE_MENU

    page.evaluate("""({required, positions}) => {
        const head = grid.querySelector('.gridHead .gridLine');
        const original = [...head.children].map(node => node.innerText);
        const captions = Array.from({length: 45}, (_, index) => 'Доп. поле ' + (index + 1));
        positions.forEach((index, i) => captions[index] = required[i]);
        const valuesFor = values => captions.map(heading => {
            const index = original.indexOf(heading);
            return (index >= 0 ? values[index] : null) ?? registerExtra(values[0], heading);
        });
        const rows = [...dataPages[0], ...dataPages[1].slice(1)];
        window.registerReportRows = rows.map(valuesFor);
        window.registerHeaders = captions;
        head.replaceChildren(...line(captions).children);
        render(dataPages[0].map(valuesFor));
        grid.querySelector('.gridBody .gridLine > .gridBox:last-child').insertAdjacentHTML(
            'beforeend', '<span id="source-order-checkbox" class="checkbox zoomI"></span>');
        window.sourceOrderInputs = [];
        for (const type of ['click', 'scroll', 'wheel', 'keydown']) {
            grid.addEventListener(type, event => {
                sourceOrderInputs.push(type);
                if (event.target.id === 'source-order-checkbox') event.target.classList.toggle('select');
            }, true);
        }
        document.body.insertAdjacentHTML('afterbegin',
            '<main id="mainSurface" class="fullSize IWeb"><nav id="themesCellLimiter">1C</nav></main>');
        const surface = document.querySelector('#mainSurface'), bar = document.querySelector('#openedCell_cont');
        surface.append(bar, list, card);
        list.id = 'page6';
        const heading = list.querySelector('.toplineBoxTitle');
        heading.id = 'VW_page6headerTopLine_title';
        heading.textContent = 'Заказ-наряд';
        heading.after(heading.cloneNode(true)); heading.nextElementSibling.removeAttribute('id');
        heading.style.visibility = 'hidden';
        const caller = bar.firstElementChild;
        caller.id = 'openedCell_cmd_00000000-0000-0000-0000-000000000006';
        caller.classList.add('select'); caller.title = 'Заказ-наряд';
        caller.innerHTML = '<span class="openedItemTitle dots">Заказ-наряд</span>';
        bar.insertAdjacentHTML('beforeend', '<button id="foreign-tab" class="openedItem dots">Чужая форма</button>');
        list.insertAdjacentHTML('beforeend', '<button class="press pressCommand pressMore" ' +
            'id="form6_allActionsФормаКоманднаяПанель" onclick="actions()">Ещё</button>');
        window.view = list; window.active = 'orders';
        window.report = () => {
            document.querySelector('#modalSurface').remove();
            const data = projectRegisterReport();
            caller.classList.remove('select'); list.hidden = true;
            bar.insertAdjacentHTML('beforeend', '<button id="openedCell_cmd_00000000-0000-0000-0000-000000000009" ' +
                'class="openedItem dots select" title="Список"><span class="openedItemTitle dots">Список</span>' +
                '<i class="ico iHoverRound openedClose" title="Закрыть" ' +
                'style="display:inline-block;width:12px;height:12px"></i></button>');
            const reportTab = bar.lastElementChild;
            surface.insertAdjacentHTML('beforeend', '<section id="page9"><h1 class="toplineBoxTitle" ' +
                'id="VW_page9headerTopLine_title" title="Список">Список</h1>' +
                '<textarea class="textDoc" id="form9_TextDocument"></textarea></section>');
            const reportPage = surface.lastElementChild;
            reportPage.querySelector('textarea').value = data;
            reportTab.querySelector('.openedClose').onclick = () => {
                reportTab.remove(); reportPage.remove(); caller.classList.add('select'); list.hidden = false;
            };
        };
    }""", {
        "required": list(REGISTER_COLUMNS),
        "positions": [0, 1, 8, 12, 13, 22, 35] if scenario.startswith("last-arrow") or scenario in (
            "stock", "early-press", "shift-ninth", "shift-lost",
        )
        else [0, 1, 9, 10, 20, 34, 44],
    })
    page.evaluate(_NATIVE_MENU)
    page.evaluate(_DIALOG, {"onlySelected": scenario == "selected-only", "caption": "Вывести список"})
    _install_virtual_export_columns(page, scenario)


@pytest.mark.parametrize("scenario", ["shift-ninth", "shift-lost"])
@pytest.mark.chrome
def test_five_visible_columns_recentre_after_ninth_mark_and_recheck_before_submit(register, monkeypatch, scenario):
    from zakaz.contract_check_browser import export_native_text

    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", export_native_text)
    _install_native_register_dialog(page, scenario)
    if scenario == "shift-lost":
        with pytest.raises(OneCReadError, match="колонки заказ-нарядов изменились"):
            order_register(page, launcher, stop)
    else:
        rows = order_register(page, launcher, stop)
        assert len(rows) == 6
    assert page.evaluate("afterNinth") == [[6, False], [7, False], [8, False], [9, True], [10, False]]
    actions = page.evaluate("fixtureExportActions")
    assert [action[1] for action in actions if isinstance(action, list)] == list(REGISTER_COLUMNS)
    assert actions.count("none") == 1 and "all" not in actions
    offsets = page.evaluate("registerColumnPages")
    assert offsets[:4] == [0, 0, 4, 5]
    assert max(offsets) == 40 and offsets[-1] == 0
    if scenario == "shift-lost":
        assert "submit" not in actions and actions[-1] == "cancel"
        assert page.evaluate("registerSubmittedHeaders") == []
    else:
        assert actions.count("submit") == 1 and actions[-1] == "submit"
        assert page.evaluate("registerSubmittedHeaders") == list(REGISTER_COLUMNS)
    assert page.evaluate("[sourceOrderInputs,turns,writes]") == [[], [], 0]
    assert page.locator("#page6").is_visible() and not page.locator("#page9, #modalSurface").count()


@pytest.mark.parametrize("scenario", ["last-arrow", "last-arrow-lost", "last-arrow-covered"])
@pytest.mark.chrome
def test_last_column_arrow_proves_the_first_mark_before_submit(register, monkeypatch, scenario):
    from zakaz.contract_check_browser import export_native_text

    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", export_native_text)
    _install_native_register_dialog(page, scenario)
    if scenario == "last-arrow":
        assert len(order_register(page, launcher, stop)) == 6
    else:
        reason = ("колонки заказ-нарядов изменились" if scenario == "last-arrow-lost"
                  else "переход назад.*control-unavailable")
        with pytest.raises(OneCReadError, match=reason):
            order_register(page, launcher, stop)
    actions = page.evaluate("fixtureExportActions")
    offsets = page.evaluate("registerColumnPages")
    assert max(offsets) == 40
    assert [action[1] for action in actions if isinstance(action, list)] == list(REGISTER_COLUMNS)
    assert "overlay" not in actions and "all" not in actions and actions.count("none") == 1
    if scenario == "last-arrow-covered":
        assert offsets[-2:] == [4, 1] and page.evaluate("arrowClicks") == []
    else:
        assert offsets[-3:] == [4, 1, 0] and page.evaluate("arrowClicks") == [1]
    if scenario == "last-arrow":
        assert actions.count("submit") == 1 and actions[-1] == "submit"
        assert page.evaluate("registerSubmittedHeaders") == list(REGISTER_COLUMNS)
    else:
        assert "submit" not in actions and actions[-1] == "cancel"
        assert page.evaluate("registerSubmittedHeaders") == []
    assert page.evaluate("[sourceOrderInputs,turns,writes]") == [[], [], 0]
    assert page.locator("#page6").is_visible() and not page.locator("#page9, #modalSurface").count()


@pytest.mark.chrome
def test_offscreen_column_lost_after_reverse_check_is_rejected_by_file_header(register, monkeypatch):
    from zakaz import contract_check_browser as browser

    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", browser.export_native_text)
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 4)
    monkeypatch.setattr(browser, "_JOURNAL_SETTLE_SECONDS", 0.1)
    _install_native_register_dialog(page, "late-loss")
    with pytest.raises(OneCReadError, match="Состав колонок выгрузки"):
        order_register(page, launcher, stop)
    assert page.evaluate("registerSubmittedHeaders") == list(REGISTER_COLUMNS[:-1])
    assert page.evaluate("fixtureExportActions").count("submit") == 1
    assert "all" not in page.evaluate("fixtureExportActions")
    assert page.evaluate("sourceOrderInputs") == []
    assert page.locator("#page6").is_visible()
    assert not page.locator("#page9, #modalSurface").count()


def _retain_native_today(page):
    page.evaluate("""() => {
        addFilter('Сегодня');
        const chip = document.querySelector('.trainItem');
        chip.querySelector('.trainClose').onclick = () => {
            chip.hidden = true;
            body.replaceChildren(...[...body.children].map(node => node.cloneNode(true)));
        };
    }""")


@pytest.mark.chrome
def test_retained_today_disappearing_during_output_invalidates_the_result(register, monkeypatch):
    from zakaz.contract_check_browser import export_native_text

    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", export_native_text)
    _install_native_register_dialog(page, "success")
    _retain_native_today(page)
    page.evaluate("""() => {
        const original = window.report;
        window.report = () => {
            original();
            document.querySelector('.trainItem').remove();
        };
    }""")
    # The origin changed while the report was mounting. An unconfirmed tab
    # must not be closed on the assumption it still belongs to this read.
    with pytest.raises(OneCReadError, match="Не подтверждён возврат"):
        order_register(page, launcher, stop)
    assert page.evaluate("fixtureExportActions").count("submit") == 1
    assert page.locator("#foreign-tab").count() == 1
    assert page.locator("#page6").count() == 1
    assert page.locator("#page9").is_visible()
    assert not page.locator("#modalSurface").count()
    assert page.evaluate("turns") == []


@pytest.mark.parametrize("scenario, error", [
    ("success", None),
    ("stock", None),
    ("nested-title", None),
    ("plain-title", None),
    ("split-cell", "чтение списка.*cell.*cells=2"),
    ("double-title", "чтение списка.*label.*labels=2"),
    ("blank-title", "чтение списка.*label"),
    ("invisible-title", "чтение списка.*label"),
    ("early-press", None),
    ("ambiguous-box", "чтение списка.*checkbox"),
    ("covered", "отметка поля 1.*control-unavailable"),
    ("retained-today", None),
    ("missing", "[Кк]олон"),
    ("substituted", "[Кк]олон"),
    ("unchecked", "отметка поля 35"),
    ("selected-only", "Только выделенные|только выделенных"),
    ("cancelled", "отменено"),
])
@pytest.mark.chrome
def test_native_text_round_trip_closes_only_its_document_or_dialog(register, monkeypatch, scenario, error):
    from zakaz.contract_check_browser import export_native_text

    page, launcher, stop = register
    monkeypatch.setattr(register_reader, "export_native_text", export_native_text)
    if scenario == "cancelled":
        page.expose_function("cancelRegisterExport", stop.set)
    _install_native_register_dialog(page, scenario)
    if scenario == "retained-today":
        _retain_native_today(page)
    assert len(page.evaluate("registerHeaders")) == 45
    source_rows = page.locator("#page6 .gridBody .gridLine").all_text_contents()

    if error:
        with pytest.raises(OneCReadError, match=error):
            order_register(page, launcher, stop)
        actions = page.evaluate("fixtureExportActions")
        assert actions[-1] == "cancel"
        assert "submit" not in actions
        assert page.evaluate("registerSubmittedHeaders") == []
        if scenario in ("ambiguous-box", "split-cell", "double-title", "blank-title", "invisible-title"):
            assert "none" not in actions
            assert not any(isinstance(action, list) for action in actions)
        if scenario == "covered":
            assert "overlay" not in actions
            assert not any(isinstance(action, list) for action in actions)
        if scenario == "unchecked":
            assert ["column", "Причина обращения (неисправности)"] in actions
        if scenario == "cancelled":
            assert stop.is_set()
    else:
        rows = {order.number: order for order in order_register(page, launcher, stop)}
        actions = page.evaluate("fixtureExportActions")
        assert actions[-1] == "submit"
        assert actions.count("none") == 1
        assert page.evaluate("registerSubmittedHeaders") == list(REGISTER_COLUMNS)
        assert {action[1] for action in actions if isinstance(action, list)} == set(REGISTER_COLUMNS)
        pages = page.evaluate("registerColumnPages")
        if scenario in ("stock", "early-press"):
            assert pages == [32, 22, 12, 2, 0, 0, 10, 20, 30, 35, 25, 15, 5, 0]
            assert len([a for a in actions if isinstance(a, list)]) == 7
        else:
            assert list(dict.fromkeys(pages))[:5] == [0, 10, 20, 30, 34]
        assert pages[-1] == 0
        assert set(rows) == {"Т-001", "Т-002", "Т-003", "Т-004", "Т-005", "ЧУЖОЙ"}
        assert rows["Т-002"].reason == "Диагностика Проверить фильтр"
        assert rows["Т-002"].vin == "WVWZZZ1JZXW000001"
        assert rows["Т-002"].mileage == 100095
        assert rows["Т-002"].total == Decimal("700.00")
        assert rows["Т-002"].works == ()
    assert "all" not in actions
    assert "only selected" not in actions
    assert page.evaluate("turns") == []
    assert page.evaluate("sourceOrderInputs") == []
    assert page.locator("#source-order-checkbox.select").count() == 0
    assert page.locator("#page6 .gridBody .gridLine").all_text_contents() == source_rows
    assert page.locator("#foreign-tab").count() == 1
    assert page.locator("#page6").is_visible() and page.locator("#page9").count() == 0
    assert page.locator("#fixture-output, #modalSurface").count() == 0


def test_register_uses_bounded_queue_job(tmp_path):
    stopped = threading.Event()

    class Backend:
        def start(self):
            pass

        def pump(self):
            stopped.wait(0.005)

        def order_register(self, cancelled):
            assert cancelled.wait(2)
            stopped.set()
            return ()

        def close(self):
            pass

    reader = OneCReadWorker(tmp_path, tmp_path, "", _backend_factory=Backend, _register_timeout=0.1)
    async def run():
        try:
            with pytest.raises(OneCReadError):
                await reader.order_register()
            assert await asyncio.to_thread(stopped.wait, 2)
        finally:
            await reader.close()

    # Sync Playwright runs its own loop in the fixture's thread.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(asyncio.run, run()).result(timeout=5)
