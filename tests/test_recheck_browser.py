"""Fresh tab, native document identity and all three supported grids, without production pages."""
import os
import threading
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal
from unittest.mock import Mock

import pytest
from test_one_c_fill_form import completed_editor, editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401
from test_recheck_card import saved_card  # noqa: F401

from zakaz import one_c_list
from zakaz.one_c_fill_evidence import SaveControl, SaveEvidence
from zakaz.one_c_recheck import recheck_order, verify_saved_grids
from zakaz.one_c_recheck_card import inspect_recheck_card
from zakaz.one_c_worker import OneCReadError, _BrowserSession

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in browser check")
NUMBER = "26112080017"
DATE = "20.11.2026 11:00:00"


@pytest.mark.parametrize("case", [
    "match", "boxless", "changed_amount", "wrong_unit", "other_certificate", "extra_sto", "owned",
    "sintec_pieces", "sintec_wrong_quantity",
])
def test_open_and_compare_native_saved_card_without_creation(completed_editor, monkeypatch, case):  # noqa: F811
    page, browser, plan = completed_editor
    plan = replace(plan, header=replace(plan.header, recovered_plate_certificate="1234567890"))
    if case.startswith("sintec_"):
        oil = replace(plan.materials[0], name="Масло моторное Sintec Platinum 7000 SAE 5W-30",
                      article=None, unit="л", quantity=Decimal(5))
        plan = replace(plan, materials=(oil,))
    page.evaluate("""([caseName, materialName]) => {
        window.showRecordedCard = () => {
            list.hidden = true;
            document.querySelectorAll('.openedItem.select').forEach(el => el.classList.remove('select'));
            afterCreate();
            const title = document.querySelector('#page4 h1');
            const tab = document.querySelector('.openedItem.select');
            if (caseName === 'boxless') {
                document.querySelector('#form5_container').style.cssText='width:0;height:0;overflow:visible';
                document.querySelector('#form5_Страницы').style.width='800px';
            }
            const heading = 'Заказ-наряд 26112080017 от 20.11.2026 11:00:00';
            tab.title = title.title = title.textContent = heading;
            tab.innerHTML = '<span class="openedItemTitle dots">' + heading + '</span>';
            document.getElementById('form5_ТС1_i0').value += ' - ' +
                (caseName === 'other_certificate' ? '1234567891' : '1234567890');
            const cells = [...document.querySelectorAll('#page4 .gridBody .gridBoxText')];
            if (cells[4].textContent !== '50' || cells[8].textContent !== 'шт') throw Error('unexpected grid');
            if (caseName === 'changed_amount') cells[4].textContent='51,00';
            if (caseName === 'wrong_unit') cells[8].textContent='литр';
            if (caseName.startsWith('sintec_')) {
                cells[6].textContent = materialName;
                cells[7].textContent = '';
                cells[9].textContent = caseName === 'sintec_pieces' ? '5' : '4';
            }
            if (caseName === 'extra_sto') {
                const bodies = document.querySelectorAll('#page4 .gridBody');
                bodies[2].innerHTML=bodies[1].innerHTML;
            }
        };
        if (caseName === 'owned') showRecordedCard();
    }""", [case, plan.materials[0].name])

    browser._background_order_tab = lambda *_: nullcontext(page)
    browser._page_and_form = lambda: _BrowserSession._page_and_form(browser)
    browser.read_saved_order_fields = lambda *a, **k: _BrowserSession.read_saved_order_fields(browser, *a, **k)
    monkeypatch.setattr(one_c_list, "find_single_order_number", lambda *a, **k: (None, {}, 0))
    open_row = Mock(side_effect=lambda *a: page.evaluate("showRecordedCard()") if case != "owned" else None)
    monkeypatch.setattr(one_c_list, "open_verified_row", open_row)
    permission = Mock(return_value=True)
    evidence = SaveEvidence(7000, document_date=DATE, before_click_document_date=DATE,
                            before_click_status=plan.header.status)
    control = SaveControl(permission, Mock(), evidence)
    if case in {"match", "boxless", "sintec_pieces"}:
        checked = recheck_order(browser, plan, NUMBER, control, threading.Event())
        assert checked.saved_number == NUMBER and checked.save_evidence.readback_mileage == 7000
    else:
        with pytest.raises(OneCReadError):
            recheck_order(browser, plan, NUMBER, control, threading.Event())
    assert open_row.call_count <= 1
    permission.assert_not_called()
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].every(k => !localStorage[k])")


@pytest.mark.parametrize("case", ["match", "missing", "repair", "surplus"])
def test_supplier_real_grid_seals_survive_header_repair(saved_card, monkeypatch, case):  # noqa: F811
    page, browser, form, order, plan = saved_card
    monkeypatch.setattr("zakaz.one_c_recheck.verify_saved_grids", verify_saved_grids)
    page.evaluate("""scenario => {
        const root = document.getElementById('form1_container');
        const tabs = document.createElement('div'), content = document.createElement('div');
        tabs.id = 'tabHeader_form1_Страницы';
        content.id = 'form1_Страницы';
        root.appendChild(content).append(tabs);
        const grids = [];
        for (const [id,label,gridId] of [
            ['ОбщиеДанные','Общие данные',null],
            ['Автоработы','Автоработы','НеисправностиИРаботы'],
            ['МатериалыСТО','Материалы заказчика','ЗапчастиИМатериалыСобственные'],
            ['МатериалыЗаказчика','Материалы СТО','ЗапчастиИМатериалы']
        ]) {
            const tab = document.createElement('button');
            tab.className='tabsItem';tab.id='thpage_form1_'+id;tab.textContent=label;tabs.append(tab);
            tab.onclick=()=>grids.forEach(el=>el.hidden=el.id!=='form1_'+gridId);
            if (!gridId) continue;
            const grid=document.createElement('div');grid.id='form1_'+gridId;grid.className='grid';grid.hidden=true;
            const line=values=>'<div class="gridLine">'+values.map((v,i)=>
                '<div class="gridBox" colindex="'+i+'"><span class="gridBoxText">'+v+'</span></div>').join('')+'</div>';
            const row=scenario==='surplus' && grids.length===0 ? line(['1','Шиномонтаж']) : '';
            grid.innerHTML='<div class="gridContent"><div class="gridHead">'+line(['N','Наименование'])+
                '</div><div class="gridBody">'+row+'</div></div>';
            content.append(grid);grids.push(grid);
        }
        if (scenario!=='match') document.getElementById('form1_ПричинаОбращения_i0').value='';
    }""", case)
    permit = Mock(return_value=True) if case != "missing" else None
    if case in {"surplus", "missing"}:
        with pytest.raises(OneCReadError):
            inspect_recheck_card(browser, form, order, plan, authorize_repair=permit)
        if permit:
            permit.assert_not_called()
    else:
        result, changed = inspect_recheck_card(browser, form, order, plan, authorize_repair=permit)
        assert result.mileage == plan.header.mileage and changed == (case == "repair")
        assert permit.call_count == int(changed)
    assert page.evaluate("commands") == (["Записать"] if case == "repair" else [])
