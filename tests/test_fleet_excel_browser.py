"""Exercise the background vehicle export in routed, synthetic 1C tabs."""

import base64
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin

import pytest
from openpyxl import Workbook
from test_contract_check_edge import pytestmark  # noqa: F401 - opt-in Edge checks
from test_driver_browser import driver_browser  # noqa: F401 - isolated browser fixture
from test_one_c_fleet import (
    _fleet_menu_without_output,
    _navigation_fixture,
    _paged_current_fixture,
    background_directory,  # noqa: F401 - routed vehicle fixtures
)

from zakaz import contract_check_browser
from zakaz.one_c_worker import FleetReadEvidence, OneCReadError, _load_helpers

_FILENAME = "fixture-fleet.xlsx"
_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_HEADERS = ("Код", "Госномер", "Модель", "СТС", "VIN", "Подразделение", "Статус ТС", "Не загружать штрафы")
_ROWS = (
    ("00001", "А123ВС00", "Первая", "9900000001", "XTA210990Y1234567", "Тест 1", "На линии", "Нет"),
    ("00002", "", "Вторая", "", "", "Тест 2", "В ремонте", "Нет"),
    ("00003", "А123ВС00", "Третья", "9900000003", "XTA210990Y1234569", "Тест 1", "На линии", "Нет"),
)

_EXCEL_ACTIONS = r"""({scenario, filename, mime, headers, rows, payload, attachment, initialFilter}) => {
    const test = window.fleetExcelTest = {excel: [], picker: [], legacy: [], paging: []};
    const more = fleet.querySelector('.pressMore');
    const menuId = more.id + '_submenu';
    const prefix = 'form6';

    const headings = fleet.querySelector('.gridHead .gridLine');
    if (scenario === 'truncated' || scenario === 'counted') {
        const grid = headings.closest('.grid');
        grid.setAttribute('role', 'grid');
        grid.setAttribute('aria-rowcount', scenario === 'counted' ? '4' : '5');  // Includes header.
        headings.setAttribute('aria-rowindex', '1');
    }
    headings.replaceChildren(...headers.slice(0, -1).map(header => {
        const cell = document.createElement('span');
        cell.className = 'gridBox';
        cell.textContent = header;
        return cell;
    }));
    const [first, second, third] = rows.map(row => row.slice(0, -1));
    const filterValue = fleet.querySelector('input[id$="Значение_i0"]');
    const filterToggle = fleet.querySelector('button.check');
    const filterDropdown = fleet.querySelector('button[id$="Значение_DLB"]');
    const currentRows = [[first, second], [second, third]];
    const excludedRow = ['00100', 'В321СХ00', 'Вне отбора', '', '', 'Тест 3', 'Архив'];
    function applyFilter() {
        if (!filterToggle.classList.contains('select')) window.pages = [...currentRows, [third, excludedRow]];
        else window.pages = filterValue.value === 'Нет' ? currentRows : [[excludedRow]];
        render(0);
    }
    if (initialFilter !== null) filterValue.value = initialFilter;
    const toggleFilter = filterToggle.onclick;
    filterToggle.onclick = () => {
        toggleFilter();
        applyFilter();
    };
    const openFilter = filterDropdown.onclick;
    filterDropdown.onclick = () => {
        openFilter();
        for (const choice of fleet.querySelectorAll('#editDropDown button')) {
            const choose = choice.onclick;
            choice.onclick = () => {
                choose();
                applyFilter();
            };
        }
    };
    applyFilter();
    for (const turn of turns) {
        turn.addEventListener('pointerdown', () => test.paging.push(turn.title));
        turn.addEventListener('click', () => test.paging.push(turn.title));
    }

    const toolbar = document.createElement('button');
    toolbar.id = prefix + '_ФормаВывестиСписок';
    toolbar.className = 'press pressCommand';
    toolbar.textContent = 'Вывести список...';
    toolbar.onclick = () => test.legacy.push('toolbar');
    more.before(toolbar);

    function closeMenu() {
        document.getElementById(menuId)?.remove();
        more.classList.remove('pressChecked');
    }

    function download() {
        const link = document.createElement('a');
        if (attachment) {
            link.href = attachment;
        } else {
            const bytes = Uint8Array.from(atob(payload), char => char.charCodeAt(0));
            link.href = URL.createObjectURL(new Blob([bytes], {type: mime}));
            link.download = filename;
        }
        link.click();
    }

    function openPicker() {
        const title = scenario === 'foreign-picker' ? 'Подтверждение операции' : 'Выберите поля к выгрузке';
        const fields = [...headers, 'Комментарий'].map((label, index) =>
            `<label><input type="checkbox" ${index === 0 ? 'checked' : ''}>${label}</label>`).join('');
        document.getElementById('mainSurface').insertAdjacentHTML('beforeend', `
            <div id="modalSurface" class="surface surfaceBlack" style="min-height:1px"></div>
            <div id="VW_page5ps0" class="fullSize IWeb"
                 style="position:fixed;top:3em;left:2em;background:white;z-index:10">
                <div id="VW_page5ps0headerTopLine" class="frameTopline flex">
                    <div class="topline flex flex-ai-center">
                        <div class="toplineCenter flex flex-1-1-auto flex-ai-center">
                            <div class="toplineBox">${title}</div>
                        </div>
                    </div>
                </div>
                <div class="absolute"><div id="form8_container" class="IWeb">
                    <div id="form8_mainGroup" class="mainGroup fullSize">
                        <div id="form8_ФормаКоманднаяПанель">
                            <button id="form8_ФормаОк" class="press pressCommand pressDefault">Ок</button>
                            <button id="form8_ФормаОтмена" class="press pressCommand">Отмена</button>
                        </div>
                        <div id="form8_СписокРеквизитовКоманднаяПанель">
                            <button id="form8_СписокРеквизитовВыбратьВсе"
                                    class="press pressCommand" title="Выбрать все"></button>
                            <button id="form8_СписокРеквизитовСнятьВсе"
                                    class="press pressCommand" title="Снять все"></button>
                        </div>
                        <div id="form8_СписокРеквизитов" class="grid">${fields}</div>
                    </div>
                </div></div>
            </div>`);

        const picker = document.getElementById('VW_page5ps0');
        const boxes = [...picker.querySelectorAll('input[type="checkbox"]')];
        const bind = (name, action) => picker.querySelector(`#form8_${name}`).onclick = action;
        function closePicker() {
            picker.remove();
            document.getElementById('modalSurface').remove();
        }
        test.picker.push('open');
        bind('СписокРеквизитовВыбратьВсе', () => {
            test.picker.push('all');
            boxes.forEach(box => { box.checked = true; });
        });
        bind('СписокРеквизитовСнятьВсе', () => {
            test.picker.push('clear');
            boxes.forEach(box => { box.checked = false; });
        });
        bind('ФормаОк', () => {
            test.picker.push('ok');
            closePicker();
            if (boxes.every(box => box.checked) && scenario !== 'picker-no-file') download();
        });
        bind('ФормаОтмена', () => {
            test.picker.push('cancel');
            closePicker();
        });
    }

    window.showExportMenu = () => {
        if (document.getElementById(menuId)) {
            closeMenu();
            return;
        }
        outputActions.push('more');
        more.classList.add('pressChecked');
        const menu = document.createElement('div');
        menu.id = menuId;
        menu.className = 'cloud panelsBorder panelsShadow jumpsV zoom100';
        menu.innerHTML = '<div class="frameSubmenu"><div class="submenu"></div></div>';
        const items = menu.querySelector('.submenu');
        function item(key, caption, dispatch) {
            const block = document.createElement('div');
            block.id = prefix + '_popup_Форма' + key;
            block.className = 'submenuBlock';
            const control = document.createElement('div');
            control.className = 'submenuName';
            control.textContent = caption;
            control.onclick = dispatch;
            block.append(control);
            items.append(block);
            return block;
        }
        item('ВывестиСписок', 'Вывести список...', () => {
            test.legacy.push('menu');
            closeMenu();
        });
        function launchExcel() {
            test.excel.push([filterValue.value, filterToggle.classList.contains('select')]);
            closeMenu();
            if (scenario === 'changed-grid') body.querySelector('.gridBox').textContent = '09999';
            if (scenario.startsWith('picker') || scenario === 'foreign-picker') setTimeout(openPicker, 140);
            else if (scenario !== 'no-response') {
                download();
                if (scenario === 'duplicate-download') download();
            }
        }
        const caption = scenario === 'renamed' ? 'Сохранить в Excel (черновик)' : 'Сохранить в Excel';
        if (scenario === 'late-excel' || scenario === 'incomplete') {
            if (scenario === 'late-excel') setTimeout(() => item('СохранитьВExcel', caption, launchExcel), 950);
            fleet.append(menu);
            return;
        }
        const excel = item('СохранитьВExcel', caption, launchExcel);
        if (scenario === 'hidden') excel.hidden = true;
        if (scenario === 'duplicate') item('СохранитьВExcel', caption, launchExcel);
        fleet.append(menu);
    };
}"""


@pytest.fixture(scope="module")
def browser(driver_browser):  # noqa: F811 - reuse the offline Edge process, not the driver's pages
    _, launcher = _load_helpers(Path(__file__).resolve().parents[1] / "tools/windows_1c")
    return driver_browser, launcher


def _xlsx(scenario):
    if scenario == "corrupt":
        return b"Not a workbook"
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Автомобили"
    sheet.append((*_HEADERS, "Комментарий"))
    for index, row in enumerate(_ROWS):
        if index == 0 and scenario == "wrong-division":
            row = (*row[:5], "Другое подразделение", *row[6:])
        if index == 0 and scenario == "wrong-status":
            row = (*row[:6], "В ремонте", row[-1])
        if index == 2 and scenario == "wrong-filter":
            row = (*row[:-1], "Да")
        if index == 2 and scenario == "different-tail":
            row = ("00123", *row[1:])  # Same length, wrong code beyond the visible window.
        sheet.append((*row, "Фикстурное поле"))
    data = BytesIO()
    workbook.save(data)
    workbook.close()
    return data.getvalue()


def _prepare_excel_form(page, scenario, origin, *, initial_filter=None):
    page.reload()
    _navigation_fixture(page, origin)
    payload = _xlsx(scenario)
    attachment = None
    if scenario == "foreign-file":
        attachment = urljoin(page.url, f"/Alpha/ru/{_FILENAME}")
        page.route(attachment, lambda route: route.fulfill(
            status=200, body=payload, content_type=_MIME,
            headers={"Content-Disposition": f"attachment; filename={_FILENAME}"},
        ))
    downloads = []
    page.on("download", lambda download: downloads.append(download.suggested_filename))
    page.evaluate(_EXCEL_ACTIONS, {
        "scenario": scenario, "filename": _FILENAME, "mime": _MIME, "headers": _HEADERS, "rows": _ROWS,
        "payload": base64.b64encode(payload).decode("ascii"), "attachment": attachment,
        "initialFilter": initial_filter,
    })
    return downloads


def _assert_only_excel(page):
    assert page.evaluate("outputActions") == ["more"]
    assert page.evaluate("fleetExcelTest.legacy") == []
    assert page.evaluate("fleetExcelTest.paging") == []
    assert page.evaluate("current") == 0


@pytest.mark.parametrize(("base", "origin", "title", "scenario"), [
    ("Alpha", "orders", "Заказ-наряд", "direct"),
    ("Beta", "home", "Начальная страница", "picker"),
    ("Gamma", "journal", "Договоры", "direct"),
    ("Beta", "home", "Начальная страница", "late-excel"),
])
def test_current_fleet_prefers_excel_and_restores_original_form(
    background_directory, monkeypatch, base, origin, title, scenario,  # noqa: F811
):
    from playwright.sync_api import ElementHandle, Locator, Page

    session, tabs, stop = background_directory
    page = tabs[base]
    downloads = _prepare_excel_form(page, scenario, origin)

    def unexpected(*args, **kwargs):
        pytest.fail("Background vehicle export used browser input or activated another browser tab")

    monkeypatch.setattr(Locator, "click", unexpected)
    monkeypatch.setattr(ElementHandle, "click", unexpected)
    monkeypatch.setattr(Page, "bring_to_front", unexpected)
    evidence = FleetReadEvidence()
    rows = session.current_fleet_vehicles(stop, base=base, prefer_excel=True, evidence=evidence)
    assert evidence.source == "xlsx" and evidence.expected_count is None

    assert [(row.code, row.registration, row.model, row.registration_certificate, row.vin)
            for row in rows] == [row[:5] for row in _ROWS]
    assert downloads == [_FILENAME]
    assert page.evaluate("fleetExcelTest.excel") == [["Нет", True]]
    assert page.evaluate("fleetExcelTest.picker") == (["open", "all", "ok"] if scenario == "picker" else [])
    _assert_only_excel(page)
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert page.locator(".openedItem.select").inner_text() == title
    assert page.locator("#modalSurface, #VW_page5ps0").count() == 0
    assert all(tab.evaluate("actions.length + outputActions.length") == 0
               for other, tab in tabs.items() if other != base)


@pytest.mark.parametrize(("scenario", "previous", "verify_grid"), [
    ("direct", ("00001", "00002"), False),  # New code, no loss.
    ("direct", (), True),  # No baseline.
    ("direct", ("00001", "00002", "00003", "00004"), True),  # Genuine departure.
    ("counted", ("00004",), False),  # Independent total from 1C.
    ("different-tail", ("00001", "00002", "00003"), True),
])
def test_scheduled_excel_checks_unexplained_losses_in_the_same_grid(
    background_directory, scenario, previous, verify_grid,  # noqa: F811
):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    downloads = _prepare_excel_form(page, scenario, "home")
    evidence = FleetReadEvidence(previous_codes=frozenset(previous))
    if scenario == "different-tail":
        with pytest.raises(OneCReadError, match="коды"):
            session.current_fleet_vehicles(stop, base="Beta", prefer_excel=True, evidence=evidence)
        assert evidence.source is None
    else:
        rows = session.current_fleet_vehicles(stop, base="Beta", prefer_excel=True, evidence=evidence)
        assert evidence.source == "xlsx"
        assert [row.code for row in rows] == [row[0] for row in _ROWS]
    assert downloads == [_FILENAME]
    assert bool(page.evaluate("fleetExcelTest.paging")) is verify_grid
    assert page.evaluate("fleetExcelTest.legacy") == []
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert page.locator(".openedItem.select").inner_text() == "Начальная страница"


def test_fleet_excel_restores_the_original_active_fines_filter(background_directory):  # noqa: F811
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    downloads = _prepare_excel_form(page, "direct", "journal", initial_filter="Да")
    value = page.locator('input[id$="Значение_i0"]')
    assert value.input_value() == "Да"
    assert page.locator("button.check.select").count() == 1
    assert page.evaluate("body.textContent.includes('Вне отбора')")

    rows = session.current_fleet_vehicles(stop, base="Beta", prefer_excel=True)

    assert [row.code for row in rows] == [row[0] for row in _ROWS]
    assert downloads == [_FILENAME]
    assert page.evaluate("fleetExcelTest.excel") == [["Нет", True]]
    assert page.evaluate("navigationActions") == ["theme", "menu", "restore"]
    assert page.locator(".openedItem.select").inner_text() == "Договоры"
    assert value.input_value() == "Да"
    assert page.locator("button.check.select").count() == 1
    assert page.evaluate("body.textContent.includes('Вне отбора')")
    _assert_only_excel(page)


@pytest.mark.parametrize(("scenario", "opened", "downloaded", "picker"), [
    ("corrupt", True, True, []),
    ("wrong-division", True, True, []),
    ("wrong-status", True, True, []),
    ("wrong-filter", True, True, []),
    ("truncated", True, True, []),
    ("duplicate-download", True, True, []),
    ("changed-grid", True, True, []),
    ("foreign-file", True, True, []),
    ("no-response", True, False, []),
    ("picker-no-file", True, False, ["open", "all", "ok"]),
    ("foreign-picker", True, False, ["open"]),
    ("renamed", False, False, []),
    ("duplicate", False, False, []),
    ("hidden", False, False, []),
    ("incomplete", False, False, []),
])
def test_excel_failure_never_uses_legacy_export_or_pages(
    background_directory, monkeypatch, scenario, opened, downloaded, picker,  # noqa: F811
):
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    downloads = _prepare_excel_form(page, scenario, "journal")
    monkeypatch.setattr(contract_check_browser, "_FORM_SECONDS", 1.5)
    monkeypatch.setattr(contract_check_browser, "_REPORT_SECONDS", 1.5)
    monkeypatch.setattr(contract_check_browser, "_RESTORE_SECONDS", 1.5)

    with pytest.raises(OneCReadError):
        session.current_fleet_vehicles(stop, base="Beta", prefer_excel=True)

    assert page.evaluate("fleetExcelTest.excel") == ([["Нет", True]] if opened else [])
    assert page.evaluate("fleetExcelTest.picker") == picker
    assert downloads == ([_FILENAME] * (2 if scenario == "duplicate-download" else 1) if downloaded else [])
    _assert_only_excel(page)
    if scenario == "foreign-picker":
        assert page.locator("#VW_page5ps0headerTopLine").inner_text() == "Подтверждение операции"
        assert page.locator("#modalSurface").is_visible()
        assert page.evaluate("navigationActions") == ["theme", "menu"]

@pytest.mark.parametrize("source", ["text", "grid"])
def test_complete_menu_without_excel_reports_its_real_source(background_directory, source):  # noqa: F811
    session, tabs, stop = background_directory
    page = tabs["Beta"]
    if source == "grid":
        _paged_current_fixture(page)
    else:
        _fleet_menu_without_output(page)
        page.evaluate("""() => {
            const original = window.showExportMenu;
            window.showExportMenu = button => {
                original(button);
                const menu = document.getElementById(button.id + '_submenu');
                const command = document.createElement('div');
                command.className = 'submenuBlock';
                command.id = 'form6_popup_ФормаВывестиСписок';
                command.innerHTML = '<button class="submenuName">Вывести список...</button>';
                command.onclick = () => {
                    button.classList.remove('pressChecked');
                    showExport(command);
                };
                menu.querySelector('.submenu').append(command);
            };
        }""")
    evidence = FleetReadEvidence()
    rows = session.current_fleet_vehicles(stop, base="Beta", prefer_excel=True, evidence=evidence)
    assert len(rows) == (4 if source == "grid" else 2)
    assert evidence.source == source
