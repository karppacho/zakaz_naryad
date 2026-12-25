"""Exercise the native repair-type picker on an isolated order form in Chrome."""

from threading import Event

import pytest
from test_one_c_list import chromium  # noqa: F401

from zakaz.one_c_fill_form import _NewForm
from zakaz.one_c_fill_maintenance import maintenance_marks_match, select_maintenance
from zakaz.one_c_worker import OneCReadError


@pytest.fixture
def form(request):
    browser, _ = request.getfixturevalue("chromium")
    with browser.new_context() as context:
        page = context.new_page()
        page.set_content("""<!doctype html><meta charset=utf-8>
        <style>.gridBox,.checkbox {display:inline-block;min-width:12px;min-height:14px}.gridBody{min-height:16px}</style>
        <button class="openedItem select" id="openedCell_cmd_new" title="Заказ-наряд (создание)">Заказ</button>
        <main id=page5><h1 id=VW_page5headerTopLine_title class=toplineBoxTitle
        title="Заказ-наряд (создание) *">Заказ</h1><div id=form6_container>
        <label id=form6_ТипыРемонтов><input id=form6_ТипыРемонтов_i0>
        <i class=chips></i></label><button id=form6_ТипыРемонтов_CB>…</button>
        <button onclick="writes++">Записать</button></div></main>
        <script>
        window.writes=0;window.applies=0;window.closes=0;window.toggled=[];
        window.options=['Другая работа','ТО','Техническое Обслуживание'];
        window.original=['Другая работа','ТО'];
        function showChips(names){document.querySelector('.chips').replaceChildren(...names.map(s=>{
          const el=document.createElement('span');el.className='chipsItem';el.title=s;
          el.innerHTML='<span class="chipsTitle"></span>';el.firstChild.textContent=s;return el;
        }))}
        showChips(original);
        form6_ТипыРемонтов_CB.onclick=()=>{
          const dialog=document.createElement('div');dialog.className='cloud';dialog.id='VW_page5ps0win';
          dialog.innerHTML='<div class="toplineBoxTitle" title="Типы ремонта">Типы ремонта</div>'+
            '<div class="grid" id="form8_СписокВыбранных"><div class="gridContent"><div class="gridHead">'+
            '<div class="gridLine"><div class="gridBox" colindex=0>Выбран</div><div class="gridBox" colindex=1>Тип ремонта</div></div>'+
            '</div><div class="gridBody" tabindex=0></div></div></div>'+
            '<a id="form8_ФормаВыбрать">Выбрать</a><a id="xheaderTopLine_cmd_CloseButton" title="Закрыть">×</a>';
          page5.append(dialog); const body=dialog.querySelector('.gridBody');
          body.onkeydown=e=>{if(e.key==='End'&&e.ctrlKey&&!body.children.length){
            for (const name of options){
              const row=document.createElement('div');row.className='gridLine';
              row.innerHTML='<div class="gridBox" colindex=0><span class="checkbox" check=true></span></div>'+
                '<div class="gridBox" colindex=1></div>';row.lastChild.textContent=name;body.append(row);
              const box=row.querySelector('.checkbox');box.classList.toggle('select',original.includes(name));
              box.onclick=()=>{toggled.push(name);if(window.exclusive)body.querySelectorAll('.checkbox.select').forEach(x=>x.classList.remove('select'));box.classList.toggle('select')};
            }
          }};
          form8_ФормаВыбрать.onclick=()=>{applies++;showChips([...body.querySelectorAll('.checkbox.select')].map(x=>x.parentElement.nextSibling.textContent));dialog.remove()};
          xheaderTopLine_cmd_CloseButton.onclick=()=>{closes++;dialog.remove()};
        };
        </script>""")

        yield _NewForm(page, page, "form6", "openedCell_cmd_new", "page5", Event())


def test_adds_both_marks_to_blank_repair_field_once(form):
    form.page.evaluate("original = []; showChips(original)")
    assert select_maintenance(form)
    assert select_maintenance(form)
    assert form.page.locator(".chipsTitle").all_text_contents() == ["ТО", "Техническое Обслуживание"]
    assert form.page.evaluate("[toggled,applies,closes,writes]") == [["ТО", "Техническое Обслуживание"], 1, 0, 0]


def test_adds_missing_mark_and_retains_other_selected_types(form):
    assert select_maintenance(form)
    assert form.page.evaluate("[toggled,applies,closes,writes]") == [["Техническое Обслуживание"], 1, 0, 0]
    assert form.page.locator(".chipsTitle").all_text_contents() == ["Другая работа", "ТО", "Техническое Обслуживание"]
    assert select_maintenance(form)
    assert form.page.evaluate("applies") == 1


@pytest.mark.parametrize(("marks", "expected", "matches"), [
    (["Другая работа"], False, True),
    (["ТО"], False, False),
    (["Техническое Обслуживание"], False, False),
    (["ТО"], True, False),
    (["Другая работа", "ТО", "Техническое Обслуживание"], True, True),
    (["ТО", "ТО", "Техническое Обслуживание"], True, False),
])
def test_checks_both_maintenance_marks_and_allows_other_repair_types(form, marks, expected, matches):
    form.page.evaluate("marks => showChips(marks)", marks)
    assert maintenance_marks_match(form.frame, form.prefix, expected) is matches


@pytest.mark.parametrize("change", [
    "options.push('ТО')", "options.pop()", "window.exclusive=true",
])
def test_unconfirmed_picker_closes_without_applying(form, change):
    form.page.evaluate(change)
    assert not select_maintenance(form)
    assert form.page.evaluate("[applies,closes,writes]") == [0, 1, 0]
    assert form.page.locator(".chipsTitle").all_text_contents() == ["Другая работа", "ТО"]


@pytest.mark.parametrize("replacement", ["none", "another-form", "another-picker"])
def test_cancel_discards_only_its_open_picker(form, monkeypatch, replacement):
    check = form.check

    def cancel_after_toggle(*, allow_picker=False):
        if allow_picker and form.page.evaluate("toggled.length > 0"):
            form.cancelled.set()
            if replacement == "another-form":
                form.page.locator("#openedCell_cmd_new").evaluate("el => el.classList.remove('select')")
            elif replacement == "another-picker":
                form.page.evaluate("""() => {
                    const original = document.querySelector('.cloud');
                    const next = original.cloneNode(true);
                    next.querySelector('[title="Закрыть"]').onclick = () => closes++;
                    original.replaceWith(next);
                }""")
        check(allow_picker=allow_picker)

    monkeypatch.setattr(form, "check", cancel_after_toggle)
    with pytest.raises(OneCReadError):
        select_maintenance(form)
    assert form.cancelled.is_set()
    assert form.page.evaluate("[applies,closes,writes]") == [0, int(replacement == "none"), 0]
    assert form.page.locator(".cloud:visible").count() == int(replacement != "none")
    assert form.page.locator(".chipsTitle").all_text_contents() == ["Другая работа", "ТО"]
