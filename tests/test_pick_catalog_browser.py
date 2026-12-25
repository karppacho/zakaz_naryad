"""Opt-in Edge checks for the native Alpha catalogue export on synthetic tabs."""

import base64
from io import BytesIO

import pytest
from openpyxl import Workbook
from test_contract_check_edge import pytestmark  # noqa: F401 - opt-in Edge checks
from test_driver_browser import driver_browser  # noqa: F401 - isolated browser process
from test_fleet_excel_browser import browser  # noqa: F401 - fixture uses driver_browser
from test_one_c_fleet import _navigation_fixture, background_directory  # noqa: F401

from zakaz.one_c_worker import OneCReadError

_FILENAME = "fixture-materials.xlsx"
_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_HEADERS = ("Наименование", "Код", "Бренд", "Артикул", "Услуга")
_MATERIALS = (
    ("Фильтр", "0004", "Марка 1", "R-002", "Нет"),
    ("Уплотнение", "", "", "R-003", "Нет"),
    ("Масло", "", "", "", "Нет"),
)
_WORKS = (
    ("Фикстурная работа", "", "", "", "Да"),
    ("Фикстурная замена", "", "", "", "Да"),
)
_MATERIAL_WITH_SEPARATED_TABS = ("Деталь", "", " \tБренд", "AB\t42", "Нет")

_CATALOG_FORM = r"""({
    mode, fault, headers, materialRows, workRows, nativeText, payload, mime, filename, reportRowCount
}) => {
    const trace = window.catalogTest = {filters: [], picker: [], export: [], groups: []};
    document.head.insertAdjacentHTML('beforeend', `<style>
        .checkbox.zoomI {display:inline-block;width:12px;height:12px}
    </style>`);
    theme.textContent = 'Склад';
    link.textContent = 'Номенклатура';
    const title = fleet.querySelector('.toplineBoxTitle');
    const formPage = document.createElement('div');
    formPage.id = 'page6';
    formPage.className = 'fullSize IWeb';
    fleet.before(formPage);
    formPage.append(fleet);
    title.id = 'VW_page6headerTopLine_title';
    title.title = title.textContent = 'Номенклатура';
    document.getElementById('form6_ДругаяТаблица').remove();

    const show = window.showFleet;
    window.showFleet = () => {
        show();
        const tab = document.getElementById(fleetTabId);
        tab.title = tab.querySelector('.openedItemTitle').textContent = 'Номенклатура';
    };

    const headings = fleet.querySelector('.gridHead .gridLine');
    headings.replaceChildren(...headers.map(label => {
        const cell = document.createElement('span');
        cell.className = 'gridBox';
        cell.textContent = label;
        return cell;
    }));
    const catalogGrid = document.getElementById('form6_Список');
    const renderRows = window.render;
    window.render = index => {
        renderRows(index);
        if (reportRowCount) {
            catalogGrid.setAttribute('role', 'grid');
            headings.setAttribute('aria-rowindex', '1');
            // Header + rows, excluding one overlapped data row per additional page.
            catalogGrid.setAttribute('aria-rowcount', 1 + window.pages.flat().length - (window.pages.length - 1));
        }
        for (const row of body.querySelectorAll('.gridLine:not(.gridLineEmpty)')) {
            const flag = row.lastElementChild;
            const selected = flag.textContent === 'Да' ? ' select' : '';
            flag.innerHTML = '<div class="gridBoxImg"><div class="checkbox zoomI checkboxReadOnly'
                + selected + '"></div></div>';
        }
    };
    fleet.querySelector('button.check').parentElement.remove();  // Remove vehicle-only filter.
    const toolbar = document.createElement('div');
    toolbar.innerHTML = [
        ['Материалы', 'Материалы'], ['Услуги', 'Услуги'],
        ['Инструмент', 'Инструмент'], ['СОстатками', 'С остатками'],
    ].map(([key, label]) => {
        const id = 'form6_Фильтр' + key;
        return `<div id="${id}" class="checkbox zoomI" title="${label}"></div>
                <span id="${id}#title_text">${label}</span>`;
    }).join('') + `<input id="form6_ФильтрСклад_i0"><input id="form6_ПоискПоШтрихкоду_i0">`;
    fleet.prepend(toolbar);
    const materials = document.getElementById('form6_ФильтрМатериалы');
    const works = document.getElementById('form6_ФильтрУслуги');
    const other = document.getElementById('form6_ФильтрИнструмент');
    if (fault === 'filter') other.classList.add('select');
    if (fault === 'search') fleet.querySelector('input[id$="СтрокаПоиска_i0"]').value = 'Введённый поиск';
    if (fault === 'warehouse') document.getElementById('form6_ФильтрСклад_i0').value = 'Чужой склад';
    if (fault === 'barcode') document.getElementById('form6_ПоискПоШтрихкоду_i0').value = '12345';
    const pagesFor = list => list.length <= 2 ? [list] : [list.slice(0, 2), list.slice(1)];
    const unfiltered = [...materialRows, ...workRows];
    window.pages = pagesFor(unfiltered);
    render(0);
    for (const button of toolbar.querySelectorAll('.checkbox')) {
        button.onclick = () => {
            const enabled = button.classList.toggle('select');
            trace.filters.push([button.id, enabled]);
            const activeRows = materials.classList.contains('select') ? materialRows
                : works.classList.contains('select') ? workRows : unfiltered;
            window.pages = pagesFor(activeRows);
            render(enabled && fault === 'retained' ? 1 : 0);
        };
    }

    const treeRows = ['Номенклатура', 'Автоработы'].map((name, index) => {
        const selected = index === Number(fault === 'group') ? ' select' : '';
        return `<div class="gridLine"><div class="gridBox gridBoxTree${selected}">
            <div class="gridBoxTitle${selected}"><span class="gridBoxText">${name}</span></div>
        </div></div>`;
    }).join('');
    fleet.insertAdjacentHTML('beforeend', `<aside><div>Группа</div>
        <div id="form6_Дерево" class="grid"><div class="gridContent"><div class="gridBody">
            ${treeRows}
        </div></div></div></aside>`);
    for (const entry of document.querySelectorAll('#form6_Дерево .gridBoxText')) {
        entry.onclick = () => trace.groups.push(entry.textContent);
    }

    const more = fleet.querySelector('.pressMore');
    const menuId = more.id + '_submenu';
    window.nativeText = nativeText;
    function dismissMenu() {
        document.getElementById(menuId)?.remove();
        more.classList.remove('pressChecked');
    }
    function download() {
        const bytes = Uint8Array.from(atob(payload), char => char.charCodeAt(0));
        const url = URL.createObjectURL(new Blob([bytes], {type: mime}));
        const anchor = document.createElement('a');
        anchor.href = url;
        anchor.download = filename;
        anchor.click();
    }
    function openPicker() {
        const boxes = headers.map((label, index) =>
            `<label><input type="checkbox" ${index === 0 ? 'checked' : ''}>${label}</label>`).join('');
        document.getElementById('mainSurface').insertAdjacentHTML('beforeend', `
            <div id="modalSurface" class="surface surfaceBlack" style="min-height:1px"></div>
            <div id="VW_page5ps0" class="fullSize IWeb"
                 style="position:fixed;top:3em;left:2em;background:white;z-index:10">
                <div id="VW_page5ps0headerTopLine" class="frameTopline">
                    <div class="toplineBox">Выберите поля к выгрузке</div>
                </div>
                <div class="absolute"><div id="form8_container" class="IWeb">
                    <div id="form8_mainGroup" class="mainGroup fullSize">
                        <div id="form8_ФормаКоманднаяПанель">
                            <button id="form8_ФормаОк" class="press pressCommand pressDefault">Ок</button>
                            <button id="form8_ФормаОтмена" class="press pressCommand">Отмена</button>
                        </div>
                        <div id="form8_СписокРеквизитовКоманднаяПанель">
                            <button class="press pressCommand" id="form8_СписокРеквизитовВыбратьВсе" title="Выбрать все">Все</button>
                            <button class="press pressCommand" id="form8_СписокРеквизитовСнятьВсе" title="Снять все">Снять все</button>
                        </div>
                        <div id="form8_СписокРеквизитов" class="grid">${boxes}</div>
                    </div>
                </div></div>
            </div>`);
        const picker = document.getElementById('VW_page5ps0');
        const fields = [...picker.querySelectorAll('input')];
        const bind = (id, action) => picker.querySelector('#form8_' + id).onclick = action;
        const close = () => {
            picker.remove();
            document.getElementById('modalSurface').remove();
        };
        trace.picker.push('open');
        bind('СписокРеквизитовВыбратьВсе', () => {
            trace.picker.push('all');
            fields.forEach(input => { input.checked = true; });
        });
        bind('СписокРеквизитовСнятьВсе', () => {
            trace.picker.push('clear');
            fields.forEach(input => { input.checked = false; });
        });
        bind('ФормаОк', () => {
            trace.picker.push('ok');
            if (fields.every(input => input.checked)) download();
            close();
        });
        bind('ФормаОтмена', close);
    }
    window.showExportMenu = () => {
        if (document.getElementById(menuId)) return dismissMenu();
        outputActions.push('more');
        more.classList.add('pressChecked');
        const menu = document.createElement('div');
        menu.id = menuId;
        menu.className = 'cloud panelsBorder panelsShadow jumpsV zoom100';
        menu.innerHTML = '<div class="frameSubmenu"><div class="submenu"></div></div>';
        const commands = menu.querySelector('.submenu');
        function add(id, caption, dispatch) {
            const block = document.createElement('div');
            block.id = 'form6_popup_Форма' + id;
            block.className = 'submenuBlock';
            const control = document.createElement('button');
            control.className = 'submenuName';
            control.textContent = caption;
            control.onclick = () => {
                trace.export.push([caption, materials.classList.contains('select'), works.classList.contains('select')]);
                trace.exportRowCount = catalogGrid.getAttribute('aria-rowcount');
                dispatch(control);
            };
            block.append(control);
            commands.append(block);
        }
        add('ВывестиСписок', 'Вывести список...', control => {
            more.classList.remove('pressChecked');
            showExport(control);
        });
        if (mode !== 'text') {
            add('СохранитьВExcel', 'Сохранить в Excel', () => {
                dismissMenu();
                if (mode === 'picker') openPicker();
                else download();
            });
        }
        fleet.append(menu);
    };
}"""


def _xlsx(rows):
    with BytesIO() as data:
        workbook = Workbook()
        try:
            sheet = workbook.active
            sheet.title = "Номенклатура"
            sheet.append(_HEADERS)
            for row in rows:
                sheet.append(row)
            workbook.save(data)
        finally:
            workbook.close()
        return data.getvalue()


def _prepare_catalog(
    page, *, kind="materials", mode="direct", fault="", material_rows=_MATERIALS, export_rows=None,
    report_row_count=False, origin="home",
):
    page.reload()
    _navigation_fixture(page, origin)
    if export_rows is None:
        export_rows = material_rows if kind == "materials" else _WORKS
    if fault == "different-tail":
        export_rows = (*_MATERIALS[:2], ("Другая карточка", "", "", "", "Нет"))
    if fault == "wrong-kind":
        export_rows = _WORKS
    text_rows = (_HEADERS, *export_rows, (str(len(export_rows)), "", "", "", ""))
    downloads = []
    page.on("download", lambda download: downloads.append(download.suggested_filename))
    page.evaluate(_CATALOG_FORM, {
        "mode": mode,
        "fault": fault,
        "headers": _HEADERS,
        "materialRows": material_rows,
        "workRows": _WORKS,
        "nativeText": "\n".join("\t".join(row) for row in text_rows),
        "payload": base64.b64encode(_xlsx(export_rows)).decode("ascii"),
        "mime": _MIME,
        "filename": _FILENAME,
        "reportRowCount": report_row_count,
    })
    return downloads


@pytest.fixture
def background_catalog(background_directory, monkeypatch):  # noqa: F811
    from playwright.sync_api import ElementHandle, Locator, Page

    def unexpected(*args, **kwargs):
        pytest.fail("Background catalogue export used browser input or activated another browser tab")

    monkeypatch.setattr(Locator, "click", unexpected)
    monkeypatch.setattr(ElementHandle, "click", unexpected)
    monkeypatch.setattr(Page, "bring_to_front", unexpected)
    return background_directory


def _assert_restored(tabs):
    page = tabs["Alpha"]
    assert page.locator(".openedItem.select").inner_text() == "Начальная страница"
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert page.locator("#modalSurface, #VW_page5ps0").count() == 0
    assert page.locator("#form6_ФильтрМатериалы.select, #form6_ФильтрУслуги.select").count() == 0
    assert page.evaluate("catalogTest.groups") == []
    assert all(tab.evaluate("actions.length + outputActions.length") == 0
               for other, tab in tabs.items() if other != "Alpha")


@pytest.mark.parametrize(("mode", "source", "command"), [
    ("direct", "xlsx", "Сохранить в Excel"),
    ("picker", "xlsx", "Сохранить в Excel"),
    ("text", "text", "Вывести список..."),
])
def test_pick_catalog_materials_verifies_native_list_and_restores_home(background_catalog, mode, source, command):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    downloads = _prepare_catalog(page, mode=mode)

    result = session.pick_catalog(stop, kind="materials")

    assert result.rows == tuple((name, code, article) for name, code, _, article, _ in _MATERIALS)
    assert result.expected_count == len(_MATERIALS)
    assert result.source == source
    assert downloads == ([_FILENAME] if source == "xlsx" else [])
    assert page.evaluate("catalogTest.export") == [[command, True, False]]
    assert page.evaluate("catalogTest.picker") == (["open", "all", "ok"] if mode == "picker" else [])
    assert page.evaluate("catalogTest.filters") == [["form6_ФильтрМатериалы", True], ["form6_ФильтрМатериалы", False]]
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


def test_pick_catalog_works_reads_service_filter_not_a_group(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    downloads = _prepare_catalog(page, kind="works", mode="text")

    result = session.pick_catalog(stop, kind="works")

    assert result.rows == tuple((name, code, article) for name, code, _, article, _ in _WORKS)
    assert result.expected_count == len(_WORKS)
    assert result.source == "text"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", False, True]]
    assert page.evaluate("catalogTest.filters") == [["form6_ФильтрУслуги", True], ["form6_ФильтрУслуги", False]]
    assert page.locator("#form6_Дерево .gridBoxTitle.select .gridBoxText").text_content() == "Номенклатура"
    _assert_restored(tabs)


@pytest.mark.parametrize("hidden", [True, False])
def test_pick_catalog_returns_to_text_only_order_heading_without_changing_filters(background_catalog, hidden):
    from zakaz import one_c_list

    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, kind="works", mode="text", origin="orders")
    page.evaluate("""hidden => {
        const form = document.createElement('div');
        form.id = 'page7';
        orders.before(form);
        form.append(orders);
        orders.querySelector('h1').removeAttribute('title');
        orders.insertAdjacentHTML('beforeend', `<div id="form7_СписокСостояниеПросмотра">
            <div class="trainItem">Сегодня<button class="trainClose" title="Закрыть"></button></div></div>`);
        window.originalChip = orders.querySelector('.trainItem');
        originalChip.hidden = hidden;
        originalChip.onclick = () => originalChip.remove();
    }""", hidden)
    field = page.locator(one_c_list._SEARCH)
    assert one_c_list._scan(field, "", "identity")["state"] == "ready"

    for kind, values in (("works", _WORKS), ("materials", _MATERIALS)):
        rows = (_HEADERS, *values, (str(len(values)), "", "", "", ""))
        page.evaluate("text => window.nativeText=text", "\n".join("\t".join(row) for row in rows))
        assert len(session.pick_catalog(stop, kind=kind).rows) == len(values)
        assert page.locator(".openedItem.select").inner_text() == "Заказ-наряд"
        assert page.evaluate("originalChip === orders.querySelector('.trainItem')")
        assert page.evaluate("originalChip.hidden") is hidden
        assert field.input_value() == ""
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore", "restore"]


@pytest.mark.parametrize(("fault", "reason"), [
    ("orders.querySelector('input').focus()", "editor"),
    ("orders.querySelector('h1').title = 'Чужой заголовок'", "order_form"),
    ("orders.querySelector('.gridBox').remove()", "order_form"),
    ("orders.querySelector('h1').removeAttribute('title')", "order_form"),
    ("theme.textContent = 'Автопарк'", "section"),
])
def test_pick_catalog_navigation_refuses_unsafe_origin_with_safe_reason(background_catalog, caplog, fault, reason):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, kind="works", mode="text", origin="orders")
    page.evaluate(fault)
    with caplog.at_level("INFO", logger="zakaz.one_c_fleet"), pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="works")
    assert failed.value.catalog_stage == "navigation"
    assert f"selection navigation refused: reason={reason}" in caplog.text
    assert "Чужой заголовок" not in caplog.text
    assert page.evaluate("navigationActions") == []
    assert page.evaluate("catalogTest.filters") == []
    assert page.evaluate("catalogTest.export") == []


@pytest.mark.parametrize("fault", ["filter", "search", "group", "warehouse", "barcode"])
def test_pick_catalog_refuses_existing_operator_filters_before_export(background_catalog, fault):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    downloads = _prepare_catalog(page, fault=fault)

    with pytest.raises(OneCReadError):
        session.pick_catalog(stop, kind="materials")

    assert downloads == []
    assert page.evaluate("catalogTest.export") == []
    assert page.evaluate("catalogTest.filters") == []
    assert page.locator("#form6_ФильтрИнструмент.select").count() == int(fault == "filter")
    assert page.locator("#form6_ФормаКоманднаяПанельСписокСтрокаПоиска_i0").input_value() == (
        "Введённый поиск" if fault == "search" else ""
    )
    assert page.locator("#form6_ФильтрСклад_i0").input_value() == ("Чужой склад" if fault == "warehouse" else "")
    assert page.locator("#form6_ПоискПоШтрихкоду_i0").input_value() == ("12345" if fault == "barcode" else "")
    assert page.locator("#form6_Дерево .gridBoxTitle.select .gridBoxText").text_content() == (
        "Автоработы" if fault == "group" else "Номенклатура"
    )
    _assert_restored(tabs)


def test_pick_catalog_rejects_mismatch_beyond_first_visible_page(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    downloads = _prepare_catalog(page, fault="different-tail")
    assert page.locator("#form6_Список").get_attribute("aria-rowcount") is None

    with pytest.raises(OneCReadError):
        session.pick_catalog(stop, kind="materials")

    assert downloads == [_FILENAME]
    assert page.evaluate("catalogTest.export") == [["Сохранить в Excel", True, False]]
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


def test_pick_catalog_preserves_literal_quotes_and_invisible_characters_in_grid(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    rows = (*_MATERIALS, ('"Корпус"', "", "Марка", "", "Нет"),
            ("Фильтр\ufeffДВС", "003", "", "A-1", "Нет"))
    downloads = _prepare_catalog(page, mode="text", material_rows=rows, report_row_count=True)
    result = session.pick_catalog(stop, kind="materials")
    assert result.rows == tuple((name, code, article) for name, code, _, article, _ in rows)
    assert result.expected_count == len(rows)
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    _assert_restored(tabs)


@pytest.mark.parametrize(("name", "display"), [
    ("Деталь А", "Деталь Б"),
    ("Деталь А", "Деталь\ufeffА"),
    ("Деталь А", "Деталь\x1fА"),
])
def test_pick_catalog_refuses_changed_name_even_if_both_ids_are_empty(background_catalog, caplog, name, display):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    tail = ("", "Марка", "", "Нет")
    _prepare_catalog(page, mode="text", material_rows=(*_MATERIALS, (display, *tail)),
                     export_rows=(*_MATERIALS, (name, *tail)), report_row_count=True)
    with caplog.at_level("INFO"), pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="materials")
    assert failed.value.catalog_stage == "compare-grid"
    assert "field_matches=[0, 1, 1]" in caplog.text
    assert "Деталь" not in caplog.text
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    _assert_restored(tabs)


@pytest.fixture(params=[1, 2], ids=["one-tab", "two-tabs"])
def tabbed_material_rows(request):
    tabs = "\t" * request.param
    tail = (f"Масло{tabs}синтетическое", "0007", "Марка 2", "00042", "Нет")
    grid_tail = ("Масло синтетическое", *tail[1:])
    return (*_MATERIALS, grid_tail), (*_MATERIALS, tail)


def test_pick_catalog_preserves_raw_name_tabs_and_identifiers(background_catalog, tabbed_material_rows):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    material_rows, export_rows = tabbed_material_rows
    downloads = _prepare_catalog(
        page, mode="text", material_rows=material_rows, export_rows=export_rows, report_row_count=True,
    )

    result = session.pick_catalog(stop, kind="materials")

    assert result.rows == tuple((name, code, article) for name, code, _, article, _ in export_rows)
    assert result.expected_count == len(material_rows)
    assert result.source == "text"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    assert page.evaluate("catalogTest.exportRowCount") == str(len(material_rows) + 1)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


@pytest.mark.parametrize(("column", "old", "new"), [
    pytest.param(0, "синтетическое", "минеральное", id="name"),
    pytest.param(1, "0007", "007", id="code"),
    pytest.param(3, "00042", "0042", id="article"),
])
def test_pick_catalog_rejects_raw_tab_tail_mismatch_with_row_count(
    background_catalog, tabbed_material_rows, column, old, new,
):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    material_rows, export_rows = tabbed_material_rows
    different_tail = list(export_rows[-1])
    different_tail[column] = different_tail[column].replace(old, new)
    downloads = _prepare_catalog(
        page, mode="text", material_rows=material_rows, export_rows=(*export_rows[:-1], different_tail),
        report_row_count=True,
    )

    with pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="materials")

    assert failed.value.catalog_stage == "compare-grid"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    assert page.evaluate("catalogTest.exportRowCount") == str(len(material_rows) + 1)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


@pytest.mark.parametrize(("export_name", "export_brand"), [
    pytest.param("\tМасло синтетическое", "Марка 2", id="leading-name-tab"),
    pytest.param("Масло синтетическое\t", "Марка 2", id="trailing-name-tab"),
    pytest.param("Масло синтетическое", "Марка\t2", id="inner-brand-tab"),
    pytest.param("Масло\nсинтетическое", "Марка 2", id="inner-name-lf"),
    pytest.param("Масло синтетическое\n", "Марка 2", id="trailing-name-lf-before-tab"),
])
def test_pick_catalog_matches_wide_text_tail_to_visible_row(background_catalog, export_name, export_brand):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    material_rows = (*_MATERIALS, ("Масло синтетическое", "0007", "Марка 2", "00042", "Нет"))
    export_rows = (*_MATERIALS, (export_name, "0007", export_brand, "00042", "Нет"))
    downloads = _prepare_catalog(
        page, mode="text", material_rows=material_rows, export_rows=export_rows, report_row_count=True,
    )

    result = session.pick_catalog(stop, kind="materials")

    assert result.rows == tuple((name.strip(), code, article) for name, code, _, article, _ in export_rows)
    assert result.expected_count == len(material_rows)
    assert result.source == "text"
    assert downloads == []
    assert page.evaluate("catalogTest.exportRowCount") == str(len(material_rows) + 1)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


def test_pick_catalog_rejects_unmatched_lf_prefix_in_text_tail(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    grid_tail = ("Масло синтетическое", "0007", "Марка 2", "00042", "Нет")
    export_tail = ("Лишний текст\nМасло синтетическое", *grid_tail[1:])
    downloads = _prepare_catalog(
        page, mode="text", material_rows=(*_MATERIALS, grid_tail), export_rows=(*_MATERIALS, export_tail),
        report_row_count=True,
    )

    with pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="materials")

    assert failed.value.catalog_stage == "compare-grid"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    assert page.evaluate("catalogTest.exportRowCount") == str(len(_MATERIALS) + 2)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


def test_pick_catalog_preserves_article_with_separated_tabs_in_text_tail(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    material_rows = (*_MATERIALS, ("Деталь", "", "Бренд", "AB 42", "Нет"))
    export_rows = (*_MATERIALS, _MATERIAL_WITH_SEPARATED_TABS)
    downloads = _prepare_catalog(
        page, mode="text", material_rows=material_rows, export_rows=export_rows, report_row_count=True,
    )

    result = session.pick_catalog(stop, kind="materials")

    assert result.rows == tuple((name, code, article) for name, code, _, article, _ in export_rows)
    assert result.expected_count == len(material_rows)
    assert result.source == "text"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    assert page.evaluate("catalogTest.exportRowCount") == str(len(material_rows) + 1)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


@pytest.mark.parametrize("grid_article", [
    pytest.param("AB 43", id="different-article"),
    pytest.param("42", id="article-prefix-shifted-into-brand"),
])
def test_pick_catalog_rejects_mismatched_article_with_separated_tabs_in_text_tail(background_catalog, grid_article):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    material_rows = (*_MATERIALS, ("Деталь", "", "Бренд", grid_article, "Нет"))
    downloads = _prepare_catalog(
        page, mode="text", material_rows=material_rows, export_rows=(*_MATERIALS, _MATERIAL_WITH_SEPARATED_TABS),
        report_row_count=True,
    )

    with pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="materials")

    assert failed.value.catalog_stage == "compare-grid"
    assert downloads == []
    assert page.evaluate("catalogTest.export") == [["Вывести список...", True, False]]
    assert page.evaluate("catalogTest.exportRowCount") == str(len(material_rows) + 1)
    assert "next" in page.evaluate("nav")
    _assert_restored(tabs)


def test_pick_catalog_returns_to_start_if_1c_retains_the_selected_material(background_catalog):
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, mode="text", fault="retained")
    result = session.pick_catalog(stop, kind="materials")
    assert result.expected_count == len(_MATERIALS)
    assert page.evaluate("nav") == ["first", "next"]
    _assert_restored(tabs)


def test_wrong_service_flag_in_text_aborts_before_paging(background_catalog, monkeypatch):
    monkeypatch.setattr("zakaz.contract_check_browser._REPORT_SECONDS", 10)
    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, mode="text", fault="wrong-kind")
    with pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="materials")
    assert failed.value.catalog_stage == "parse"
    assert not page.evaluate("nav")
    _assert_restored(tabs)


def test_cancel_after_filter_change_restores_without_export(background_catalog, monkeypatch):
    from zakaz import one_c_pick_catalog as catalog

    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, mode="text")
    toggle = catalog._toggle

    def interrupt(*args, **kwargs):
        toggle(*args, **kwargs)
        if kwargs["enable"]:
            stop.set()

    monkeypatch.setattr(catalog, "_toggle", interrupt)
    with pytest.raises(OneCReadError, match="отменено"):
        session.pick_catalog(stop, kind="materials")
    assert page.evaluate("catalogTest.export") == []
    assert page.evaluate("catalogTest.filters") == [["form6_ФильтрМатериалы", True], ["form6_ФильтрМатериалы", False]]
    _assert_restored(tabs)


def test_missed_catalogue_return_recovers_real_order_field_in_same_tab(background_catalog, monkeypatch):
    from zakaz import one_c_fleet, one_c_list

    session, tabs, stop = background_catalog
    page = tabs["Alpha"]
    _prepare_catalog(page, kind="works", mode="text")
    monkeypatch.setattr(one_c_fleet, "_NAVIGATION_SECONDS", 2)
    page.evaluate("""() => {
        const home = document.querySelector('#openedCell_cmd_HOME');
        const restore = home.onclick;
        home.onclick = () => { home.onclick = restore; window.missedReturn = true; };
        const tab = document.createElement('button');
        tab.className = 'openedItem dots';
        tab.id = 'openedCell_cmd_document_list';
        tab.title = tab.textContent = 'Заказ-наряд';
        document.querySelector('#openedCell_cont').append(tab);
        orders.querySelector('h1').title = orders.querySelector('h1').textContent = tab.title;
        orders.querySelector('.gridBody').innerHTML = '<div class="gridLineEmpty">Нет данных</div>';
        tab.onclick = () => {
            document.querySelector('.openedItem.select').classList.remove('select');
            tab.classList.add('select');
            fleet.hidden = true;
            orders.hidden = false;
        };
    }""")
    with pytest.raises(OneCReadError) as failed:
        session.pick_catalog(stop, kind="works")
    assert failed.value.catalog_stage == "restore"
    assert page.evaluate("missedReturn")
    assert page.locator(".openedItem.select").inner_text() == "Номенклатура"

    rows = (_HEADERS, *_MATERIALS, (str(len(_MATERIALS)), "", "", "", ""))
    page.evaluate("text => window.nativeText=text", "\n".join("\t".join(row) for row in rows))
    assert len(session.pick_catalog(stop, kind="materials").rows) == len(_MATERIALS)
    assert page.locator(".openedItem.select").inner_text() == "Номенклатура"
    field = one_c_list._list_field(page, session.launcher, stop, register_attempt="test", verify_filter_refresh=True)
    assert field.get_attribute("id") == "form7_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"
    assert page.locator(".openedItem.select").inner_text() == "Заказ-наряд"
    assert page.locator("#modalSurface:visible").count() == 0
    assert all(tab.evaluate("actions.length + outputActions.length") == 0
               for base, tab in tabs.items() if base != "Alpha")
