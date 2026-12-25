import os
from dataclasses import replace

import pytest
from test_one_c_fill_form import completed_editor, editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.one_c_fill_form import _fill_fields, _NewForm

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                                reason="Opt-in isolated Chromium integration")


@pytest.mark.parametrize(("case", "base", "clicks", "confirmed"), [
    ("prefilled", "Alpha", 0, True),
    ("applied", "Alpha", 1, True),
    ("delayed", "Alpha", 1, True),
    ("unapplied_then_applied", "Alpha", 2, True),
    ("unapplied_twice", "Alpha", 2, False),
    ("replaced_field", "Alpha", 1, False),
    ("changed_vehicle", "Alpha", 1, False),
    ("changed_model", "Alpha", 1, False),
    ("changed_tab", "Alpha", 1, False),
    ("vehicle_changes_on_retry_click", "Alpha", 1, False),
    ("no_candidate", "Alpha", 0, False),
    ("ambiguous", "Alpha", 0, False),
    ("unapplied_then_applied", "Beta", 1, False),
])
def test_photo_status_retries_only_after_a_proven_unapplied_selection(
    completed_editor, monkeypatch, case, base, clicks, confirmed,  # noqa: F811
):
    page, browser, plan = completed_editor
    plan = replace(plan, target_base=base, write_requested=True)
    page.evaluate("""([scenario, expected]) => {
        window.statusClicks = 0;
        window.onNewOrder = section => {
            const field = section.querySelector('#form5_СтатусЗаявки_i0');
            const original = 'В ремонте';
            field.value = scenario === 'prefilled' ? expected : original;
            const menu = document.createElement('div');
            menu.id = 'editDropDown';
            menu.onmousedown = e => e.preventDefault();
            menu.onpointerdown = () => {
                if (scenario === 'vehicle_changes_on_retry_click' && statusClicks === 1) {
                    section.querySelector('#form5_ТС1_i0').value = 'А321ВС799';
                }
            };
            const options = scenario === 'ambiguous' ? [expected, expected]
                : [scenario === 'no_candidate' ? 'Принят' : expected];
            menu.innerHTML = '<ol class="eddList">' + options.map((name, i) =>
                `<li listindex="${i}"><span class="eddText">${name}</span></li>`).join('') + '</ol>';
            field.oninput = () => document.body.append(menu);
            field.onblur = () => menu.remove();
            menu.onclick = () => {
                window.statusClicks++;
                menu.remove();
                field.value = original;
                if (scenario === 'applied' || (scenario === 'unapplied_then_applied' && statusClicks === 2)) {
                    field.value = expected;
                } else if (scenario === 'delayed') {
                    setTimeout(() => { field.value = expected; }, 250);
                } else if (scenario === 'replaced_field') {
                    field.replaceWith(field.cloneNode(true));
                } else if (scenario === 'changed_vehicle') {
                    section.querySelector('#form5_ТС1_i0').value = 'А321ВС799';
                } else if (scenario === 'changed_model') {
                    section.querySelector('#form5_Модель_i0').value = 'Kia Rio';
                } else if (scenario === 'changed_tab') {
                    document.querySelector('.openedItem.select').classList.remove('select');
                    addOrderTab('foreign').classList.add('select');
                }
            };
        };
    }""", [case, plan.header.status])
    form = _NewForm.open(browser)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *_args, **_kwargs: None)

    result = _fill_fields(form, plan, row_proofs=[])

    assert page.evaluate("window.statusClicks") == clicks
    assert page.evaluate("localStorage.length") == 0
    if case == "vehicle_changes_on_retry_click":
        assert form.field("ТС1").input_value() == "А321ВС799"
    assert ("Статус заказ-наряда" in result.filled) is confirmed
    if confirmed:
        assert not result.pending
        assert result.save_evidence.status_after_fill == plan.header.status
    else:
        assert result.pending
