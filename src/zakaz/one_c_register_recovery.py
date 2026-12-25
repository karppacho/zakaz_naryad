"""One bounded retry from a stale native order list, never an exception to the filter check."""

from __future__ import annotations

import time
from contextlib import suppress

from zakaz.one_c_list import _SEARCH, _check_cancelled, _list_field, _scan
from zakaz.one_c_worker import OneCReadError

# The old 1C list cannot prove who removed its hidden Today filter. Only replace
# a positively identified idle list, never a document, browser tab or dialog.
# Bind every step to the original frame and abort on user interaction.
_REOPEN = r"""(field, attempt) => {
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(r => r.width && r.height);
    const all = (selector, root=document) => [...root.querySelectorAll(selector)];
    const shown = (selector, root=document) => all(selector, root).filter(visible);
    const one = nodes => nodes.length === 1 ? nodes[0] : null;
    const clean = value => (value || '').replace(/\s+/g,' ').trim();
    const main = one(shown('#mainSurface')), bar = one(all('#openedCell_cont'));
    const form = field.closest('[id^="page"]'), prefix = /^(form\d+)_/.exec(field.id)?.[1];
    if (!prefix || !/^page\d+$/.test(form?.id) || !main?.contains(form) || !main.contains(bar)) return null;
    const orders = label => ['Заказ-наряд','Заказ-наряды'].includes(label);
    const search = 'input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]';
    const tabs = () => all('.openedItem', bar);
    const selected = () => one(shown('.openedItem.select'));
    const label = tab => clean(one(all(':scope > .openedItemTitle', tab))?.textContent);
    const isOrder = tab => tab?.matches('.openedItem.dots') && orders(label(tab)) &&
        /^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(tab.id) &&
        [tab.title, tab.getAttribute('aria-label')].map(clean).every(v => !v || v === label(tab));
    const heading = () => one(shown('.toplineBoxTitle'));
    const titled = (node, name) => !!node && clean(node.title || node.innerText) === name &&
        (!clean(node.innerText) || clean(node.innerText) === name);
    const active = selected();
    if (!isOrder(active) || !bar.contains(active) || !form.contains(heading()) ||
        !titled(heading(), label(active)) || one(shown(search)) !== field || field.value ||
        field[Symbol.for('zakaz.orderFilterRefresh')]?.attempt === attempt) return null;
    const original = tabs(), other = original.filter(tab => tab !== active);
    const allowed = tab => tab.matches('#openedCell_cmd_HOME.openedItem.openedHome') ||
        (['Автомобили','Номенклатура'].includes(label(tab)) &&
            [tab.title, tab.getAttribute('aria-label')].map(clean).every(v => !v || v === label(tab)));
    if (new Set(original.map(tab => tab.id)).size !== original.length ||
        other.some(tab => !allowed(tab)))
        return null;
    const chip = one(all('[id="'+prefix+'_СписокСостояниеПросмотра"] .trainItem'));
    const grid = one(shown('[id="'+prefix+'_Список"].grid'));
    const previous = field[Symbol.for('zakaz.orderFilterRefresh')];
    const cleared = field[Symbol.for('zakaz.registerCleared')];
    const matches = proof => proof?.chip === chip && proof.grid === grid && proof.page === form;
    // Ownership permits discarding this view, never exporting from it.
    if (!(matches(previous) && previous.attempt && previous.changed) &&
        !(matches(cleared) && cleared.attempt === attempt)) return null;
    if (!form.contains(grid) || !form.contains(chip) || visible(chip) || clean(chip.textContent) !== 'Сегодня' ||
        grid.closest('[aria-busy="true"]') || shown('[aria-busy="true"],.grid input,.grid textarea,' +
        '[contenteditable="true"],.checkbox.select[id*="Использование"]', form).length) return null;
    const crosses = all(':scope > .ico.iHoverRound.openedClose', active);
    const header = one(all('[id="VW_'+form.id+'headerTopLine_cmd_CloseButton"]', form));
    if (crosses.length > 1) return null;
    const close = visible(crosses[0]) ? crosses[0] : header;
    const exact = (selector, text) => shown(selector, main).filter(el => clean(el.innerText) === text);
    const section = () => one(exact('#themesCellLimiter .themeBox .themeBoxName', 'Автосервис'));
    if (!visible(close) || clean(close.title) !== 'Закрыть' || !section()) return null;

    let interrupted = false, target, targetField;
    const events = ['pointerdown','keydown','input','change','wheel','visibilitychange'];
    const notice = e => { if (e.isTrusted) interrupted = true; };
    const safe = () => !interrupted && main.isConnected && bar === one(all('#openedCell_cont')) &&
        !main.querySelector('.dirty,.modified,[aria-invalid="true"]') &&
        !shown('#modalSurface,#authWindow,#editDropDown,[aria-modal="true"],[role="dialog"],' +
            'input[type="password"],input[id$="_Номер_i0"],input[id$="_ТС1_i0"],textarea[id$="_TextDocument"]').length &&
        !document.activeElement?.closest('input:not([type="button"]):not([readonly]),textarea,select,' +
            '[contenteditable="true"],[role="textbox"]') && other.every(t => bar.contains(t) && allowed(t));
    const click = node => {
        if (!visible(node) || node.closest('form,a[href],label,:disabled,[aria-disabled="true"],.disabled,' +
            '[inert],[aria-hidden="true"],[contenteditable="true"]')) return 'blocked';
        const r = node.getBoundingClientRect();
        if (!node.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2))) return 'blocked';
        node.click();
        return 'done';
    };
    if (!safe()) return null;
    for (const event of events) document.addEventListener(event, notice, true);
    let origin;
    const step = phase => {
        if (!safe()) return 'blocked';
        if (phase === 'close') {
            if (selected() !== active || !isOrder(active) || !form.contains(field) || field.value ||
                tabs().length !== original.length || one(shown(search)) !== field ||
                !form.contains(grid) || !form.contains(heading()) || !section() ||
                !(active.contains(close) || form.contains(close)) || clean(close.title) !== 'Закрыть' ||
                !titled(heading(),label(active)) || !form.contains(chip) || visible(chip) ||
                clean(chip.textContent) !== 'Сегодня' || !field.isConnected ||
                one(all('[id="'+prefix+'_СписокСостояниеПросмотра"] .trainItem')) !== chip) return 'blocked';
            return click(close);
        }
        if (active.isConnected || form.isConnected || field.isConnected) return phase === 'section' ? 'wait' : 'blocked';
        const current = selected();
        if (phase === 'list') {
            const added = tabs().filter(t => !other.includes(t));
            if (!added.length || !current || current === origin) return 'wait';
            if (one(added) !== current || !isOrder(current) || original.some(t => t.id === current.id))
                return 'blocked';
            const fresh = one(shown(search));
            if (!fresh || !titled(heading(), label(current))) return 'wait';
            const owner = fresh.closest('[id^="page"]');
            if (fresh === field || fresh.value || !main.contains(owner) || !owner.contains(heading())) return 'blocked';
            target ??= current;
            targetField ??= fresh;
            if (current !== target || fresh !== targetField) return 'blocked';
            return fresh.id;
        }
        if (!current) return 'wait';
        if (tabs().length !== other.length || (origin && current !== origin)) return 'blocked';
        const home = current.matches('#openedCell_cmd_HOME.openedItem.openedHome');
        if (home ? shown('.toplineBoxTitle').length && !titled(heading(),'Начальная страница') :
            !other.includes(current) || !['Автомобили','Номенклатура'].includes(label(current)) ||
            !titled(heading(),label(current))) return 'blocked';
        origin = current;
        if (phase === 'section') return click(section());
        const commands = exact('.functionItem > .functionItemBox', 'Заказ-наряд');
        return commands.length ? click(one(commands)) : 'wait';
    };
    const same = f => targetField === f && target === selected() && isOrder(target) &&
        one(shown(search)) === f && !f.value && titled(heading(),label(target));
    return {step, same, owns: f => safe() && same(f),
        dispose: () => { for (const event of events) document.removeEventListener(event, notice, true); }};
}"""


def reopen_order_list(page, field, launcher, cancelled, attempt, next_attempt):
    """Return a new idle field; never accept an old search, or retry a click."""
    from playwright.sync_api import Error as BrowserError

    detail = "Не удалось безопасно переоткрыть список заказ-нарядов: скрытый отбор."
    guard = None
    try:
        _check_cancelled(cancelled)
        launcher.collect_report(page)
        old = field.element_handle(timeout=3500)
        try:
            frame = old.owner_frame()
            if frame is None or not launcher.allowed_url(frame.url) or launcher.login_url(frame.url):
                raise OneCReadError(detail)
            guard = old.evaluate_handle(_REOPEN, attempt)
        finally:
            old.dispose()
        for phase in ("close", "section", "command", "list"):
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                _check_cancelled(cancelled)
                launcher.collect_report(page)
                state = guard.evaluate("(g, phase) => g?.step(phase)", phase)
                if state == "done":
                    break
                if phase == "list" and state not in (None, "blocked", "wait"):
                    fresh = frame.locator(_SEARCH)
                    if (fresh.count() == 1 and fresh.get_attribute("id") == state
                            and _scan(fresh, "", "navigationReady")["state"] == "ready"
                            and guard.evaluate("g => g.step('list')") == state):
                        fresh = _list_field(page, launcher, cancelled, visible_only=True, reopened=guard,
                                            verify_filter_refresh=True, register_attempt=next_attempt)
                        if not fresh.evaluate("(f, guard) => guard.same(f)", guard):
                            raise OneCReadError(detail)
                        return fresh
                elif state != "wait":
                    raise OneCReadError(detail)
                page.wait_for_timeout(100)
            else:
                raise OneCReadError(detail)
    except BrowserError:
        raise OneCReadError(detail) from None
    finally:
        if guard is not None:
            with suppress(BrowserError):
                try:
                    guard.evaluate("g => g?.dispose()")
                finally:
                    guard.dispose()
    raise OneCReadError(detail)
