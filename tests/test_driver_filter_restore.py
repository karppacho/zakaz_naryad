"""Exercise a bot-owned drivers tab with the isolated routed Edge fixture."""

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from uuid import uuid4

import pytest
import test_contract_check_edge as edge
from test_driver_browser import driver_browser, driver_page  # noqa: F401 - pytest fixtures

from zakaz import contract_check_browser as browser
from zakaz.contract_check_source import ContractSourceError

pytestmark = edge.pytestmark

_FIXTURE_SCRIPT = r"""
    window.addEventListener("DOMContentLoaded", () => {
        const test = window.driverFilterTest = {
            active: [true, true], clicks: [], pointerDowns: [],
            openedWith: [], submittedWith: [], closedWith: [],
        };
        const open = window.openDriverList;
        window.openDriverList = () => {
            open();
            const search = document.querySelector('#view input[id*="СтрокаПоиска"]');
            const prefix = search.id.split('_')[0];
            if (scenario === "filled-search") search.value = "Синтетический поиск";
            test.search = search;

            const hiddenSearch = document.createElement('input');
            const secondary = document.createElement('label');
            secondary.id = prefix + '_ПанельВодителейСтрокаПоиска';
            secondary.hidden = true;
            hiddenSearch.id = secondary.id + '_i0';
            hiddenSearch.className = 'editInput';
            hiddenSearch.hidden = true;
            secondary.append(hiddenSearch);
            search.after(secondary);

            const settings = document.createElement('section');
            search.after(settings);
            for (const [index, style] of ['checkbox', 'check'].entries()) {
                const id = prefix + '_ПользовательскиеНастройкиЭлемент' + (index + 1) + 'Использование';
                const label = document.createElement('label');
                label.id = id + '#title_text';
                label.htmlFor = id;
                label.textContent = ['Подразделение', 'Состояние'][index];
                const toggle = document.createElement('button');
                toggle.type = 'button';
                toggle.id = id;
                toggle.textContent = 'Отбор ' + (index + 1);
                toggle.classList.add(style, 'zoomI');
                toggle.classList.toggle('select', test.active[index]);
                toggle.disabled = scenario === "disabled-second" && index === 1;
                toggle.addEventListener('pointerdown', () => test.pointerDowns.push(index));
                toggle.addEventListener('click', () => {
                    test.clicks.push(index);
                    if (scenario === "unconfirmed-click") return;
                    test.active[index] = toggle.classList.toggle('select');
                    if (test.clicks.length === 1) secondary.replaceWith(secondary.cloneNode(true));
                });
                settings.append(label, toggle);
            }
        };

        const showDialog = window.exportDialog;
        window.exportDialog = () => {
            if (active === 'drivers') test.openedWith.push([...test.active]);
            showDialog();
        };
        const showReport = window.report;
        window.report = name => {
            if (name === 'drivers') test.submittedWith.push([...test.active]);
            return showReport(name);
        };
        document.addEventListener('click', event => {
            const close = event.target.closest('.openedClose');
            if (close?.closest('.openedItem')?.querySelector('.openedItemTitle')
                   ?.textContent === 'Список водителей') {
                test.closedWith.push([...test.active]);
            }
        }, true);
    });
"""


def _cancel_after_first_filter_change(lease, steps):
    with closing(steps):
        while True:
            edge._leased_step(lease, steps)
            active = lease.page.evaluate("window.driverFilterTest.active")
            if active != [True, True]:
                # The browser has changed exactly one switch. Cancel at the
                # first matching yield, even if the worker has not settled it.
                assert sum(active) == 1
                break
            lease.page.wait_for_timeout(35)


@pytest.mark.parametrize("scenario", [
    "success", "short-export", "filled-search", "unconfirmed-click",
    "default", "disabled-second", "cancel-after-first",
])
def test_owned_driver_filters_are_temporary(driver_page, monkeypatch, scenario):  # noqa: F811
    page = driver_page
    config = {
        "driverLayout": "short" if scenario == "short-export" else "qualified",
        "driverTitle": "Список водителей",
        "reportReady": True,
    }
    page.add_init_script(
        f"const scenario = {json.dumps(scenario)};\n"
        f"window.fixtureDirectConfig = {json.dumps(config)};\n"
        + _FIXTURE_SCRIPT
    )
    page.goto(edge.Beta)
    monkeypatch.setattr(browser, "_DRIVER_FORM_SECONDS", 1.0)
    # Allow repeated reads and background validation on a shared Windows runner.
    monkeypatch.setattr(browser, "_REPORT_SECONDS", 9.0)
    lease = browser.preserve_contract_form(page, base="Beta", url=edge.Beta)
    if scenario != "default":
        lease.allow_temporary_driver_filters = True
    try:
        source = browser._ContractPage(page, "Beta", edge.Beta)
        with ThreadPoolExecutor(max_workers=1) as pool:
            steps = source._driver_list(uuid4().hex, pool)
            if scenario == "success":
                export = edge._drain_contract_steps(lease, steps)
                assert len(export.rows) == export.expected_count == 2
            elif scenario == "short-export":
                with pytest.raises(ContractSourceError, match="количество"):
                    edge._drain_contract_steps(lease, steps)
            elif scenario == "cancel-after-first":
                _cancel_after_first_filter_change(lease, steps)
            else:
                with pytest.raises(ContractSourceError):
                    edge._drain_contract_steps(lease, steps)
    finally:
        try:
            lease.restore()
        except ContractSourceError:
            if scenario != "unconfirmed-click":
                raise
        else:
            lease.verify_origin()

    evidence = page.evaluate("""() => {
        const {search, ...events} = window.driverFilterTest;
        return {...events, search: search.value};
    }""")
    assert evidence["active"] == [True, True]
    if scenario in ("success", "short-export"):
        assert evidence["openedWith"] == evidence["submittedWith"] == [[False, False]]
        assert evidence["closedWith"] == [[True, True]]
        assert Counter(evidence["clicks"]) == {0: 2, 1: 2}
        assert evidence["search"] == ""
        assert page.evaluate("active") == "home"
        assert page.evaluate("window.closedTools") == ["report", "drivers"]
    else:
        assert evidence["openedWith"] == evidence["submittedWith"] == []
        if scenario == "unconfirmed-click":
            assert evidence["closedWith"] in ([], [[True, True]])
            assert len(evidence["clicks"]) == 1
            return
        assert evidence["closedWith"] == [[True, True]]
        assert page.evaluate("active") == "home"
        if scenario == "cancel-after-first":
            first, restored = evidence["clicks"]
            assert first == restored
        else:
            assert evidence["clicks"] == evidence["pointerDowns"] == []
            assert evidence["search"] == ("Синтетический поиск" if scenario == "filled-search" else "")
