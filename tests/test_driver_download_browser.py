"""Verify the native drivers XLSX download in a fully routed headless Edge."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

import pytest
import test_contract_check_edge as edge
from openpyxl import Workbook
from test_driver_browser import driver_browser  # noqa: F401 - pytest fixture
from test_driver_filter_restore import _FIXTURE_SCRIPT as _FILTER_FIXTURE

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = edge.pytestmark

_FILENAME = "fixture-driver-download.xlsx"
_ROWS = (
    ("Водитель Синтетический Первый", "Аренда", "Долг: тест 1"),
    ("Водитель Синтетический Второй", "Выкуп", "Долг: тест 2"),
)
_HEADERS = ("ФИО", "Код", "Условия работы", "Работа с задолженностью → Комментарий")

_FIXTURE_SCRIPT = r"""
    window.addEventListener("DOMContentLoaded", () => {
        const test = window.driverDownloadTest = {menuOpenedWith: [], excel: [], legacy: [], picker: []};
        const prefix = prefixes.drivers;
        const gridId = prefix + '_Список';
        const moreId = prefix + '_allActionsФормаКоманднаяПанель';
        const hasPicker = scenario.startsWith('picker-');
        const hasLegacyCommands = hasPicker || ['excel', 'corrupt', 'downloads-disabled'].includes(scenario);

        const open = window.openDriverList;
        window.openDriverList = () => {
            open();
            const directory = document.getElementById(gridId);
            directory.outerHTML = grid(gridId, xlsxHeaders, xlsxRows, '', '', xlsxRows.length) +
                navigator(gridId, true, true);
            if (!hasLegacyCommands) return;

            const toolbar = document.createElement('button');
            toolbar.id = prefix + '_ФормаВывестиСписок';
            toolbar.className = 'press pressCommand';
            toolbar.textContent = 'Вывести список...';
            toolbar.addEventListener('click', () => {
                test.legacy.push('toolbar');
                view.insertAdjacentHTML('beforeend', '<div class="cloud"><span id="export"></span></div>');
                window.exportDialog();
            });
            document.getElementById(moreId).before(toolbar);
        };

        function closeMenu() {
            document.getElementById(moreId + '_submenu')?.remove();
            document.getElementById(moreId).classList.remove('pressChecked');
        }

        async function download() {
            const link = document.createElement('a');
            if (scenario === 'downloads-disabled') {
                // Let the attachment response trigger a normal HTTPS download.
                link.href = downloadFilename;
                link.click();
                return;
            }
            // Route the bytes before triggering the browser's real download event.
            const response = await fetch(downloadFilename);
            const url = URL.createObjectURL(await response.blob());
            link.href = url;
            link.download = downloadFilename;
            link.click();
            URL.revokeObjectURL(url);
        }

        function openPicker() {
            const heading = scenario === 'picker-unrelated' ? 'Подтверждение операции' : 'Выберите поля к выгрузке';
            view.insertAdjacentHTML('beforeend', `
                <div id="modalSurface" class="surface surfaceBlack" style="min-height:1px"></div>
                <div id="VW_page5ps0" class="fullSize IWeb"
                     style="position:fixed;top:3em;left:2em;background:white;z-index:10">
                    <div id="VW_page5ps0headerTopLine" class="frameTopline flex">
                        <div class="topline flex flex-ai-center">
                            <div class="toplineCenter flex flex-1-1-auto flex-ai-center">
                                <div class="toplineBox">${heading}</div>
                            </div>
                        </div>
                    </div>
                    <div class="absolute">
                        <div id="form8_container" class="IWeb">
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
                                <div id="form8_СписокРеквизитов" class="grid">
                                    <label><input type="checkbox" checked>ФИО</label>
                                    <label><input type="checkbox">Условия работы</label>
                                </div>
                            </div>
                        </div>
                    </div>
                </div>`);

            const picker = document.getElementById('VW_page5ps0');
            const fields = [...picker.querySelectorAll('input[type="checkbox"]')];
            const on = (name, action) => picker.querySelector(`#form8_${name}`).addEventListener('click', action);
            function closePicker() {
                picker.remove();
                document.getElementById('modalSurface').remove();
            }
            test.picker.push('open');
            on('СписокРеквизитовВыбратьВсе', () => {
                test.picker.push('select-all');
                fields.forEach(field => { field.checked = true; });
            });
            on('СписокРеквизитовСнятьВсе', () => {
                test.picker.push('clear-all');
                fields.forEach(field => { field.checked = false; });
            });
            on('ФормаОк', () => {
                test.picker.push('ok');
                closePicker();
                if (fields.every(field => field.checked)) download();
            });
            on('ФормаОтмена', () => {
                test.picker.push('cancel');
                closePicker();
            });
        }

        const actions = window.actions;
        window.actions = () => {
            if (active !== 'drivers') return actions();
            if (document.getElementById(moreId + '_submenu')) {
                closeMenu();
                return;
            }

            const filterState = () => [...window.driverFilterTest.active];
            test.menuOpenedWith.push(filterState());
            document.getElementById(moreId).classList.add('pressChecked');
            const menu = document.createElement('div');
            menu.id = moreId + '_submenu';
            menu.className = 'cloud panelsBorder panelsShadow jumpsV zoom100';
            menu.innerHTML = '<div class="frameSubmenu"><div class="submenu"></div></div>';
            const items = menu.querySelector('.submenu');
            function item(key, caption) {
                const block = document.createElement('div');
                block.id = prefix + '_popup_Форма' + key;
                block.className = 'submenuBlock';
                const label = document.createElement('div');
                label.className = 'submenuName';
                label.textContent = caption;
                block.append(label);
                items.append(block);
                return label;
            }
            item('Изменить', 'Изменить');
            item('Обновить', 'Обновить');
            item('Найти', 'Найти');
            if (hasLegacyCommands) {
                const output = item('ВывестиСписок', 'Вывести список...');
                output.id = 'export';
                output.addEventListener('click', () => {
                    test.legacy.push('menu');
                    document.getElementById(moreId).classList.remove('pressChecked');
                    window.exportDialog();
                });
            }
            if (scenario !== 'absent') {
                const caption = scenario === 'lookalike' ? 'Сохранить в Excel (черновик)' : 'Сохранить в Excel';
                item('СохранитьВExcel', caption).addEventListener('click', () => {
                    test.excel.push(filterState());
                    closeMenu();
                    if (scenario === 'no-response') return;
                    if (scenario === 'picker-success') setTimeout(openPicker, 220);
                    else if (hasPicker) openPicker();
                    else download();
                });
            }
            item('НастройкаСписка', 'Настройка списка');
            item('ИзменитьФорму', 'Изменить форму');
            item('Справка', 'Справка');
            view.append(menu);
        };

        document.addEventListener('keydown', event => {
            if (event.key !== 'Escape') return;
            if (document.getElementById('VW_page5ps0')) test.picker.push('escape');
            if (document.getElementById(moreId + '_submenu')) closeMenu();
        });
    });
"""


@pytest.fixture
def driver_download_page(driver_browser, scenario):  # noqa: F811
    context = driver_browser.new_context(
        accept_downloads=scenario != "downloads-disabled", service_workers="block",
    )
    body = edge._FIXTURE.read_text(encoding="utf-8")
    context.route("**/*", lambda route: route.fulfill(
        status=200, content_type="text/html; charset=utf-8", body=body,
    ) if route.request.url == edge.Beta else route.abort())
    try:
        yield context.new_page()
    finally:
        context.close()


def _driver_xlsx(rows):
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Список водителей"
    sheet.append(("Комментарий", *_HEADERS))
    for row in rows:
        sheet.append(("Обычный комментарий не нужен", *row))
    data = BytesIO()
    workbook.save(data)
    workbook.close()
    return data.getvalue()


def _cancel_after_picker_opens(lease, steps):
    with closing(steps):
        while True:
            edge._leased_step(lease, steps)
            if lease.page.locator("#VW_page5ps0headerTopLine").is_visible():
                assert lease.page.evaluate("window.driverDownloadTest.picker") == ["open"]
                break
            lease.page.wait_for_timeout(35)


@pytest.mark.parametrize("scenario", [
    "excel", "absent", "lookalike", "corrupt", "downloads-disabled",
    "picker-success", "picker-cancel", "picker-unrelated", "no-response",
])
def test_driver_excel_download_and_filter_recovery(driver_download_page, monkeypatch, scenario):
    page = driver_download_page
    rows = [(name, f"TEST{index:02}", terms, debt)
            for index, (name, terms, debt) in enumerate(_ROWS, start=1)]
    payload = b"This is not an XLSX file" if scenario == "corrupt" else _driver_xlsx(rows)
    requested = []
    observed_downloads = []
    page.on("download", lambda item: observed_downloads.append(item.suggested_filename))

    def fixture_download(route):
        requested.append((route.request.method, route.request.url))
        route.fulfill(
            status=200, body=payload,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={_FILENAME}"},
        )

    download_url = edge.Beta + _FILENAME
    page.context.route(download_url, fixture_download)
    config = {"driverLayout": "qualified", "driverTitle": "Список водителей", "reportReady": True}
    page.add_init_script(
        f"const scenario = {json.dumps(scenario)};\n"
        f"const xlsxHeaders = {json.dumps(_HEADERS)};\n"
        f"const xlsxRows = {json.dumps(rows)};\n"
        f"const downloadFilename = {json.dumps(_FILENAME)};\n"
        f"window.fixtureDirectConfig = {json.dumps(config)};\n"
        + _FILTER_FIXTURE + _FIXTURE_SCRIPT
    )
    page.goto(edge.Beta)
    monkeypatch.setattr(browser, "_DRIVER_FORM_SECONDS", 2.0)
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 3.0)
    if scenario == "no-response":
        monkeypatch.setattr(browser, "_FORM_SECONDS", 1.0)
        monkeypatch.setattr(browser, "_RESTORE_SECONDS", 1.0)
    lease = browser.preserve_contract_form(page, base="Beta", url=edge.Beta)
    lease.allow_temporary_driver_filters = True
    attempt = uuid4().hex
    try:
        source = browser._ContractPage(page, "Beta", edge.Beta)
        with ThreadPoolExecutor(max_workers=1) as pool:
            steps = source._driver_list(attempt, pool)
            if scenario in ("corrupt", "lookalike", "picker-unrelated", "no-response"):
                with pytest.raises(ContractSourceError):
                    edge._drain_contract_steps(lease, steps)
            elif scenario == "picker-cancel":
                _cancel_after_picker_opens(lease, steps)
            else:
                export = edge._drain_contract_steps(lease, steps)
                assert export.base == "Beta"
                assert export.attempt_id == attempt
                assert export.rows == _ROWS
                if scenario in ("excel", "downloads-disabled", "picker-success"):
                    assert export.source_sha256 == sha256(payload).hexdigest()
                else:
                    assert export.expected_count == len(_ROWS)
    finally:
        if scenario == "picker-unrelated":
            with pytest.raises(ContractSourceError):
                lease.restore()
        else:
            lease.restore()
            lease.verify_origin()

    downloads = scenario in ("excel", "corrupt", "downloads-disabled", "picker-success")
    expected_requests = 2 if scenario == "downloads-disabled" else int(downloads)
    assert requested == [("GET", download_url)] * expected_requests
    assert observed_downloads == ([_FILENAME] if downloads else [])
    assert page.evaluate("window.driverDownloadTest") == {
        "menuOpenedWith": [[False, False]],
        "excel": [[False, False]] if downloads or scenario.startswith("picker-") or scenario == "no-response" else [],
        "legacy": [],
        "picker": {
            "picker-success": ["open", "select-all", "ok"],
            "picker-cancel": ["open", "cancel"],
            "picker-unrelated": ["open"],
        }.get(scenario, []),
    }
    assert page.evaluate("counters.exports") == []
    if scenario == "picker-unrelated":
        assert page.locator("#VW_page5ps0headerTopLine").inner_text() == "Подтверждение операции"
        assert page.locator("#modalSurface").is_visible()
        assert page.evaluate("window.driverFilterTest.closedWith") == []
        assert page.evaluate("window.driverFilterTest.clicks") == [0, 1]
        assert page.evaluate("window.closedTools") == []
        assert page.evaluate("active") == "drivers"
        return

    assert not page.locator("#VW_page5ps0, #modalSurface").count()
    assert page.evaluate("window.driverFilterTest.closedWith") == [[True, True]]
    assert Counter(page.evaluate("window.driverFilterTest.clicks")) == {0: 2, 1: 2}
    assert page.evaluate("window.closedTools") == ["drivers"]
    assert page.evaluate("active") == "home"
