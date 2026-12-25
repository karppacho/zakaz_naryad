"""Prove that only the newly opened 1C form can receive rehearsal input."""

import os
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.one_c_fill_form import _NewForm
from zakaz.one_c_fill_rows import AmbiguousMaterialReference
from zakaz.one_c_worker import OneCFillWaiting, OneCReadError
from zakaz.work_match import AmbiguousWorkReference, work_names_match

pytestmark = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                                reason="Opt-in real Chromium integration")


@pytest.fixture
def editor(order_list):  # noqa: F811
    page, launcher, _ = order_list
    page.evaluate("""() => {
        const title = 'Заказ-наряд (создание)';
        const tabs = document.getElementById('openedCell_cont');
        window.addOrderTab = (name, caption=title) => {
            const tab = document.createElement('button');
            tab.id = 'openedCell_cmd_' + name;
            tab.title = tab.textContent = caption;
            tab.className = 'openedItem dots';
            tabs.append(tab);
            return tab;
        };
        window.addOrderPage = (pageId, prefix, caption=title) => {
            const section = document.createElement('section');
            section.id = pageId;
            section.innerHTML = '<h1 class="toplineBoxTitle"></h1><div style="width:0;height:0;overflow:visible">' +
                '<input><div><input></div><textarea></textarea></div>';
            const [heading, root] = section.children;
            heading.title = heading.textContent = caption;
            root.id = prefix + '_container';
            const [vehicle, warehouse, reason] = root.children;
            vehicle.id = prefix + '_ТС1_i0';
            warehouse.id = prefix + '_Склад';
            warehouse.firstChild.id = prefix + '_Склад_i0';
            warehouse.firstChild.value = 'Старый склад';
            reason.id = prefix + '_ПричинаОбращения_i0';
            document.body.append(section);
            return section;
        };
        const create = document.createElement('a');
        create.id = 'form6_ФормаСоздать';
        create.href = '#'; create.textContent = 'Создать';
        create.onclick = (event) => {
            event.preventDefault();
            document.getElementById('list').hidden = true;
            window.afterCreate();
        };
        document.getElementById('list').append(create);
        window.afterCreate = () => {
            addOrderTab('new').classList.add('select');
            addOrderPage('page4','form5');
        };
    }""")
    return page, SimpleNamespace(_page=lambda: page, launcher=launcher)


@pytest.fixture
def completed_editor(editor, monkeypatch):
    from zakaz.one_c_fill import FillHeader, FillMaterial, FillPlan, FillWork
    from zakaz.one_c_fill_evidence import SavedReadback, observed_mileage
    from zakaz.one_c_fill_form import FillResult, _select_vehicle
    from zakaz.one_c_fill_rows import _open_named_grid, _record_grid
    from zakaz.one_c_worker import _load_helpers

    page, browser = editor
    browser.document, _ = _load_helpers(Path(__file__).resolve().parents[1] / "tools/windows_1c")
    header = FillHeader(date(2026, 11, 20), "А123ВС799", None, "Лада", 7000,
                        "ТЕСТ!!!ТЕСТ!!!ТЕСТ Замена масла", False)
    line = FillWork(0, "Замена масла", None, Decimal(1), Decimal(50), Decimal(50))
    material = FillMaterial(0, "Фильтр М123", "М123", None, "шт", Decimal(2))
    plan = FillPlan(header, (line,), (material,), (), Decimal(50))
    # Isolate the irreversible boundary after the existing grid fill and readback.
    # Simulate the native form being rebuilt after a successful server response.
    page.evaluate("""fields => {
        window.afterCreate = () => {
            const tab = addOrderTab('ed086bc2-4334-4bbf-9160-bb136caf47ae');
            tab.classList.add('select');
            const section = addOrderPage('page4','form5');
            const title = section.querySelector('h1');
            title.id = 'VW_page4headerTopLine_title';
            const root = section.querySelector('#form5_container');
            root.style.cssText=''; root.replaceChildren();
            for (const [suffix, value] of Object.entries(fields)) {
                const input = document.createElement('input'); input.id='form5_'+suffix+'_i0';
                input.value=value; root.append(input);
            }
            const vehicle=root.querySelector('#form5_ТС1_i0');
            const vehicleMenu=document.createElement('div'); vehicleMenu.id='editDropDown';
            vehicleMenu.innerHTML='<ol class="eddList"><li listindex="0"><span class="eddText"></span></li></ol>';
            vehicleMenu.querySelector('.eddText').textContent=fields['ТС1'];
            vehicleMenu.onmousedown=e=>e.preventDefault();
            vehicleMenu.onclick=() => {
                vehicle.value=fields['ТС1'];
                vehicleMenu.remove();
            };
            vehicle.oninput=() => document.body.append(vehicleMenu);
            vehicle.onblur=() => vehicleMenu.remove();
            const total=document.createElement('span');
            total.id='form5_СуммаИтого#title_text'; total.textContent='Итого:'; root.append(total);
            const pages=document.createElement('div'), tabs=document.createElement('div'), panels=document.createElement('main');
            pages.id='form5_Страницы'; tabs.id='tabHeader_form5_Страницы'; pages.append(tabs, panels); root.append(pages);
            const tableSpecs = [
                ['ОбщиеДанные','Общие данные',null,[],[]],
                ['Автоработы','Автоработы','НеисправностиИРаботы',['N','Работа','Количество','Цена','Сумма'],
                 [['1','Замена масла','1','50','50']]],
                ['МатериалыСТО','Материалы заказчика','ЗапчастиИМатериалыСобственные',
                 ['N','Номенклатура','Артикул','Единица','Количество'],[['1','Фильтр М123','М123','шт','2']]],
                ['МатериалыЗаказчика','Материалы СТО','ЗапчастиИМатериалы',['N','Номенклатура'],[]]
            ];
            for (const [name,caption,id,columns,rows] of tableSpecs) {
                const tab=document.createElement('button'); tab.className='tabsItem';
                tab.id='thpage_form5_'+name; tab.textContent=caption;tabs.append(tab);
                if (!id) continue;
                const panel=document.createElement('section'), grid=document.createElement('div'); panel.hidden=true;
                grid.id='form5_'+id; grid.className='grid'; panel.append(grid); panels.append(panel);
                const line=values => '<div class="gridLine">'+values.map((v,i)=>
                    '<div class="gridBox" colindex="'+i+'"><span class="gridBoxText">'+v+'</span></div>').join('')+'</div>';
                grid.innerHTML='<div class="gridContent"><div class="gridHead">'+line(columns)+
                    '</div><div class="gridBody">'+rows.map(line).join('')+'</div></div>';
            }
            section.addEventListener('click', e => {
                const tab=e.target.closest('.tabsItem'); if (!tab) return;
                const active=tableSpecs.find(s=>'thpage_form5_'+s[0]===tab.id);
                if (active) for (const grid of section.querySelectorAll('.grid')) {
                    const panel=grid.closest('section');
                    if (panel!==section) panel.hidden=grid.id!==('form5_'+active[2]);
                }
            });
            for (const [name,text] of [['Записать','Записать'],['Провести','Провести'],
                                       ['ЗаписатьИЗакрыть','Записать и закрыть']]) {
                const cmd=document.createElement('button'); cmd.id='form5_Форма'+name;
                cmd.textContent=text; section.prepend(cmd);
                cmd.onclick=()=>{
                    localStorage[name]=Number(localStorage[name]||0)+1;
                    if(name!=='Записать') return;
                    localStorage.order=JSON.stringify(Object.fromEntries(
                        [...root.querySelectorAll('input')].map(e=>[e.id,e.value])));
                    const fresh=root.cloneNode(true);
                    root.replaceWith(fresh);
                    const caption='Заказ-наряд №26112080017 от 20.11.2026 11:00:00';
                    tab.title=tab.textContent=title.title=title.textContent=caption;
                    window.afterSave?.(fresh,tab,title);
                };
            }
            window.onNewOrder?.(section);
        };
    }""", {"ТС1": header.plate, "Модель": header.model, "ТипОперации": header.operation,
           "Контрагент": header.contractor, "ДоговорКонтрагента": header.contract, "Склад": header.warehouse,
           "СтатусЗаявки": header.status, "ТипЦен": header.price_type, "Дата": "20.11.2026", "Пробег": "7 000",
           "ПричинаОбращения": header.reason, "СуммаИтого": "50,00"})
    def completed(form, plan, *, row_proofs):
        form.vehicle_selection = _select_vehicle(form, plan.header)
        pending = []
        for kinds in (("works",), ("materials", "customer_materials"), ("sto_materials", "sto_on_customer_grid")):
            grid = _open_named_grid(form, kinds)
            _record_grid(grid, kinds, grid.snapshot(), row_proofs, pending)
        page.locator("#thpage_form5_ОбщиеДанные").click()
        return FillResult(("Работа 1 — позиция",), tuple(pending))

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", completed)

    def reopen(_order, _vehicle, _cancelled, *, expected_maintenance=None):
        from zakaz.one_c_fill_maintenance import maintenance_marks_match

        if expected_maintenance is not None and not maintenance_marks_match(page, "form5", expected_maintenance):
            raise OneCReadError("Не подтверждены отметки ТО")
        stored = page.evaluate("JSON.parse(localStorage.order)")
        return SavedReadback(observed_mileage(stored["form5_Пробег_i0"]), stored["form5_СтатусЗаявки_i0"])

    browser.read_saved_order_fields = reopen
    return page, browser, plan


@pytest.mark.parametrize("case", ["standard", "reordered_layout", "reselect_vehicle", "wrong_number", "wrong_date", "wrong_vehicle",
                                  "save_error", "status_not_saved", "repeat_prompt", "prior_uncertain", "prior_open", "resume_confirmed",
                                  "foreign_buttons", "delayed_prompt", "delayed_backdrop", "delayed_native_buttons",
                                  "duplicate_yes", "no_prompt", "late_old_fields", "switch_while_loading", "single_digit_hour",
                                  "late_native_question", "prompt_period", "prompt_comma", "padded_heading",
                                  "measurement_copy", "transparent_copy", "same_panel_copy", "aria_copy_inside",
                                  "nested_native_buttons", "native_title_and_commands", "late_native_buttons",
                                  "confirmation_timeout_after_click", "replaced_page_on_return", "replaced_root_on_return",
                                  "preview", "matching_model", "certificate_without_oil",
                                  "old_model_mismatch_without_certificate", "model_contradicts_plan_without_certificate",
                                  "unconfirmed_model_without_certificate", "wrong_model", "blank_model", "missing_model",
                                  "model_changes_on_save", "oil_model_conflict_without_certificate",
                                  "oil_model_conflict_with_certificate", "oil_model_with_stale_live_model_with_certificate",
                                  "oil_model_with_stale_live_model_without_certificate"])
def test_open_order_resolution_saves_old_status_once_and_returns_to_the_same_draft(
    completed_editor, monkeypatch, caplog, case,
):
    from zakaz import one_c_test_save
    from zakaz.one_c_fill_evidence import SaveControl, SavedReadback, SaveEvidence
    from zakaz.one_c_fill_form import _fill_fields, _select_vehicle, fill_new_form

    page, browser, plan = completed_editor
    if case == "native_title_and_commands":
        caplog.set_level("INFO", logger="zakaz.one_c_fill_form")
    if case == "confirmation_timeout_after_click":
        from playwright.sync_api import ElementHandle, TimeoutError

        real_click = ElementHandle.click

        def delayed_receipt(button, **kwargs):
            is_confirmation = button.inner_text() == "Да"
            real_click(button, **kwargs)
            if is_confirmation:
                raise TimeoutError("Confirmation reached the simulated 1C page before Playwright timed out")

        monkeypatch.setattr(ElementHandle, "click", delayed_receipt)
    old_number = "26120380053"
    if case in {"matching_model", "wrong_model", "blank_model", "missing_model", "model_changes_on_save",
                "oil_model_with_stale_live_model_with_certificate", "oil_model_with_stale_live_model_without_certificate"}:
        plan = replace(plan, header=replace(plan.header, material_vehicle_model="LADA (ВАЗ)"))
    if case in {"old_model_mismatch_without_certificate", "unconfirmed_model_without_certificate"}:
        plan = replace(plan, header=replace(plan.header, model="Kia Rio"))
    if case in {"oil_model_conflict_without_certificate", "oil_model_conflict_with_certificate"}:
        plan = replace(plan, header=replace(plan.header, model="Kia Rio", material_vehicle_model="Kia Rio"))
    page.evaluate("""caseName => {
        window.events = [];
        window.oldStatusEdits = 0;
        window.vehiclePicks = 0;
        window.onNewOrder = section => {
            if (caseName === 'resume_confirmed') return;
            const draftTab = document.querySelector('.openedItem.select');
            window.originalDraftTab ??= draftTab;
            const newVehicle = section.querySelector('#form5_ТС1_i0');
            const newModel = section.querySelector('#form5_Модель_i0');
            const hasCertificate = ['native_title_and_commands', 'certificate_without_oil', 'oil_model_conflict_with_certificate',
                'oil_model_with_stale_live_model_with_certificate'].includes(caseName);
            const vehicleDetail = hasCertificate ? ' — 1234567890'
                : caseName === 'unconfirmed_model_without_certificate' ? ' — Карточка 2' : '';
            const kia = ['certificate_without_oil', 'old_model_mismatch_without_certificate',
                'model_contradicts_plan_without_certificate', 'unconfirmed_model_without_certificate'].includes(caseName);
            const oilConflict = caseName.startsWith('oil_model_conflict');
            const staleModel = caseName.startsWith('oil_model_with_stale_live_model');
            const pickedModel = oilConflict || staleModel ? 'Hyundai Solaris' : kia ? 'Kia Rio' : 'Лада';
            const orderTime = ['single_digit_hour', 'padded_heading'].includes(caseName) ? '9:28:34' : '17:28:34';
            newModel.value = staleModel || caseName === 'unconfirmed_model_without_certificate' ? pickedModel : '';
            function question() {
                const overlay = document.createElement('div'); overlay.id = 'modalSurface';
                overlay.style.cssText = 'height:1px;width:1px';
                const dialog = document.createElement('section');
                if (caseName === 'reordered_layout') dialog.style.cssText = 'position:fixed;top:50px;left:100px;border:1px solid';
                else dialog.setAttribute('role', 'alertdialog');
                const questionEnd = {prompt_period: '.<br>Открыть его?', prompt_comma: ',<br>Открыть его?'}[caseName]
                    ?? '<br>открыть его?';
                dialog.innerHTML = '<p>Существует незакрытый заказ-наряд Заказ-наряд 26120380053 от '
                    + `03.12.2026 ${orderTime}${questionEnd}</p><button>Да</button><button>Нет</button>`;
                let yes = dialog.querySelector('button');
                if (caseName === 'nested_native_buttons') {
                    for (const button of dialog.querySelectorAll('button')) {
                        const shell = document.createElement('div');
                        shell.className = 'press pressButton';
                        button.replaceWith(shell);
                        shell.append(button);
                    }
                }
                if (caseName === 'native_title_and_commands') {
                    // The underlying editor can contain unrelated binary controls.
                    section.insertAdjacentHTML('beforeend', '<aside style="position:fixed;left:700px;border:1px solid">'
                        + '<p>Значение поля</p><button>Да</button><button>Нет</button></aside>');
                    dialog.removeAttribute('role');
                    dialog.className = 'cloud panelsBorder panelsShade';
                    dialog.style.cssText = 'position:fixed;top:50px;left:100px;border:1px solid';
                    dialog.insertAdjacentHTML('afterbegin',
                        '<div class="frameTopline"><div class="toplineBox">1С:Предприятие</div></div>');
                    dialog.lastElementChild.remove();
                    yes.remove();
                    dialog.insertAdjacentHTML('beforeend', '<div class="press pressCommand pressDefault">Да</div>'
                        + '<div class="press pressCommand">Нет</div>');
                    yes = dialog.querySelector('.pressDefault');
                }
                if (['measurement_copy', 'transparent_copy', 'native_title_and_commands'].includes(caseName)) {
                    // Playwright considers the sizing clone visible despite its position/opacity.
                    const sizing = document.createElement('div');
                    if (caseName !== 'transparent_copy') sizing.id = 'form5_measurementDiv';
                    sizing.style.cssText = 'position:absolute;left:-10000px;top:0;width:400px';
                    if (caseName === 'transparent_copy') sizing.style.opacity = '0';
                    const copy = dialog.cloneNode(true);
                    if (caseName === 'native_title_and_commands') copy.style.position = 'static';
                    sizing.append(copy);
                    document.body.append(sizing);
                }
                if (caseName === 'same_panel_copy' || caseName === 'aria_copy_inside') {
                    dialog.removeAttribute('role');
                    dialog.style.cssText = 'position:fixed;top:50px;left:100px;border:1px solid';
                    const copy = dialog.querySelector('p').cloneNode(true);
                    if (caseName === 'aria_copy_inside') copy.setAttribute('aria-hidden', 'true');
                    dialog.prepend(copy);
                }
                if (caseName === 'delayed_backdrop') {
                    setTimeout(() => document.body.append(overlay, dialog), 350);
                } else {
                    document.body.append(overlay);
                }
                if (['delayed_prompt', 'late_native_question'].includes(caseName)) {
                    setTimeout(() => document.body.append(dialog), caseName === 'late_native_question' ? 1950 : 350);
                } else if (['delayed_native_buttons', 'late_native_buttons'].includes(caseName)) {
                    dialog.innerHTML = '<div><div>Существует незакрытый заказ-наряд Заказ-наряд 26120380053 от</div>'
                        + '<div>03.12.2026 17:28:34</div><div>открыть его?</div></div><footer></footer>';
                    yes = document.createElement('div');
                    yes.className = 'press pressButton pressDefault';
                    yes.innerHTML = '<span>Да</span>';
                    const no = document.createElement('div');
                    no.className = 'press pressButton';
                    no.innerHTML = '<span>Нет</span>';
                    document.body.append(dialog);
                    const delay = caseName === 'late_native_buttons' ? 2300 : 350;
                    setTimeout(() => dialog.querySelector('footer').append(no, yes), delay);
                } else if (caseName !== 'delayed_backdrop') {
                    document.body.append(dialog);
                }
                if (caseName === 'foreign_buttons') {
                    const unrelated = document.createElement('section');
                    unrelated.append(...dialog.querySelectorAll('button'));
                    unrelated.querySelector('button').onclick = () => window.events.push('Да');
                    const outer = document.createElement('main'); outer.append(dialog, unrelated);
                    document.body.append(outer);
                    return;
                }
                if (caseName === 'duplicate_yes') {
                    const copy = yes.cloneNode(true);
                    copy.onclick = () => window.events.push('Да');
                    dialog.append(copy);
                }
                yes.onclick = () => {
                    window.events.push('Да'); overlay.remove(); dialog.remove();
                    section.hidden = true; draftTab.classList.remove('select');
                    const number = caseName === 'wrong_number' ? '26120380054' : '26120380053';
                    const cardTime = {wrong_date: '17:28:35', padded_heading: '09:28:34'}[caseName] ?? orderTime;
                    const caption = `Заказ-наряд ${number} от 03.12.2026 ${cardTime}`;
                    const tab = addOrderTab('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', caption);
                    tab.classList.add('select');
                    const old = addOrderPage('page8','form42');
                    const title = old.querySelector('h1'), root = old.querySelector('#form42_container');
                    const vehicle = root.querySelector('#form42_ТС1_i0');
                    vehicle.value = caseName === 'wrong_vehicle' ? 'А123ВС77' : 'А123ВС799' + vehicleDetail;
                    if (['late_old_fields', 'switch_while_loading'].includes(caseName)) {
                        root.hidden = true;
                        if (caseName === 'switch_while_loading') {
                            setTimeout(() => {
                                old.hidden = true; tab.classList.remove('select');
                                section.hidden = false; draftTab.classList.add('select');
                            }, 350);
                            setTimeout(() => {
                                section.hidden = true; draftTab.classList.remove('select');
                                old.hidden = false; tab.classList.add('select'); root.hidden = false;
                            }, 750);
                        } else {
                            setTimeout(() => { root.hidden = false; }, 350);
                        }
                    }
                    const model = document.createElement('input'); model.id = 'form42_Модель_i0';
                    model.value = kia || oilConflict ? 'Kia Rio' : 'Лада';
                    if (caseName === 'wrong_model') model.value = 'Geely Atlas';
                    if (caseName === 'old_model_mismatch_without_certificate') model.value = 'Hyundai Solaris';
                    if (caseName === 'blank_model') model.value = '';
                    if (caseName !== 'missing_model') root.append(model);
                    const suffix = caseName === 'reordered_layout' ? 'ОтдельныйСтатус' : 'СтатусЗаявки';
                    const label = document.createElement('label'); label.id = `form42_${suffix}#title_text`;
                    label.textContent = 'Статус заказ-наряда:';
                    const status = document.createElement('input'); status.id = `form42_${suffix}_i0`;
                    status.value = caseName === 'native_title_and_commands' ? 'Открыт' : 'Открыта';
                    window.initialOldOrderStatus = status.value;
                    root.prepend(status, label);
                    const dirty = enabled => {
                        tab.title = tab.firstChild.textContent = title.title = title.textContent = caption + (enabled ? ' *' : '');
                    };
                    dirty(true);
                    status.oninput = () => {
                        window.oldStatusEdits++;
                        if (document.getElementById('editDropDown')) return;
                        const menu = document.createElement('div'); menu.id = 'editDropDown';
                        menu.innerHTML = '<ol class="eddList"><li listindex="0"><span class="eddText">'
                            + 'Ремонт завершен</span></li></ol>';
                        menu.onmousedown = e => e.preventDefault();
                        menu.onclick = () => { status.value = 'Ремонт завершен'; menu.remove(); dirty(true); };
                        document.body.append(menu);
                    };
                    const save = document.createElement('button'); save.id = 'form42_ФормаЗаписать';
                    save.textContent = 'Записать'; old.prepend(save);
                    const post = document.createElement('button'); post.id = 'form42_ФормаПровести';
                    post.textContent = 'Провести';
                    post.onclick = () => window.events.push('Провести старый');
                    old.prepend(post);
                    if (caseName === 'model_changes_on_save') {
                        save.onpointerdown = () => { model.value = 'Geely Atlas'; window.oldModelChanged = true; };
                    }
                    save.onclick = () => {
                        window.events.push('Записать старый');
                        if (caseName === 'save_error') {
                            const modal = document.createElement('div'); modal.id = 'modalSurface';
                            modal.textContent = 'Ошибка записи'; document.body.append(modal);
                            return;
                        }
                        if (caseName === 'status_not_saved') status.value = 'Открыта';
                        localStorage.oldOrderStatus = status.value;
                        dirty(false);
                    };
                    const close = document.createElement('button'); close.className = 'ico iHoverRound openedClose';
                    close.setAttribute('aria-label', 'Закрыть'); close.style.cssText = 'width:14px;height:14px';
                    tab.append(close);
                    close.onclick = () => {
                        window.events.push('Закрыть старый'); tab.remove(); old.remove();
                        section.hidden = false; draftTab.classList.add('select');
                        if (['replaced_page_on_return', 'replaced_root_on_return'].includes(caseName)) {
                            const original = caseName === 'replaced_page_on_return'
                                ? section : section.querySelector('#form5_container');
                            const replacement = original.cloneNode(false);
                            replacement.append(...original.childNodes);
                            original.replaceWith(replacement);
                        }
                        if (['reselect_vehicle', 'repeat_prompt'].includes(caseName)) newVehicle.value = '';
                        if (staleModel) newModel.value = 'Лада';
                    };
                };
            }
            const input = newVehicle.oninput;
            newVehicle.oninput = () => {
                input(); const menu = document.getElementById('editDropDown');
                if (menu.dataset.bound) return;
                menu.dataset.bound = 'true';
                menu.querySelector('.eddText').textContent = 'А123ВС799' + vehicleDetail;
                const picked = menu.onclick;
                menu.onclick = () => {
                    window.vehiclePicks++;
                    picked();
                    newVehicle.value = 'А123ВС799' + vehicleDetail;
                    newModel.value = pickedModel;
                    if (caseName !== 'no_prompt' && (caseName !== 'reselect_vehicle' || !localStorage.oldOrderStatus))
                        question();
                };
            };
        };
        window.afterSave = (_form, tab) => {
            window.savedOriginalDraft = tab === window.originalDraftTab;
            window.events.push('Записать новый');
        };
    }""", case)

    events = []
    checkpoints = []

    def permit(_evidence):
        events.append("permit-new")
        return True

    def checkpoint(evidence, number):
        checkpoints.append(evidence)
        events.append(number or evidence.closing_order_number or evidence.closed_order_number)
        return True

    prior = SaveEvidence(plan.header.mileage, closing_order_number=old_number) if case == "prior_uncertain" else None
    if case in {"prior_open", "resume_confirmed"}:
        prior = SaveEvidence(plan.header.mileage, closing_order_number=old_number,
                             closing_order_date="03.12.2026 17:28:34", closing_order_certificate="",
                             closing_order_model="Лада")
        read_new = browser.read_saved_order_fields

        def verify_previous(order, vehicle, cancelled):
            if order.number != old_number:
                return read_new(order, vehicle, cancelled)
            assert (order.date, order.plate, vehicle.presentation, vehicle.model) == (
                prior.closing_order_date, plan.header.plate, (plan.header.plate, ""), prior.closing_order_model,
            )
            events.append("read-old")
            return SavedReadback(None, "Ремонт завершён" if case == "resume_confirmed" else "Открыта")

        browser.read_saved_order_fields = verify_previous
    fixture_fill = one_c_test_save._fill_fields

    def fill_into(form, plan, filled, pending, row_proofs):
        if row_proofs is None:
            _select_vehicle(form, plan.header)
            return
        result = fixture_fill(form, plan, row_proofs=row_proofs)
        filled.extend(result.filled)
        pending.extend(result.pending)

    monkeypatch.setattr("zakaz.one_c_fill_form._fill_fields_into", fill_into)
    monkeypatch.setattr(one_c_test_save, "_fill_fields", _fill_fields)
    if case == "preview":
        result = fill_new_form(browser, plan)
    else:
        result = one_c_test_save.save_new_test_order(browser, plan, authorize_save=SaveControl(permit, checkpoint, prior))

    if case in {"standard", "reordered_layout", "reselect_vehicle", "delayed_prompt", "delayed_backdrop",
                "delayed_native_buttons", "late_old_fields", "single_digit_hour",
                "late_native_question", "prompt_period", "prompt_comma", "padded_heading",
                "measurement_copy", "transparent_copy", "same_panel_copy", "aria_copy_inside",
                "nested_native_buttons", "native_title_and_commands", "late_native_buttons",
                "confirmation_timeout_after_click",
                "matching_model", "certificate_without_oil",
                "oil_model_with_stale_live_model_with_certificate"}:
        assert result.saved_number == "26112080017", result
        assert result.save_evidence.closed_order_number == old_number
        assert page.evaluate("localStorage.oldOrderStatus") == "Ремонт завершен"
        assert page.evaluate("window.events") == ["Да", "Записать старый", "Закрыть старый", "Записать новый"]
        assert page.evaluate("window.savedOriginalDraft")
        if case == "delayed_backdrop":
            assert page.evaluate("window.vehiclePicks") == 1
        assert events[:3] == [old_number, old_number, "permit-new"]
        if case == "certificate_without_oil":
            assert checkpoints[0].closing_order_certificate == "1234567890"
            assert checkpoints[0].closing_order_model == "KIA RIO"
        if case == "native_title_and_commands":
            assert page.evaluate("window.initialOldOrderStatus") == "Открыт"
            assert checkpoints[0].closing_order_certificate == "1234567890"
            assert "matched=2, active=1, result=one_question" in caplog.text
    elif case == "resume_confirmed":
        assert result.saved_number == "26112080017", result
        assert result.save_evidence.closed_order_number == old_number
        assert result.save_evidence.closed_order_verified_only
        assert page.evaluate("window.events") == ["Записать новый"]
        assert events[:3] == ["read-old", old_number, "permit-new"]
    elif case == "no_prompt":
        assert result.saved_number == "26112080017"
        assert result.save_evidence.closed_order_number is None
        assert page.evaluate("window.events") == ["Записать новый"]
        assert page.evaluate("window.savedOriginalDraft")
        assert page.evaluate("window.vehiclePicks") == 1
    else:
        if case in {"wrong_number", "wrong_date", "wrong_vehicle", "wrong_model", "blank_model", "missing_model",
                    "switch_while_loading",
                    "old_model_mismatch_without_certificate",
                    "model_contradicts_plan_without_certificate", "unconfirmed_model_without_certificate",
                    "oil_model_conflict_without_certificate", "oil_model_conflict_with_certificate",
                    "oil_model_with_stale_live_model_without_certificate"}:
            assert page.evaluate("window.oldStatusEdits") == 0
            assert events == []
        if case == "model_changes_on_save":
            assert page.evaluate("window.oldModelChanged") is True
            assert page.evaluate("window.events") == ["Да"]
            assert events == [old_number]
            assert result.save_evidence.closing_order_number == old_number
            assert checkpoints[0].closing_order_model == "LADA"
        assert result.pending and result.saved_number is None and "permit-new" not in events
        browser_events = page.evaluate("window.events")
        assert "Провести старый" not in browser_events
        assert browser_events.count("Да") == (
            0 if case in {"prior_uncertain", "prior_open", "foreign_buttons", "duplicate_yes", "preview",
                          "model_contradicts_plan_without_certificate", "unconfirmed_model_without_certificate",
                          "oil_model_conflict_without_certificate", "oil_model_conflict_with_certificate",
                          "oil_model_with_stale_live_model_without_certificate"} else 1
        )
        assert browser_events.count("Записать старый") == (
            1 if case in {"save_error", "status_not_saved", "repeat_prompt",
                          "replaced_page_on_return", "replaced_root_on_return"} else 0
        )
        if case in {"replaced_page_on_return", "replaced_root_on_return"}:
            assert "Исходная форма нового заказа изменилась" in result.pending[0]
            assert result.save_evidence.closed_order_number == old_number
            assert browser_events == ["Да", "Записать старый", "Закрыть старый"]
        if case in {"save_error", "status_not_saved", "prior_uncertain", "prior_open"}:
            assert result.save_evidence.closing_order_number == old_number


@pytest.mark.parametrize("scenario", ["photo-save", "photo-preview", "supplier-save"])
def test_maintenance_uses_only_the_required_rows_in_chromium(completed_editor, monkeypatch, scenario):
    from test_one_c_fill_rows import HTML as grid_editor

    from zakaz.domain import Issue
    from zakaz.one_c_fill_form import _fill_fields, fill_new_form
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    work = plan.works[0]
    plan = replace(
        plan, header=replace(plan.header, maintenance=True, reason="ТЕСТ!!!ТЕСТ!!!ТЕСТ ЗАМЕНА ГРМ + ТО ДВС"),
        works=(replace(work, name="ЗАМЕНА ГРМ", price=Decimal(7000), amount=Decimal(7000)),
               replace(work, index=1, name="ТО ДВС", price=Decimal(800), amount=Decimal(800))),
        materials=tuple(replace(plan.materials[0], index=i, name=f"Деталь {article}", article=article,
                                quantity=Decimal(1))
                        for i, article in enumerate(("CT1221K1", "FA2966", "ASINFC2853", "BRF256"))),
        payable_total=Decimal(7800),
    )
    if scenario == "supplier-save":
        plan = _supplier_zero_plan(plan)
        _configure_supplier_document(page, plan.header, "blank")

    def add_maintenance_templates(form):
        form.check()
        page.evaluate("window.applyMaintenanceTemplates()")
        return True

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_fill_form.select_maintenance", add_maintenance_templates)
    page.evaluate("""([html,workNames,materials]) => {
      const setupHeader = window.onNewOrder;
      window.onNewOrder = section => {
        setupHeader?.(section);
        const doc = new DOMParser().parseFromString(html.replaceAll('form3', 'form5'), 'text/html');
        const root=section.querySelector('#form5_container');
        root.querySelector('#form5_Страницы').remove();
        root.append(doc.querySelector('#form5_Страницы'));
        document.head.append(doc.querySelector('style'));
        eval(doc.querySelector('script').textContent + `
          for (const [index,title] of [[5,'Цена'],[6,'Сумма']]) {
              sections[0][3].push([index,title]);
              const head=main.querySelector('.gridHead .gridLine');
              const cell=head.firstChild.cloneNode(true); cell.setAttribute('colindex',index);
              cell.firstChild.textContent=title; head.append(cell);
          }
          const grid = document.querySelector('#form5_НеисправностиИРаботы');
          const sto = document.querySelector('#form5_ЗапчастиИМатериалы');
          const recalculate = () => {
              const amounts = [...grid.querySelectorAll('.gridBody [colindex="6"] span')];
              const oil = sto.querySelector('.gridBody .gridLine') ? 1034.16 : 0;
              root.querySelector('#form5_СуммаИтого_i0').value =
                  (oil + amounts.reduce((sum, cell) => sum + Number(cell.textContent), 0)).toFixed(2);
          };
          window.applyMaintenanceTemplates = () => {
              if (!root.querySelector('#form5_ТипыРемонтов')) {
                  root.insertAdjacentHTML('beforeend', '<div id="form5_ТипыРемонтов"></div>');
              }
              root.querySelector('#form5_ТипыРемонтов').insertAdjacentHTML('beforeend',
                  ['ТО','Техническое Обслуживание'].map(name =>
                      '<span class="chipsItem" title="' + name + '"><span class="chipsTitle">' + name + '</span></span>'
                  ).join(''));
              root.querySelector('#form5_НеисправностиИРаботыДобавить').click();
              grid.querySelector('.gridBody [colindex="2"] span').textContent = 'Работы по ТО';
              grid.querySelector('.gridBody [colindex="6"] span').textContent = '600';
              root.querySelector('#form5_ЗапчастиИМатериалыДобавить').click();
              sto.querySelector('.gridBody [colindex="2"] span').textContent = 'Масло моторное G-Energy';
              recalculate();
          };
          root.addEventListener('keyup', recalculate);
          root.addEventListener('keydown', event => {
              // Model a native numeric cell commit. The generic grid fixture has no Tab
              // handler; the browser otherwise goes to the order-list button while
              // leaving this editor open, which the production guard rightly rejects.
              if (event.key !== 'Tab' || !/Редактор[0-9]+_i0$/.test(event.target.id)) return;
              const body = event.target.closest('.gridContent')?.querySelector(':scope > .gridBody');
              if (!body) return;
              event.preventDefault();
              body.focus();
          });
          grid.addEventListener('change', event => {
              if (event.target.id.endsWith('Редактор5_i0')) {
                  grid.querySelector('.gridBody .gridLine.select [colindex="6"] span').textContent = event.target.value;
                  recalculate();
              }
          });
          for(const [article, name] of materials) window.catalog[name]={article,unit:'шт'};
          root.addEventListener('input', event => {
              const material=event.target.id.endsWith('Номенклатура_i0');
              if (!material && !event.target.id.endsWith('Работа_i0')) return;
              const query=event.target.value.trim().toUpperCase();
              const selected=material?materials.find(([code])=>code===query)?.[1]:
                  workNames.find(name=>name.includes(query));
              if(!selected) return;
              let menu=document.querySelector('#editDropDown');
              if (!menu) {
                  menu=document.createElement('div'); menu.id='editDropDown';
                  menu.innerHTML='<ol class="eddList"><li listindex="0"><span class="eddText"></span></li></ol>';
                  menu.querySelector('.eddText').textContent=selected;
                  root.append(menu);
              }
              menu.onclick=()=>{event.target.value=selected; event.target.dispatchEvent(new Event('change')); menu.remove()};
          });
        `);
        root.querySelector('#form5_ПричинаОбращения_i0').value='';
    }}""", [grid_editor, [w.name for w in plan.works], [[m.article, m.name] for m in plan.materials]])
    if scenario == "photo-preview":
        plan = replace(plan, issues=(Issue(field="draft", code="review_required", message="Сверить"),
                                     Issue(field="works.1", code="work_unmapped", message="Проверить в форме")))
        result = fill_new_form(browser, plan)
        assert result.pending == plan.source_warnings
        assert page.locator("#form5_СуммаИтого_i0").input_value() == "7800.00"
        assert page.evaluate("localStorage.length") == 0
        return
    result = save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert not result.pending, result.pending
    assert result.saved_number == "26112080017"
    assert page.evaluate("JSON.parse(localStorage.order)['form5_ПричинаОбращения_i0']") == (
        "ТЕСТ!!!ТЕСТ!!!ТЕСТ ЗАМЕНА ГРМ + ТО ДВС"
    )
    if scenario == "supplier-save":
        assert page.evaluate("JSON.parse(localStorage.order)['form5_СуммаИтого_i0']") == "0.00"
        assert page.locator("#form5_container .gridBody .gridLine").count() == 0
        assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]
        return
    assert page.evaluate("JSON.parse(localStorage.order)['form5_СуммаИтого_i0']") == "7800.00"
    assert "Сумма подтверждённых авторабот" in result.filled
    assert page.locator("#form5_НеисправностиИРаботы .gridBody .gridBoxText").all_text_contents() == [
        "1", "ЗАМЕНА ГРМ", "1", "1", "7000", "7000",
        "2", "ТО ДВС", "1", "1", "800", "800",
    ]
    assert page.locator("#form5_ЗапчастиИМатериалыСобственные .gridBody .gridBoxText").all_text_contents() == [
        value for i, m in enumerate(plan.materials, 1) for value in (str(i), m.name, m.article, "шт", "1", "1")
    ]
    assert page.locator("#form5_ЗапчастиИМатериалы .gridBody .gridLine").count() == 0
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


@pytest.mark.parametrize("marker", [None, "ТЕСТ!!!ТЕСТ!!!ТЕСТ", "!!!ТЕСТ!!!ТЕСТ!!!"],
                         ids=["without-marker", "frozen", "frozen-legacy"])
def test_exact_test_save_preserves_confirmed_reason_without_posting(completed_editor, marker):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    reason = f"{marker} Замена масла" if marker else "Замена масла"
    plan = replace(plan, header=replace(plan.header, reason=reason), write_requested=marker is None)
    page.evaluate("""reason => { window.onNewOrder = section => {
        section.querySelector('#form5_ПричинаОбращения_i0').value = reason;
    }}""", reason)
    approvals = []

    def approve():
        approvals.append(page.locator("#form5_ПричинаОбращения_i0").input_value())
        return True

    result = save_new_test_order(browser, plan, authorize_save=approve)
    assert approvals == [plan.header.reason]
    assert result.saved_number == "26112080017" and not result.pending
    page.reload()
    record = page.evaluate("JSON.parse(localStorage.order)")
    assert (record["form5_ПричинаОбращения_i0"], record["form5_ТС1_i0"]) == (plan.header.reason, plan.header.plate)
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


@pytest.mark.parametrize("case", ["pending", "total", "no-command", "denied", "changed-reason", "old-marker", "cancelled"])
def test_test_save_rejects_unconfirmed_form_without_click(completed_editor, case, monkeypatch):
    import threading

    from zakaz.one_c_fill_form import FillResult
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    seen, cancelled = [], threading.Event()
    if case == "pending":
        monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", lambda *_, **__: FillResult((), ("Работа 1 — цена",)))
    if case == "total":
        page.evaluate("() => {window.onNewOrder = () => {document.querySelector('#form5_СуммаИтого_i0').value='70'}}")
    if case == "no-command":
        page.evaluate("() => {window.onNewOrder = () => {document.querySelector('#form5_ФормаЗаписать').remove()}}")

    def approve():
        seen.append(True)
        if case == "changed-reason":
            page.locator("#form5_ПричинаОбращения_i0").fill("ТЕСТ!!!ТЕСТ!!!ТЕСТ другая причина")
        if case == "old-marker":
            page.locator("#form5_ПричинаОбращения_i0").fill("!!!ТЕСТ!!!ТЕСТ!!! Замена масла")
        if case == "cancelled":
            cancelled.set()
        return case != "denied"

    result = save_new_test_order(browser, plan, authorize_save=approve, cancelled=cancelled)
    assert result.saved_number is None and result.pending
    assert seen == ([True] if case in ("denied", "changed-reason", "old-marker", "cancelled") else [])
    assert page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("case", [
    "saved", "saved-stale-tooltip", "failed", "foreign", "unrelated-dialog", "uncertain",
    "native-discard", "native-duplicate", "native-foreign", "native-unrelated", "native-preexisting",
])
def test_save_operation_closes_only_its_finished_or_failed_tab(completed_editor, monkeypatch, case):
    from zakaz.one_c_fill_form import FillResult
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    page.evaluate("""scenario => { window.onNewOrder = section => {
        const owner = document.querySelector('.openedItem.select');
        window.ownedTabId = owner.id;
        const manual = addOrderTab('manual', 'Заказ-наряд №00025 от 20.11.2026');
        const close = document.createElement('span');
        close.className = 'ico iHoverRound openedClose';
        close.title = 'Закрыть';
        close.style.cssText = 'display:inline-block;width:12px;height:12px';
        window.closedTabs = [];
        window.closeClicks = 0;
        window.answers = [];
        function remove() {
            closedTabs.push(owner.id);
            owner.remove();
            section.remove();
            document.getElementById('list').hidden = false;
        }
        window.showCloseDialog = () => {
            const modal = document.createElement('div');
            modal.id = 'modalSurface';
            const native = scenario.startsWith('native-');
            if (native) modal.className = 'surface surfaceBlack';
            const prompt = document.createElement('p');
            if (native) prompt.id = 'form5_Message';
            prompt.textContent = ['unrelated-dialog', 'native-unrelated'].includes(scenario) ? 'Повторить подключение?' :
                native ? 'Данные были изменены. Сохранить изменения?' : 'Сохранить изменения?';
            modal.append(prompt);
            const labels = native ? ['Да', 'Нет', 'Отмена'] : ['Да', 'Нет'];
            if (scenario === 'native-duplicate') labels.push('Нет');
            for (const label of labels) {
                const button = document.createElement(native ? 'div' : 'button');
                if (native) button.className = 'press pressButton' + (label === 'Да' ? ' pressDefault' : '');
                button.textContent = native ? '\\u00a0' + label : label;
                button.onclick = () => {
                    window.answers.push(label);
                    if (label === 'Да') window.unexpectedSave = true;
                    if (label === 'Нет') { modal.remove(); remove(); }
                };
                modal.append(button);
            }
            document.body.append(modal);
        };
        close.onclick = () => {
            window.closeClicks++;
            if (scenario.startsWith('saved')) return remove();
            if (scenario === 'native-foreign') window.switchTab();
            window.showCloseDialog();
        };
        owner.append(close);
        window.afterSave = (_, tab, heading) => {
            if (scenario === 'saved-stale-tooltip') {
                const caption = document.createElement('span'), badge = document.createElement('span');
                caption.className = 'openedItemTitle dots'; caption.textContent = heading.title;
                badge.className = 'openedItemNumber dots';
                tab.title = 'Заказ-наряд (создание)';
                tab.replaceChildren(caption, badge);
            }
            tab.append(close);
        };
        if (['foreign', 'native-foreign'].includes(scenario)) {
            window.switchTab = () => { owner.classList.remove('select'); manual.classList.add('select'); };
        }
    }}""", case)
    if case in {"failed", "foreign", "unrelated-dialog"} or case.startswith("native-"):
        def partial(*_args, **_kwargs):
            if case == "foreign":
                page.evaluate("switchTab()")
            elif case == "native-preexisting":
                page.evaluate("showCloseDialog()")
            return FillResult((), ("Не подтверждены материалы",))
        monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", partial)
    if case == "uncertain":
        monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.3)
        monkeypatch.setattr("zakaz.one_c_test_save._saved_identity", lambda *args: None)
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=lambda: True, close_when_finished=True)
    else:
        result = save_new_test_order(browser, plan, authorize_save=lambda: True, close_when_finished=True)
        assert bool(result.saved_number) == case.startswith("saved")
        assert bool(result.pending) != case.startswith("saved")
    closes = case.startswith("saved") or case in {"failed", "native-discard"}
    assert page.evaluate("closedTabs") == ([page.evaluate("ownedTabId")] if closes else [])
    assert page.locator("#openedCell_cmd_manual").count() == 1
    assert page.evaluate("Boolean(window.unexpectedSave)") is False
    assert page.evaluate("window.answers") == (["Нет"] if case in {"failed", "native-discard"} else [])
    if case.startswith("native-"):
        assert page.evaluate("window.closeClicks") == (0 if case == "native-preexisting" else 1)
        assert page.locator("#modalSurface").count() == (0 if closes else 1)
    assert page.evaluate("Number(localStorage['Записать']||0)") == (1 if case.startswith("saved") or case == "uncertain" else 0)
    if closes:
        assert page.locator("#page4").count() == 0
        page.evaluate("""() => { window.onNewOrder = null; window.afterCreate = () => {
            addOrderTab('next').classList.add('select'); addOrderPage('page8','form9');
        }}""")
        assert _NewForm.open(browser).prefix == "form9"


def test_native_save_returns_number_with_empty_modal_surface_and_hidden_title(completed_editor):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    page.evaluate("""() => { window.onNewOrder = section => {
        const modal = document.createElement('div');
        modal.id='modalSurface'; modal.style.cssText='width:0;height:0;position:absolute';
        document.body.append(modal);
        const staleTitle = document.createElement('span');
        staleTitle.hidden=true; staleTitle.className='toplineBoxTitle'; section.prepend(staleTitle);
    }}""")
    result = save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert page.locator("#modalSurface").evaluate("el => el.getClientRects().length") == 1
    assert not page.locator("#modalSurface").is_visible()
    assert result.saved_number == "26112080017" and not result.pending
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


@pytest.mark.parametrize("scenario", ["next-order", "mismatched-number", "edited", "foreign-tab"])
def test_saved_native_caption_with_stale_creation_tooltip(completed_editor, monkeypatch, scenario):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.6)
    page.evaluate("""mismatch => { window.afterSave = (_,tab,heading) => {
        const caption = tab.title.replace('№','');
        heading.title=caption; heading.textContent=''; heading.style.minHeight='24px';
        tab.title='Заказ-наряд (создание)';
        const name=document.createElement('div'), badge=document.createElement('div');
        name.className='openedItemTitle dots'; name.textContent=mismatch ? caption.replace('17 от','18 от') : caption;
        badge.className='openedItemNumber dots';
        tab.replaceChildren(name,badge);
    }}""", scenario == "mismatched-number")
    if scenario == "mismatched-number":
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=lambda: True)
    else:
        result = save_new_test_order(browser, plan, authorize_save=lambda: True)
        assert result.saved_number == "26112080017" and not result.pending
        page.evaluate("""scenario => {
            const saved = document.querySelector('.openedItem.select');
            if (scenario === 'foreign-tab') saved.replaceWith(saved.cloneNode(true));
            if (scenario === 'edited') {
                const field = document.querySelector('#form5_ПричинаОбращения_i0');
                field.value += ' исправлено'; field.dispatchEvent(new Event('input', {bubbles:true}));
            }
            document.querySelector('#openedCell_cmd_list').addEventListener('click', () => {
                saved.classList.remove('select'); document.querySelector('#page4').hidden=true;
            });
            window.afterCreate = () => {
                addOrderTab('second').classList.add('select'); addOrderPage('page8','form9');
            };
        }""", scenario)
        if scenario == "next-order":
            assert _NewForm.open(browser).prefix == "form9"
            assert page.locator("#page4").count() == 1
        else:
            with pytest.raises(OneCFillWaiting, match="несохранённая форма"):
                _NewForm.open(browser)
            assert page.locator("#page8").count() == 0
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


def test_save_timeout_after_delivery_uses_receipt_without_second_click(completed_editor, monkeypatch):
    from playwright.sync_api import ElementHandle
    from playwright.sync_api import TimeoutError as BrowserTimeout

    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    native_click = ElementHandle.click

    def timeout_after_click(command, **kwargs):
        is_save = command.get_attribute("id") == "form5_ФормаЗаписать" and not kwargs.get("trial")
        native_click(command, **kwargs)
        if is_save:
            raise BrowserTimeout("response delayed after native click")

    monkeypatch.setattr(ElementHandle, "click", timeout_after_click)
    result = save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert result.saved_number == "26112080017"
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


def test_click_during_permission_check_cannot_consume_or_submit_the_order(completed_editor):
    from zakaz.one_c_test_save import SaveClickNotSent, save_new_test_order

    page, browser, plan = completed_editor

    def approve():
        page.locator("#form5_ФормаЗаписать").click()
        return True

    outcome = save_new_test_order(browser, plan, authorize_save=approve)
    assert isinstance(outcome, SaveClickNotSent)
    assert not outcome.saved_number and page.evaluate("localStorage.length") == 0


def test_interrupted_fill_keeps_verified_fields_and_never_requests_save(completed_editor, monkeypatch, caplog):
    from zakaz.one_c_fill_form import _fill_fields
    from zakaz.one_c_test_save import save_new_test_order
    from zakaz.one_c_worker import OneCReadError

    page, browser, plan = completed_editor

    def interrupt(*args, **kwargs):
        try:
            raise RuntimeError("private-data")
        except RuntimeError as exc:
            raise OneCReadError("Материал 1 — 1С не подтвердила поле «количество факт».") from exc

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", interrupt)
    result = save_new_test_order(browser, plan, authorize_save=lambda: pytest.fail("premature save"))
    assert "Транспортное средство" in result.filled
    assert "Причина обращения" in result.filled
    assert result.pending[0] == "Материал 1 — 1С не подтвердила поле «количество факт»."
    assert "RuntimeError" in caplog.text and "private-data" not in caplog.text
    assert result.saved_number is None and page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("available", [True, False])
def test_unresolved_photo_warehouse_rechecked_before_materials(completed_editor, monkeypatch, available):
    from zakaz.one_c_fill_form import _fill_fields, _NewForm

    page, browser, plan = completed_editor
    calls = []
    select = _NewForm.select_reference

    def delayed_warehouse(form, suffix, query, matches, **kwargs):
        if suffix == "Склад":
            calls.append("warehouse")
            return available and calls.count("warehouse") == 2 and select(form, suffix, query, matches, **kwargs)
        return select(form, suffix, query, matches, **kwargs)

    monkeypatch.setattr(_NewForm, "select_reference", delayed_warehouse)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *args: calls.append("rows"))
    result = _fill_fields(_NewForm.open(browser), plan)
    assert calls == (["warehouse", "warehouse", "rows"] if available else ["warehouse", "warehouse"])
    assert ("Склад" in result.filled) is available
    assert ("Склад" in result.pending) is not available
    assert page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("case", ["lost", "masked-number", "other-tab", "other-reason", "other-plate", "wrong-total"])
def test_unproven_response_after_save_never_reclicks(completed_editor, case, monkeypatch):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.45)
    page.evaluate("""which => { window.afterSave = (root, tab, heading) => {
        if (which === 'lost') tab.title=heading.title='Заказ-наряд (создание) *';
        if (which === 'masked-number') {
            tab.title=tab.textContent=heading.title=heading.textContent='Заказ-наряд №0000 от 20.11.2026 11:00:00';
        }
        if (which === 'other-tab') tab.id='openedCell_cmd_49535111-5d8f-4b87-a209-00caae173df0';
        if (which === 'other-reason') root.querySelector('#form5_ПричинаОбращения_i0').value='ТЕСТ!!!ТЕСТ!!!ТЕСТ иначе';
        if (which === 'other-plate') root.querySelector('#form5_ТС1_i0').value='А321ВС799';
        if (which === 'wrong-total') root.querySelector('#form5_СуммаИтого_i0').value='0';
    }}""", case)
    with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
        save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


def test_change_during_native_mouse_action_never_saves_other_reason(completed_editor, monkeypatch):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.3)
    page.evaluate("""() => { window.onNewOrder = section => {
        section.querySelector('#form5_ФормаЗаписать').addEventListener('pointerup', () => {
            section.querySelector('#form5_ПричинаОбращения_i0').value = 'Другое значение';
        });
    }}""")
    with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
        save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("changed_header", [False, True])
def test_early_mileage_reply_continues_after_verified_header_without_entering_it_again(
        completed_editor, monkeypatch, changed_header):
    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor
    page.evaluate("""() => window.onNewOrder = section => {
        const mileage = section.querySelector('#form5_Пробег_i0');
        mileage.value = '7 100';
        mileage.onblur = () => { if (mileage.value === '7000') mileage.value = '7 100'; };
    }""")
    form = _NewForm.open(browser)
    rows = []
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *_args, **_kwargs: rows.append(1))
    rejected = _fill_fields(form, plan, row_proofs=[])
    assert rejected.save_evidence.one_c_mileage == 7100 and not rows
    # Any re-selection of a verified reference is a regression, even with the same final text.
    select_reference = form.select_reference

    def select_after_reply(suffix, *args, **kwargs):
        assert suffix == "Склад"
        return select_reference(suffix, *args, **kwargs)

    monkeypatch.setattr(form, "select_reference", select_after_reply)
    if changed_header:
        form.field("Контрагент").fill("Изменено вручную")
    corrected = replace(plan, header=replace(plan.header, mileage=7200))
    result = _fill_fields(form, corrected, row_proofs=[], resume_filled=rejected.filled)
    if changed_header:
        assert result.pending and not rows and form.field("Пробег").input_value() == "7 100"
    else:
        assert not result.pending and rows == [1] and form.field("Пробег").input_value() == "7200"


def _supplier_zero_plan(photo):
    header = replace(photo.header, operation="Ремонт на своем СТО", warehouse="ЦЕНТРАЛЬНЫЙ СКЛАД",
                     station="ДЕМОСЕРВИС", contractor=None, contract=None, price_type=None)
    return replace(photo, header=header, works=(), materials=(), supplier_pdf=True, payable_total=Decimal(0))


def _configure_supplier_document(page, header, case):
    page.evaluate("""([operation, warehouse, mode]) => { window.onNewOrder = section => {
        const root = section.querySelector('#form5_container');
        const field = suffix => root.querySelector('#form5_' + suffix + '_i0');
        root.insertAdjacentHTML('beforeend', '<div id="form5_ТипыРемонтов">' +
            '<input id="form5_ТипыРемонтов_i0"><span class="chips"></span></div>');
        const addMark = (container, mark) => {
            const chips = container.querySelector('#form5_ТипыРемонтов .chips');
            chips.innerHTML = '<span class="chipsItem"><span class="chipsTitle"></span></span>';
            chips.firstChild.title = chips.firstChild.firstChild.textContent = mark;
        };
        if (mode === 'mark-before-save') addMark(root, 'ТО');
        if (mode === 'no-repair-field') root.querySelector('#form5_ТипыРемонтов').remove();
        field('ТипОперации').value = operation;
        field('Склад').value = warehouse;
        field('Контрагент').value = mode === 'hidden-contractor' ? 'Старое значение' : '';
        field('Контрагент').hidden = true;
        const contract = field('ДоговорКонтрагента'); contract.remove();
        field('СуммаИтого').value = '0,00';
        for (const [suffix, text, amount] of [
            ['ПредварительнаяСтоимость', 'Предварительная стоимость', '0,00'],
            ['СуммаРемонтаРаботы', 'Стоимость работ', mode === 'nonzero-work' ? '7,00' : '0,00'],
            ['СуммаРемонтаЗапчасти', 'Стоимость материалов заказчика', '0,00'],
            ['СуммаРемонтаЗапчастиСобственные', 'Стоимость материалов СТО', '0,00'],
            ['СуммаБезСкидок', 'Стоимость материалов СТО без скидок и наценок', mode === 'blank-amount' ? '' : '0,00'],
            ['Списание', 'Списание', ''],
            ['СтанцияТехОбслуживания', 'СТО', ''],
        ]) {
            const label = document.createElement('span'), input = document.createElement('input');
            label.id = 'form5_' + suffix + '#title_text'; label.textContent = text + ':';
            input.id = 'form5_' + suffix + '_i0'; input.value = amount; root.append(label, input);
        }
        const station = field('СтанцияТехОбслуживания');
        if (mode === 'missing-station') station.remove();
        else station.addEventListener('input', () => {
            if (document.querySelector('#editDropDown') || station.value !== 'ДЕМОСЕРВИС') return;
            const menu = document.createElement('div');
            menu.id = 'editDropDown';
            menu.innerHTML = '<ol class="eddList"><li listindex="0"><span class="eddText">ДЕМОСЕРВИС</span></li></ol>';
            menu.onclick = () => { station.value = 'ДЕМОСЕРВИС'; menu.remove() };
            root.append(menu);
        });
        const work = root.querySelector('#form5_НеисправностиИРаботы .gridBody .gridLine');
        const material = root.querySelector('#form5_ЗапчастиИМатериалыСобственные .gridBody .gridLine');
        if (mode !== 'unexpected-work') work.remove();
        if (mode === 'unexpected-stock') root.querySelector('#form5_ЗапчастиИМатериалы .gridBody').append(material);
        else if (mode !== 'unexpected-material') material.remove();
        section.querySelector('#form5_ФормаЗаписать').addEventListener('pointerup', () => {
            if (mode === 'contract-during-click') {
                contract.value = 'Другой договор'; root.append(contract);
            }
            if (mode === 'writeoff-during-click') field('Списание').value = 'Списание';
            if (mode === 'expense-during-click') field('ПредварительнаяСтоимость').value = '1,00';
            if (mode === 'mark-during-click') addMark(root, 'Техническое Обслуживание');
        });
        window.afterSave = fresh => {
            if (mode === 'station-after-save') fresh.querySelector('#form5_СтанцияТехОбслуживания_i0').value = 'Другая СТО';
            if (mode === 'amount-after-save') fresh.querySelector('#form5_СуммаБезСкидок_i0').value = '2,00';
            if (mode === 'work-after-save') fresh.querySelector('#form5_НеисправностиИРаботы .gridBody').append(work);
            if (mode === 'mark-after-save') addMark(fresh, 'ТО');
        };
    }}""", [header.operation, header.warehouse, case])


@pytest.mark.parametrize("case", [
    "blank", "hidden-contractor", "stale-work-plan", "missing-station",
    "unexpected-work", "unexpected-material", "unexpected-stock", "nonzero-work", "blank-amount",
    "contract-during-click", "expense-during-click", "writeoff-during-click",
    "station-after-save", "amount-after-save", "work-after-save",
    "mark-before-save", "mark-during-click", "mark-after-save", "no-repair-field",
])
def test_supplier_pdf_verifies_zero_document_through_save_and_readback(completed_editor, monkeypatch, case):
    from zakaz.one_c_fill_form import _fill_fields
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, photo = completed_editor
    plan = _supplier_zero_plan(photo)
    if case == "stale-work-plan":
        plan = replace(plan, works=photo.works)
    _configure_supplier_document(page, plan.header, case)
    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.5)
    if case.endswith(("during-click", "after-save")):
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=lambda: True)
    else:
        result = save_new_test_order(browser, plan, authorize_save=lambda: True)
        assert bool(result.saved_number) == (case == "blank"), result
    expected_writes = int(case == "blank" or case.endswith("after-save"))
    counts = page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))")
    assert counts == [expected_writes, 0, 0]
    if case == "blank":
        saved = page.evaluate("JSON.parse(localStorage.order)")
        assert saved["form5_СтанцияТехОбслуживания_i0"] == plan.header.station
        assert saved["form5_Склад_i0"] == plan.header.warehouse
        assert saved["form5_СуммаИтого_i0"] == "0,00"
        assert saved["form5_ПричинаОбращения_i0"] == plan.header.reason
        assert page.locator("#form5_container .gridBody .gridLine").count() == 0


@pytest.mark.parametrize(("stage", "column"), [("before", 4), ("approval", 2), ("click", 4),
                                              ("response", 2), ("response", 4)])
def test_changed_material_with_same_total_and_line_count(completed_editor, monkeypatch, stage, column):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.5)
    approvals = []
    page.evaluate("""([stage,col]) => {
        window.changeItem = () => {
            const root=document.querySelector('#form5_ЗапчастиИМатериалыСобственные .gridBody');
            root.querySelector('[colindex="'+col+'"] .gridBoxText').textContent=col===2?'ЧУЖОЙ':'3';
        };
        window.onNewOrder = section => {
            if (stage==='before') section.querySelector('#thpage_form5_ОбщиеДанные').onclick=window.changeItem;
            if (stage==='click') section.querySelector('#form5_ФормаЗаписать').onpointerup=window.changeItem;
        };
        if (stage==='response') window.afterSave=window.changeItem;
    }""", [stage, column])

    def approve():
        approvals.append(True)
        if stage == "approval":
            page.evaluate("() => changeItem()")
        return True

    if stage in ("before", "approval"):
        result = save_new_test_order(browser, plan, authorize_save=approve)
        assert result.pending and result.saved_number is None
    else:
        with pytest.raises(OneCReadError, match="результат записи не подтверждён"):
            save_new_test_order(browser, plan, authorize_save=approve)
    assert page.evaluate("['Записать','Провести'].map(k=>Number(localStorage[k]||0))") == [
        int(stage == "response"), 0,
    ]
    assert approvals == ([] if stage == "before" else [True])


def test_tabs_can_detach_whole_verified_grids_and_reload_for_saved_readback(completed_editor):
    from zakaz.one_c_test_save import save_new_test_order

    page, browser, plan = completed_editor
    page.evaluate("""() => { window.onNewOrder = section => {
        function bindPanels(root) {
            const main=root.querySelector('main');
            const panels=[...main.children];
            const tabs=['thpage_form5_Автоработы','thpage_form5_МатериалыСТО','thpage_form5_МатериалыЗаказчика'];
            for(const [i,panel] of panels.entries()) {
                section.querySelector('#'+tabs[i]).addEventListener('click', () => {
                    for(const p of panels) p.remove();
                    main.append(panel); panel.hidden=false;
                });
            }
            section.querySelector('#thpage_form5_ОбщиеДанные').addEventListener('click', () => {
                for(const p of panels) p.remove();
            });
            return panels;
        }
        const panels=bindPanels(section.querySelector('#form5_container'));
        window.afterSave = fresh => {
            for(const p of panels) fresh.querySelector('main').append(p.cloneNode(true));
            bindPanels(fresh);
        };
    }}""")
    result = save_new_test_order(browser, plan, authorize_save=lambda: True)
    assert result.saved_number == "26112080017" and not result.pending
    assert page.evaluate("Number(localStorage['Записать'])") == 1


def test_reads_only_the_verified_new_order_total(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    page.evaluate("""() => {
        const root=document.getElementById('form5_container');
        const title=document.createElement('span'), total=document.createElement('input');
        title.id='form5_СуммаИтого#title_text'; title.textContent='Итого:';
        total.id='form5_СуммаИтого_i0'; total.value='56\u00a0000,00'; total.readOnly=true;
        root.append(title,total);
    }""")
    assert form.order_total() == Decimal("56000.00")
    page.locator('[id="form5_СуммаИтого_i0"]').evaluate("e => e.remove()")
    assert form.order_total() is None


def test_opens_only_new_tab_and_uses_actual_page_ancestor(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    assert (form.prefix, form.page_id, form.tab_id) == ("form5", "page4", "openedCell_cmd_new")
    assert not page.locator("#form5_container").is_visible()
    page.locator("#page4 .toplineBoxTitle").evaluate("e=>e.title += ' *'")
    assert form.reason("Тестовая работа")
    with pytest.raises(OneCFillWaiting, match="уже открыта"):
        _NewForm.open(browser)
    assert page.locator('[title="Заказ-наряд (создание)"].openedItem').count() == 1
    assert page.locator("#form5_ПричинаОбращения_i0").input_value() == "Тестовая работа"
    assert page.evaluate("writes") == 0


@pytest.mark.parametrize(("caption", "selected", "dirty_text_only"), [
    ("Заказ-наряд (создание)", True, False),
    ("Заказ-наряд (создание) *", False, False),
    ("Заказ-наряд №007 от 18.11.2026", False, True),
])
def test_waits_for_manually_opened_order_then_creates_once(editor, caption, selected, dirty_text_only):
    page, browser = editor
    page.evaluate("""([caption, selected, dirtyTextOnly]) => {
        const tab = addOrderTab('manual', caption);
        if (selected) tab.classList.add('select');
        if (dirtyTextOnly) tab.textContent += ' *';
        const old = addOrderPage('page8','form9',caption);
        old.hidden = !selected;
        document.getElementById('form9_ПричинаОбращения_i0').value = 'Ручная правка';
        window.createClicks = 0;
        document.getElementById('form6_ФормаСоздать').addEventListener('click', () => createClicks++);
    }""", [caption, selected, dirty_text_only])
    with pytest.raises(OneCFillWaiting, match="уже открыта"):
        _NewForm.open(browser)
    assert page.evaluate("[createClicks, writes]") == [0, 0]
    assert page.locator("#form9_ПричинаОбращения_i0").input_value() == "Ручная правка"

    page.evaluate("() => { document.querySelector('#openedCell_cmd_manual').remove(); "
                  "document.querySelector('#page8').remove() }")
    form = _NewForm.open(browser)
    assert form.reason("Проверенная строка")
    assert page.evaluate("[createClicks, writes]") == [1, 0]


@pytest.mark.parametrize("already_open", [True, False])
def test_open_refuses_existing_orders_and_reused_tabs(editor, already_open):
    page, browser = editor
    caption = "Заказ-наряд №007 от 18.11.2026"
    page.evaluate("""([alreadyOpen, caption]) => {
        const tab = alreadyOpen ? addOrderTab('previous', caption) : null;
        window.afterCreate = () => {
            (tab || addOrderTab('new', caption)).classList.add('select');
            addOrderPage('page4','form5', caption);
        };
    }""", [already_open, caption])
    with pytest.raises(OneCReadError) as error:
        _NewForm.open(browser)
    assert not isinstance(error.value, OneCFillWaiting)
    assert page.locator("#form5_ПричинаОбращения_i0").input_value() == ""
    assert page.evaluate("writes") == 0


def test_new_tab_must_not_bind_to_transient_body_of_another_order(editor):
    page, browser = editor
    page.evaluate("""() => {
        addOrderTab('old', 'Заказ-наряд №007 от 18.11.2026');
        const old = addOrderPage('page8', 'form9');
        old.hidden = true;
        window.afterCreate = () => {
            addOrderTab('new').classList.add('select');
            old.hidden = false;
            setTimeout(() => { old.hidden=true; addOrderPage('page4','form5'); }, 700);
        };
    }""")
    form = _NewForm.open(browser)
    assert (form.prefix, form.page_id) == ("form5", "page4")
    assert page.locator("#form9_ПричинаОбращения_i0").input_value() == ""


def test_timeout_after_create_click_is_not_safe_to_retry_automatically(editor, monkeypatch):
    from playwright.sync_api import Locator, TimeoutError

    page, browser = editor
    original = Locator.click

    def delivered_then_timed_out(locator, **kwargs):
        is_create = locator.get_attribute("id") == "form6_ФормаСоздать"
        original(locator, **kwargs)
        if is_create:
            raise TimeoutError("browser disconnected after delivery")

    monkeypatch.setattr(Locator, "click", delivered_then_timed_out)
    with pytest.raises(TimeoutError):
        _NewForm.open(browser)
    assert page.locator("#openedCell_cmd_new").count() == 1
    assert page.evaluate("writes") == 0


@pytest.mark.parametrize("mutation", [
    "document.querySelector('.openedItem.select').classList.remove('select'); addOrderTab('other').classList.add('select')",
    "document.querySelector('.openedItem.select').title='Заказ-наряд №007'",
    "document.querySelector('#page4 .toplineBoxTitle').title='Заказ-наряд №007'",
    "document.querySelector('#form5_container').id='form55_container'",
])
def test_identity_is_rechecked_before_touching_fields(editor, mutation):
    page, browser = editor
    form = _NewForm.open(browser)
    page.evaluate("() => {" + mutation + "}")
    with pytest.raises(OneCReadError):
        form.reason("Не должна появиться")
    assert page.locator("#form5_ПричинаОбращения_i0").input_value() == ""
    assert page.evaluate("writes") == 0


def show_reference_options(page, labels, *, suffix="Склад", selected_model=None):
    page.evaluate("""([labels, suffix, selectedModel]) => {
        const field = document.getElementById('form5_' + suffix + '_i0');
        const menu = document.createElement('div');
        menu.id='editDropDown'; menu.hidden=true;
        const list = document.createElement('ol'); list.className='eddList'; menu.append(list);
        window.committed = 'old-ref'; window.chosen = [];
        for (const [i, label] of labels.entries()) {
            const item = document.createElement('li'); item.setAttribute('listindex', i);
            const span = document.createElement('span'); span.className='eddText'; span.textContent=label;
            item.onclick=() => {
                window.chosen.push(label); window.committed=i; field.value=label; menu.hidden=true;
                if (selectedModel !== null) document.getElementById('form5_Модель_i0').value=selectedModel;
            };
            item.append(span); list.append(item);
        }
        document.body.append(menu);
        field.oninput=() => {menu.hidden=false;};
        menu.onmousedown=e=>e.preventDefault();
        field.onblur=() => {menu.hidden=true;};
        field.onkeydown=e => {if(e.key==='Escape') menu.hidden=true;};
    }""", [labels, suffix, selected_model])


@pytest.mark.parametrize(("labels", "query"), [
    (["Склад А", "Склад А", "Показать все"], "Склад А"),
    (["Склад Б", "Показать все"], "Склад А"),
    (["Показать все"], "Показать все"),
])
def test_lookup_preserves_original_reference_on_ambiguity_and_never_opens_show_all(editor, labels, query):
    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, labels)
    assert not form.select_reference("Склад", query, lambda value: value == query)
    assert page.locator("#form5_Склад_i0").input_value() == "Старый склад"
    assert page.evaluate("[committed, chosen, writes]") == ["old-ref", [], 0]


@pytest.mark.parametrize(("source_model", "material_model", "selected_model", "final_model", "outcome"), [
    ("Geely Atlas", None, "BELGEE X70", "BELGEE X70", "matched"),
    (None, None, "BELGEE X70", "BELGEE X70", "matched"),
    ("Geely Atlas", "BELGEE X70", "BELGEE X70", "BELGEE X70", "matched"),
    ("Geely Atlas", "Geely Atlas", "BELGEE X70", "BELGEE X70", "rejected"),
    ("GEELY Atlas", None, "BELGEE X70", "Geely Atlas", "pending"),
    ("Фото", "BA3 Largus Cross", "LADA Largus Cross", "LADA (ВАЗ) Largus Cross", "matched"),
    ("Фото", "BA3 Largus Cross", "LADA Largus", "LADA Largus", "rejected"),
], ids=["photo-label", "no-photo-label", "oil-current-model", "oil-stale-model", "changed-model",
        "oil-model-alias", "oil-stale-trim"])
def test_vehicle_uses_full_plate_and_checks_live_model(
    completed_editor, monkeypatch, source_model, material_model, selected_model, final_model, outcome,
):
    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor
    plan = replace(plan, header=replace(plan.header, model=source_model, material_vehicle_model=material_model))
    form = _NewForm.open(browser)
    page.evaluate("""model => {
        document.getElementById('form5_ТС1_i0').value='';
        document.getElementById('form5_Модель_i0').value='';
        document.getElementById('thpage_form5_ОбщиеДанные').onclick=() => {
            document.getElementById('form5_Модель_i0').value=model;
        };
    }""", final_model)
    exact = f"{plan.header.plate} — Карточка 2"
    show_reference_options(page, ["А123ВС99 — Карточка 1", exact], suffix="ТС1", selected_model=selected_model)

    rows = []
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *args: rows.append(True))
    if outcome == "rejected":
        with pytest.raises(OneCReadError, match="Модель автомобиля в 1С отличается от модели, по которой подобрано масло"):
            _fill_fields(form, plan)
        assert not rows
    else:
        result = _fill_fields(form, plan)
        assert rows == [True]
        assert "Транспортное средство" in result.filled
        assert ("Модель автомобиля" in result.filled) is (outcome == "matched")
        assert ("Модель автомобиля — значение изменилось при перечитывании формы" in result.pending) is (
            outcome == "pending"
        )
    assert page.evaluate("chosen") == [exact]
    assert page.evaluate("localStorage.length") == 0


@pytest.mark.parametrize("drift", [False, True], ids=["same-card", "other-card-same-plate"])
def test_recovered_plate_requires_certificate_from_fleet(completed_editor, drift):
    from zakaz.one_c_fill_form import _select_vehicle

    page, browser, plan = completed_editor
    header = replace(plan.header, recovered_plate_certificate="1111111111")
    other = f"{header.plate} — 2222222222"
    expected = f"{header.plate} — 1111 111111"
    labels = [other] if drift else [other, expected]
    form = _NewForm.open(browser)
    show_reference_options(page, labels, suffix="ТС1", selected_model="Chery Tiggo 7 Pro Max")
    if drift:
        with pytest.raises(OneCReadError, match="по полному номеру и СТС"):
            _select_vehicle(form, header)
        assert page.evaluate("chosen") == []
    else:
        assert _select_vehicle(form, header).presentation == (header.plate, header.recovered_plate_certificate)
        assert page.evaluate("chosen") == [expected]


@pytest.mark.parametrize("drift", [False, True], ids=["same-card", "other-card-same-plate"])
def test_selected_card_requires_same_qualifier_before_save(completed_editor, monkeypatch, drift):
    from zakaz import one_c_test_save

    page, browser, plan = completed_editor
    fill = one_c_test_save._fill_fields
    card = f"{plan.header.plate} — 1111111111"

    def replace_bound_card(form, plan, *, row_proofs):
        show_reference_options(page, [card], suffix="ТС1", selected_model="BELGEE X70")
        result = fill(form, plan, row_proofs=row_proofs)
        if drift:
            page.locator("#form5_ТС1_i0").evaluate("(e, value) => e.value = value", f"{plan.header.plate} — 2222222222")
        return result

    monkeypatch.setattr(one_c_test_save, "_fill_fields", replace_bound_card)
    def authorize():
        assert not drift
        return True

    result = one_c_test_save.save_new_test_order(browser, plan, authorize_save=authorize)
    if drift:
        assert result.pending == ("Реквизиты или итог изменились перед записью",)
        assert result.saved_number is None and page.evaluate("localStorage.length") == 0
    else:
        assert result.saved_number and not result.pending
        assert page.evaluate("JSON.parse(localStorage.order)['form5_ТС1_i0']") == card
        assert page.evaluate("JSON.parse(localStorage.order)['form5_Модель_i0']") == "BELGEE X70"


def test_vehicle_lookup_blocks_duplicate_appearing_at_click(completed_editor, monkeypatch):
    from playwright.sync_api import ElementHandle

    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor
    form = _NewForm.open(browser)
    card = f"{plan.header.plate} — 1111111111"
    show_reference_options(page, [card], suffix="ТС1", selected_model="BELGEE X70")
    click = ElementHandle.click

    def add_duplicate(element, **kwargs):
        element.evaluate("""(span, other) => {
            const duplicate = span.closest('li').cloneNode(true);
            duplicate.querySelector('.eddText').textContent = other;
            span.closest('ol').append(duplicate);
        }""", f"{plan.header.plate} — 2222222222")
        return click(element, **kwargs)

    monkeypatch.setattr(ElementHandle, "click", add_duplicate)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *a: pytest.fail("premature rows"))
    result = _fill_fields(form, plan)
    assert result.pending == ("Транспортное средство",)
    assert page.evaluate("chosen") == []


@pytest.mark.parametrize("prefilled", [False, True], ids=["empty", "prefilled"])
def test_duplicate_full_plate_blocks_confirmation_and_save(completed_editor, monkeypatch, prefilled):
    from zakaz import one_c_test_save
    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor
    original = plan.header.plate if prefilled else ""
    page.evaluate("""original => { window.onNewOrder = section => {
        section.querySelector('#form5_ТС1_i0').value = original;
    }}""", original)
    labels = [f"{plan.header.plate} — Карточка 1", f"{plan.header.plate} — Карточка 2"]
    readback = one_c_test_save._fill_fields

    def confirm_rows(form, plan, filled, pending, *, row_proofs):
        result = readback(form, plan, row_proofs=row_proofs)
        filled.extend(result.filled)
        pending.extend(result.pending)

    def fill_with_duplicate_lookup(form, plan, *, row_proofs):
        show_reference_options(page, labels, suffix="ТС1")
        return _fill_fields(form, plan, row_proofs=row_proofs)

    monkeypatch.setattr(one_c_test_save, "_fill_fields", fill_with_duplicate_lookup)
    monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", confirm_rows)
    result = one_c_test_save.save_new_test_order(browser, plan, authorize_save=lambda: pytest.fail("premature save"))
    assert "Транспортное средство" in result.pending
    assert "Транспортное средство" not in result.filled
    assert "Модель автомобиля" not in result.filled
    assert page.locator("#form5_ТС1_i0").input_value() == original
    assert page.evaluate("chosen") == []
    assert result.saved_number is None and page.evaluate("localStorage.length") == 0


def test_quantity_replaces_whole_part_of_native_decimal_editor(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    page.evaluate("""() => {
        const input = document.createElement('input');
        input.id = 'form5_КоличествоПлан_i0';
        input.value = '1,00';
        form5_container.append(input);
        input.onkeydown = e => {
            if (e.key === 'Backspace' && input.selectionStart === 0 && input.selectionEnd === input.value.length) {
                e.preventDefault();
                input.value = '0,00';
                input.setSelectionRange(1, 1);
            }
            if (e.key === '4') {
                e.preventDefault();
                input.value = input.selectionStart <= 1 ? '4,00' : '0,04';
            }
        };
    }""")
    assert form.number("КоличествоПлан", 4)
    assert form.field("КоличествоПлан").input_value() == "4,00"


def test_unmatched_grid_lookup_returns_control_to_the_row(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["Другая работа", "Показать все"])
    page.evaluate("""() => {
        const input = document.getElementById('form5_Склад_i0');
        input.id = 'form5_НеисправностиИРаботыРабота_i0';
        input.value = '';
        // Native 1C keeps the suggestions attached to the active table editor.
        input.onblur = () => { document.getElementById('editDropDown').hidden = false; };
    }""")
    assert not form.select_reference("НеисправностиИРаботыРабота", "Работа", lambda s: s == "Работа")
    assert form.field("НеисправностиИРаботыРабота").input_value() == ""
    assert page.evaluate("[chosen, writes]") == [[], 0]


def test_native_work_picker_refuses_two_equivalent_catalogue_entries(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["ЗАМЕНА ВАНОСА", "ЗАМЕНА ВАНУСА", "Показать все"])
    page.locator("#form5_Склад_i0").evaluate("e=>{e.id='form5_НеисправностиИРаботыРабота_i0';e.value=''}")
    with pytest.raises(AmbiguousWorkReference):
        form.select_reference("НеисправностиИРаботыРабота", "ван", lambda text: work_names_match("замена ванс", text))
    assert form.field("НеисправностиИРаботыРабота").input_value() == ""
    assert page.evaluate("[chosen,writes]") == [[], 0]


@pytest.mark.parametrize("duplicate", [False, True])
def test_native_material_picker_returns_only_a_unique_card_label(editor, duplicate):
    page, browser = editor
    form = _NewForm.open(browser)
    label = "Фильтр - ASINFC2853"
    show_reference_options(page, [label, label if duplicate else label + "0", "Показать все"])
    suffix = "ЗапчастиИМатериалыСобственныеНоменклатура"
    page.locator("#form5_Склад_i0").evaluate("(e,s)=>{e.id='form5_'+s+'_i0'; e.value=''}", suffix)
    if duplicate:
        with pytest.raises(AmbiguousMaterialReference):
            form.select_reference(suffix, "ASINFC2853", lambda text: text == label)
        assert form.field(suffix).input_value() == ""
        assert page.evaluate("chosen") == []
    else:
        assert form.select_reference(suffix, "ASINFC2853", lambda text: text == label) == label
        assert page.evaluate("chosen") == [label]
    assert page.evaluate("writes") == 0


@pytest.mark.parametrize("found", [True, False])
def test_lookup_leaves_transparent_1c_surface_and_releases_focus(editor, found):
    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["Новый склад"] if found else ["Другой склад"])
    page.evaluate("""() => {
        const host=document.createElement('div'); host.id='mainSurface'; document.body.append(host);
        const surface=document.createElement('div'); surface.className='surface'; surface.tabIndex=0;
        surface.style.cssText='position:fixed;inset:0;z-index:5'; surface.hidden=true; host.append(surface);
        const menu=document.querySelector('#editDropDown'), field=document.querySelector('#form5_Склад_i0');
        menu.style.cssText='position:fixed;top:40px;left:40px;z-index:6;background:white';
        field.addEventListener('input',()=>{surface.hidden=false;});
        surface.onclick=()=>{surface.hidden=true;menu.hidden=true;};
        window.saveQuestions = 0;
        document.addEventListener('keydown',e=>{if(e.key==='Escape' && menu.hidden) saveQuestions++;},true);
        if (menu.querySelector('.eddText').textContent === 'Другой склад') {
            field.addEventListener('input',()=>setTimeout(()=>{ menu.hidden=true; }, 350));
        }
    }""")
    assert form.select_reference("Склад", "Новый склад", lambda text: text == "Новый склад") == found
    assert not page.locator("#mainSurface > .surface").is_visible()
    assert page.locator("#form5_Склад_i0").input_value() == ("Новый склад" if found else "Старый склад")
    assert page.locator("#form5_Склад_i0").evaluate("e=>e !== document.activeElement")
    assert page.evaluate("saveQuestions") == 0
    assert page.evaluate("chosen") == (["Новый склад"] if found else [])


def test_disappearing_option_does_not_turn_query_text_into_confirmed_reference(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["Новый склад"])
    page.evaluate("""() => {
        const menu=document.querySelector('#editDropDown');
        menu.style.pointerEvents='none';
        document.querySelector('#form5_Склад_i0').addEventListener('input',()=>{
            setTimeout(()=>{menu.hidden=true;}, 650);
        });
    }""")
    assert not form.select_reference("Склад", "Новый склад", lambda text: text == "Новый склад")
    assert page.locator("#form5_Склад_i0").input_value() == "Старый склад"
    assert page.evaluate("[committed, chosen, writes]") == ["old-ref", [], 0]


def test_already_typed_editor_text_requires_a_new_catalogue_selection(editor):
    page, browser = editor
    form = _NewForm.open(browser)
    field = page.locator("#form5_Склад_i0")
    field.fill("Новый склад")
    show_reference_options(page, ["Новый склад"])
    assert form.select_reference("Склад", "Новый склад", lambda text: text == "Новый склад")
    assert page.evaluate("[committed, chosen, writes]") == [0, ["Новый склад"], 0]


@pytest.mark.parametrize("full_list_only", [False, True])
def test_enum_uses_exact_native_selection_from_filtered_or_full_list(editor, full_list_only):
    page, browser = editor
    form = _NewForm.open(browser)
    query = "Ремонт на стороннем СТО"
    show_reference_options(page, [query])
    page.evaluate("""fullOnly => {
        const field = document.querySelector('#form5_Склад_i0');
        field.id = 'form5_ТипОперации_i0';
        const menu = document.querySelector('#editDropDown');
        const button = document.createElement('button');
        button.id = 'form5_ТипОперации_DLB';
        button.onclick = () => { window.fullLists++; menu.hidden = !fullOnly; };
        if (fullOnly) field.oninput = () => { menu.hidden = true; };
        window.fullLists = 0;
        field.parentElement.append(button);
    }""", full_list_only)
    assert form.select_reference("ТипОперации", query, lambda value: value == query)
    assert page.evaluate("[committed, chosen, fullLists, writes]") == [0, [query], int(full_list_only), 0]


@pytest.mark.parametrize("case", ["operation", "other-tab", "status", "other-vehicle"])
def test_own_station_operation_rebinds_only_the_same_new_order(editor, case):
    page, browser = editor
    form = _NewForm.open(browser)
    operation = "Ремонт на своем СТО"
    status = case in {"status", "other-vehicle"}
    suffix = "СтатусЗаявки" if status else "ТипОперации"
    query = "Ремонт завершен" if status else operation
    show_reference_options(page, [query])
    page.evaluate("""([operationValue, suffix, query, mode]) => {
        document.querySelector('#form5_Склад_i0').id = 'form5_' + suffix + '_i0';
        document.querySelector('#form5_ТС1_i0').value = 'А123ВС799';
        document.querySelector('#editDropDown li').addEventListener('click', () => {
            document.querySelector('#page4').remove();
            const replacement = addOrderPage('page4', 'form9');
            const retired = document.createElement('div');
            retired.id = 'form5_container'; retired.hidden = true; replacement.append(retired);
            const operation = replacement.querySelector('#form9_Склад_i0');
            operation.id = 'form9_ТипОперации_i0';
            operation.value = operationValue;
            if (suffix === 'СтатусЗаявки') {
                const status = document.createElement('input');
                status.id = 'form9_СтатусЗаявки_i0'; status.value = query;
                operation.after(status);
                const vehicle = replacement.querySelector('#form9_ТС1_i0');
                vehicle.value = mode === 'other-vehicle' ? 'А321ВС799' : 'А123ВС799';
            }
            if (mode === 'other-tab') {
                document.querySelector('#openedCell_cmd_new').classList.remove('select');
                addOrderTab('another').classList.add('select');
            }
        });
    }""", [operation, suffix, query, case])
    if case in {"operation", "status"}:
        assert form.select_reference(suffix, query, lambda text: text == query, supplier_status=status)
        assert (form.tab_id, form.page_id, form.prefix) == ("openedCell_cmd_new", "page4", "form9")
    else:
        with pytest.raises(OneCReadError, match="изменилась активная вкладка|Не удалось подтвердить новую форму"):
            form.select_reference(suffix, query, lambda text: text == query, supplier_status=status)
    assert page.evaluate("chosen") == [query]


def test_lookup_recovers_trusted_click_if_playwright_times_out_after_delivery(editor, monkeypatch):
    from playwright.sync_api import ElementHandle, TimeoutError

    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["Новый склад"])
    click = ElementHandle.click
    attempts = []

    def delivered(element, **kwargs):
        click(element, **kwargs)
        attempts.append(1)
        raise TimeoutError("The action timed out after dispatch")

    monkeypatch.setattr(ElementHandle, "click", delivered)
    assert form.select_reference("Склад", "Новый склад", lambda value: value == "Новый склад")
    assert len(attempts) == 1
    assert page.evaluate("[committed, chosen, writes]") == [0, ["Новый склад"], 0]


def test_cleared_lookup_backdrop_is_not_clicked_again(editor, monkeypatch):
    from playwright.sync_api import ElementHandle, TimeoutError

    page, browser = editor
    form = _NewForm.open(browser)
    show_reference_options(page, ["Другая позиция"])
    page.evaluate("""() => {
        const host = document.createElement('div');
        host.id = 'mainSurface';
        host.innerHTML = '<div tabindex="0" class="surface" style="position:fixed;inset:0"></div>';
        document.body.append(host);
    }""")
    calls = []

    def vanishes(element, **kwargs):
        assert element.evaluate("e=>e.className") == "surface"
        calls.append(1)
        element.evaluate("e=>e.remove()")
        raise TimeoutError("Backdrop was removed before dispatch")

    monkeypatch.setattr(ElementHandle, "click", vanishes)
    assert not form.select_reference("Склад", "Новый склад", lambda value: value == "Новый склад")
    assert len(calls) == 1
    assert page.evaluate("[committed, chosen, writes]") == ["old-ref", [], 0]
