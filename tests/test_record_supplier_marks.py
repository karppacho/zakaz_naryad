"""Verify the repair marks Alpha saves for a supplier PDF."""

import os
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from test_one_c_fill_form import (
    _configure_supplier_document,
    completed_editor,  # noqa: F401
    editor,  # noqa: F401
)
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.domain import Draft, WorkLine
from zakaz.one_c_fill import prepare_fill
from zakaz.one_c_fill_form import _fill_fields
from zakaz.one_c_test_save import save_new_test_order
from zakaz.one_c_worker import OneCReadError

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in browser check")
MARKS = ["ТО", "Техническое Обслуживание"]
CHIPS = "#form5_ТипыРемонтов .chipsItem"


@pytest.mark.parametrize("stage", ["preserved", "gearbox", "during-click", "after-save", "reopened", "unexpected-reopened"])
def test_alpha_supplier_pdf_checks_maintenance_marks_through_save(completed_editor, monkeypatch, stage):  # noqa: F811
    page, browser, photo = completed_editor
    work = {
        "gearbox": "Замена масла акпп",
        "unexpected-reopened": "Замена колеса",
    }.get(stage, "ТО Джили")
    draft = Draft(
        ocr_engine="pdf:demo_service", source_contractor='ООО "УК ДЕМОСЕРВИС"',
        plate=photo.header.plate, model=photo.header.model, mileage=photo.header.mileage,
        source_reason="Замена колеса", total=500,
        works=[WorkLine(name=work, performed=True, quantity=1, price=500, amount=500)],
    )
    plan = prepare_fill(draft, now=datetime(2026, 11, 20, 9, tzinfo=UTC), test_save=True)
    _configure_supplier_document(page, plan.header, "blank")
    page.evaluate("""([stage, chips]) => {
        const configure = window.onNewOrder;
        window.onNewOrder = section => {
            configure(section);
            if (stage === 'during-click') {
                section.querySelector('#form5_ФормаЗаписать').addEventListener('pointerup', () => {
                    section.querySelector(chips + ':first-child')?.remove();
                });
            }
            window.afterSave = fresh => {
                if (stage === 'after-save') fresh.querySelector(chips + ':last-child')?.remove();
                if (stage === 'reopened') fresh.querySelector('#form5_Пробег_i0').value = '7500';
                window.savedMarks = [...fresh.querySelectorAll(chips)].map(chip => chip.title);
            };
        };
    }""", [stage, CHIPS])

    def choose_marks(form):
        form.frame.locator("#form5_ТипыРемонтов .chips").evaluate("""(field, marks) => {
            field.innerHTML = marks.map(mark =>
                `<span class="chipsItem" title="${mark}"><span class="chipsTitle">${mark}</span></span>`
            ).join('');
        }""", MARKS)
        return True

    if stage in {"reopened", "unexpected-reopened"}:
        reopen = browser.read_saved_order_fields

        def reopen_with_changed_marks(*args, **kwargs):
            if stage == "reopened":
                page.locator(CHIPS).first.evaluate("chip => chip.remove()")
            else:
                page.locator("#form5_ТипыРемонтов .chips").evaluate("""field => {
                    field.innerHTML = '<span class="chipsItem" title="ТО"><span class="chipsTitle">ТО</span></span>';
                }""")
            return reopen(*args, **kwargs)

        read_saved_order = Mock(side_effect=reopen_with_changed_marks)
        monkeypatch.setattr(browser, "read_saved_order_fields", read_saved_order)

    select_maintenance = Mock(side_effect=choose_marks)
    monkeypatch.setattr("zakaz.one_c_fill_form.select_maintenance", select_maintenance)
    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.5)

    if stage in {"preserved", "gearbox"}:
        result = save_new_test_order(browser, plan, authorize_save=lambda: True)
        assert result.saved_number == "26112080017", result
        select_maintenance.assert_called_once()
        assert page.evaluate("window.savedMarks") == MARKS
        saved = page.evaluate("JSON.parse(localStorage.order)")
        assert saved["form5_ПричинаОбращения_i0"] == draft.reason
        assert saved["form5_СуммаИтого_i0"] == "0,00"
        assert page.locator("#form5_container .gridBody .gridLine").count() == 0
    else:
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=lambda: True)
        if stage == "unexpected-reopened":
            select_maintenance.assert_not_called()
        else:
            select_maintenance.assert_called_once()

    if stage == "after-save":
        assert page.evaluate("window.savedMarks") == [MARKS[0]]
    if stage in {"reopened", "unexpected-reopened"}:
        expected_maintenance = stage == "reopened"
        assert page.evaluate("window.savedMarks") == (MARKS if expected_maintenance else [])
        read_saved_order.assert_called_once()
        assert read_saved_order.call_args.kwargs["expected_maintenance"] is expected_maintenance

    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k => Number(localStorage[k] || 0))") == [
        int(stage != "during-click"), 0, 0,
    ]
