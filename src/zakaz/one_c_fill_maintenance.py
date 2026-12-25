"""Select the two maintenance marks in the new order's native repair-type picker."""

import re
import time

from zakaz.one_c_worker import OneCReadError

MAINTENANCE_MARKS = ("ТО", "Техническое Обслуживание")

# Use the same check while sealing the native click and when reading the saved card.
MAINTENANCE_MARKS_MATCH = """([prefix, marks, expected]) => {
    const roots = document.querySelectorAll('[id="' + prefix + '_container"]');
    if (roots.length !== 1) return false;
    const fields = roots[0].querySelectorAll('[id="' + prefix + '_ТипыРемонтов"]');
    if (fields.length !== 1) return false;
    const names = [...fields[0].querySelectorAll('.chipsItem')].map(e =>
        e.querySelector('.chipsTitle')?.textContent.trim() === e.title.trim() ? e.title.trim() : null);
    return names.every(Boolean) && names.length === new Set(names).size &&
        marks.every(name => names.includes(name) === expected);
}"""


def maintenance_marks_match(frame, prefix: str, expected: bool) -> bool:
    return frame.evaluate(MAINTENANCE_MARKS_MATCH, [prefix, MAINTENANCE_MARKS, expected])


def _chips(form):
    chips = form.frame.locator(f'[id="{form.prefix}_ТипыРемонтов"] .chipsItem[title]')
    return set(chips.evaluate_all("""els => els.filter(e => e.querySelector('.chipsTitle')?.textContent.trim()
        === e.title.trim()).map(e => e.title.trim())"""))


def select_maintenance(form) -> bool:
    from playwright.sync_api import TimeoutError as BrowserTimeout

    form.check()
    before = _chips(form)
    required = set(MAINTENANCE_MARKS)
    if required <= before:
        return True
    scope = form.frame.locator(f'[id="{form.page_id}"]:visible')
    clouds = scope.locator('.cloud[id$="win"]:visible')
    trigger = scope.locator(f'[id="{form.prefix}_ТипыРемонтов_CB"]:visible')
    if clouds.count() or trigger.count() != 1 or form.field("ТипыРемонтов").count() != 1:
        return False
    trigger.click(timeout=3500)
    picker = clouds.filter(has=form.frame.locator('.toplineBoxTitle[title="Типы ремонта"]:visible'))
    try:
        picker.wait_for(state="visible", timeout=3500)
    except BrowserTimeout:
        return False
    if clouds.count() != 1 or picker.count() != 1:
        return False
    window = scope.locator(f'[id="{picker.get_attribute("id")}"]:visible').and_(picker)
    opened = window.element_handle(timeout=2500)
    try:
        form.check(allow_picker=True)
        grid = window.locator('[id$="_СписокВыбранных"].grid:visible')
        if grid.count() != 1:
            return False
        prefix = re.fullmatch(r"(form\d+)_СписокВыбранных", grid.get_attribute("id") or "")
        if not prefix:
            return False
        head = grid.locator(".gridHead:not(.gridFoot) .gridLine")
        if any([text.strip() for text in head.locator(f'.gridBox[colindex="{i}"]').all_inner_texts()] != [name]
               for i, name in enumerate(("Выбран", "Тип ремонта"))):
            return False
        body = grid.locator(":scope > .gridContent > .gridBody:visible")
        if body.count() != 1:
            return False
        body.press("Control+End", timeout=3000)
        def marked_names():
            return set(body.locator(':scope > .gridLine:visible').evaluate_all("""rows => rows
                .filter(r => r.querySelector('.gridBox[colindex="0"] .checkbox.select'))
                .map(r => r.querySelector('.gridBox[colindex="1"]')?.innerText.trim())"""))

        boxes = []
        for name in MAINTENANCE_MARKS:
            cell = form.frame.locator('.gridBox[colindex="1"]', has_text=re.compile(rf"^\s*{re.escape(name)}\s*$"))
            row = body.locator(":scope > .gridLine:visible").filter(has=cell)
            box = row.locator(':scope > .gridBox[colindex="0"] .checkbox:visible')
            box.first.wait_for(state="visible", timeout=2500)
            if box.count() != 1:
                return False
            boxes.append(box)
        already_marked = marked_names()
        for box in boxes:
            form.check(allow_picker=True)
            if box.count() != 1:
                return False
            if not box.evaluate("e => e.classList.contains('select')"):
                box.click(timeout=2500)
                box.and_(form.frame.locator(".select")).wait_for(state="visible", timeout=2000)
        form.check(allow_picker=True)
        if not (already_marked | required) <= marked_names():
            return False
        choose = window.locator(f'a[id="{prefix[1]}_ФормаВыбрать"]:visible')
        if choose.count() != 1 or choose.inner_text().strip() != "Выбрать":
            return False
        form.check(allow_picker=True)
        choose.click(timeout=3500)
        window.wait_for(state="hidden", timeout=4000)
        until = time.monotonic() + 2
        while time.monotonic() < until:
            form.check()
            if before | required <= _chips(form):
                return True
            form.page.wait_for_timeout(100)
        return False
    except BrowserTimeout:
        return False
    finally:
        try:
            if window.count() == 1 and window.evaluate("(now, opened) => now === opened", opened):
                # Cancellation still permits dismissing this exact form's picker.
                form._check_identity(allow_picker=True)
                close = opened.query_selector_all('[id$="headerTopLine_cmd_CloseButton"][title="Закрыть"]:visible')
                if len(close) != 1:
                    raise OneCReadError("Закройте окно выбора типов ремонта в новой форме.")
                close[0].click(timeout=3000)
                window.wait_for(state="hidden", timeout=3000)
        finally:
            opened.dispose()
