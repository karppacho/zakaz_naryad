"""Choose and verify the seven order fields in 1C's virtualized output dialog."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Generator

from .contract_check_source import ContractSourceError

logger = logging.getLogger(__name__)

_READ_ISSUES = frozenset({
    "grid", "format", "busy", "body", "row", "label", "checkbox", "cell",
    "duplicate", "checked-state", "empty",
})

# Only interact with the field selector in an owned dialog. It is a different
# grid from the list of orders. Never send input to the OS or click by position.
ORDER_COLUMN_STEP = r"""({token, active, action, expected, field}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    if (guard?.token !== token || guard.interrupted || !guard.origin(false)
        || active?.[0] !== 'dialog' || !guard.sameScreen(active)) return false;
    const panel = guard.exportDialog;
    const form = panel?.form;
    const prefix = active[1].split('_')[0] + '_';
    const one = (root, selector) => {
        const nodes = root?.querySelectorAll(selector);
        return nodes?.length === 1 ? nodes[0] : null;
    };
    const visible = el => el?.isConnected && el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && [...el.getClientRects()].some(r => r.width > 0 && r.height > 0);
    const gridId = prefix + 'AvailableColumnsElement';
    const grid = one(form, '[id="' + gridId + '"].grid');
    const read = () => {
        if (!grid || !form.contains(grid) || !visible(grid)) return {reason:'grid'};
        if (panel.format.value !== 'Текстовый документ') return {reason:'format'};
        if (grid.querySelector('[aria-busy="true"]') || grid.closest('[aria-busy="true"]'))
            return {reason:'busy'};
        const body = one(grid, ':scope > .gridContent > .gridBody');
        if (!visible(body)) return {reason:'body'};
        const boxes = [], names = [], marked = [];
        for (const row of body.children) {
            if (!visible(row)) continue;
            if (!row.matches('.gridLine')) return {reason:'row'};
            // 1C may wrap the label (and the icon) in .gridBoxTitle. Bind
            // both to one cell rather than assuming a fixed wrapper depth.
            const cells = row.querySelectorAll('.gridBox');
            const labels = row.querySelectorAll('.gridBoxText');
            const checks = row.querySelectorAll('.checkbox');
            const issue = reason => ({reason, row:names.length + 1,
                cells:cells.length, labels:labels.length, checks:checks.length});
            const cell = cells[0], label = labels[0], box = checks[0];
            if (cells.length !== 1 || !visible(cell) || cell.closest('.gridLine') !== row)
                return issue('cell');
            if (checks.length !== 1 || !visible(box) || !box.matches('.zoomI')
                || box.closest('.gridBoxImg')?.closest('.gridBox') !== cell
                || box.closest('.gridLine') !== row) return issue('checkbox');
            if (labels.length > 1 || (label && (label.closest('.gridBox') !== cell
                || (!visible(label) && getComputedStyle(label).display !== 'contents')
                || label.closest('.gridLine') !== row || label.closest('.gridBoxImg')
                || label.contains(box)))) return issue('label');
            const clean = text => text.replace(/\s+/g,' ').trim().toLowerCase().replace(/ё/g,'е');
            // Use rendered cell text, not textContent, aria labels or a
            // neighbouring cell. A hidden or conflicting caption is not proof.
            const name = clean(cell.innerText);
            if (!name || (label && clean(label.innerText) !== name)) return issue('label');
            if (names.includes(name)) return {reason:'duplicate'};
            const on = box.classList.contains('select');
            if (box.hasAttribute('aria-checked') && box.getAttribute('aria-checked') !== String(on))
                return {reason:'checked-state'};
            names.push(name);
            boxes.push(box);
            if (on) marked.push(name);
        }
        return names.length ? {view:{names,marked}, boxes} : {reason:'empty'};
    };
    const current = read();
    if (action === 'read') return current.view ?? current;
    const same = snapshot => snapshot.view && ['names','marked'].every(
        key => JSON.stringify(snapshot.view[key]) === JSON.stringify(expected[key]));
    if (!same(current)) return false;
    if (action === 'seal') {
        guard.orderFieldsReady = () => guard.exportDialog?.form === form
            && one(form, '[id="' + gridId + '"].grid') === grid && same(read());
        return true;
    }
    const target = snapshot => {
        if (action === 'clear') return one(form, '[id="' + prefix + 'UnckeckAll"].press.pressCommand');
        if (action === 'mark' && !snapshot.view.marked.includes(field))
            return snapshot.boxes[snapshot.view.names.indexOf(field)];
        if (!['back','back_one','next'].includes(action)) return null;
        const bar = one(grid, '[id="vertScroll_' + gridId + '"].scroll.scrollV');
        const tracks = bar?.querySelectorAll(':scope > .scrollBar > .scrollTrack');
        if (tracks?.length !== 2 || bar.closest('.grid') !== grid) return null;
        // There may be no clickable track above the thumb when exactly
        // one row is offscreen. Choose one control BEFORE dispatch, never
        // try another after a press whose outcome is unknown.
        if (action === 'back_one' && tracks[0].getBoundingClientRect().height < 3) {
            const up = one(bar, ':scope > .scrollArrow.scrollArrowBack');
            if (!up || up.matches('.scrollArrowNext') ||
                up.closest('.disabled,[inert],[aria-disabled=true],:disabled,a,label,input,button,select,textarea'))
                return null;
            return up;
        }
        return tracks[action === 'next' ? 1 : 0];
    };
    const el = target(current);
    const arrow = action === 'back_one' && el?.matches('.scrollArrow.scrollArrowBack');
    const mode = arrow ? 'order_column_up' : 'order_column';
    const refusal = reason => ({reason, control:arrow ? 'up' : action});
    if (!el) return refusal('missing');
    if (!visible(el)) return refusal('hidden');
    if (!guard.arm(el, mode)) return refusal('guard');
    try {
        // Check the hit against the already identified control. A stock
        // checkbox can receive a press on its icon, not the outer container.
        const hit = () => {
            const r = el.getBoundingClientRect();
            const node = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
            if (!node || !el.contains(node)) return null;
            if (arrow && node.closest('input,button,select,textarea,a,label,[role="button"],[contenteditable="true"]')
                && node !== el) return null;
            if (action !== 'mark' || node === el) return el;
            if (node.closest('.checkbox') !== el
                || node.closest('input,button,select,textarea,a,label,[role="button"],[contenteditable="true"]'))
                return null;
            return node;
        };
        const control = hit();
        if (!control) return refusal('covered');
        let pressed = false, changedOnPress = false;
        const sent = guard.act(control, 'click', null, mode, () => {
            if (guard.interrupted || !guard.sameScreen(active) || !guard.origin(false)) return false;
            const now = read();
            // guard.act checks before down and again before click. A control
            // that already reacted to down must not receive a second toggle.
            if (pressed && now.view && !same(now)) {
                changedOnPress = true;
                return false;
            }
            if (!same(now) || target(now) !== el || hit() !== control) return false;
            pressed = true;
            return true;
        });
        // The caller must still observe the exact requested transition twice.
        return sent || changedOnPress || refusal(pressed ? 'after-press' : 'before-press');
    } finally { guard.disarm(); }
}"""


def select_order_columns(
    step: Callable, headers: tuple[str, ...], wanted: tuple[str, ...],
) -> Generator[None, None, None]:
    """Visit only the selector's pages, proving coverage before authorizing OK."""
    required = set(wanted)
    if (len(wanted) != 7 or len(required) != 7 or not required.issubset(headers)
            or len(set(headers)) != len(headers) or not all(headers)):
        raise ContractSourceError("Состав колонок заказ-нарядов 1С неоднозначен.")

    def fail(phase, reason, view=None, shape=""):
        names = view["names"] if view else ()
        first = headers.index(names[0]) + 1 if names and names[0] in headers else 0
        # Only known stage names, structural codes and counts may leave the
        # selector. The scheduler intentionally suppresses raw source errors.
        marked = len(view["marked"]) if view else 0
        detail = f"{phase}; {reason}{shape}; начало={first}, видно={len(names)}, отмечено={marked}"
        logger.warning("1C order columns: %s", detail)
        raise ContractSourceError(f"1С не подтвердила выбор колонок заказ-нарядов: {detail}.")

    def observe(phase, ready, *, before=None, target=None):
        # Wait for the native grid to redraw. A timeout is not permission to
        # repeat a click: a delayed second click would undo a selection.
        deadline = time.monotonic() + 4
        previous = None
        reason = "no-view"
        shape = ""
        while time.monotonic() < deadline:
            view = step("read")
            shape = ""
            if view and "names" in view:
                reason = "unstable"
                if view == previous:
                    if ready(view):
                        return view
                    reason = "unchanged"
                previous = view
            else:
                code = view.get("reason") if view else None
                reason = code if isinstance(code, str) and code in _READ_ISSUES else "no-view"
                if reason in ("label", "cell", "checkbox"):
                    shape = "".join(
                        f" {key}={view[key]}" for key in ("row", "cells", "labels", "checks")
                        if type(view.get(key)) is int and 0 <= view[key] <= 999
                    )
                previous = None
            yield
        if before is not None and previous:
            # Diagnose a moved viewport separately from an unacknowledged
            # toggle. Never log the actual labels from the form.
            shape += (f" окно_сдвинуто={int(before['names'] != previous['names'])}"
                      f" цель_видна={int(target in previous['names'])}"
                      f" цель_отмечена={int(target in previous['marked'])}")
        fail(phase, reason, previous, shape)

    def position(view):
        names = tuple(view["names"])
        start = headers.index(names[0]) if names and names[0] in headers else -1
        if start < 0 or headers[start:start + len(names)] != names:
            raise ContractSourceError("Колонки в окне вывода и журнале 1С не совпали.")
        return start, start + len(names)

    def send(action, view, phase, field=None):
        result = step(action, view, field)
        if result is not True:
            detail = ""
            if isinstance(result, dict):
                if result.get("control") in ("back", "back_one", "next", "up", "mark", "clear"):
                    detail += f" control={result['control']}"
                if result.get("reason") in ("missing", "hidden", "guard", "covered", "before-press", "after-press"):
                    detail += f" reason={result['reason']}"
            fail(phase, "control-unavailable", view, detail)

    def move(view, direction):
        start, end = position(view)
        phase = "переход назад" if direction == "back" else "переход вперёд"
        action = "back_one" if direction == "back" and start == 1 else direction
        send(action, view, phase)
        yield
        other = yield from observe(phase, lambda v: v["names"] != view["names"])
        left, right = position(other)
        if not (left < start <= right if direction == "back" else left <= end < right):
            raise ContractSourceError("Пропущена часть списка колонок заказ-нарядов.")
        return other

    view = yield from observe("чтение списка", bool)
    while position(view)[0]:
        view = yield from move(view, "back")
    send("clear", view, "снятие отметок")
    yield
    view = yield from observe("снятие отметок", lambda v: not v["marked"] and position(v)[0] == 0)
    confirmed = set()
    while True:
        start, end = position(view)
        if set(view["marked"]) != confirmed.intersection(view["names"]):
            raise ContractSourceError("Выбранные колонки заказ-нарядов изменились.")
        name = next((n for n in view["names"] if n in required and n not in confirmed), None)
        if name is not None:
            phase = f"отметка поля {headers.index(name) + 1}"
            send("mark", view, phase, name)
            yield
            expected = confirmed | {name}

            def acknowledged(after):
                # The virtual grid can scroll its last row into view on
                # selection. The target must still be visible and checked;
                # every other visible check must come from this same pass.
                left, right = position(after)
                same_window = (left, right) == (start, end)
                scrolled = name == headers[end - 1] and (left, right) == (start + 1, end + 1)
                return ((same_window or scrolled) and name in after["names"]
                        and set(after["marked"]) == expected.intersection(after["names"]))

            view = yield from observe(phase, acknowledged, before=view, target=name)
            confirmed = expected
            continue
        if end == len(headers):
            break
        view = yield from move(view, "next")

    if confirmed != required:
        raise ContractSourceError("Не все колонки заказ-нарядов подтверждены.")
    # A virtualized grid can silently lose selections when a page changes.
    # Re-check all fields, including those no longer mounted, before submit.
    while True:
        if set(view["marked"]) != required.intersection(view["names"]):
            raise ContractSourceError("Выбранные колонки заказ-нарядов изменились.")
        if not position(view)[0]:
            break
        view = yield from move(view, "back")
    send("seal", view, "проверка перед ОК")
    logger.info("1C order columns: verified=%d selected=%d", len(headers), len(required))
