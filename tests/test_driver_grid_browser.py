"""Exercise drivers-list output and bounded paging in a routed Edge context."""

import json
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import test_contract_check_edge as edge
from test_driver_browser import driver_browser, driver_page  # noqa: F401 - pytest fixtures

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = edge.pytestmark

_FIXTURE_SCRIPT = r"""
    window.addEventListener("DOMContentLoaded", () => {
        const test = window.driverGridTest = {
            toolbar: 0, menu: [], navigation: [], pageAtClose: [],
        };
        const prefix = prefixes.drivers;
        const gridId = prefix + '_Список';
        const menuId = prefix + '_allActionsФормаКоманднаяПанель';
        const headers = ['ФИО', 'Код', 'Условия работы',
            scenario === 'missing-debt' ? 'Комментарий' : 'Работа с задолженностью → Комментарий'];
        const rows = [1, 2, 3, 4].map(number => [
            'Тестовый Водитель ' + number, 'TEST0' + number, 'Условие ' + number, 'Долг ' + number,
        ]);
        if (scenario === 'skipped-page') rows.push(['Пропущенный Водитель', 'TEST05', 'Условие 5', 'Долг 5']);

        function renderPage(position) {
            test.position = position;
            const driverGrid = document.getElementById(gridId);
            driverGrid.setAttribute('aria-rowcount', String(rows.length + 1));
            const indices = position === 0 ? [0, 1, 2] : scenario === 'skipped-page' ? [3, 4] : [2, 3];
            driverGrid.querySelector('.gridBody').innerHTML =
                indices.map(index => line(rows[index], '', '', index + 2)).join('');
            document.getElementById('vertButtonScroll_' + gridId)?.remove();
            driverGrid.insertAdjacentHTML('afterend',
                navigator(gridId, position === 0, position === 1, 'moveFixtureDriverPage'));
        }
        window.moveFixtureDriverPage = renderPage;

        const open = window.openDriverList;
        window.openDriverList = () => {
            open();
            if (scenario === 'toolbar') {
                const output = document.createElement('button');
                output.type = 'button';
                output.id = prefix + '_ФормаВывестиСписок';
                output.className = 'press pressCommand';
                output.textContent = 'Вывести список...';
                output.addEventListener('click', () => {
                    test.toolbar++;
                    // Reuse the stock fixture's dialog builder. It expects to
                    // remove the command container before creating the dialog.
                    const trigger = document.createElement('div');
                    trigger.className = 'cloud';
                    trigger.innerHTML = '<span id="export"></span>';
                    view.append(trigger);
                    window.exportDialog();
                });
                document.getElementById(menuId).before(output);
                return;
            }
            document.querySelector('#' + gridId + ' .gridHead').innerHTML = line(headers, '', '', 1);
            renderPage(0);
        };

        const actions = window.actions;
        window.actions = () => {
            if (active !== 'drivers') return actions();
            const menu = document.getElementById(menuId + '_submenu');
            test.menu.push(menu ? 'close' : 'open');
            const more = document.getElementById(menuId);
            more.classList.toggle('pressChecked', !menu);
            if (menu) {
                menu.remove();
                return;
            }
            const commands = [
                ['Изменить', 'Изменить'], ['Обновить', 'Обновить'], ['Найти', 'Найти'],
                ['НастройкаСписка', 'Настройка списка'],
                ['ИзменитьФорму', 'Изменить форму'], ['Справка', 'Справка'],
            ];
            const items = commands.map(([key, label]) => '<div class="submenuBlock" id="' +
                prefix + '_popup_Форма' + key + '"><div class="submenuName">' + label + '</div></div>');
            view.insertAdjacentHTML('beforeend', '<div class="cloud panelsBorder panelsShadow jumpsV zoom100" id="' +
                menuId + '_submenu"><div class="frameSubmenu"><div class="submenu">' + items.join('') +
                '</div></div></div>');
        };

        document.addEventListener('click', event => {
            const bar = event.target.closest('[id="vertButtonScroll_' + gridId + '"]');
            if (bar) test.navigation.push(event.target.title);
            const close = event.target.closest('.openedClose');
            if (close?.closest('.openedItem')?.querySelector('.openedItemTitle')
                   ?.textContent === 'Список водителей') {
                test.pageAtClose.push(test.position ?? null);
            }
        }, true);
    });
"""


@pytest.mark.parametrize("scenario", ["toolbar", "paged", "skipped-page", "missing-debt"])
def test_owned_driver_list_uses_only_proven_output_or_pages(driver_page, monkeypatch, scenario):  # noqa: F811
    page = driver_page
    config = {"driverLayout": "qualified", "driverTitle": "Список водителей", "reportReady": True}
    page.add_init_script(
        f"const scenario = {json.dumps(scenario)};\n"
        f"window.fixtureDirectConfig = {json.dumps(config)};\n"
        + _FIXTURE_SCRIPT
    )
    page.goto(edge.Beta)
    monkeypatch.setattr(browser, "_DRIVER_FORM_SECONDS", 2.0)
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 4.0)
    lease = browser.preserve_contract_form(page, base="Beta", url=edge.Beta)
    try:
        source = browser._ContractPage(page, "Beta", edge.Beta)
        with ThreadPoolExecutor(max_workers=1) as pool:
            steps = source._driver_list(uuid4().hex, pool)
            if scenario in ("skipped-page", "missing-debt"):
                with pytest.raises(ContractSourceError):
                    edge._drain_contract_steps(lease, steps)
            else:
                export = edge._drain_contract_steps(lease, steps)
                if scenario == "toolbar":
                    assert export.expected_count == len(export.rows) == 2
                    assert [row[2] for row in export.rows] == ["Долг: тест 1", "Долг: тест 2"]
                else:
                    assert export.expected_count == len(export.rows) == 4
                    assert export.rows == tuple(
                        (f"Тестовый Водитель {i}", f"Условие {i}", f"Долг {i}") for i in range(1, 5)
                    )
    finally:
        lease.restore()
        lease.verify_origin()

    evidence = page.evaluate("window.driverGridTest")
    assert page.evaluate("active") == "home"
    if scenario == "toolbar":
        assert evidence["toolbar"] == 1
        assert evidence["menu"] == ["open", "close"]
        assert evidence["navigation"] == []
        assert page.evaluate("counters.exports") == ["drivers"]
        return
    assert evidence["toolbar"] == 0
    assert evidence["menu"] == ["open", "close"]
    assert page.evaluate("counters.exports") == []
    if scenario == "paged":
        assert evidence["navigation"] == ["Следующая страница", "В начало"]
        assert evidence["pageAtClose"] == [0]
    elif scenario == "skipped-page":
        assert evidence["navigation"].count("Следующая страница") == 1
        assert "В конец" not in evidence["navigation"]
    else:
        assert evidence["navigation"] == []
