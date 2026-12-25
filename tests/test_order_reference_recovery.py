"""Check bounded recovery of order references in a synthetic 1C browser."""

import os
from dataclasses import replace

import pytest
from test_one_c_fill_form import (
    _configure_supplier_document,
    _supplier_zero_plan,
    completed_editor,  # noqa: F401
    editor,  # noqa: F401
)
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.one_c_fill_form import AdditionalWindow, _fill_fields, _NewForm, _select_vehicle
from zakaz.one_c_test_save import save_new_test_order
from zakaz.one_c_worker import OneCReadError

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                                reason="Opt-in real Chromium integration")


@pytest.mark.parametrize("case", ["empty", "stale", "wrong-plate", "wrong-certificate", "duplicate", "open-order",
                                  "already-clicked"])
def test_vehicle_retypes_full_plate_only_after_unapplied_lookup(completed_editor, case):  # noqa: F811
    page, browser, plan = completed_editor
    header = replace(plan.header, plate="Р508СУ797", recovered_plate_certificate="4512345678")
    form = _NewForm.open(browser)
    page.evaluate("""mode => {
        const field = document.querySelector('#form5_ТС1_i0');
        const model = document.querySelector('#form5_Модель_i0');
        const exact = 'P 508 CY 797 — СТС № 45 12 345678';
        const otherRegion = 'Р508СУ799 — 4512345678';
        const otherCertificate = 'Р508СУ797 — 4512345679';
        const menu = document.createElement('div');
        menu.id = 'editDropDown';
        menu.onmousedown = e => e.preventDefault();
        window.queries = [];
        window.selections = [];
        field.value = '';
        field.onblur = () => menu.remove();
        field.oninput = () => {
            const query = field.value;
            queries.push(query);
            if (mode === 'empty' && queries.length === 1) field.value = 'р508су';
            const isSequential = queries.includes('Р508СУ79') && query === 'Р508СУ797';
            const firstExact = ['open-order', 'already-clicked'].includes(mode);
            let labels = mode === 'stale' ? [otherRegion] : [];
            if (firstExact) labels = ['Р508СУ797 — 4512345678'];
            else if (isSequential) labels = {
                'wrong-plate': [otherRegion],
                'wrong-certificate': [otherCertificate],
                duplicate: [exact, 'Р508СУ797 - 4512345678'],
            }[mode] || [otherRegion, otherCertificate, exact];
            const list = document.createElement('ol');
            list.className = 'eddList';
            for (const [i, label] of labels.entries()) {
                const item = document.createElement('li');
                item.setAttribute('listindex', i);
                const span = document.createElement('span');
                span.className = 'eddText';
                span.textContent = label;
                item.append(span);
                item.onclick = () => {
                    selections.push(label);
                    field.value = mode === 'already-clicked' ? 'р508су' : label;
                    model.value = 'Лада';
                    menu.remove();
                    if (mode === 'open-order') {
                        const modal = document.createElement('div');
                        modal.id = 'modalSurface';
                        modal.textContent = 'Существует незакрытый заказ-наряд Заказ-наряд 26112080017 ' +
                            'от 20.11.2026 11:00:00 открыть его?';
                        document.body.append(modal);
                    }
                };
                list.append(item);
            }
            menu.replaceChildren(list);
            if (labels.length) document.body.append(menu);
            else menu.remove();
        };
    }""", case)
    if case in {"empty", "stale"}:
        assert _select_vehicle(form, header).presentation == (header.plate, header.recovered_plate_certificate)
        assert page.evaluate("selections") == ["P 508 CY 797 — СТС № 45 12 345678"]
    elif case == "open-order":
        with pytest.raises(AdditionalWindow) as raised:
            _select_vehicle(form, header)
        assert raised.value.open_order_number == "26112080017"
    else:
        with pytest.raises(OneCReadError, match="по полному номеру и СТС"):
            _select_vehicle(form, header)
        assert page.evaluate("selections") == (["Р508СУ797 — 4512345678"] if case == "already-clicked" else [])
    queries = page.evaluate("queries")
    assert queries[0] == header.plate
    assert ("Р508СУ79" in queries) is (case not in {"open-order", "already-clicked"})
    assert page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("case", ["empty-list", "not-applied", "blank-initial", "applied", "still-open",
                                  "different-vehicle"])
def test_supplier_retries_only_verified_unapplied_status_before_save(completed_editor, monkeypatch, case):  # noqa: F811
    page, browser, photo = completed_editor
    plan = _supplier_zero_plan(photo)
    _configure_supplier_document(page, plan.header, "blank")
    page.evaluate("""([target, mode]) => {
        const configure = window.onNewOrder;
        window.statusSearches = 0;
        window.statusClicks = 0;
        window.onNewOrder = section => {
            configure(section);
            const status = section.querySelector('#form5_СтатусЗаявки_i0');
            const original = mode === 'blank-initial' ? '' : 'Открыта';
            status.value = original;
            status.onfocus = () => { statusSearches++; };
            const menu = document.createElement('div');
            menu.id = 'editDropDown';
            menu.innerHTML = '<ol class="eddList"><li listindex="0"><span class="eddText"></span></li></ol>';
            menu.querySelector('.eddText').textContent = target;
            menu.onmousedown = e => e.preventDefault();
            menu.onclick = () => {
                statusClicks++;
                menu.remove();
                status.value = mode === 'applied' || statusClicks === 2 && mode !== 'still-open' ||
                    mode === 'empty-list' ? target : original;
                if (mode === 'different-vehicle') {
                    section.querySelector('#form5_ТС1_i0').value = 'А321ВС799';
                }
            };
            status.oninput = () => {
                if (status.value === target && (mode !== 'empty-list' || statusSearches > 1)) document.body.append(menu);
            };
            status.onblur = () => menu.remove();
        };
    }""", [plan.header.status, case])
    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    succeeds = case in {"empty-list", "not-applied", "blank-initial", "applied"}

    def authorize():
        assert succeeds
        return True

    result = save_new_test_order(browser, plan, authorize_save=authorize)
    assert bool(result.saved_number) is succeeds, result
    expected_searches = 1 if case in {"applied", "different-vehicle"} else 2
    expected_clicks = 2 if case in {"not-applied", "blank-initial", "still-open"} else 1
    assert page.evaluate("[statusSearches, statusClicks]") == [expected_searches, expected_clicks]
    assert page.evaluate("Number(localStorage['Записать'] || 0)") == int(succeeds)
    if succeeds:
        stored = page.evaluate("JSON.parse(localStorage.order)")
        assert stored["form5_СтатусЗаявки_i0"] == plan.header.status
        assert stored["form5_ТС1_i0"] == plan.header.plate
