"""Exercise the durable 1C write boundary without a live Alpha session."""

import os
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_one_c_fill_form import completed_editor, editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz import one_c_fill_form, one_c_test_save
from zakaz.domain import normalize_vehicle_model
from zakaz.one_c_fill_evidence import SaveControl, SavedReadback
from zakaz.one_c_fill_form import FillResult, _NewForm
from zakaz.one_c_list import NonUniqueOrderNumber, find_orders
from zakaz.one_c_search import OrderCandidate, OrderChoices
from zakaz.one_c_test_save import (
    SaveMileageRejected,
    SaveUnconfirmed,
    held_mileage_form_open,
    save_new_test_order,
)
from zakaz.one_c_worker import OneCReadError, _BrowserSession

BROWSER = pytest.mark.skipif(os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1",
                             reason="Opt-in real Chromium integration")
NUMBER = "26112080017"
DATE = "20.11.2026 11:00:00"


@pytest.mark.parametrize("case", ["corrected", "second_rejection", "cancelled", "other_token", "closed", "replaced",
                                  "numbered", "late_number", "edited_rows", "changed_plan", "late_before_save",
                                  "edited_during_resume", "early", "late_after_fill"])
@BROWSER
def test_held_mileage_reply_uses_the_same_browser_editor_and_saved_rows(completed_editor, monkeypatch, case):  # noqa: F811
    page, browser, plan = completed_editor
    actual_fill = case in {"early", "late_after_fill"}
    fill = Mock(wraps=one_c_fill_form._fill_fields if actual_fill else one_c_test_save._fill_fields)
    monkeypatch.setattr(one_c_test_save, "_fill_fields", fill)
    monkeypatch.setattr(one_c_test_save, "_READBACK_SECONDS", 0.6)
    rows_captured = []
    if actual_fill:
        from zakaz.one_c_fill_rows import _open_named_grid, _record_grid

        def capture_fixture_rows(form, _plan, _filled, pending, *, row_proofs):
            rows_captured.append(1)
            for kinds in (("works",), ("materials", "customer_materials"), ("sto_materials", "sto_on_customer_grid")):
                grid = _open_named_grid(form, kinds)
                _record_grid(grid, kinds, grid.snapshot(), row_proofs, pending)

        monkeypatch.setattr(one_c_fill_form, "fill_rows", capture_fixture_rows)
    browser.snapshot_orders_before_save = Mock(return_value=frozenset({"26111980001"}))
    page.evaluate(r"""caseName => {
        const create = window.afterCreate;
        window.creates = 0;
        window.fieldEdits = [];
        window.afterCreate = () => { window.creates++; create(); };
        window.onNewOrder = section => {
            const tab = document.querySelector('.openedItem.select');
            const title = section.querySelector('.toplineBoxTitle');
            const caption = document.createElement('span');
            caption.className = 'openedItemTitle dots';
            caption.textContent = title.title;
            tab.replaceChildren(caption);
            const date = section.querySelector('#form5_Дата_i0');
            date.value = '20.11.2026 11:00:00';
            const field = section.querySelector('#form5_Пробег_i0');
            const wrapper = document.createElement('div');
            wrapper.className = 'inputsBox dots';
            field.before(wrapper);
            wrapper.append(field);
            section.addEventListener('input', event => {
                if (window.observeReply) window.fieldEdits.push(event.target.id);
            });
            if (caseName === 'late_before_save' || caseName === 'late_after_fill') {
                section.querySelector('#thpage_form5_ОбщиеДанные').onclick = () => {
                    if (!window.observeReply) field.value = '7100';
                };
            }
            if (caseName === 'early') {
                field.value = '7 100';
                field.onblur = () => { if (field.value === '7000') field.value = '7 100'; };
            }
            if (caseName === 'edited_during_resume') {
                field.onblur = () => { if (window.observeReply) date.value = '20.11.2026 12:00:00'; };
            }
            const save = section.querySelector('#form5_ФормаЗаписать');
            const nativeSuccess = save.onclick;
            save.onclick = event => {
                const value = Number(field.value.replace(/\s/g, ''));
                const minimum = caseName === 'second_rejection' && value >= 7100 ? 7200 : 7100;
                if (value >= minimum) return nativeSuccess(event);
                localStorage['Записать'] = Number(localStorage['Записать'] || 0) + 1;
                setTimeout(() => {
                    caption.textContent = title.textContent = title.title = 'Заказ-наряд (создание)*';
                    wrapper.classList.add('markIncomplete');
                    section.querySelector('.messages')?.remove();
                    const panel = document.createElement('div');
                    panel.className = 'messages'; panel.id = 'VW_page4messageCell';
                    panel.innerHTML = '<div id="VW_page4messageDiv" class="gridHL"><div class="gridBody">' +
                        '<div id="msg0" class="gridLine"><div class="gridBox"><div class="gridBoxText"></div>' +
                        '</div></div></div></div>';
                    panel.querySelector('.gridBoxText').textContent = `Пробег ${value} км. на дату ${date.value}` +
                        ` не может меньше предыдущего пробега ${minimum} км. с датой от 19.11.2026 10:30:45`;
                    section.append(panel);
                }, 25);
            };
        };
    }""", case)

    permit = Mock(return_value=True)
    first_cancelled = threading.Event()
    first = save_new_test_order(browser, plan, authorize_save=SaveControl(permit, Mock(), retain_mileage_form=True),
                                cancelled=first_cancelled, close_when_finished=True)
    assert first.pending and first.save_evidence.mileage_rejected and not first.tab_closed
    assert first.save_evidence.held_form_token and held_mileage_form_open(browser)
    assert first.save_evidence.before_click_document_date == DATE
    attempts = 0 if case in {"late_before_save", "early", "late_after_fill"} else 1
    assert permit.call_count == attempts
    assert page.evaluate("Number(localStorage['Записать']||0)") == attempts

    first_cancelled.set()  # A resumed job must use its own cancellation event.
    stopped = threading.Event()
    if case == "cancelled":
        stopped.set()
    prior = first.save_evidence
    if case == "other_token":
        prior = replace(prior, held_form_token="some-other-order")
    if case == "closed":
        page.evaluate("document.querySelector('.openedItem.select').remove(); document.querySelector('#page4').remove()")
        assert not held_mileage_form_open(browser)
    if case == "replaced":
        page.locator("#page4").evaluate("e => e.replaceWith(e.cloneNode(true))")
    if case == "numbered":
        page.locator("#form5_container").evaluate("""e => {
            const number = document.createElement('input'); number.id = 'form5_Номер_i0';
            number.value = '26112080017'; e.append(number);
        }""")
    if case == "late_number":
        page.locator("#VW_page4headerTopLine_title").evaluate("""e => {
            const draft = e.title; e.title = 'Заказ-наряд №26112080017 от 20.11.2026 11:00:00'; e.title = draft;
        }""")
    if case == "edited_rows":
        page.locator("#form5_НеисправностиИРаботы .gridBody .gridBoxText").last.evaluate("e => e.textContent = '51'")
    corrected = replace(plan, header=replace(plan.header, mileage=7100))
    if case == "changed_plan":
        corrected = replace(corrected, header=replace(corrected.header, reason=corrected.header.reason + " другой"))
    control = SaveControl(permit, Mock(return_value=True), prior, retain_mileage_form=True)
    page.evaluate("window.observeReply = true")

    if case in {"corrected", "second_rejection", "late_before_save", "early", "late_after_fill"}:
        resumed = save_new_test_order(browser, corrected, authorize_save=control, cancelled=stopped,
                                      close_when_finished=True)
        attempts += 1
        assert permit.call_count == attempts
        edited = set(page.evaluate("window.fieldEdits"))
        if case == "early":
            assert "form5_Пробег_i0" in edited and edited <= {"form5_Пробег_i0", "form5_ПричинаОбращения_i0"}
        else:
            assert edited == {"form5_Пробег_i0"}
        if case == "second_rejection":
            assert isinstance(resumed, SaveMileageRejected) and resumed.save_evidence.one_c_mileage == 7200
            assert resumed.save_evidence.held_form_token != first.save_evidence.held_form_token
            assert resumed.save_evidence.held_form_token and held_mileage_form_open(browser)
            with pytest.raises(SaveUnconfirmed, match="прежнюю форму"):
                save_new_test_order(browser, corrected, authorize_save=control)
            assert held_mileage_form_open(browser)
            latest = replace(plan, header=replace(plan.header, mileage=7200))
            current = SaveControl(permit, Mock(return_value=True), resumed.save_evidence, retain_mileage_form=True)
            saved = save_new_test_order(browser, latest, authorize_save=current, close_when_finished=True)
            attempts += 1
            assert permit.call_count == attempts and not held_mileage_form_open(browser)
            assert saved.saved_number == NUMBER and saved.save_evidence.actual_mileage == 7200
            assert set(page.evaluate("window.fieldEdits")) == {"form5_Пробег_i0"}
        else:
            assert resumed.saved_number == NUMBER and not held_mileage_form_open(browser)
            assert resumed.save_evidence.actual_mileage == 7100
    else:
        with pytest.raises(SaveUnconfirmed) as error:
            save_new_test_order(browser, corrected, authorize_save=control, cancelled=stopped, close_when_finished=True)
        assert error.value.evidence.issue == "held_mileage_form_unconfirmed"
        assert permit.call_count == attempts
        assert set(page.evaluate("window.fieldEdits")) == (
            {"form5_Пробег_i0"} if case == "edited_during_resume" else set()
        )
        if case == "other_token":
            assert held_mileage_form_open(browser)

    assert page.evaluate("window.creates") == 1
    assert fill.call_count == (2 if case == "early" else 1)
    assert len(rows_captured) == int(actual_fill)
    browser.snapshot_orders_before_save.assert_called_once()
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [attempts, 0, 0]


@BROWSER
def test_fresh_register_read_does_not_clear_matching_operator_search(completed_editor):  # noqa: F811
    page, browser, plan = completed_editor
    page.evaluate("plate => { input.value = plate; }", plan.header.plate)
    with pytest.raises(OneCReadError, match="действующий поиск"):
        find_orders(page, browser.launcher, plan.header.plate, threading.Event(), refresh=True)
    assert page.evaluate("input.value") == plan.header.plate
    assert page.evaluate("window.queries") == []
    assert page.evaluate("window.writes") == 0


@pytest.mark.parametrize("scenario", [
    "native_refusal", "reverted_to_previous", "stale", "stale_hidden", "stale_split", "stale_split_hidden", "new_hidden",
    "outside_form", "balloon_only",
    "other_message", "additional_message", "modal", "other_mileage", "other_date", "previous_not_older",
    "date_without_time", "missing_mileage_marker", "unexplained_field_change", "different_vehicle",
    "replacement_form", "numbered_form",
    "briefly_numbered", "delayed_success",
    "register_unchanged", "register_empty", "register_new_order", "register_missing_order",
    "register_incomplete_after", "register_error_after", "register_duplicate_after", "register_duplicate_before",
    "register_incomplete_before", "register_cannot_close",
    "register_modal_unchanged", "register_modal_new_order", "register_modal_unknown",
    "register_modal_duplicate", "register_modal_foreign_controls", "register_modal_measurement",
    "register_modal_owner_lost", "register_modal_preexisting",
])
@BROWSER
def test_native_save_refuses_only_the_current_unsaved_orders_new_mileage_warning(
        completed_editor, monkeypatch, scenario):  # noqa: F811
    page, browser, plan = completed_editor
    order_date, attempted, previous, prior_date = DATE, "7 000", "7 100", "19.11.2026 10:30:45"
    if scenario == "native_refusal":
        order_date, attempted, previous, prior_date = "10.12.2026 13:09:29", "273 950", "274 018", "07.12.2026 16:45:58"
        plan = replace(plan, header=replace(plan.header, date=date(2026, 12, 10), mileage=273950))
    production = scenario.startswith("register_")
    modal_case = scenario.startswith("register_modal_")
    modal_closes = scenario in {"register_modal_unchanged", "register_modal_new_order"}
    exercise_native_refresh = modal_closes or scenario in {"register_unchanged", "register_new_order"}
    register_calls = []
    native_reads = []
    if production:
        old_order = OrderCandidate("26111980001", prior_date, plan.header.plate)
        duplicate = replace(old_order, date="19.11.2026 10:30:46")
        before = (old_order, duplicate) if scenario == "register_duplicate_before" else (old_order,)
        after = {
            "register_missing_order": (),
            "register_duplicate_after": (old_order, duplicate),
        }.get(scenario, before)
        if scenario == "register_empty":
            before = after = ()

        if exercise_native_refresh:
            page.evaluate("""([plate, priorDate]) => {
                const nav = document.createElement('div');
                nav.id = 'vertButtonScroll_' + grid.id;
                for (const title of ['В начало', 'Следующая страница']) {
                    const turn = document.createElement('button');
                    turn.className = 'turn disabled'; turn.title = turn.textContent = title;
                    nav.append(turn);
                }
                grid.after(nav);
                window.items = [['26111980001', priorDate, plate, '7100', 'Осмотр', '50']];
                window.listTransitions = [];
                let applied = '';
                let clearing = false;
                input.value = applied;

                function showRows() {
                    render(window.items);
                    if (!applied) return;
                    for (const row of body.children) {
                        const cell = row.children[2].querySelector('.gridBoxText');
                        if (cell.textContent !== applied) continue;
                        cell.innerHTML = '<b><span></span></b>';
                        cell.querySelector('span').textContent = applied;
                    }
                }

                function refreshRows(next) {
                    grid.setAttribute('aria-busy', 'true');
                    setTimeout(() => {
                        applied = next;
                        showRows();
                        grid.setAttribute('aria-busy', 'false');
                        clearing = false;
                    }, window.delay);
                }

                const clear = document.createElement('button');
                clear.id = input.id.replace(/_i0$/, '_CLR');
                clear.textContent = 'Очистить';
                clear.onclick = () => {
                    window.listTransitions.push('clear');
                    clearing = true;
                    input.value = '';
                    refreshRows('');
                };
                input.after(clear);
                showRows();
                input.addEventListener('input', () => {
                    if (clearing) window.listTransitions.push('typed-before-clear');
                });
                input.onkeydown = event => {
                    if (event.key !== 'Enter') return;
                    // Clearing the text with Backspace does not clear the server's applied filter.
                    const next = input.value;
                    window.queries.push(next);
                    if (next === applied) {
                        window.listTransitions.push('ignored');
                        return;
                    }
                    window.listTransitions.push('search');
                    refreshRows(next);
                };
            }""", [plan.header.plate, prior_date])
            if not modal_case:
                # The pre-existing filter must belong to the bot, not the operator.
                prior = find_orders(page, browser.launcher, plan.header.plate, threading.Event())
                assert prior.complete_for(plan.header.plate)
                assert page.evaluate("window.queries") == [plan.header.plate]
                page.evaluate("() => { window.queries.length = 0; window.listTransitions.length = 0; }")

        def verify_fresh_read(current_page, launcher, plate, cancelled, *, refresh):
            assert current_page is page and plate == plan.header.plate and not cancelled.is_set()
            assert refresh and not page.locator("#page4").count()
            if register_calls:
                assert page.locator("#list").is_visible()
            register_calls.append(plate)
            if exercise_native_refresh:
                result = find_orders(current_page, launcher, plate, cancelled, refresh=refresh)
                native_reads.append(result)
                return result
            if len(register_calls) == 1:
                return OrderChoices(before, complete=scenario != "register_incomplete_before")
            if scenario == "register_error_after":
                raise OneCReadError("Не удалось обновить журнал заказов.")
            return OrderChoices(after, complete=scenario != "register_incomplete_after")

        monkeypatch.setattr("zakaz.one_c_list.find_orders", verify_fresh_read)
        browser.snapshot_orders_before_save = lambda plate, cancel: _BrowserSession.snapshot_orders_before_save(
            browser, plate, cancel,
        )
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.6)
    page.evaluate("""([scenario, date, attempted, previous, priorDate]) => window.onNewOrder = section => {
        const tab = document.querySelector('.openedItem.select');
        const heading = section.querySelector('.toplineBoxTitle');
        const creation = 'Заказ-наряд (создание)';
        const modalClose = scenario.startsWith('register_modal_');
        const caption = document.createElement('span');
        caption.className = 'openedItemTitle dots';
        caption.textContent = creation;
        tab.replaceChildren(caption);
        const field = section.querySelector('#form5_Пробег_i0');
        field.value = attempted.replace(' ', '\\u00a0');
        const wrapper = document.createElement('div');
        wrapper.className = 'inputsBox dots';
        field.before(wrapper);
        wrapper.append(field);
        section.querySelector('#form5_Дата_i0').value = scenario === 'date_without_time' ? date.split(' ')[0] : date;
        const panel = document.createElement('div');
        panel.id = 'VW_page4messageCell';
        panel.className = 'messages';
        panel.innerHTML = '<div id="VW_page4messageDiv" class="gridHL gridSelectLine panelsBorder">' +
            '<div class="gridContent"><div class="gridBody"><div id="msg0" class="gridLine flex select eActivityBack active">' +
            '<div class="gridBox"><div class="gridBoxText"></div></div></div></div></div></div>';
        const attemptedText = scenario === 'other_mileage' ? '6\\u00a0999' : field.value;
        const attemptedDate = scenario === 'other_date' ? date.replace('11:00:00','11:00:01') : date;
        const previousDate = scenario === 'previous_not_older' ? date : priorDate;
        const warning = scenario === 'other_message' ? 'Ошибка проверки статуса заказа.' :
            'Пробег ' + attemptedText + ' км. на дату ' + attemptedDate +
            ' не может меньше предыдущего пробега ' + previous.replace(' ', '\\u202f') + ' км. с датой от ' + previousDate;
        const label = panel.querySelector('.gridBoxText');
        label.textContent = warning;
        if (scenario.startsWith('stale_split')) {
            // Block children create a rendered separator absent in textContent.
            const first = document.createElement('div'), second = document.createElement('div');
            first.textContent = warning.slice(0, 6);
            second.textContent = warning.slice(7);
            label.replaceChildren(first, second);
        }
        if (scenario.startsWith('stale')) {
            section.append(panel);
            panel.hidden = scenario.endsWith('_hidden');
        }
        if (scenario.startsWith('register_') && scenario !== 'register_cannot_close') {
            const close = document.createElement('span');
            close.className = 'ico iHoverRound openedClose';
            close.style.cssText = 'display:inline-block;width:12px;height:12px';
            window.closeEvents = [];
            function removeDraft() {
                tab.remove();
                section.remove();
                document.getElementById('list').hidden = false;
            }
            function addDialog(backdrop) {
                const dialog = document.createElement('section');
                const label = scenario === 'register_modal_unknown'
                    ? 'Сохранить данные другого заказа?' : 'Данные были изменены. Сохранить изменения?';
                dialog.style.cssText = 'position:fixed;top:50px;left:100px;border:1px solid';
                dialog.innerHTML = '<p>' + label + '</p>' +
                    '<div class="press pressButton">Да</div>' +
                    '<div class="press pressButton">Нет</div>' +
                    '<div class="press pressButton">Отмена</div>';
                for (const choice of dialog.querySelectorAll('.pressButton')) {
                    choice.onclick = () => {
                        window.closeEvents.push(choice.innerText);
                        if (choice.innerText !== 'Нет') return;
                        backdrop?.remove();
                        dialog.remove();
                        removeDraft();
                    };
                }
                if (scenario === 'register_modal_duplicate') {
                    const copy = dialog.querySelectorAll('.pressButton')[1].cloneNode(true);
                    copy.onclick = () => window.closeEvents.push('duplicate');
                    dialog.append(copy);
                }
                if (scenario === 'register_modal_foreign_controls') {
                    const unrelated = document.createElement('section');
                    unrelated.append(...dialog.querySelectorAll('.pressButton'));
                    const wrapper = document.createElement('main');
                    wrapper.append(dialog, unrelated);
                    document.body.append(wrapper);
                    return;
                }
                if (scenario === 'register_modal_measurement') {
                    const measurement = document.createElement('div');
                    measurement.id = 'measurementDiv';
                    measurement.append(dialog);
                    document.body.append(measurement);
                    return;
                }
                document.body.append(dialog);
            }
            if (scenario === 'register_modal_preexisting') addDialog();
            close.onclick = () => {
                window.closeEvents.push('close');
                if (!modalClose) return removeDraft();
                const backdrop = document.createElement('div');
                backdrop.id = 'modalSurface';
                backdrop.style.cssText = 'height:1px;width:1px';
                document.body.append(backdrop);
                if (scenario === 'register_modal_owner_lost') {
                    tab.classList.remove('select');
                    addOrderTab('manual', 'Заказ-наряд №00025 от 20.11.2026').classList.add('select');
                }
                if (scenario !== 'register_modal_preexisting') setTimeout(() => addDialog(backdrop), 120);
            };
            tab.append(close);
        }
        const save = section.querySelector('#form5_ФормаЗаписать');
        const nativeSuccess = save.onclick;
        save.onclick = event => {
            if (scenario !== 'delayed_success') localStorage['Записать'] = Number(localStorage['Записать'] || 0) + 1;
            setTimeout(() => {
                if (scenario === 'register_new_order' || scenario === 'register_modal_new_order') {
                    // The rendered register stays unchanged until a fresh search.
                    window.items.push(['26112080017', date, 'А123ВС799', '7000', 'Осмотр', '50']);
                }
                const dirty = modalClose ? creation + '*' : creation + ' *';
                caption.textContent = heading.title = heading.textContent = dirty;
                if (modalClose) tab.title = dirty;
                if (scenario !== 'missing_mileage_marker') wrapper.classList.add('markIncomplete');
                if (scenario === 'reverted_to_previous') field.value = '7 100';
                if (scenario === 'unexplained_field_change') field.value = '12 100';
                const balloon = document.createElement('div');
                balloon.className = 'mt-8 balloonMessage';
                balloon.textContent = warning;
                document.body.append(balloon);
                if (scenario !== 'balloon_only') (scenario === 'outside_form' ? document.body : section).append(panel);
                panel.hidden = false;
                if (scenario === 'new_hidden') panel.style.opacity = '0';
                if (scenario === 'additional_message') {
                    const row = panel.querySelector('#msg0').cloneNode(true);
                    row.id = 'msg1';
                    row.querySelector('.gridBoxText').textContent = 'Ошибка проверки статуса заказа.';
                    panel.querySelector('.gridBody').append(row);
                }
                if (scenario === 'different_vehicle') section.querySelector('#form5_ТС1_i0').value = 'В456СТ799';
                if (scenario === 'modal') {
                    const modal = document.createElement('div');
                    modal.id = 'modalSurface';
                    modal.textContent = 'Другая ошибка 1С';
                    document.body.append(modal);
                }
                if (scenario === 'numbered_form') {
                    const number = document.createElement('input');
                    number.id = 'form5_Номер_i0';
                    number.value = '26112080017';
                    section.querySelector('#form5_container').append(number);
                }
                if (scenario === 'briefly_numbered') {
                    heading.title = 'Заказ-наряд №26112080017 от ' + date;
                    heading.title = creation + ' *';
                }
                if (scenario === 'replacement_form') section.replaceWith(section.cloneNode(true));
                if (scenario === 'delayed_success') setTimeout(() => nativeSuccess(event), 65);
            }, 25);
        };
    }""", [scenario, order_date, attempted, previous, prior_date])
    permit = Mock(return_value=True)
    checkpoint = Mock(return_value=True)
    control = SaveControl(permit, checkpoint)

    success = {"native_refusal", "reverted_to_previous", "register_unchanged", "register_empty",
               "register_modal_unchanged"}
    stopped_before_refresh = (scenario in {"register_duplicate_before", "register_incomplete_before",
                                           "register_cannot_close"} or (modal_case and not modal_closes))
    if scenario in success:
        result = save_new_test_order(browser, plan, authorize_save=control, close_when_finished=production)
        assert isinstance(result, SaveMileageRejected)
        assert result.saved_number is None and result.pending
        assert result.tab_closed is production
        evidence = result.save_evidence
        assert evidence.issue == "native_mileage_rejected" and evidence.mileage_rejected
        assert evidence.before_click_mileage == plan.header.mileage
        assert evidence.one_c_mileage == int(previous.replace(" ", ""))
        assert evidence.response_mileage == (evidence.one_c_mileage if scenario == "reverted_to_previous" else
                                             plan.header.mileage)
        assert f"предыдущего пробега {previous} км. с датой от {prior_date}" in evidence.window_text
        checkpoint.assert_not_called()
    elif scenario == "delayed_success":
        result = save_new_test_order(browser, plan, authorize_save=control)
        assert result.saved_number == NUMBER and not result.save_evidence.mileage_rejected
        assert all(call.args[1] == NUMBER for call in checkpoint.call_args_list)
    else:
        with pytest.raises(SaveUnconfirmed) as error:
            save_new_test_order(browser, plan, authorize_save=control, close_when_finished=production)
        assert not error.value.evidence.mileage_rejected and error.value.saved_number is None
        checkpoint.assert_not_called()
        if production:
            assert error.value.evidence.issue == "native_mileage_rejection_unconfirmed"
            if modal_case or exercise_native_refresh:
                assert error.value.evidence.failure_stage == ("refusal_close" if stopped_before_refresh else
                                                             "refusal_register")
            assert f"предыдущего пробега {previous}" in error.value.evidence.window_text
    if production:
        assert register_calls == [plan.header.plate] * (1 if stopped_before_refresh else 2)
        assert bool(page.locator("#page4").count()) == stopped_before_refresh
        if exercise_native_refresh:
            assert page.evaluate("window.queries") == register_calls
            transitions = ["search", "clear", "search"]
            if not modal_case:
                transitions.insert(0, "clear")
            assert page.evaluate("window.listTransitions") == transitions
            original_numbers = {"26111980001"}
            refreshed_numbers = original_numbers if scenario in success else original_numbers | {NUMBER}
            assert all(result.complete_for(plan.header.plate) for result in native_reads)
            assert [{entry.number for entry in result.candidates} for result in native_reads] == [
                original_numbers, refreshed_numbers,
            ]
        if modal_case:
            assert page.evaluate("window.closeEvents") == (["close"] if stopped_before_refresh else ["close", "Нет"])
    permit.assert_called_once()
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


@pytest.mark.parametrize("scenario", [
    "replacement", "late_replacement", "zero", "invalid", "unknown_window", "retained_focus",
    "altered_input", "vehicle_changed", "timeout",
])
@BROWSER
def test_native_mileage_rejection_requires_confirmed_readback_before_save(completed_editor, monkeypatch, scenario):  # noqa: F811
    from playwright.sync_api import Locator
    from playwright.sync_api import TimeoutError as BrowserTimeout

    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    if scenario == "late_replacement":
        # Grid editing has separate coverage; the test targets re-reading the header on General.
        monkeypatch.setattr("zakaz.one_c_fill_form.fill_rows", lambda *_args, **_kwargs: None)
    page.evaluate("""scenario => window.onNewOrder = section => {
        const field = section.querySelector('#form5_Пробег_i0');
        field.value = '7 100';
        field.oninput = () => {
            if (scenario === 'altered_input' && field.value === '7000') field.value = '6999';
        };
        field.onkeydown = event => {
            if (event.key === 'Tab' && scenario === 'retained_focus') {
                event.preventDefault();
                field.value = '7 100';
            }
        };
        field.onblur = () => {
            if (scenario === 'late_replacement') return;
            field.value = scenario === 'zero' ? '0' : scenario === 'invalid' ? '7,1' : '7 100';
            if (scenario === 'vehicle_changed') section.querySelector('#form5_ТС1_i0').value = 'В456СТ799';
            if (scenario === 'unknown_window') {
                const overlay = document.createElement('div');
                overlay.id = 'modalSurface';
                overlay.textContent = 'Неизвестное окно';
                document.body.append(overlay);
            }
        };
        if (scenario === 'late_replacement') {
            section.querySelector('#thpage_form5_ОбщиеДанные').addEventListener('click', () => field.value = '7 100');
        }
    }""", scenario)
    if scenario == "timeout":
        press = Locator.press

        def timeout_before_tab(locator, key, **kwargs):
            if key == "Tab" and locator.get_attribute("id") == "form5_Пробег_i0":
                raise BrowserTimeout("Tab completion not observed")
            return press(locator, key, **kwargs)

        monkeypatch.setattr(Locator, "press", timeout_before_tab)
    permit = Mock(return_value=True)
    result = save_new_test_order(browser, plan, authorize_save=permit)

    assert result.pending and result.saved_number is None
    rejected = scenario in {"replacement", "late_replacement"}
    assert result.save_evidence.mileage_rejected is rejected
    assert result.save_evidence.one_c_mileage == (7100 if rejected else None)
    if scenario == "unknown_window":
        assert result.save_evidence.issue == "additional_window"
    permit.assert_not_called()
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [0, 0, 0]


@pytest.mark.parametrize(("stage", "change", "rejected"), [
    ("after_fill", "mileage", True),
    ("after_trial", "mileage", True),
    ("before_seal", "mileage", True),
    ("after_fill", "reverts_during_trial", False),
    ("after_fill", "command", False),
    ("after_trial", "status", False),
    ("before_seal", "duplicate_status", False),
    ("before_seal", "rows", False),
    ("before_seal", "window", False),
    ("before_seal", "invalid", False),
    ("before_seal", "zero", False),
    ("before_seal", "focus", False),
    ("before_seal", "same_mileage", False),
])
@BROWSER
def test_final_save_checks_report_only_verified_mileage_replacement(
        completed_editor, monkeypatch, stage, change, rejected):  # noqa: F811
    from playwright.sync_api import ElementHandle

    from zakaz import one_c_test_save as save

    page, browser, plan = completed_editor
    entered = []

    def replace_in_browser():
        entered.append(page.locator("#form5_Пробег_i0").input_value())
        page.evaluate("""change => {
            const mileage = document.getElementById('form5_Пробег_i0');
            mileage.value = {invalid:'7,1', zero:'0', same_mileage:'70 00'}[change] || '7 100';
            if (change === 'focus') mileage.focus();
            if (change === 'command') document.getElementById('form5_ФормаЗаписать').disabled = true;
            const status = document.getElementById('form5_СтатусЗаявки_i0');
            if (change === 'status') status.value = 'Открыта';
            if (change === 'duplicate_status') status.after(status.cloneNode());
            if (change === 'rows') {
                document.querySelector('#form5_НеисправностиИРаботы .gridBody .gridBoxText').textContent = '2';
            }
            if (change === 'window') {
                const modal = document.createElement('div');
                modal.id = 'modalSurface';
                modal.textContent = 'Неизвестное окно';
                document.body.append(modal);
            }
        }""", change)

    fill_fields = save._fill_fields
    click = ElementHandle.click
    seal = save._unchanged_command

    def fill_then_replace(form, plan, *, row_proofs):
        result = fill_fields(form, plan, row_proofs=row_proofs)
        assert not result.pending and len(row_proofs) == 3
        assert form.number("Пробег", plan.header.mileage)
        if stage == "after_fill":
            replace_in_browser()
        return replace(result, filled=(*result.filled, "Пробег"))

    def trial_then_replace(handle, **kwargs):
        outcome = click(handle, **kwargs)
        if kwargs.get("trial"):
            if stage == "after_trial":
                replace_in_browser()
            if change == "reverts_during_trial":
                page.locator("#form5_Пробег_i0").evaluate("field => field.value = '7000'")
        return outcome

    def replace_then_seal(*args, **kwargs):
        if stage == "before_seal":
            replace_in_browser()
        return seal(*args, **kwargs)

    monkeypatch.setattr(save, "_fill_fields", fill_then_replace)
    monkeypatch.setattr(ElementHandle, "click", trial_then_replace)
    monkeypatch.setattr(save, "_unchanged_command", replace_then_seal)
    permit = Mock(return_value=True)
    checkpoint = Mock(return_value=True)
    result = save_new_test_order(browser, plan, authorize_save=SaveControl(permit, checkpoint))

    assert entered == ["7000"]
    assert result.pending and result.saved_number is None
    assert bool(result.save_evidence and result.save_evidence.mileage_rejected) is rejected
    assert (result.save_evidence.one_c_mileage if result.save_evidence else None) == (7100 if rejected else None)
    if rejected:
        assert "Пробег" not in result.filled
        assert result.save_evidence.planned_mileage == 7000
        assert result.save_evidence.failure_stage == "before_click"
    permit.assert_not_called()
    checkpoint.assert_not_called()
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [0, 0, 0]


@pytest.mark.parametrize("phase", ["response", "reopened", "reopen_failed"])
@BROWSER
def test_save_records_native_mileage_before_click_and_after_reopen(completed_editor, phase):  # noqa: F811
    page, browser, plan = completed_editor
    page.evaluate("""mileage => window.afterSave = root => {
        root.querySelector('#form5_Пробег_i0').value = mileage;
    }""", "7 050" if phase == "response" else "7 000")
    recorded = []

    def reopen(order, vehicle, cancelled):
        assert (order.number, order.date, order.plate) == (NUMBER, DATE, plan.header.plate)
        assert vehicle.presentation[0] == plan.header.plate and not cancelled.is_set()
        assert [number for _, number in recorded] == [None, NUMBER, NUMBER]
        assert recorded[-1][0].response_mileage is not None
        if phase == "reopen_failed":
            raise OneCReadError("read timed out")
        return SavedReadback(7050, plan.header.status)

    browser.read_saved_order_fields = reopen
    control = SaveControl(lambda sample: recorded.append((sample, None)) or True,
                          lambda sample, number: recorded.append((sample, number)) or True)
    if phase == "reopen_failed":
        with pytest.raises(SaveUnconfirmed) as error:
            save_new_test_order(browser, plan, authorize_save=control)
        assert error.value.saved_number == NUMBER
        assert error.value.evidence.response_mileage == 7000 and error.value.evidence.readback_mileage is None
    else:
        result = save_new_test_order(browser, plan, authorize_save=control)
        evidence = result.save_evidence
        assert result.saved_number == NUMBER and evidence.mileage_discrepancy
        assert not evidence.mileage_rejected and evidence.one_c_mileage is None
        assert evidence.planned_mileage == evidence.before_click_mileage == 7000
        assert evidence.response_mileage == (7050 if phase == "response" else 7000)
        assert evidence.readback_mileage == 7050
    expected = [None, NUMBER, NUMBER]
    assert [number for _, number in recorded] == (expected if phase == "reopen_failed" else expected + [NUMBER])
    assert page.evaluate("['Записать','Провести','ЗаписатьИЗакрыть'].map(k=>Number(localStorage[k]||0))") == [1, 0, 0]


@pytest.mark.parametrize("variant", ["matched", "mismatch", "no-baseline", "other-header", "other-vehicle"])
@BROWSER
def test_number_absent_in_response_uses_only_verified_register_readback(completed_editor, monkeypatch, variant):  # noqa: F811
    page, browser, plan = completed_editor
    monkeypatch.setattr("zakaz.one_c_test_save._READBACK_SECONDS", 0.3)
    page.evaluate("""date => {
        window.onNewOrder = root => { root.querySelector('#form5_Дата_i0').value = date; };
        window.afterSave = (_, tab, heading) => {
            tab.title = tab.textContent = heading.title = heading.textContent = 'Заказ-наряд (создание)';
        };
    }""", DATE)
    looked_up = []

    @contextmanager
    def open_saved(plate, date, before, cancelled):
        looked_up.append((plate, date, before))
        if variant != "other-header":
            page.evaluate("""([caption, mileage, foreign]) => {
                const tab = document.querySelector('.openedItem.select');
                const heading = document.querySelector('.toplineBoxTitle');
                tab.title = tab.textContent = heading.title = heading.textContent = caption;
                document.querySelector('#form5_Пробег_i0').value = mileage;
                if (foreign) document.querySelector('#form5_ТС1_i0').value = 'А321ВС799';
            }""", [f"Заказ-наряд №{NUMBER} от {DATE}", "7 050" if variant == "mismatch" else "7 000",
                      variant == "other-vehicle"])
        form = _NewForm(page, page.main_frame, "form5", "openedCell_cmd_ed086bc2-4334-4bbf-9160-bb136caf47ae",
                        "page4", cancelled)
        yield form, OrderCandidate(NUMBER, date, plate)

    browser.snapshot_orders_before_save = lambda *_: None if variant == "no-baseline" else frozenset()
    browser.open_saved_order_at = open_saved
    if variant in {"matched", "mismatch"}:
        result = save_new_test_order(browser, plan, authorize_save=lambda: True)
        assert result.saved_number == NUMBER
        assert result.save_evidence.response_mileage is None
        assert result.save_evidence.readback_mileage == (7050 if variant == "mismatch" else 7000)
        assert result.save_evidence.mileage_discrepancy is (variant == "mismatch")
    else:
        with pytest.raises(SaveUnconfirmed) as error:
            save_new_test_order(browser, plan, authorize_save=lambda: True)
        assert error.value.saved_number is None
    assert looked_up == ([] if variant == "no-baseline" else [(plan.header.plate, DATE, frozenset())])
    assert page.evaluate("Number(localStorage['Записать']||0)") == 1


@pytest.mark.parametrize("variant", [
    "known_before", "ambiguous", "incomplete", "day_only", "day_only_nearby", "duplicate_number",
])
def test_register_refuses_insufficient_proof_before_opening_a_form(monkeypatch, variant):
    plate = "А123ВС799"
    current = OrderCandidate(NUMBER, DATE.split()[0] if variant == "day_only" else DATE, plate)
    candidates = (current,)
    if variant == "ambiguous":
        candidates += (replace(current, number="26112080018"),)
    elif variant == "day_only_nearby":
        candidates += (replace(current, number="26112080018", date=DATE.split()[0]),)
    elif variant == "duplicate_number":
        candidates += (replace(current, date="20.11.2026 10:00:00"),)
    choices = OrderChoices(candidates, complete=variant != "incomplete")
    monkeypatch.setattr("zakaz.one_c_list.find_orders", lambda *_args, **_kwargs: choices)
    monkeypatch.setattr("zakaz.one_c_list.open_order", lambda *_args, **_kwargs: pytest.fail("Guessed a saved row"))
    browser = SimpleNamespace(_page=lambda: object(), launcher=object(), _background_order_tab=lambda *_: nullcontext())
    baseline = frozenset({NUMBER}) if variant == "known_before" else frozenset()
    with pytest.raises(OneCReadError):
        with _BrowserSession.open_saved_order_at(browser, plate, DATE, baseline, threading.Event()):
            pytest.fail("Opened an unproven order")


def test_readback_does_not_open_a_duplicate_native_number(monkeypatch):
    selected = OrderCandidate(NUMBER, DATE, "А123ВС799")
    browser = SimpleNamespace(launcher=object(), _background_order_tab=lambda *_: nullcontext(SimpleNamespace(frames=[])))

    def duplicate(*_):
        raise NonUniqueOrderNumber("duplicate native number")

    monkeypatch.setattr("zakaz.one_c_list.find_single_order_number", duplicate)
    monkeypatch.setattr("zakaz.one_c_list.open_verified_row", lambda *_: pytest.fail("Opened an ambiguous number"))
    with pytest.raises(NonUniqueOrderNumber):
        _BrowserSession.read_saved_order_fields(browser, selected, object(), threading.Event())


@pytest.mark.parametrize(("already_open", "expected_maintenance", "marks_match"), [
    (True, None, None), (False, None, None), (False, True, True), (False, True, False),
    (False, False, True), (False, False, False),
])
def test_readback_requires_a_new_native_tab(already_open, expected_maintenance, marks_match):
    from zakaz.one_c_fill_maintenance import MAINTENANCE_MARKS, MAINTENANCE_MARKS_MATCH

    tab_id = "openedCell_cmd_ed086bc2-4334-4bbf-9160-bb136caf47ae"
    selected = OrderCandidate(NUMBER, DATE, "А123ВС799")
    page = object()
    frame = Mock()
    fields = {
        "general": {"vehicle": selected.plate, "model": "Лада", "mileage": "7 000", "status": "Открыта"},
        "native_heading": {"tab_id": tab_id},
    }

    def evaluate(script, args=None):
        if script == MAINTENANCE_MARKS_MATCH:
            assert args == ["form5", MAINTENANCE_MARKS, expected_maintenance]
            assert expected_maintenance is not None
            return marks_match
        return fields

    frame.evaluate.side_effect = evaluate
    document = SimpleNamespace(DOCUMENT_READ_SCRIPT="Read the native form", _identity=lambda *_args, **_kwargs: {
        "form_prefix": "form5", "identity_verified": True, "identity_method": "native_active_heading",
        "number": NUMBER, "date": DATE,
    })
    browser = SimpleNamespace(document=document, _page_and_form=lambda: (page, frame, "form5"))
    vehicle = SimpleNamespace(presentation=(selected.plate, ""), model=normalize_vehicle_model("Лада"))
    existing = {frame: {tab_id}} if already_open else {}

    def read():
        return _BrowserSession._vehicle_order_form(browser, page, selected, threading.Event(),
                                                    saved_vehicle=vehicle, previous_tabs=existing,
                                                    expected_maintenance=expected_maintenance)

    if already_open:
        with pytest.raises(OneCReadError, match="повторное открытие"):
            read()
    elif marks_match is False:
        with pytest.raises(OneCReadError, match="не совпали отметки ТО"):
            read()
    else:
        assert read() == SavedReadback(7000, "Открыта")


@BROWSER
def test_unknown_window_is_read_only_and_blocks_click(completed_editor, monkeypatch):  # noqa: F811
    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor

    def interrupted(form, _, filled, pending, proofs):
        filled.append("Тип операции")
        form.step = "выбор транспортного средства"
        page.evaluate("""() => {
            const modal = document.createElement('div'); modal.id = 'modalSurface';
            modal.innerHTML = '<p>Неизвестный вопрос 1С?</p><button>Да</button><button>Нет</button>';
            modal.onclick = () => window.answered = true;
            document.body.append(modal);
        }""")
        form.check()

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_fill_form._fill_fields_into", interrupted)
    result = save_new_test_order(browser, plan, authorize_save=lambda: pytest.fail("Unexpected permit"),
                                 close_when_finished=True)
    assert isinstance(result, FillResult) and result.saved_number is None and not result.tab_closed
    assert result.save_evidence.window_step == "выбор транспортного средства"
    assert "Неизвестный вопрос 1С?" in result.save_evidence.window_text
    assert page.locator("#modalSurface").is_visible() and not page.evaluate("Boolean(window.answered)")
    assert page.evaluate("localStorage.length") == 0


@BROWSER
def test_saved_number_survives_status_reset_after_reopening(completed_editor):  # noqa: F811
    page, browser, plan = completed_editor
    checkpoints = []

    def reopen(order, vehicle, cancelled):
        assert order.number == NUMBER
        assert [number for _, number in checkpoints] == [None, NUMBER, NUMBER]
        # A fresh form can show Open even when the response showed Repair completed.
        return SavedReadback(7000, "Открыта")

    browser.read_saved_order_fields = reopen
    permit = SaveControl(lambda sample: checkpoints.append((sample, None)) or True,
                         lambda sample, number: checkpoints.append((sample, number)) or True)
    with pytest.raises(SaveUnconfirmed) as error:
        save_new_test_order(browser, plan, authorize_save=permit)
    assert error.value.saved_number == NUMBER
    evidence = error.value.evidence
    assert evidence.before_click_status == evidence.response_status == plan.header.status
    assert evidence.readback_status == "Открыта"
    assert evidence.issue == "readback_status_mismatch"
    assert [number for _, number in checkpoints] == [None, NUMBER, NUMBER, NUMBER]
    assert page.evaluate("Number(localStorage['Записать']||0)") == 1


@BROWSER
def test_native_number_is_checkpointed_before_attempting_to_read_response_fields(
        completed_editor, monkeypatch):  # noqa: F811
    _, browser, plan = completed_editor
    checkpoints = []

    def failed_response_read(_form):
        assert [number for _, number in checkpoints] == [None, NUMBER]
        assert checkpoints[-1][0].document_date == DATE
        assert checkpoints[-1][0].response_mileage is None
        raise OneCReadError("Измерение не дочитано")

    monkeypatch.setattr("zakaz.one_c_test_save._form_readback", failed_response_read)
    control = SaveControl(lambda sample: checkpoints.append((sample, None)) or True,
                          lambda sample, number: checkpoints.append((sample, number)) or True)
    with pytest.raises(SaveUnconfirmed) as error:
        save_new_test_order(browser, plan, authorize_save=control)
    assert error.value.saved_number == NUMBER
    assert error.value.evidence.failure_stage == "response_validation"


@BROWSER
@pytest.mark.parametrize(("number", "date", "step", "nested", "recognized"), [
    ("91000000001", "09.12.2026 11:37:01", "выбор транспортного средства", True, True),
    ("91000000002", "09.10.2026 17:39:41", "выбор транспортного средства", False, True),
    ("91000000003", "03.12.2026 17:28:34", "выбор транспортного средства", True, True),
    ("91000000002", "09.10.2026 17:39:41", "ответ на команду записи", False, False),
])
def test_identifies_only_the_open_order_question_during_vehicle_selection(
        completed_editor, monkeypatch, number, date, step, nested, recognized):  # noqa: F811
    from zakaz.one_c_fill_form import _fill_fields

    page, browser, plan = completed_editor

    def interrupted(form, *_):
        form.step = step
        page.evaluate("""([number, date, nested]) => {
            const overlay = document.createElement('div');
            overlay.id = 'modalSurface'; overlay.style.cssText = 'height:100px;width:100px';
            const dialog = document.createElement('section');
            dialog.innerHTML = '<p>Существует незакрытый заказ-наряд Заказ-наряд ' + number
                + ' от ' + date + '<br>открыть его?</p><button>Да</button><button>Нет</button>';
            dialog.onclick = () => window.answered = true;
            document.body.append(overlay);
            (nested ? overlay : document.body).append(dialog);
        }""", [number, date, nested])
        form.check()

    monkeypatch.setattr("zakaz.one_c_test_save._fill_fields", _fill_fields)
    monkeypatch.setattr("zakaz.one_c_fill_form._fill_fields_into", interrupted)
    result = save_new_test_order(browser, plan, authorize_save=lambda: pytest.fail("Unexpected permit"),
                                 close_when_finished=True)
    assert result.saved_number is None and not result.tab_closed
    assert result.save_evidence.open_order_number == (number if recognized else None)
    assert result.save_evidence.issue == "additional_window"
    assert page.locator("#modalSurface").is_visible() and not page.evaluate("Boolean(window.answered)")
    assert page.evaluate("localStorage.length") == 0
