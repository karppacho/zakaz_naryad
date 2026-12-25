"""Read the official vehicle directory and perform targeted searches in 1C."""

from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager, nullcontext, suppress

from zakaz.one_c_list import _check_cancelled
from zakaz.one_c_search import FleetVehicle
from zakaz.one_c_worker import FleetReadEvidence, OneCReadError

logger = logging.getLogger(__name__)

_SEARCH = 'input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]:visible'
_TITLE = '.toplineBoxTitle[title="Автомобили"]:visible'
_LAYOUT = "Не удалось подтвердить полный список в справочнике «Автомобили» 1С."
_NAVIGATION = "Не удалось безопасно открыть «Автопарк → Автомобили» в этой базе 1С."
_RESTORE = "Не удалось подтвердить возврат к исходной форме 1С после чтения справочника."
_NAVIGATION_SECONDS = 8

_FILTER_NAMES = ("Не загружать штрафы", "Не выгружать штрафы")
_FILTER_ERROR = "Не удалось подтвердить отбор «Не загружать штрафы: Нет» в справочнике 1С."
_SEARCH_ERROR = "В справочнике «Автомобили» действует посторонний поиск или отбор."


class _FleetRestorePending(OneCReadError):
    """The native export could not prove it has finished at the fleet form."""


# 1C exposes fast filters through a named checkbox and a paired native field.
_FILTERS = r"""(field, {finesFilterNames, query}) => {
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(r => r.width && r.height);
    const shown = selector => [...document.querySelectorAll(selector)].filter(visible);
    const clean = text => text.replace(/\s+/g, ' ').trim();
    const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(field.id)?.[1];
    if (!prefix || !visible(field) ||
        shown('.toplineBoxTitle[title="Автомобили"]').length !== 1) return null;
    if (shown('#modalSurface').length) return null;
    if (field.value.trim() !== query || shown('#'+prefix+'_СписокСостояниеПросмотра .trainItem').length)
        return {search:true};
    const labels = shown('[id^="'+prefix+'_"][id*="ПользовательскиеНастройкиЭлемент"]'
        + '[id$="Использование#title_text"]');
    const filters = [];
    for (const label of labels) {
        const name = clean(label.innerText).replace(/\s*:$/, '');
        const base = label.id.replace(/Использование#title_text$/, '');
        if (!/^[\p{L}\p{N}_]+$/u.test(base) || !name || filters.some(row => row.name === name))
            return null;
        const checks = shown('[id="'+base+'Использование"]');
        if (checks.length !== 1 || !checks[0].matches('.check, .checkbox')) return null;
        const active = checks[0].classList.contains('select');
        const values = shown('input[id="'+base+'Значение_i0"]');
        if (finesFilterNames.includes(name) && values.length !== 1) return null;
        filters.push({name, base, active, value: values.length === 1 ? clean(values[0].value) : null});
    }
    return {filters};
}"""


# The toolbar can settle before the async grid request. Watch the rows rather
# than allowing their previous contents to pass the normal stability check.
_WATCH_ROWS = r"""field => {
    const prefix = /^(form\d+)_/.exec(field.id)?.[1];
    const grid = () => prefix && document.getElementById(prefix + '_Список');
    const original = grid();
    if (!original) return null;
    const body = () => grid()?.querySelector(':scope > .gridContent > .gridBody');
    const before = body();
    if (!before) return null;
    let changed = false;
    const observer = new MutationObserver(records => {
        changed ||= body() !== before || records.some(record => before.contains(record.target));
    });
    observer.observe(original, {subtree:true, childList:true, characterData:true});
    return {changed: () => (changed || body() !== before) && !!body(), stop: () => observer.disconnect()};
}"""


def _filter_state(field, query=""):
    state = field.evaluate(_FILTERS, {"finesFilterNames": _FILTER_NAMES, "query": query})
    if state is None:
        raise OneCReadError(_FILTER_ERROR)
    if state.get("search"):
        raise OneCReadError(_SEARCH_ERROR)
    matching = [row for row in state["filters"] if row["name"] in _FILTER_NAMES]
    if len(matching) > 1:
        raise OneCReadError(_FILTER_ERROR)
    if any(row["name"] not in _FILTER_NAMES and row["active"] for row in state["filters"]):
        raise OneCReadError(_SEARCH_ERROR)
    return matching[0] if matching else None


def _click(target, *, background):
    if not background:
        target.click(timeout=3500)
        return
    clicked = target.evaluate("""node => {
        if (!node.isConnected || !node.checkVisibility() || node.matches(':disabled,[aria-disabled=true]')
                || node.ownerDocument.querySelector('#modalSurface')?.checkVisibility())
            return false;
        const {left, top, width, height} = node.getBoundingClientRect();
        if (!node.contains(node.ownerDocument.elementFromPoint(left + width / 2, top + height / 2)))
            return false;
        node.click();
        return true;
    }""")
    if not clicked:
        raise OneCReadError(_LAYOUT)


def _set_filter(page, launcher, field, start, *, active, value, background=False, cancelled=None, query=""):
    # Act on the unique native controls in the frame that owns this list.
    frame = field.locator("xpath=ancestor::html")
    base = start["base"]

    def click(target, expected):
        launcher.collect_report(page)
        if background:
            if _filter_state(field, query) != expected:
                raise OneCReadError(_FILTER_ERROR)
            _check_cancelled(cancelled)
        _click(target, background=background)

    def control(suffix):
        candidate = frame.locator(f'[id="{base}{suffix}"]:visible')
        if candidate.count() != 1:
            raise OneCReadError(_FILTER_ERROR)
        return candidate

    def change(target, *, expected_value, expected_active=None):
        before = _filter_state(field, query)
        if before is None or before["base"] != base or (background and before != state):
            raise OneCReadError(_FILTER_ERROR)
        watcher = field.evaluate_handle(_WATCH_ROWS)
        try:
            if not watcher.evaluate("watcher => !!watcher"):
                raise OneCReadError(_LAYOUT)
            click(target, before)
            until = time.monotonic() + 8
            while time.monotonic() < until:
                if background:
                    _check_cancelled(cancelled)
                row = _filter_state(field, query)
                if (row and row["base"] == base and row["value"] == expected_value
                        and (expected_active is None or row["active"] == expected_active)):
                    if not (before["active"] or row["active"]) or watcher.evaluate("watcher => watcher.changed()"):
                        return row
                page.wait_for_timeout(100)
            raise OneCReadError(_FILTER_ERROR)
        finally:
            watcher.evaluate("watcher => watcher?.stop()")
            watcher.dispose()

    state = _filter_state(field, query)
    if state is None or state["base"] != base or (background and state != start):
        raise OneCReadError(_FILTER_ERROR)
    if state["value"] != value:
        if value not in ("Да", "Нет") or frame.locator("#editDropDown:visible").count():
            raise OneCReadError(_FILTER_ERROR)
        click(control("Значение_DLB"), state)
        option = frame.locator("#editDropDown:visible ol.eddList > li[listindex] .eddText:visible").filter(
            has_text=re.compile(rf"^\s*{re.escape(value)}\s*$")
        )
        option.first.wait_for(timeout=3500)
        if option.count() != 1:
            raise OneCReadError(_FILTER_ERROR)
        # Native selection can auto-enable this filter.
        state = change(option, expected_value=value)
    if state["active"] != active:
        state = change(control("Использование"), expected_active=active, expected_value=value)
    return state


# The attachment archive reads the three base fields. Fleet sync also requests
# the optional identity columns from the same directory row.
_GRID = r"""(field, {action, expected, includeIdentity, includeDivision, current, background, code, query = '', direct}) => {
    const visible = el => el && el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(r => r.width && r.height);
    const one = (root, selector) => {
        const found = [...root.querySelectorAll(selector)].filter(visible);
        return found.length === 1 ? found[0] : null;
    };
    const text = el => el.innerText.replace(/\s+/g, ' ').trim();
    const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(field.id)?.[1];
    if (!prefix || !visible(field) || !one(document,'.toplineBoxTitle[title="Автомобили"]'))
        return {state:'unsupported'};
    const grid = one(document, '#'+prefix+'_Список.grid');
    if (!grid || grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]'))
        return {state:'loading'};
    if (field.value.trim() !== query ||
        [...document.querySelectorAll('#'+prefix+'_СписокСостояниеПросмотра .trainItem')].some(visible))
        return {state:'filtered'};
    const head = one(grid, ':scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine');
    const body = one(grid, ':scope > .gridContent > .gridBody');
    if (!head || !body) return {state:'loading'};
    const boxes = row => [...row.children].filter(e => e.classList.contains('gridBox'));
    const headers = boxes(head);
    const columns = headers.map(e => visible(e) ? text(e).toLowerCase() : '');
    const column = name => columns.indexOf(name) === columns.lastIndexOf(name) ? columns.indexOf(name) : -1;
    const alias = names => {
        const found = columns.filter(name => names.includes(name));
        return found.length === 1 ? found[0] : null;
    };
    const plate = includeDivision ? alias(['гос номер', 'гос. номер', 'госномер', 'гос.номер']) : 'гос номер';
    const indices = ['код', plate, 'модель'].map(column);
    if (indices.includes(-1)) return {state:'unsupported'};
    const keys = indices.map(i => headers[i].getAttribute('colindex'));
    const keyed = headers.some(e => e.hasAttribute('colindex'));
    if (keyed && keys.some(k => !k || headers.filter(e => e.getAttribute('colindex') === k).length !== 1))
        return {state:'unsupported'};
    const identityNames = includeDivision ? [
        alias(['стс', 'свидетельство о регистрации', 'свидетельство о регистрации тс']),
        alias(['vin', 'идентификационный номер (vin)']),
        alias(['подразделение', 'подразделение тс']), alias(['статус тс']),
    ] : includeIdentity ? ['стс', 'vin'] : [];
    const identityIndices = identityNames.map(column);
    if (current && !direct && identityIndices[0] === -1) return {state:'unsupported'};
    const identityKeys = identityIndices.map(index => {
        const key = headers[index]?.getAttribute('colindex');
        return key && headers.filter(e => e.getAttribute('colindex') === key).length === 1 ? key : null;
    });
    const nav = one(grid.parentElement, '#vertButtonScroll_'+grid.id);
    if (!nav) return {state:'unsupported'};
    const first = one(nav,'.turn[title="В начало"]');
    const next = one(nav,'.turn[title="Следующая страница"]');
    if (!first || !next) return {state:'unsupported'};
    const atStart = first.classList.contains('disabled'), atEnd = next.classList.contains('disabled');
    if (background) {
        const last = one(nav,'.turn[title="В конец"]');
        if (!last) return {state:'unsupported'};
        if (atEnd !== last.classList.contains('disabled')) return {state:'loading'};
    }
    const rows = [], codes = new Set();
    let empty = false, targetCell = null;
    for (const row of body.children) {
        if (!visible(row)) continue;
        if (row.classList.contains('gridLineEmpty')) {
            if (empty) return {state:'unsupported'};
            empty = true;
            continue;
        }
        if (!row.classList.contains('gridLine')) return {state:'unsupported'};
        const cells = boxes(row);
        const cellByKey = key => {
            if (!key) return null;
            const candidates = cells.filter(e => e.getAttribute('colindex') === key);
            return candidates.length === 1 ? candidates[0] : null;
        };
        // 1C can render fewer body cells than header cells. Native colindex ties
        // each requested value to its caption independently of horizontal virtualization.
        const cellByPosition = i => {
            if (i < 0 || !cells[i]) return null;
            const h = headers[i].getBoundingClientRect(), c = cells[i].getBoundingClientRect();
            return Math.abs(h.left-c.left) <= 1 && Math.abs(h.right-c.right) <= 1 ? cells[i] : null;
        };
        if (!keyed && (cells.length !== columns.length || cells.some(e=>e.hasAttribute('colindex'))))
            return {state:'unsupported'};
        const matched = keyed ? keys.map(cellByKey) : indices.map(cellByPosition);
        if (matched.some(e => !visible(e))) return {state:'unsupported'};
        const data = matched.map(text);
        if (query) {
            const origin = data[1].includes(query) ? matched[1] : row;
            if (![...origin.querySelectorAll('.gridBoxText b span')].some(mark => text(mark).includes(query)))
                return {state:'unconfirmed'};
        }
        if (!data[0] || codes.has(data[0]) || data.some(s => s.length > 1000)) return {state:'unsupported'};
        for (const [index, key] of identityKeys.entries()) {
            const cell = keyed ? cellByKey(key)
                : (current || includeDivision) ? cellByPosition(identityIndices[index]) : null;
            const value = visible(cell) ? cell.innerText.trim() : null;
            const hasControl = value === '' && cell.querySelector('input, textarea, select, button, img, a, [role="img"]');
            const confirmed = value !== null && value.length <= 1000 && !hasControl;
            if (current && !direct && index === 0 && !confirmed) return {state:'unsupported'};
            data.push(confirmed ? value : null);
        }
        rows.push(data);
        codes.add(data[0]);
        if (data[0] === code) targetCell = matched[0];
    }
    if (empty && (rows.length || !atStart || !atEnd)) return {state:'loading'};
    if (!empty && !rows.length) return {state:'loading'};
    // A second, ordinary scroll viewport could hide additional rows behind the native one.
    const scrollViewport = [grid, body, body.parentElement].some(el =>
        ['scroll','auto'].includes(getComputedStyle(el).overflowY) && el.scrollHeight > el.clientHeight+2);
    if (!direct && scrollViewport) return {state:'unsupported'};
    const chunk = {state:'ready', rows, atStart, atEnd, gridId:grid.id};
    if (direct) {
        chunk.headers = columns.filter(Boolean);
        if (scrollViewport) chunk.scrollViewport = true;
        // A virtual grid may expose only its viewport. Do not infer the total
        // from the number of DOM rows, or subtract an unnumbered header.
        const total = Number(grid.getAttribute('aria-rowcount'));
        if (grid.matches('[role="grid"],[role="treegrid"]') && head.getAttribute('aria-rowindex') === '1'
            && Number.isSafeInteger(total) && total > 1) chunk.expectedCount = total - 1;
    }
    if (!action) return chunk;
    if (JSON.stringify(chunk) !== JSON.stringify(expected)) return null;
    if (action === 'vehicle') return targetCell;
"""

_BACKGROUND_TURN = r"""
    const turn = action === 'first' && !atStart ? first : action === 'next' && !atEnd ? next : null;
    if (!background || !turn) return turn;
    // Keep the entire gesture on this control, even if it moves on pointerdown.
    // No OS input, tab activation, coordinate click or retry after dispatch.
    const available = () => turn.isConnected && turn.parentElement === nav && visible(turn)
        && turn.matches('.turn:not(.disabled):not(:disabled):not([aria-disabled="true"])')
        && !visible(document.getElementById('modalSurface'));
    const rect = turn.getBoundingClientRect();
    const options = {view:window, bubbles:true, cancelable:true, composed:true, button:0, detail:1,
        clientX:rect.left + rect.width / 2, clientY:rect.top + rect.height / 2};
    const pointer = {pointerId:1, pointerType:'mouse', isPrimary:true};
    if (!available() || !turn.contains(document.elementFromPoint(options.clientX, options.clientY))) return false;
    const originalRows = [...body.children], originalText = body.textContent;
    const samePage = () => available() && body.isConnected && body.children.length === originalRows.length
        && originalRows.every((row, i) => body.children[i] === row) && body.textContent === originalText;
    turn.dispatchEvent(new PointerEvent('pointerdown', {...options, ...pointer, buttons:1}));
    const pressed = samePage();
    if (pressed) turn.dispatchEvent(new MouseEvent('mousedown', {...options, buttons:1}));
    if (turn.isConnected && turn.parentElement === nav)
        turn.dispatchEvent(new PointerEvent('pointerup', {...options, ...pointer}));
    if (pressed && turn.isConnected && turn.parentElement === nav) turn.dispatchEvent(new MouseEvent('mouseup', options));
    // A handler may already have turned or replaced the list while processing the press.
    if (pressed && samePage()) turn.dispatchEvent(new MouseEvent('click', options));
    return true;
}"""

_GRID += _BACKGROUND_TURN


def _fleet_field(page, launcher, cancelled):
    def controls(selector):
        return [node for frame in page.frames
                if launcher.allowed_url(frame.url) and not launcher.login_url(frame.url)
                for node in frame.locator(selector).all()]

    def named(selector, name):
        return [node for node in controls(selector) if node.inner_text().strip() == name]

    def wait(find):
        until = time.monotonic() + 8
        while time.monotonic() < until:
            _check_cancelled(cancelled)
            found = find()
            if found:
                return found
            page.wait_for_timeout(150)
        return []

    def click(nodes):
        _check_cancelled(cancelled)
        launcher.collect_report(page)
        if len(nodes) != 1:
            raise OneCReadError("Не удалось открыть «Автопарк → Автомобили» в 1С.")
        nodes[0].click(timeout=3500)

    _check_cancelled(cancelled)
    launcher.collect_report(page)
    if not controls(_TITLE):
        tabs = named('#openedCell_cont .openedItem.dots[id^="openedCell_cmd_"]:visible', "Автомобили")
        if tabs:
            click(tabs)
        else:
            def links():
                return named(".functionItem > .functionItemBox:visible", "Автомобили")

            # Clicking the already open section toggles its menu off.
            entries = links()
            if not entries:
                click(named("#themesCellLimiter .themeBox .themeBoxName:visible", "Автопарк"))
                entries = wait(links)
            click(entries)
    if len(wait(lambda: controls(_TITLE))) != 1:
        raise OneCReadError(_LAYOUT)
    fields = wait(lambda: controls(_SEARCH))
    if len(fields) != 1:
        raise OneCReadError(_LAYOUT)
    return fields[0]


_BACKGROUND_NAVIGATION = r"""nomenclature => {
    const refuse = reason => nomenclature ? {request: () => reason, dispose: () => {}} : null;
    const all = (root, selector) => [...root.querySelectorAll(selector)];
    const visible = node => node?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...node.getClientRects()].some(rect => rect.width && rect.height);
    const shown = (selector, root = document) => all(root, selector).filter(visible);
    const one = nodes => nodes.length === 1 ? nodes[0] : null;
    const clean = text => (text || '').replace(/\s+/g, ' ').trim();
    const fleet = nomenclature ? 'Номенклатура' : 'Автомобили', home = 'Начальная страница';
    const section = nomenclature ? 'Склад' : 'Автопарк';
    const orders = ['Заказ-наряд', 'Заказ-наряды'];
    const safeLists = [fleet, 'Статусы ТС: Автомобили', 'Договоры', ...orders];
    const tabId = /^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
    const main = one(shown('#mainSurface'));
    const findBars = () => all(document, '#openedCell_cont');
    const initialBars = findBars();
    let bar = one(initialBars);
    const homeTab = one(shown('#openedCell_cmd_HOME.openedItem.openedHome'));
    if (!main || initialBars.length > 1 || (bar && !main.contains(bar)) ||
        (homeTab && !main.contains(homeTab))) return refuse('layout');
    const tabs = () => bar ? all(bar, '.openedItem') : [];
    const selected = () => one([...tabs(), ...(homeTab && !bar?.contains(homeTab) ? [homeTab] : [])]
        .filter(tab => visible(tab) && tab.classList.contains('select')));
    const label = tab => {
        if (tab === homeTab) return clean(one(all(tab, '.openedHomeTitle'))?.textContent);
        const captions = all(tab, ':scope > .openedItemTitle');
        return captions.length > 1 ? '' : clean(captions[0]?.textContent || tab.innerText);
    };
    const tabMatches = (tab, caption) => tab === homeTab ? caption === home && label(tab) === home :
        tab?.matches('.openedItem.dots') && tabId.test(tab.id) && label(tab) === caption &&
        [tab.title, tab.getAttribute('aria-label')].map(clean).filter(Boolean).every(name => name === caption);
    const edit = el => el?.matches('input:not([type="button"]):not([readonly]),textarea,select,' +
        '[contenteditable]:not([contenteditable="false"]),[role="textbox"]');
    const blocked = () => shown('#modalSurface,#authWindow,[aria-modal="true"],[role="dialog"],' +
        'input[type="password"],input[id$="_Номер_i0"],input[id$="_ТС1_i0"],textarea[id$="_TextDocument"]').length;
    const list = caption => {
        const heading = one(shown('.toplineBoxTitle'));
        if (!heading) return null;
        const title = clean(heading.title), text = clean(heading.innerText);
        // The journal reader also accepts a visible order heading without a tooltip.
        // Keep this fallback local to the same order form, never the target catalogue.
        const textOnly = nomenclature && orders.includes(caption) && !title && text === caption;
        if ((!textOnly && title !== caption) || (text && text !== caption)) return null;
        const search = one(shown('input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]'));
        const id = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(search?.id)?.[1];
        const grid = id && one(shown('[id="' + id + '_Список"].grid'));
        if (!grid || !main.contains(search) || !main.contains(grid) || !main.contains(heading)) return null;
        if (orders.includes(caption)) {
            if (textOnly) {
                const form = heading.closest('[id^="page"]');
                if (!form || search.closest('[id^="page"]') !== form || grid.closest('[id^="page"]') !== form)
                    return null;
            }
            const header = one(shown(':scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine', grid));
            if (!header) return null;
            const columns = shown(':scope > .gridBox', header).map(node => clean(node.innerText).toLowerCase());
            const has = names => columns.filter(name => names.includes(name)).length === 1;
            if (!has(['номер', 'номер документа']) || !has(['дата', 'дата документа', 'дата заказ-наряда']) ||
                !has(['транспортное средство', 'автомобиль', 'тс', 'госномер', 'гос. номер', 'гос.номер'])) return null;
        }
        return {id, search, grid};
    };
    const origin = selected();
    if (!origin) return refuse('selection');
    if (blocked() || shown('#editDropDown').length) return refuse('blocked');
    if (edit(document.activeElement)) return refuse('editor');
    const originName = label(origin);
    const listState = view => view && JSON.stringify([view.id, view.search.value,
        shown('[id="' + view.id + '_СписокСостояниеПросмотра"] .trainItem').map(node => clean(node.innerText))]);
    const originState = safeLists.includes(originName) ? listState(list(originName)) : null;
    const originIsCurrent = () => {
        if (selected() !== origin || !tabMatches(origin, originName)) return false;
        if (originName === home) {
            const headings = shown('.toplineBoxTitle');
            return origin === homeTab && (headings.length === 0 || (headings.length === 1 &&
                clean(headings[0].title || headings[0].innerText) === home));
        }
        return originState !== null && listState(list(originName)) === originState;
    };
    if (!tabMatches(origin, originName)) return refuse('origin_tab');
    if (!originIsCurrent()) return refuse(orders.includes(originName) ? 'order_form' : 'origin_form');

    const originalTabs = tabs().map(node => ({node, id:node.id, title:node.title, name:label(node),
        aria:node.getAttribute('aria-label')}));
    const targetTabs = originalTabs.filter(({node, title, name, aria}) => node !== homeTab &&
        [title, name, aria].map(clean).includes(fleet));
    if (targetTabs.length > 1 || (targetTabs.length === 1 && !tabMatches(targetTabs[0].node, fleet)) ||
        new Set(originalTabs.map(tab => tab.id)).size !== originalTabs.length) return refuse('target_tabs');
    let targetTab = targetTabs[0]?.node, reading = null, interrupted = false;
    if (originName === fleet && targetTab !== origin) return refuse('target_tabs');
    const checkedTabs = extra => {
        const bars = findBars();
        const currentBar = one(bars);
        if (bars.length > 1 || (bar && currentBar !== bar) || (currentBar && !main.contains(currentBar))) return null;
        bar ??= currentBar;
        if (originalTabs.some(tab => !bar.contains(tab.node) || tab.node.id !== tab.id ||
            tab.node.title !== tab.title || label(tab.node) !== tab.name ||
            tab.node.getAttribute('aria-label') !== tab.aria)) return null;
        const others = tabs().filter(node => !originalTabs.some(tab => tab.node === node));
        if (others.length > extra || (others.length && (!tabMatches(others[0], fleet) ||
            originalTabs.some(tab => tab.id === others[0].id)))) return null;
        return others;
    };
    const events = ['pointerdown','click','keydown','beforeinput','input','change','wheel','visibilitychange'];
    const notice = event => { if (event.isTrusted) interrupted = true; };
    for (const event of events) document.addEventListener(event, notice, true);
    const safe = (popup = false) => !interrupted && !blocked() && (popup || !shown('#editDropDown').length);
    const exact = (selector, caption) => shown(selector, main).filter(node => clean(node.innerText) === caption);
    const menuItems = () => exact('.functionItem > .functionItemBox', fleet);
    const themeTarget = () => one(shown('#themesCellLimiter .themeBox', main).flatMap(box => {
        const names = shown('.themeBoxName', box).filter(node => clean(node.innerText) === section);
        if (names.length) return names;
        return /^themesCell_theme_\d+$/.test(box.id) && clean(box.innerText) === section ? [box] : [];
    }));
    const originSafe = () => safe() && checkedTabs(0) && originIsCurrent() && !edit(document.activeElement);
    const gesture = (target, confirm) => {
        if (!target || !confirm()) return false;
        const usable = () => target.isConnected && visible(target) &&
            !target.closest(':disabled,[aria-disabled="true"],.disabled,[inert],a[href],label') &&
            !(target instanceof HTMLButtonElement && target.form && target.type === 'submit');
        const {left, top, width, height} = target.getBoundingClientRect();
        const options = {view:window, bubbles:true, cancelable:true, composed:true, button:0, detail:1,
            clientX:left + width / 2, clientY:top + height / 2};
        if (!usable() || !target.contains(document.elementFromPoint(options.clientX, options.clientY))) return false;
        const pointer = {pointerId:1, pointerType:'mouse', isPrimary:true};
        const dispatch = (type, buttons = 0) => type.startsWith('pointer')
            ? target.dispatchEvent(new PointerEvent(type, {...options, ...pointer, buttons}))
            : target.dispatchEvent(new MouseEvent(type, {...options, buttons}));
        for (const [type, buttons] of [['pointerdown', 1], ['mousedown', 1], ['pointerup', 0],
            ['mouseup', 0], ['click', 0]]) {
            // Some handlers act on the press. Leave that result for the reader to verify.
            if (!usable() || !confirm()) break;
            dispatch(type, buttons);
        }
        return true;
    };
    const request = () => {
        if (!originSafe()) return 'interrupted';
        if (originName === fleet) return 'fleet';
        if (targetTab) return gesture(targetTab, () => originSafe() && tabMatches(targetTab, fleet)) ? 'fleet' : 'target_tab';
        const menu = menuItems();
        if (menu.length > 1) return 'commands';
        if (menu.length === 1) return 'menu';
        const theme = themeTarget();
        return gesture(theme, () => originSafe() && menuItems().length === 0 && themeTarget() === theme) ? 'menu' : 'section';
    };
    const menuState = () => !originSafe() || menuItems().length > 1 ? 'blocked' :
        menuItems().length === 1 ? 'ready' : 'wait';
    const open = () => {
        const control = one(menuItems());
        return gesture(control, () => originSafe() && one(menuItems()) === control);
    };
    const fleetState = () => {
        if (!safe()) return 'blocked';
        const extra = checkedTabs(targetTabs.length ? 0 : 1);
        if (!extra || (targetTab && !targetTabs.length && extra[0] !== targetTab)) return 'blocked';
        targetTab ??= extra[0];
        const active = selected();
        if (active && active !== origin && active !== targetTab) return 'blocked';
        const view = list(fleet);
        if (!targetTab || active !== targetTab || !view || !tabMatches(targetTab, fleet)) return 'wait';
        reading = view;
        return 'ready';
    };
    const stillReading = () => {
        const extra = checkedTabs(targetTabs.length ? 0 : 1);
        const view = list(fleet);
        return safe(true) && !!extra && (!!targetTabs.length || extra[0] === targetTab) &&
            selected() === targetTab && tabMatches(targetTab, fleet) && view?.search === reading?.search &&
            !!reading && view.grid === reading.grid;
    };
    const restore = () => {
        if (origin === targetTab) return 'ready';
        return gesture(origin, () => stillReading() && safe() &&
            (!edit(document.activeElement) || document.activeElement === reading.search && !reading.search.value.trim()) &&
            tabMatches(origin, originName)) ? 'wait' : 'blocked';
    };
    const restoreState = () => {
        const extra = checkedTabs(targetTabs.length ? 0 : 1);
        if (!safe() || !extra || (!targetTabs.length && extra[0] !== targetTab)) return 'blocked';
        if (originIsCurrent()) return 'ready';
        const active = selected();
        return !active || active === targetTab || active === origin ? 'wait' : 'blocked';
    };
    return {request, menuState, open, fleetState, stillReading, restore, restoreState,
        dispose: () => { for (const event of events) document.removeEventListener(event, notice, true); }};
}"""


@contextmanager
def _background_fleet_field(page, launcher, cancelled, *, native_export=False, nomenclature=False):
    from playwright.sync_api import Error as BrowserError

    def navigation_error(reason):
        if not nomenclature:
            return OneCReadError(_NAVIGATION)
        # Do not log arbitrary values from the page, including tab captions and search terms.
        if reason not in ("layout", "selection", "blocked", "editor", "origin_tab", "order_form",
                          "origin_form", "target_tabs", "interrupted", "target_tab", "commands",
                          "section", "menuState", "open", "fleetState", "browser"):
            reason = "unknown"
        logger.info("1C fleet selection navigation refused: reason=%s", reason)
        return OneCReadError("Не удалось безопасно открыть «Склад → Номенклатура» в этой базе 1С.")

    def wait(navigation, operation, error, *, restoring=False):
        until = time.monotonic() + _NAVIGATION_SECONDS
        while time.monotonic() < until:
            if not restoring:
                _check_cancelled(cancelled)
            launcher.collect_report(page)
            state = navigation.evaluate(f"nav => nav.{operation}()")
            if state == "ready":
                return
            if state != "wait":
                break
            page.wait_for_timeout(100)
        if error == _NAVIGATION:
            raise navigation_error(operation)
        raise OneCReadError(error)

    _check_cancelled(cancelled)
    launcher.collect_report(page)
    navigation = None
    error = _NAVIGATION
    try:
        navigation = page.evaluate_handle(_BACKGROUND_NAVIGATION, True) if nomenclature else page.evaluate_handle(
            _BACKGROUND_NAVIGATION
        )
        _check_cancelled(cancelled)
        step = navigation.evaluate("nav => nav?.request()")
        if step == "menu":
            wait(navigation, "menuState", _NAVIGATION)
            _check_cancelled(cancelled)
            if not navigation.evaluate("nav => nav.open()"):
                raise navigation_error("open")
        elif step != "fleet":
            raise navigation_error(step)
        wait(navigation, "fleetState", _NAVIGATION)
        launcher.navigation_guard = navigation
        field = page.locator(_SEARCH)
        error = _LAYOUT
        completed = False
        export_pending = False
        try:
            yield field
            completed = True
        except _FleetRestorePending:
            export_pending = True
            raise
        finally:
            if completed or (native_export and not export_pending and not launcher.turn_unconfirmed):
                error = _RESTORE
                if not native_export:
                    _check_cancelled(cancelled)
                if completed:
                    launcher.collect_report(page)
                launcher.navigation_guard = None
                result = navigation.evaluate("nav => nav.restore()")
                if result == "wait":
                    wait(navigation, "restoreState", _RESTORE, restoring=native_export)
                elif result != "ready" and completed:
                    raise OneCReadError(_RESTORE)
    except BrowserError:
        if error == _NAVIGATION:
            raise navigation_error("browser") from None
        raise OneCReadError(error) from None
    finally:
        launcher.navigation_guard = None
        if navigation is not None:
            with suppress(BrowserError):
                try:
                    navigation.evaluate("nav => nav?.dispose()")
                finally:
                    navigation.dispose()


def _wait_chunk(page, launcher, field, cancelled, before=None, *, include_identity=False, current=False,
                background=False, include_division=False, query="", direct=False):
    until = time.monotonic() + 12
    previous, since = None, 0.0
    while time.monotonic() < until:
        _check_cancelled(cancelled)
        if background:
            launcher.collect_report(page)
        _verify_filter(field, current, query)
        chunk = _grid_sample(field, include_identity=include_identity, include_division=include_division,
                             current=current, background=background, query=query, direct=direct)
        state = chunk["state"]
        if state == "unconfirmed":
            raise OneCReadError("1С не подтвердила поиск автомобиля по госномеру.")
        if state == "filtered":
            raise OneCReadError("В справочнике «Автомобили» действует поиск или отбор. Очистите его для полной синхронизации.")
        if state == "unsupported":
            raise OneCReadError(_LAYOUT)
        if state == "ready" and before is not None and chunk["gridId"] != before["gridId"]:
            raise OneCReadError(_LAYOUT)
        if state == "ready" and (before is None or chunk["rows"] != before["rows"]):
            if previous == chunk:
                if time.monotonic() - since >= 0.18:
                    launcher.collect_report(page)
                    _verify_filter(field, current, query)
                    _check_cancelled(cancelled)
                    return chunk
            else:
                previous, since = chunk, time.monotonic()
        else:
            previous = None
        page.wait_for_timeout(100)
    if background:
        step = "первичное чтение" if before is None else "переход между страницами"
        raise OneCReadError(f"1С не подтвердила {step} в справочнике «Автомобили».")
    raise OneCReadError("1С не подтвердила загрузку страницы справочника «Автомобили».")


def _grid_sample(field, *, include_identity, include_division, current, background, query="", direct=False):
    return field.evaluate(_GRID, {"action": None, "expected": None, "includeIdentity": include_identity,
                                 "includeDivision": include_division, "current": current,
                                 "background": background, "query": query, "direct": direct})


def _move(page, launcher, field, cancelled, chunk, action, *, include_identity=False, current=False,
          background=False, include_division=False, query=""):
    _check_cancelled(cancelled)
    if background:
        launcher.collect_report(page)
    _verify_filter(field, current, query)
    request = {"action": action, "expected": chunk, "includeIdentity": include_identity,
               "includeDivision": include_division, "current": current, "background": background, "query": query}
    if background:
        _check_cancelled(cancelled)
        launcher.turn_unconfirmed = True
        if field.evaluate(_GRID, request) is not True:
            raise OneCReadError(_LAYOUT)
    else:
        target = field.evaluate_handle(_GRID, request)
        try:
            element = target.as_element()
            if element is None:
                raise OneCReadError(_LAYOUT)
            _click(element, background=False)
        finally:
            target.dispose()
    return _wait_chunk(page, launcher, field, cancelled, before=chunk, include_identity=include_identity,
                       current=current, background=background, include_division=include_division, query=query)


def _verify_filter(field, current, query=""):
    row = _filter_state(field, query)
    if current and (not row or not row["active"] or row["value"] != "Нет"):
        raise OneCReadError(_FILTER_ERROR)
    if not current and row and row["active"]:
        raise OneCReadError(_SEARCH_ERROR)


def fleet_vehicles(page, launcher, cancelled, *, current=False, background=False,
                   include_division=False, native_format=None, native_caption=None,
                   prefer_excel=False, evidence: FleetReadEvidence | None = None) -> tuple[FleetVehicle, ...]:
    if prefer_excel and not (current and background):
        raise OneCReadError("Вывод Excel разрешён только для фоновой проверки актуального справочника.")
    field_scope = (_background_fleet_field(page, launcher, cancelled, native_export=True) if background
                   else nullcontext(_fleet_field(page, launcher, cancelled)))
    with field_scope as field, _fleet_access(
        page, launcher, field, cancelled, current=current, background=background, restore_filter=prefer_excel,
    ):
        return _read_fleet(page, launcher, field, cancelled, current=current, background=background,
                           prefer_excel=prefer_excel, evidence=evidence,
                           include_division=include_division, native_format=native_format, native_caption=native_caption)


@contextmanager
def _fleet_access(page, launcher, field, cancelled, *, current, background, query="", restore_filter=False):
    initial = _filter_state(field, query)
    if current and (not initial or initial["value"] not in ("Да", "Нет")):
        raise OneCReadError(_FILTER_ERROR)
    if initial is None or (initial["active"] == current and (not current or initial["value"] == "Нет")):
        yield
        return
    completed = False
    export_pending = False
    applied = None
    try:
        _check_cancelled(cancelled)
        applied = _set_filter(page, launcher, field, initial, active=current,
                              value="Нет" if current else initial["value"],
                              background=background, cancelled=cancelled, query=query)
        yield
        completed = True
    except _FleetRestorePending:
        export_pending = True
        raise
    finally:
        # A background reader only owns the exact filter it successfully applied.
        # After cancellation or an unconfirmed turn leave the operator's form alone.
        if not export_pending and (restore_filter or not current or not completed):
            if not background:
                _set_filter(page, launcher, field, initial, active=initial["active"], value=initial["value"], query=query)
            elif (applied and not cancelled.is_set() and not launcher.turn_unconfirmed
                  and field.count() == 1 and _filter_state(field, query) == applied):
                _set_filter(page, launcher, field, applied, active=initial["active"], value=initial["value"],
                            background=True, cancelled=cancelled, query=query)
            elif restore_filter and completed:
                raise OneCReadError(_RESTORE)


def _fleet_chunks(page, launcher, field, cancelled, *, current, background, include_division, start=None, query=""):
    options = dict(include_identity=True, current=current, background=background,
                   include_division=include_division, query=query)
    chunk = start if start is not None else _wait_chunk(page, launcher, field, cancelled, **options)
    if start is None and not chunk["atStart"]:
        chunk = _move(page, launcher, field, cancelled, chunk, "first", **options)
        if not chunk["atStart"]:
            raise OneCReadError(_LAYOUT)
    while True:
        _check_cancelled(cancelled)
        yield chunk
        if chunk["atEnd"]:
            return
        chunk = _move(page, launcher, field, cancelled, chunk, "next", **options)
        if chunk["atStart"]:
            raise OneCReadError(_LAYOUT)


def _verified_chunks(page, launcher, field, cancelled, *, current, background, include_division, query=""):
    vehicles: dict[str, FleetVehicle] = {}
    prior_codes: tuple[str, ...] = ()
    for chunk in _fleet_chunks(page, launcher, field, cancelled, current=current, background=background,
                               include_division=include_division, query=query):
        rows = [FleetVehicle(*raw) for raw in chunk["rows"]]
        codes = tuple(row.code for row in rows)
        overlap = next((n for n in range(min(len(prior_codes), len(codes)), 0, -1)
                        if prior_codes[-n:] == codes[:n]), 0)
        if (current and prior_codes and not overlap
                or prior_codes and overlap == len(codes)
                or any(vehicles[row.code] != row for row in rows[:overlap])
                or any(row.code in vehicles for row in rows[overlap:])):
            raise OneCReadError("Страницы справочника «Автомобили» изменились или повторяются. Повторите синхронизацию.")
        vehicles.update((row.code, row) for row in rows[overlap:])
        if background:
            launcher.turn_unconfirmed = False
        prior_codes = codes
        yield chunk, rows[overlap:]


def _current_directory_pass(page, launcher, field, cancelled, witness, *, include_division):
    """Read the actual filtered directory once, never a status or activity report."""
    from .one_c_fleet_export import check_fleet_sample

    vehicles = []
    seen = set()
    pages = 0
    for chunk, rows in _verified_chunks(page, launcher, field, cancelled, current=True,
                                         background=True, include_division=True):
        pages += 1
        if chunk["gridId"] != witness["gridId"]:
            raise OneCReadError(_LAYOUT)
        for row in rows:
            code = "".join(row.code.split())
            if not code or code in seen or row.vin is None or (include_division and row.division is None):
                raise OneCReadError("Не подтверждены код или реквизиты автомобиля в справочнике 1С.")
            seen.add(code)
            vehicles.append(row)
    _check_cancelled(cancelled)
    launcher.collect_report(page)
    _verify_filter(field, True)
    check_fleet_sample(vehicles, witness)
    if not include_division:
        vehicles = [FleetVehicle(row.code, row.registration, row.model, row.registration_certificate, row.vin)
                    for row in vehicles]
    return tuple(vehicles), pages


def _read_fleet(page, launcher, field, cancelled, *, current, background=False, prefer_excel=False,
                evidence: FleetReadEvidence | None = None,
                include_division=False, native_format=None, native_caption=None) -> tuple[FleetVehicle, ...]:
    from playwright.sync_api import Error as BrowserError

    from .contract_check_browser import (
        FleetOutputUnavailable,
        NativeExportRestoreError,
        _address_matches,
        export_native_text,
    )
    from .contract_check_source import BASES, ContractSourceError
    from .one_c_fleet_export import parse_fleet_export

    base = next((base for base in BASES if _address_matches(page.url, base)), None)
    if not base:
        raise OneCReadError("Не подтверждён адрес базы справочника «Автомобили».")
    started = time.monotonic()
    options = dict(include_identity=True, current=current, background=background, include_division=True, direct=True)
    witness = _wait_chunk(page, launcher, field, cancelled, **options)

    def check_source() -> None:
        _check_cancelled(cancelled)
        launcher.collect_report(page)
        _verify_filter(field, current)
        if _grid_sample(field, **options) != witness:
            raise OneCReadError("Строки исходной формы «Автомобили» изменились во время вывода.")

    def validate_excel(data: bytes) -> tuple[tuple[FleetVehicle, ...], bool]:
        # Runs off the browser thread; check_source revalidates the filter, form and sample
        # on the owning thread before and after the workbook is parsed.
        from .fleet_excel import verify_fleet_excel

        rows = verify_fleet_excel(data, witness={**witness, "filterConfirmed": True},
                                  current=current, include_division=include_division)
        return rows, True

    def validate_text(text: str) -> tuple[tuple[FleetVehicle, ...], bool]:
        rows = parse_fleet_export(text, witness=witness, current=current, include_division=include_division)
        return rows, False

    try:
        try:
            vehicles, excel_verified = export_native_text(
                page, base=base, title="Автомобили", prefix=witness["gridId"].removesuffix("_Список"),
                check_source=check_source, cancelled=cancelled, native_format=native_format, native_caption=native_caption,
                validate_excel=validate_excel if prefer_excel else None,
                validate=validate_text,
            )
        except FleetOutputUnavailable:
            # Only the worker's guarded current catalogue may change pages. Never after
            # a failed export, a timeout or an unverified return from a native dialog.
            if not current or not background:
                raise
            check_source()
            logger.info("1C fleet %s: no list output command, reading current directory once", base)
            vehicles, pages = _current_directory_pass(page, launcher, field, cancelled, witness,
                                                       include_division=include_division)
            if evidence is not None:
                evidence.source = "grid"
                evidence.expected_count = witness.get("expectedCount")
            logger.info("1C fleet %s: current directory verified, pages=%d rows=%d elapsed_s=%.3f",
                        base, pages, len(vehicles), time.monotonic() - started)
            return vehicles
        if (excel_verified and evidence is not None and evidence.previous_codes is not None
                and witness.get("expectedCount") is None):
            codes = {"".join(row.code.split()) for row in vehicles}
            missing = evidence.previous_codes - codes
            if missing or not evidence.previous_codes:
                # The download and the return to this exact grid have already succeeded.
                # Distinguish real departures from a truncated XLSX, never import grid
                # rows instead of a rejected file or repeat the export.
                check_source()
                logger.info("1C fleet %s: checking XLSX against grid, previous=%d missing=%d",
                            base, len(evidence.previous_codes), len(missing))
                grid, pages = _current_directory_pass(page, launcher, field, cancelled, witness,
                                                      include_division=include_division)
                if {"".join(row.code.split()) for row in grid} != codes:
                    logger.warning("1C fleet %s: XLSX codes differ from grid, xlsx=%d grid=%d",
                                   base, len(codes), len(grid))
                    raise OneCReadError("Автомобили: коды из Excel не совпали со справочником 1С.")
                logger.info("1C fleet %s: XLSX codes verified on %d grid pages", base, pages)
    except NativeExportRestoreError as error:
        raise _FleetRestorePending(f"{base}, «Автомобили»: {error}") from None
    except ContractSourceError as error:
        raise OneCReadError(f"{base}, «Автомобили»: {error}") from None
    except BrowserError:
        raise OneCReadError(_LAYOUT) from None
    if evidence is not None:
        evidence.source = "xlsx" if excel_verified else "text"
        evidence.expected_count = witness.get("expectedCount")
    logger.info("1C fleet %s: %s directory verified, source=%s rows=%d elapsed_s=%.3f",
                base, "current" if current else "historical", "xlsx" if excel_verified else "text",
                len(vehicles), time.monotonic() - started)
    return vehicles
