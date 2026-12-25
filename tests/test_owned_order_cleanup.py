"""Discard only our own, still unnumbered editor after a declined reference lookup."""

import os

import pytest
from test_one_c_fill_form import editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.one_c_fill_form import _NewForm

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                                reason="Opt-in real Chromium integration")


@pytest.mark.parametrize("scenario", ["missing", "delayed_button", "foreign", "unknown", "numbered",
                                      "cancelled", "lost_owner", "modal_on_blur"])
def test_close_after_failed_vehicle_lookup(editor, scenario):  # noqa: F811
    page, browser = editor
    form = _NewForm.open(browser)
    form.remember_owned_tab()
    page.evaluate("""scenario => {
        const owner = document.querySelector('.openedItem.select');
        const section = document.getElementById('page4');
        const field = document.getElementById('form5_ТС1_i0');
        const close = document.createElement('span');
        close.className = 'ico iHoverRound openedClose';
        close.textContent = '×';
        owner.append(close);
        window.actions = [];
        window.foreign = addOrderTab('manual', 'Заказ-наряд №00025 от 20.11.2026');
        const popup = document.createElement('div');
        popup.id = 'editDropDown';
        popup.textContent = '«А123ВС799» не найдено.';
        document.body.append(popup);
        if (scenario === 'numbered') {
            const number = document.createElement('input');
            number.id = 'form5_Номер_i0'; number.value = '26121580001';
            section.append(number);
        }
        if (scenario === 'lost_owner') delete owner[Symbol.for('zakaz.orderFormOwner')];
        function modal() {
            const panel = document.createElement('div');
            panel.id = 'modalSurface';
            panel.innerHTML = '<p>Сохранить изменения?</p><button>Да</button><button>Нет</button>';
            panel.onclick = e => {
                actions.push(e.target.innerText);
                if (e.target.innerText === 'Нет') {panel.remove(); owner.remove(); section.remove();}
            };
            document.body.append(panel);
        }
        close.onclick = () => {
            actions.push('close');
            if (!popup.isConnected) modal();
        };
        field.focus();
        if (scenario === 'foreign') foreign.focus();
        if (scenario === 'unknown') popup.innerHTML = '<button>Другое действие</button>';
        field.onblur = () => {
            actions.push('blur');
            if (scenario === 'modal_on_blur') modal();
            if (scenario === 'delayed_button') {
                close.hidden = true;
                setTimeout(() => close.hidden = false, 500);
            }
            setTimeout(() => popup.remove(), 100);
        };
    }""", scenario)
    if scenario == "cancelled":
        form.cancelled.set()
    discarded = scenario in {"missing", "delayed_button"}
    assert form.close_owned_tab() is discarded
    assert page.evaluate("window.actions") == (
        ["blur", "close", "Нет"] if discarded else ["blur"] if scenario == "modal_on_blur" else []
    )
    assert page.locator("#openedCell_cmd_manual").count() == 1
    assert page.locator("#page4").count() == int(not discarded)
