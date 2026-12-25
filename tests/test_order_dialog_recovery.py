"""Verify that late or changing browser dialogs cannot trigger an unintended click."""

import os

import pytest
from test_one_c_fill_form import editor  # noqa: F401
from test_one_c_list import chromium, order_list  # noqa: F401

from zakaz.one_c_fill_form import _VEHICLE_SELECTION_STEP, _additional_window, _NewForm
from zakaz.one_c_open_order import _open_old_card
from zakaz.one_c_worker import OneCReadError

pytestmark = pytest.mark.skipif(
    os.environ.get("ZAKAZ_RUN_BROWSER_CHECK") != "1", reason="Opt-in real Chromium integration",
)

_QUESTION = (
    "Существует незакрытый заказ-наряд Заказ-наряд 26112680001 от "
    "26.11.2026 10:20:51 открыть его?"
)


@pytest.mark.parametrize(
    "case", ["cancelled", "duplicate_question", "changed_question", "duplicate_on_click",
             "other_order_on_click", "other_question_on_click", "punctuated_order_on_click",
             "tab_changed_on_click", "foreign_dialog_buttons", "replaced_question", "replaced_backdrop",
             "copy_inside_on_click", "outer_controls", "replaced_draft_tab", "extra_nested_control",
             "foreign_native_title", "foreign_native_dialog", "foreign_unlabelled_native_dialog",
             "replaced_draft_page", "replaced_draft_root", "replaced_draft_root_on_press",
             "extra_input_action", "nested_target_replaced_on_press", "nested_target_ignores_pointer_on_press",
             "panel_replaced_on_press"],
)
def test_stops_before_answering_unverified_dialog(editor, caplog, case):  # noqa: F811
    page, browser = editor
    draft = _NewForm.open(browser)
    if case == "cancelled":
        page.expose_function("cancelDraft", draft.cancelled.set)
    page.evaluate("""([text, testCase]) => {
        window.dialogClicks = 0;
        window.dialogPresses = 0;
        window.dialogMouseDown = 0;
        window.dialogMouseUp = 0;
        const modal = document.createElement('div');
        modal.id = 'modalSurface';
        modal.style.minHeight = '1px';
        const panel = document.createElement('section');
        panel.setAttribute('role', 'alertdialog');
        if (testCase === 'outer_controls') {
            panel.removeAttribute('role');
            panel.style.cssText = 'position:fixed;top:50px;left:100px;border:1px solid';
        }
        panel.innerHTML = '<div id="orderQuestion"></div><footer></footer>';
        panel.querySelector('#orderQuestion').textContent = text;
        document.body.append(modal, panel);
    }""", [_QUESTION, case])
    window = _additional_window(draft.frame, _VEHICLE_SELECTION_STEP, draft_identity=(draft.page_id, draft.prefix))
    assert (window.shown, window.open_order_number, window.open_order_date) == (
        _QUESTION, "26112680001", "26.11.2026 10:20:51",
    )
    page.evaluate("""testCase => {
        const prompt = document.getElementById('orderQuestion');
        const panel = prompt.parentElement;
        const footer = panel.querySelector('footer');
        const addControls = () => {
            footer.innerHTML = '<button>Да</button><button>Нет</button>';
            footer.onclick = () => window.dialogClicks++;
            footer.addEventListener('pointerdown', () => window.dialogPresses++);
            footer.addEventListener('mousedown', () => window.dialogMouseDown++);
            footer.addEventListener('mouseup', () => window.dialogMouseUp++);
            if (testCase === 'outer_controls') {
                const wrapper = document.createElement('div');
                wrapper.style.cssText = 'position:fixed;top:150px;left:100px;border:1px solid';
                wrapper.append(panel, footer);
                document.body.append(wrapper);
            }
            if (testCase === 'replaced_question') prompt.replaceWith(prompt.cloneNode(true));
            if (testCase === 'replaced_backdrop') {
                const modal = document.getElementById('modalSurface');
                modal.replaceWith(modal.cloneNode(true));
            }
            if (testCase === 'replaced_draft_tab') {
                const tab = document.querySelector('.openedItem.select');
                tab.replaceWith(tab.cloneNode(true));
            }
            if (testCase === 'replaced_draft_page' || testCase === 'replaced_draft_root') {
                const original = document.getElementById(testCase === 'replaced_draft_page' ? 'page4' : 'form5_container');
                original.replaceWith(original.cloneNode(true));
            }
            if (testCase === 'replaced_draft_root_on_press') {
                footer.onpointerdown = () => {
                    const original = document.getElementById('form5_container');
                    original.replaceWith(original.cloneNode(true));
                };
            }
            if (testCase === 'panel_replaced_on_press') {
                footer.onpointerdown = () => {
                    const foreign = panel.cloneNode(true);
                    window.foreignEvents = [];
                    for (const type of ['pointerup', 'mouseup', 'click']) {
                        foreign.addEventListener(type, () => window.foreignEvents.push(type));
                    }
                    panel.replaceWith(foreign);
                };
            }
            if (testCase === 'extra_nested_control') {
                const yes = footer.firstElementChild;
                const shell = document.createElement('div');
                shell.className = 'press pressButton';
                yes.replaceWith(shell);
                shell.append(yes, yes.cloneNode(true));
            }
            if (testCase === 'extra_input_action') {
                footer.insertAdjacentHTML('beforeend', '<input type="button" value="Закрыть программу">');
            }
            if (testCase.startsWith('nested_target_')) {
                const yes = footer.firstElementChild;
                const shell = document.createElement('div');
                shell.className = 'press pressButton';
                yes.replaceWith(shell);
                shell.append(yes);
                shell.onpointerdown = () => {
                    if (testCase === 'nested_target_replaced_on_press') {
                        yes.replaceWith(yes.cloneNode(true));
                    } else {
                        yes.style.pointerEvents = 'none';
                    }
                    window.nestedGestureChanged = true;
                };
            }
            if (testCase === 'foreign_native_title') {
                panel.insertAdjacentHTML('afterbegin',
                    '<header class="frameTopline"><div class="toplineBox">Закрыть программу?</div></header>');
            }
            if (['foreign_native_dialog', 'foreign_unlabelled_native_dialog'].includes(testCase)) {
                document.body.insertAdjacentHTML('beforeend', '<section class="cloud panelsBorder">'
                    + '<p>Закрыть программу?</p><button>Да</button><button>Нет</button></section>');
                if (testCase === 'foreign_unlabelled_native_dialog') {
                    const foreign = document.body.lastElementChild;
                    foreign.removeAttribute('class');
                    foreign.style.cssText = 'position:fixed;top:200px;left:100px;border:1px solid';
                }
            }
            if (testCase === 'copy_inside_on_click') {
                footer.onpointerdown = () => panel.prepend(prompt.cloneNode(true));
            }
            if (testCase === 'changed_question') {
                footer.onpointerdown = () => {
                    prompt.textContent = prompt.textContent.replace('26112680001', '26112680002');
                };
            }
            if (['duplicate_on_click', 'other_order_on_click', 'other_question_on_click',
                 'punctuated_order_on_click'].includes(testCase)) {
                const modal = document.getElementById('modalSurface');
                modal.append(panel);
                footer.onpointerdown = () => {
                    const duplicate = document.createElement('section');
                    duplicate.id = 'lateDuplicate';
                    if (testCase === 'other_question_on_click') {
                        duplicate.setAttribute('role', 'alertdialog');
                        duplicate.innerHTML = '<p>Закрыть программу?</p><button>Да</button><button>Нет</button>';
                    } else {
                        let text = testCase === 'duplicate_on_click'
                            ? prompt.textContent : prompt.textContent.replace('26112680001', '26112680002');
                        if (testCase === 'punctuated_order_on_click') text = text.replace(' открыть', '. Открыть');
                        duplicate.append(text);
                    }
                    modal.append(duplicate);
                };
            }
            if (testCase === 'tab_changed_on_click') {
                footer.onpointerdown = () => {
                    document.querySelector('.openedItem.select').classList.remove('select');
                    addOrderTab('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', 'Чужая вкладка').classList.add('select');
                };
            }
        };
        if (testCase === 'duplicate_question') {
            const duplicate = panel.cloneNode(true);
            duplicate.firstElementChild.id = 'duplicateQuestion';
            document.body.append(duplicate);
        }
        if (testCase === 'foreign_dialog_buttons') {
            const otherDialog = document.createElement('section');
            otherDialog.setAttribute('role', 'alertdialog');
            otherDialog.append(footer);
            document.getElementById('modalSurface').append(panel, otherDialog);
        }
        if (testCase === 'cancelled') {
            setTimeout(() => window.cancelDraft(), 150);
            setTimeout(addControls, 450);
        } else {
            addControls();
        }
    }""", case)
    expected_error = "отменено" if case == "cancelled" else "дополнительное окно"
    with caplog.at_level("INFO", logger="zakaz.one_c_open_order"), pytest.raises(OneCReadError, match=expected_error):
        _open_old_card(draft, window, ("А123ВС799", ""))
    if case == "replaced_draft_tab":
        assert "reason=draft_tab_changed" in caplog.text
    if case in {"replaced_draft_page", "replaced_draft_root"}:
        assert "reason=draft_form_changed" in caplog.text
    if case == "extra_input_action":
        assert ("reason=answer_buttons_unverified, panels=1, controls=3, native_controls=0, "
                "roots=3, enabled=3, headers=0") in caplog.text
    if case.startswith("nested_target_"):
        assert page.evaluate("window.nestedGestureChanged")
        assert page.evaluate("window.dialogMouseDown") == 0
        assert page.evaluate("window.dialogMouseUp") == 0
    if case == "panel_replaced_on_press":
        assert page.evaluate("window.foreignEvents") == []
    assert "26112680001" not in caplog.text
    page.get_by_role("button", name="Да", exact=True).first.wait_for(state="visible")
    if case == "changed_question":
        assert "26112680002" in page.locator("#orderQuestion").inner_text()
    if case in {"duplicate_on_click", "other_order_on_click", "other_question_on_click", "punctuated_order_on_click"}:
        assert page.locator("#lateDuplicate").is_visible()
    assert page.evaluate("window.dialogClicks") == 0
    if case in {"duplicate_question", "outer_controls", "replaced_question", "replaced_backdrop",
                "replaced_draft_tab", "extra_nested_control", "foreign_native_title", "foreign_native_dialog",
                "replaced_draft_page", "replaced_draft_root", "foreign_unlabelled_native_dialog",
                "extra_input_action"}:
        assert page.evaluate("window.dialogPresses") == 0
    assert page.locator("#modalSurface").is_visible()
    assert (page.locator(".openedItem.select").get_attribute("id") == draft.tab_id) == (case != "tab_changed_on_click")


@pytest.mark.parametrize("case", ["two_panels", "shared_wrapper", "different_number", "different_date", "only_measurement"])
def test_vehicle_dialog_requires_one_active_question_in_one_panel(editor, caplog, case):  # noqa: F811
    page, browser = editor
    draft = _NewForm.open(browser)
    page.evaluate("""([testCase, text]) => {
        const modal = document.createElement('div');
        modal.id = 'modalSurface';
        modal.style.minHeight = '1px';
        const panel = document.createElement('section');
        panel.setAttribute('role', 'alertdialog');
        panel.innerHTML = '<p></p><button>Да</button><button>Нет</button>';
        const question = panel.firstElementChild;
        question.textContent = text;
        document.body.append(modal, panel);
        if (testCase === 'two_panels') document.body.append(panel.cloneNode(true));
        if (testCase === 'shared_wrapper') {
            const first = document.createElement('section');
            const second = document.createElement('section');
            first.append(question.cloneNode(true));
            second.append(...panel.childNodes);
            panel.append(first, second);
        }
        if (testCase === 'only_measurement') panel.id = 'measurementDiv';
        if (testCase.startsWith('different_')) {
            const other = question.cloneNode(true);
            other.textContent = testCase === 'different_number'
                ? text.replace('26112680001', '26112680002') : text.replace('10:20:51', '10:20:52');
            panel.prepend(other);
        }
    }""", [case, _QUESTION])
    with caplog.at_level("INFO", logger="zakaz.one_c_fill_form"):
        window = _additional_window(draft.frame, _VEHICLE_SELECTION_STEP)
    assert window.open_order_number is None
    assert "2611268000" not in caplog.text
    assert ("no_matching_question" if case == "only_measurement" else "ambiguous_question") in caplog.text


@pytest.mark.parametrize("reason", ["no_matching_question", "backdrop_changed"])
def test_unrecognized_vehicle_dialog_logs_only_structural_reason(editor, caplog, reason):  # noqa: F811
    page, browser = editor
    draft = _NewForm.open(browser)
    page.evaluate("""([reason, question]) => {
        const modal = document.createElement('div');
        modal.id = 'modalSurface';
        modal.style.minHeight = '1px';
        const panel = document.createElement('section');
        panel.setAttribute('role', 'alertdialog');
        panel.textContent = 'Прочее окно — ЧАСТНЫЙ РЕКВИЗИТ';
        document.body.append(modal, panel);
        if (reason === 'backdrop_changed') {
            setTimeout(() => {
                modal.replaceWith(modal.cloneNode());
                panel.textContent = question;
            }, 250);
        }
    }""", [reason, _QUESTION])
    with caplog.at_level("INFO", logger="zakaz.one_c_fill_form"):
        window = _additional_window(draft.frame, _VEHICLE_SELECTION_STEP)
    assert (window.shown, window.open_order_number) == ("", None)
    assert f"1C vehicle selection dialog not identified (reason={reason})" in caplog.text
    assert "ЧАСТНЫЙ РЕКВИЗИТ" not in caplog.text
    assert "26112680001" not in caplog.text
