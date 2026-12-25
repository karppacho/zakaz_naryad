"""Use a separate browser context to exercise the existing card's write boundary."""

import os
import threading
from dataclasses import replace
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_one_c_list import chromium  # noqa: F401

from zakaz.one_c_fill import FillHeader, FillPlan
from zakaz.one_c_fill_evidence import SavedReadback
from zakaz.one_c_fill_form import _NewForm
from zakaz.one_c_recheck_card import inspect_recheck_card
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in browser check")

NUMBER = "26121580001"
DATE = "15.12.2026 10:54:36"
PLATE = "А123ВС777"
CERTIFICATE = "1000000001"
TAB = "openedCell_cmd_a1b2c3d4-1234-1234-1234-123456789abc"
HEADING = f"Заказ-наряд {NUMBER} от {DATE}"


@pytest.fixture
def saved_card(chromium, monkeypatch):  # noqa: F811
    driver, _launcher = chromium
    header = FillHeader(
        date(2026, 12, 15), PLATE, PLATE, "HAVAL JOLION", 7000, "Замена колеса", False,
        operation="Ремонт на своем СТО", warehouse="ЦЕНТРАЛЬНЫЙ СКЛАД", station="ДЕМОСЕРВИС",
        contractor=None, contract=None, price_type=None, recovered_plate_certificate=CERTIFICATE,
    )
    plan = FillPlan(header, (), (), (), payable_total=Decimal(0), supplier_pdf=True)
    order = OrderCandidate(NUMBER, DATE, PLATE)
    with driver.new_context(service_workers="block") as context:
        context.route("**/*", lambda route: route.abort())
        page = context.new_page()
        page.set_content(f"""
            <div id="openedCell_cont"><div class="openedItem dots select" id="{TAB}" title="{HEADING}">
                <span class="openedItemTitle dots">{HEADING}</span>
            </div></div>
            <div id="page1">
                <div class="toplineBoxTitle" id="VW_page1headerTopLine_title" title="{HEADING}">{HEADING}</div>
                <div id="form1_container">
                    <input id="form1_ТС1_i0" value="{PLATE} - {CERTIFICATE}">
                    <input id="form1_Модель_i0" value="{header.model}">
                    <input id="form1_Номер_i0" value="{NUMBER}">
                    <input id="form1_Дата_i0" value="{DATE}">
                    <input id="form1_ТипОперации_i0" value="{header.operation}">
                    <input id="form1_СтатусЗаявки_i0" value="{header.status}">
                    <input id="form1_Пробег_i0" value="{header.mileage}">
                    <textarea id="form1_ПричинаОбращения_i0">{header.reason}</textarea>
                    <input id="form1_Склад_i0" value="{header.warehouse}">
                    <input id="form1_СтанцияТехОбслуживания_i0" value="{header.station}">
                    <span id="form1_СуммаИтого#title_text">Итого:</span>
                    <input id="form1_СуммаИтого_i0" value="0,00">
                    <span id="form1_ПредварительнаяСтоимость#title_text">Предварительная стоимость:</span>
                    <input id="form1_ПредварительнаяСтоимость_i0" value="0,00">
                    <span id="form1_СуммаРемонтаРаботы#title_text">Стоимость работ:</span>
                    <input id="form1_СуммаРемонтаРаботы_i0" value="0,00">
                    <span id="form1_МатериалыЗаказчика#title_text">Стоимость материалов заказчика:</span>
                    <input id="form1_МатериалыЗаказчика_i0" value="0,00">
                    <span id="form1_МатериалыСТО#title_text">Стоимость материалов СТО:</span>
                    <input id="form1_МатериалыСТО_i0" value="0,00">
                    <span id="form1_МатериалыСТОБезСкидок#title_text">Стоимость материалов СТО без скидок и наценок:</span>
                    <input id="form1_МатериалыСТОБезСкидок_i0" value="0,00">
                    <span id="form1_Списание#title_text">Списание:</span>
                    <input id="form1_Списание_i0">
                    <div id="form1_ТипыРемонтов"></div>
                    <button id="form1_ФормаЗаписать">Записать</button>
                    <button id="form1_ФормаПровести">Провести</button>
                    <button id="form1_ФормаСоздать">Создать</button>
                </div>
            </div>
        """)
        page.evaluate(r"""([heading, warehouse, station, status]) => {
            const root = document.getElementById('form1_container');
            const tab = document.querySelector('.openedItem.select');
            const caption = tab.querySelector('.openedItemTitle');
            const title = document.querySelector('.toplineBoxTitle');
            const titleChanges = text => { tab.title = caption.textContent = title.title = title.textContent = text; };
            window.edits = [];
            window.commands = [];
            root.addEventListener('input', event => { window.edits.push(event.target.id); titleChanges(heading + ' *'); });
            for (const [suffix, expected] of [['Склад', warehouse], ['СтанцияТехОбслуживания', station], ['СтатусЗаявки', status]]) {
                const field = document.getElementById('form1_' + suffix + '_i0');
                field.addEventListener('input', () => {
                    if (document.getElementById('editDropDown') || field.value !== expected) return;
                    const menu = document.createElement('div');
                    menu.id = 'editDropDown';
                    menu.innerHTML = '<ol class="eddList"><li listindex="0"><span class="eddText"></span></li></ol>';
                    menu.querySelector('.eddText').textContent = expected;
                    menu.onclick = () => { field.value = expected; menu.remove(); };
                    root.append(menu);
                });
            }
            root.querySelectorAll('button').forEach(button => button.addEventListener('click', () => {
                window.commands.push(button.textContent);
                if (!window.rejectSave) titleChanges(heading);
            }));
        }""", [HEADING, header.warehouse, header.station, header.status])

        def verify_grids(_form, _plan, check):
            check()
            return []

        monkeypatch.setattr("zakaz.one_c_recheck.verify_saved_grids", verify_grids)
        form = _NewForm(page, page.main_frame, "form1", TAB, "page1", threading.Event())
        yield page, SimpleNamespace(_page=lambda: page), form, order, plan


def test_complete_card_is_read_only(saved_card):
    page, browser, form, order, plan = saved_card
    permission = Mock(return_value=True)
    observed, changed = inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    assert observed == SavedReadback(plan.header.mileage, plan.header.status)
    assert changed is False
    permission.assert_not_called()
    assert page.evaluate("[edits, commands]") == [[], []]


@pytest.mark.parametrize(("suffix", "field_name"), [
    ("СтанцияТехОбслуживания", "station"), ("Склад", "warehouse"), ("СтатусЗаявки", "status"),
    ("Пробег", "mileage"), ("ПричинаОбращения", "reason"),
])
def test_only_empty_field_is_repaired_once(saved_card, suffix, field_name):
    page, browser, form, order, plan = saved_card
    field = form.field(suffix)
    field.evaluate("e => e.value = ''")
    permission = Mock(return_value=True)
    observed, changed = inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    assert field.input_value() == str(getattr(plan.header, field_name))
    assert observed == SavedReadback(plan.header.mileage, plan.header.status)
    assert changed is True
    permission.assert_called_once_with()
    assert set(page.evaluate("edits")) == {f"form1_{suffix}_i0"}
    assert page.evaluate("commands") == ["Записать"]


def test_multiple_missing_values_are_saved_together_and_read_without_a_second_write(saved_card):
    page, browser, form, order, plan = saved_card
    fields = ("Склад", "СтанцияТехОбслуживания", "СтатусЗаявки", "Пробег", "ПричинаОбращения")
    for suffix in fields:
        form.field(suffix).evaluate("e => e.value = ''")
    permission = Mock(return_value=True)
    observed = SavedReadback(plan.header.mileage, plan.header.status)
    assert inspect_recheck_card(browser, form, order, plan, authorize_repair=permission) == (observed, True)
    assert inspect_recheck_card(browser, form, order, plan) == (observed, False)
    permission.assert_called_once_with()
    assert set(page.evaluate("edits")) == {f"form1_{suffix}_i0" for suffix in fields}
    assert page.evaluate("commands") == ["Записать"]


@pytest.mark.parametrize(("suffix", "value", "reason"), [
    ("Номер", "26121580002", "номер"),
    ("Дата", "15.12.2026 10:54:35", "дата"),
    ("ТС1", f"{PLATE} - 1000000002", "СТС"),
    ("Модель", "KIA RIO", "модель"),
    ("СтанцияТехОбслуживания", "Другое СТО", "СТО"),
    ("Пробег", "7100", "Пробег"),
    ("СуммаРемонтаРаботы", "0,01", "Стоимость работ"),
    ("СуммаИтого", "1,00", "итог"),
    ("Списание", "Документ списания", "Списание"),
])
def test_verified_identity_and_nonempty_values_are_required_before_any_edit(saved_card, suffix, value, reason):
    page, browser, form, order, plan = saved_card
    form.field(suffix).evaluate("(e, v) => e.value = v", value)
    other_field = "Склад" if suffix != "Склад" else "ПричинаОбращения"
    form.field(other_field).evaluate("e => e.value = ''")
    permission = Mock(return_value=True)
    with pytest.raises(OneCReadError, match=reason):
        inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    permission.assert_not_called()
    assert form.field(suffix).input_value() == value
    assert page.evaluate("[edits, commands]") == [[], []]


@pytest.mark.parametrize("reason", ["denied", "readonly", "changed_while_authorizing", "cancelled_while_authorizing"])
def test_empty_fields_are_untouched_without_current_permission(saved_card, reason):
    page, browser, form, order, plan = saved_card
    field = form.field("ПричинаОбращения")
    field.evaluate("e => e.value = ''")

    def authorize():
        if reason == "changed_while_authorizing":
            field.evaluate("e => e.value = 'Заполнил сотрудник'")
        if reason == "cancelled_while_authorizing":
            form.cancelled.set()
        return reason != "denied"

    permission = Mock(side_effect=authorize) if reason != "readonly" else None
    with pytest.raises(OneCReadError):
        inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    if permission:
        permission.assert_called_once_with()
    assert page.evaluate("[edits, commands]") == [[], []]
    assert field.input_value() == ("Заполнил сотрудник" if reason == "changed_while_authorizing" else "")


@pytest.mark.parametrize("mutation", [
    "document.querySelector('.openedItemTitle').textContent = 'Другая карточка'",
    "document.querySelector('.openedItem.select').append(Object.assign(document.createElement('span'), "
    "{className:'openedItemNumber dots', textContent:'Другой номер'}))",
    "document.getElementById('form1_Пробег_i0').value = '7100'",
    "document.getElementById('form1_container').append(document.getElementById('form1_Модель_i0').cloneNode())",
    "document.querySelector('.openedItem.select').classList.remove('select')",
    "document.querySelector('#page1').append(Object.assign(document.createElement('div'), "
    "{id:'modalSurface', textContent:'Другой диалог'}))",
])
def test_native_save_is_blocked_if_card_changes_between_pointer_and_click(saved_card, mutation):
    page, browser, form, order, plan = saved_card
    form.field("ПричинаОбращения").evaluate("e => e.value = ''")
    page.locator("#form1_ФормаЗаписать").evaluate(
        "e => e.addEventListener('pointerup', () => {" + mutation + "}, {once:true})",
    )
    permission = Mock(return_value=True)
    with pytest.raises(OneCReadError):
        inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    permission.assert_called_once_with()
    assert page.evaluate("commands") == []


def test_normal_order_with_an_empty_header_does_not_use_supplier_repair(saved_card):
    page, browser, form, order, plan = saved_card
    form.field("ПричинаОбращения").evaluate("e => e.value = ''")
    with pytest.raises(OneCReadError, match="Причина обращения"):
        inspect_recheck_card(browser, form, order, replace(plan, supplier_pdf=False), authorize_repair=lambda: True)
    assert page.evaluate("[edits, commands]") == [[], []]


def test_field_populated_by_native_focus_is_preserved(saved_card):
    page, browser, form, order, plan = saved_card
    field = form.field("ПричинаОбращения")
    field.evaluate("""e => {
        e.value = '';
        e.addEventListener('focus', () => { e.value = 'Заполнил сотрудник'; }, {once:true});
    }""")
    with pytest.raises(OneCReadError, match="Причина обращения"):
        inspect_recheck_card(browser, form, order, plan, authorize_repair=lambda: True)
    assert field.input_value() == "Заполнил сотрудник"
    assert page.evaluate("[edits, commands]") == [[], []]


@pytest.mark.parametrize("dirty", [True, False])
def test_preexisting_edits_and_hidden_duplicates_block_verification(saved_card, dirty):
    page, browser, form, order, plan = saved_card
    if dirty:
        page.locator(".openedItem.select").evaluate("e => e.title += ' *'")
    else:
        form.field("Модель").evaluate("""e => {
            const duplicate = e.cloneNode();
            duplicate.hidden = true;
            duplicate.value = 'Другая модель';
            e.after(duplicate);
        }""")
    permission = Mock(return_value=True)
    with pytest.raises(OneCReadError, match="несохранённые изменения|дубли"):
        inspect_recheck_card(browser, form, order, plan, authorize_repair=permission)
    permission.assert_not_called()
    assert page.evaluate("[edits, commands]") == [[], []]
