"""Use isolated Chromium forms to verify empty warehouse and station in Beta."""

import os
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_one_c_fill_form import (
    _configure_supplier_document,
    _supplier_zero_plan,
    completed_editor,  # noqa: F401
    editor,  # noqa: F401
)
from test_one_c_list import chromium, order_list  # noqa: F401
from test_recheck_card import CERTIFICATE, saved_card  # noqa: F401

from zakaz.one_c_fill import OrderRoute
from zakaz.one_c_fill_evidence import SavedReadback
from zakaz.one_c_fill_form import _fill_fields, _NewForm
from zakaz.one_c_recheck_card import inspect_recheck_card
from zakaz.one_c_test_save import save_new_test_order
from zakaz.one_c_worker import OneCReadError

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in browser check")
REFERENCES = ("Склад", "СтанцияТехОбслуживания")


def _beta_plan(plan):
    route = OrderRoute("Филиал Б", plan.header.plate, "1000000002", CERTIFICATE, "XTA12345678901234")
    return replace(plan, header=replace(plan.header, warehouse="", station=""), target_base="Beta", route=route)


@pytest.mark.parametrize(("case", "suffix"), [
    ("empty", "Склад"),
    ("missing", "СтанцияТехОбслуживания"),
    ("autofilled", "Склад"),
    ("autofilled", "СтанцияТехОбслуживания"),
    ("during-click", "Склад"),
    ("after-save", "СтанцияТехОбслуживания"),
])
def test_beta_form_requires_present_empty_references_through_save(completed_editor, monkeypatch, case, suffix):  # noqa: F811
    page, browser, photo = completed_editor
    plan = _beta_plan(_supplier_zero_plan(photo))
    _configure_supplier_document(page, plan.header, "blank")
    page.evaluate("""([mode, suffix]) => {
        const fixture = window.onNewOrder;
        const ref = root => root.querySelector('[id="form5_' + suffix + '_i0"]');
        window.onNewOrder = section => {
            fixture(section);
            if (mode === 'missing') ref(section).remove();
            if (mode === 'autofilled') ref(section).value = 'Автоподстановка 1С';
            if (mode === 'during-click') {
                section.querySelector('#form5_ФормаЗаписать').addEventListener('pointerup', () => {
                    ref(section).value = 'Автоподстановка 1С';
                });
            }
            if (mode === 'after-save') window.afterSave = fresh => { ref(fresh).value = 'Автоподстановка 1С'; };
        };
    }""", [case, suffix])
    select_reference = _NewForm.select_reference
    selected = []

    def track_reference(form, suffix, *args, **kwargs):
        selected.append(suffix)
        return select_reference(form, suffix, *args, **kwargs)

    monkeypatch.setattr(_NewForm, "select_reference", track_reference)
    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.5)
    permission = Mock(return_value=True)

    if case in {"during-click", "after-save"}:
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=permission)
    else:
        result = save_new_test_order(browser, plan, authorize_save=permission)
        assert bool(result.saved_number) == (case == "empty"), result
    assert not set(selected).intersection(REFERENCES)
    if case in {"missing", "autofilled"}:
        permission.assert_not_called()
    if case == "autofilled":
        assert page.locator(f'[id="form5_{suffix}_i0"]').input_value() == "Автоподстановка 1С"
    expected_writes = int(case in {"empty", "after-save"})
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [
        expected_writes, 0, 0
    ]
    if case == "empty":
        saved = page.evaluate("JSON.parse(localStorage.order)")
        assert [saved[f"form5_{suffix}_i0"] for suffix in REFERENCES] == ["", ""]
        assert saved["form5_СтатусЗаявки_i0"] == plan.header.status


@pytest.mark.parametrize(("case", "suffix"), [
    ("empty", "Склад"),
    ("missing", "СтанцияТехОбслуживания"),
    ("autofilled", "Склад"),
    ("autofilled", "СтанцияТехОбслуживания"),
    ("whitespace", "Склад"),
    ("status-repair", "СтатусЗаявки"),
    ("unbound", "Склад"),
])
def test_beta_saved_card_requires_present_empty_references(saved_card, case, suffix):  # noqa: F811
    page, browser, form, order, original = saved_card
    plan = _beta_plan(original)
    for reference in REFERENCES:
        form.field(reference).evaluate("e => e.value = ''")
    if case == "missing":
        form.field(suffix).evaluate("e => e.remove()")
    if case == "autofilled":
        form.field(suffix).evaluate("e => e.value = 'Автоподстановка 1С'")
    if case == "whitespace":
        form.field(suffix).evaluate("e => e.value = ' '")
    if case == "status-repair":
        form.field(suffix).evaluate("e => e.value = ''")
    if case == "unbound":
        plan = replace(plan, route=None)
    permission = Mock(return_value=True)

    if case in {"empty", "status-repair"}:
        assert inspect_recheck_card(browser, form, order, plan, authorize_repair=permission) == (
            SavedReadback(plan.header.mileage, plan.header.status), case == "status-repair"
        )
    else:
        reason = "СТО" if suffix == "СтанцияТехОбслуживания" else suffix
        if case == "unbound":
            reason = "профилю записи"
        with pytest.raises(OneCReadError, match=reason):
            inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    if case == "status-repair":
        permission.assert_called_once_with()
        assert set(page.evaluate("edits")) == {"form1_СтатусЗаявки_i0"}
        assert page.evaluate("commands") == ["Записать"]
    else:
        permission.assert_not_called()
        assert page.evaluate("[edits, commands]") == [[], []]
