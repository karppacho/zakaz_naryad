"""Read candidates from the active 1C order list and open a verified row."""

from __future__ import annotations

import logging
import re
import time
from contextlib import suppress
from datetime import datetime
from decimal import Decimal

from zakaz.domain import normalize_plate, source_vin
from zakaz.one_c_search import (
    OrderCandidate,
    OrderChoices,
    plate_matches_query,
    validated_plate,
    validated_plate_query,
)
from zakaz.one_c_worker import OneCReadError

logger = logging.getLogger(__name__)

_SEARCH = 'input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]:visible'
_CATALOG = '.toplineBoxTitle[title="Номенклатура"]:visible'
_BLOCKED = '#modalSurface:visible, #editDropDown:visible, [aria-modal="true"]:visible, [role="dialog"]:visible'
_ORDER_TITLES = {"заказ-наряд", "заказ-наряды"}
_SAVED_CARD_TITLE = re.compile(r"заказ-наряд\s+№?\s*[^*\s]+\s+от\s+\d{2}\.\d{2}\.\d{4}(?: \d{1,2}:\d{2}:\d{2})?")
_NUMBER = re.compile(r"[\w/-]{1,40}")
_PREFETCH_GRID_WAIT = 3
_SEARCH_CLEAR_WAIT = 12


class IncompleteOrderNumberResult(OneCReadError):
    """The visible filtered grid does not prove complete coverage."""


class NonUniqueOrderNumber(OneCReadError):
    """The full order number was absent or occurred more than once."""


class OrderNumberNotVisible(NonUniqueOrderNumber):
    """A fresh lookup can reveal a newly recorded document in an empty register."""


class OrderListNotReady(OneCReadError):
    """The register has not finished rendering its contents."""


class OrderSearchGridLoading(OneCReadError):
    """The already visible grid did not become ready before background search."""


class OrderNumberRowMismatch(OneCReadError):
    """The visible row disagrees with the indexed plate, timestamp or mileage."""

# Inspect only order fields. Interactive searches return rows for the selected
# vehicle; the nightly register also includes the plate for each order.
_LIST = r"""async (field, {plate, mode, expected, expectedPage, selected, allSelected, guardFocus,
                            attempt, closeButton, finishClear, registerClear, reopened}) => {
    const register = mode === 'register';
    const visible = e => e && e.checkVisibility({checkOpacity:true,checkVisibilityCSS:true})
        && [...e.getClientRects()].some(r => r.width > 0 && r.height > 0);
    const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(field.id)?.[1];
    const searchMark = Symbol.for('zakaz.orderListRead');
    const replacementMark = Symbol.for('zakaz.orderListReplacement');
    const nativeClearMark = Symbol.for('zakaz.orderListNativeClear');
    const pendingClear = field[nativeClearMark];
    if (mode === 'nativeClearPending') return {state:pendingClear ? 'pending' : 'none'};
    if (mode === 'disarmNativeClear') {
        if (pendingClear) {
            pendingClear.disarm();
            if (!pendingClear.started || pendingClear.noCommand()) pendingClear.release();
        }
        return {state:'ready'};
    }
    if (mode === 'nativeClearTimedOut') {
        if (pendingClear) pendingClear.waitExpired = true;
        return {state:'ready'};
    }
    if (mode === 'endRegisterClear') {
        if (registerClear && pendingClear?.registerClear === registerClear) pendingClear.stopListening();
        return {state:'ready'};
    }
    if (guardFocus && mode === 'searchCleared' && !field.isConnected) pendingClear?.release();
    if (!prefix || !visible(field) || field.readOnly || field.disabled || field.type !== 'text' ||
        field.closest('.grid, [role="dialog"], [contenteditable="true"]')) return {state:'unsupported'};
    const unique = nodes => nodes.length === 1 ? nodes[0] : null;
    const roots = [...document.querySelectorAll('.grid[id]')].filter(g =>
        visible(g) && g.id === prefix + '_Список');
    const grid = unique(roots);
    if (!grid) return {state:'unsupported'};
    const form = field.closest('[id^="page"]');
    const replacement = field[replacementMark];
    const sameForm = owner => owner?.grid === grid && owner.page === form;
    const filters = () => [...document.querySelectorAll('[id="'+prefix+'_СписокСостояниеПросмотра"] .trainItem')];
    const interactive = () => {
        const fields = [...document.querySelectorAll('input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]')]
            .filter(visible);
        const blocked = [...document.querySelectorAll('#modalSurface,#editDropDown,[aria-modal="true"],[role="dialog"]')]
            .some(visible);
        const focus = document.activeElement;
        const foreignEditor = guardFocus && focus !== field && focus !== (closeButton || pendingClear?.button) &&
            focus?.closest(
            'input:not([type="button"]):not([readonly]),textarea,select,[contenteditable="true"],[role="textbox"]'
        );
        return !blocked && !foreignEditor && fields.length === 1 && fields[0] === field && !filters().some(visible);
    };
    // Validate the handoff even while the clear is repainting the grid.
    if (mode === 'watchEmpty' && (!sameForm(replacement) || replacement.plate !== plate ||
        !replacement.cleared || field.value || field[searchMark] || document.activeElement !== field ||
        !interactive())) return {state:'unsupported'};
    if (guardFocus && mode === 'searchCleared') {
        if (!sameForm(pendingClear) || pendingClear.interrupted || !pendingClear.sameTab() ||
            (field.value && field.value !== pendingClear.previousValue)) {
            pendingClear?.release();
            return {state:'unsupported'};
        }
        if (!interactive()) return {state:'unsupported'};
        if (!pendingClear.started) return {state:'unacknowledged'};
    }
    if (mode === 'ownSearch') {
        const owner = field[searchMark];
        if (!sameForm(owner) || owner.plate !== plate || field.value !== plate || !interactive() ||
            (selected && document.activeElement !== field)) return {state:'unsupported'};
        if (!owner.monitoringInput) {
            const relinquish = event => {
                if (!event.isTrusted && field[searchMark] === owner && !field[replacementMark]) return;
                field.removeEventListener('input', relinquish);
                if (field[searchMark] !== owner) return;
                const pending = field[replacementMark];
                if (pending?.owner === owner) {
                    if (event.isTrusted && event.inputType === 'deleteContentBackward' && field.value === '') {
                        pending.cleared = true;
                        field.addEventListener('input', () => { pending.cleared = false; }, {once:true});
                    } else {
                        delete field[replacementMark];
                    }
                }
                owner.observer?.disconnect();
                delete field[searchMark];
            };
            field.addEventListener('input', relinquish);
            owner.monitoringInput = true;
        }
        return {state:'applied'};
    }
    const gridBusy = () => grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]');
    const waiting = () => guardFocus && mode === 'searchCleared' && pendingClear?.waitExpired
        ? 'unacknowledged' : 'loading';
    if (gridBusy()) return {state:waiting()};
    const visiblePart = selector => unique([...grid.querySelectorAll(selector)].filter(visible));
    const header = visiblePart(':scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine');
    const body = visiblePart(':scope > .gridContent > .gridBody');
    if (!header || !body) return {state:waiting()};
    const text = e => (e?.innerText || '').replace(/\s+/g,' ').trim();
    const cells = line => [...line.children].filter(e => e.classList.contains('gridBox'));
    const columns = cells(header);
    const captions = columns.map(e => visible(e) ? text(e).toLowerCase().replace(/ё/g,'е') : '');
    const index = (...labels) => {
        const found = captions.flatMap((c,i) => labels.includes(c) ? [i] : []);
        return found.length === 1 ? found[0] : -1;
    };
    const num = index('номер','номер документа'), date = index('дата','дата документа','дата заказ-наряда'),
        car = index('транспортное средство','автомобиль','тс','госномер','гос. номер','гос.номер'),
        km = index('пробег','пробег, км'), work = index('работа','работы','автоработы'),
        reason = index('причина обращения','причина обращения (неисправности)'),
        total = index('сумма','сумма документа','итого','сумма ремонта итого'), vin = index('vin');
    if ([num,date,car].includes(-1)) return {state:'unsupported'};
    const orderHeadings = [...document.querySelectorAll('.toplineBoxTitle,h1,h2,[role="heading"]')]
        .filter(e=>visible(e) && /^(заказ-наряд|заказ-наряды)$/i.test(text(e) || e.title));
    if (!orderHeadings.length || orderHeadings.some(e =>
        e.closest('[id^="page"]') !== field.closest('[id^="page"]') ||
        (e.title && e.title !== text(e) && text(e)))) return {state:'unsupported'};
    if (grid.closest('[id^="page"]') !== field.closest('[id^="page"]')) return {state:'unsupported'};
    if (mode === 'navigationReady' &&
        ![...body.children].some(row => visible(row) && row.matches('.gridLine,.gridLineEmpty')))
        return {state:'loading'};
    // A watch reserves the next query before typing. Only ownSearch confirms
    // it and installs the listener that detects subsequent operator input.
    const activeSearch = field[searchMark];
    if (field.value && ['identity','navigationReady','watch','watchFresh','watchClear'].includes(mode)
        && (!activeSearch?.monitoringInput || !sameForm(activeSearch) || activeSearch.plate !== field.value))
        return {state:'operatorSearch'};
    const orderTitle = text(orderHeadings[0]) || orderHeadings[0].title;
    if (register && orderHeadings.some(e=>(text(e) || e.title) !== orderTitle
        || e.closest('[id^="page"]') !== field.closest('[id^="page"]'))) return {state:'unsupported'};
    if (mode === 'identity' || mode === 'navigationReady') return {state:'ready'};
    if (mode === 'beforeSearch' || mode === 'submitSearch') {
        const owner = field[searchMark];
        const replacing = mode === 'beforeSearch' && sameForm(replacement) && replacement.plate === plate &&
            replacement.owner === owner && owner?.plate === field.value;
        const ready = interactive() && field.value === expected && sameForm(owner) &&
            (replacing || owner.plate === plate) && (!selected || document.activeElement === field) &&
            (!allSelected || (field.selectionStart === 0 && field.selectionEnd === field.value.length)) &&
            (mode !== 'submitSearch' || owner.monitoringInput);
        return {state:ready ? 'ready' : 'unsupported'};
    }
    const orderNumberLookup = /^[0-9]{11}$/.test(plate);
    if (orderNumberLookup && [...document.querySelectorAll('[id="'+prefix+'_СписокСостояниеПросмотра"] .trainItem')].some(visible))
        return {state:'unsupported'};
    const nav = grid.parentElement.querySelector('[id="vertButtonScroll_' + grid.id + '"]');
    const turn = name => nav && unique([...nav.querySelectorAll('.turn')].filter(e=>e.title === name && visible(e)));
    const first = turn('В начало'), next = turn('Следующая страница');
    if (nav && !(first && next)) return {state:'unsupported'};
    const atStart = !first || first.classList.contains('disabled');
    const atEnd = !next || next.classList.contains('disabled');
    // 1C marks occurrences only after applying its search to the list.
    const highlighted = () => [...body.querySelectorAll('.gridBoxText b span')].some(e => text(e) === plate);
    const shownRows = () => [...body.children].filter(e => e.matches('.gridLine,.gridLineEmpty') && visible(e));
    const monitoringFilter = mode === 'watchFilter' || mode === 'filterRefreshed';
    const guardedClear = guardFocus && ['watchClear','searchCleared'].includes(mode);
    const mark = monitoringFilter ? Symbol.for('zakaz.orderFilterRefresh') :
        guardedClear ? nativeClearMark : searchMark;
    const rowsRefreshed = watch => {
        const lines = shownRows();
        return lines.length !== watch.count || lines.some(row => watch.previous.get(row) !== text(row));
    };
    if (mode === 'filterRefreshed') {
        const watch = field[mark];
        // Some 1C builds update the header before refreshing the rows.
        return {state:watch?.changed && (!watch.attempt || rowsRefreshed(watch)) ? 'ready' : 'loading'};
    }
    if (mode === 'searchCleared') {
        const lines = shownRows();
        const rendered = lines.some(e => e.matches('.gridLine:not(.gridLineEmpty)')) ||
            (atStart && atEnd && lines.some(e => e.classList.contains('gridLineEmpty')));
        const stillMarked = [...body.querySelectorAll('.gridBoxText b span')].some(e => visible(e) && text(e));
        const watch = field[mark];
        const newRows = watch?.oldRows && (lines.length !== watch.oldRows.length ||
            lines.some((e,i) => e !== watch.oldRows[i][0] || text(e) !== watch.oldRows[i][1]));
        const ready = nav && field.value === '' && watch?.plate === '' && watch.changed && newRows && rendered && !stillMarked;
        if (ready && guardedClear && finishClear) {
            watch.release();
            // Only a register read leaves the list for a different catalogue.
            // Do not blur an operator's editor or a field reselected after the click.
            if (registerClear && watch.clicked) {
                if (document.activeElement === field) field.blur();
                if (watch.hiddenChip && !field.value)
                    field[Symbol.for('zakaz.registerCleared')] = {attempt:registerClear, grid, page:form,
                        chip:watch.hiddenChip};
            }
        }
        return {state:ready ? 'ready' : waiting()};
    }
    if (register) {
        if (!nav || !visible(nav)) return {state:'unsupported'};
        if (field.value.trim() || filters().some(visible))
            return {state:'filtered', search:!!field.value.trim()};
        if ([...body.querySelectorAll('.gridBoxText b span')].some(e=>visible(e) && text(e)))
            return {state:'loading'};
    }
    if (mode === 'watchEmpty') mode = 'watchFresh';
    if (guardFocus && !field.value && ['watch','watchFresh'].includes(mode) &&
        [...body.querySelectorAll('.gridBoxText b span')].some(e => visible(e) && text(e)))
        return {state:'staleHighlight'};
    // On the native toolbar, deleting text does not necessarily remove the applied filter.
    if (nav && field.value && (mode === 'watchFresh' || (mode === 'watch' && field.value !== plate)))
        return {state:'clear'};
    if (mode === 'watchClear' && (!nav || field.value !== plate)) return {state:'unsupported'};
    if (['watch','watchFilter','watchFresh','watchClear'].includes(mode)) {
        const reuse = mode === 'watch';
        const clearing = mode === 'watchClear';
        let watch = field[mark];
        if (guardedClear) {
            const clearId = field.id.replace(/_i0$/, '_CLR');
            const control = unique([...document.querySelectorAll('[id="'+clearId+'"]')]);
            if (watch || !interactive() || control !== closeButton || !visible(control) ||
                control.disabled || control.getAttribute('aria-disabled') === 'true' ||
                !activeSearch?.monitoringInput || !activeSearch.changed || !sameForm(activeSearch) ||
                control.closest('[id^="page"]') !== form)
                return {state:'unsupported'};
        }
        if (!monitoringFilter) {
            delete field[replacementMark];
            // Until Backspace actually clears the input, a failed click or selection
            // must leave the previous search and its operator-input listener intact.
            if (!clearing && field.value && field.value !== plate && watch?.monitoringInput) {
                field[replacementMark] = {plate, grid, page:form, owner:watch};
                return {state:'replace',native:!!nav};
            }
        }
        if (reuse && nav && watch?.monitoringInput && field.value === plate && highlighted()) {
            watch?.observer?.disconnect();
            watch.changed = true;
            return {state:'applied'};
        }
        if (reuse && watch && watch.plate === plate && watch.changed && field.value === plate)
            return {state:'applied'};
        watch?.observer?.disconnect();
        watch = {plate:clearing ? '' : plate,changed:false,grid,page:form};
        if (monitoringFilter && attempt) {
            if (reopened && !reopened.owns(field)) return {state:'filtered'};
            // Bind the sole default chip and exact close button to this register read.
            const chip = unique(filters());
            if (!visible(chip) || text(chip) !== 'Сегодня' || !visible(closeButton) ||
                closeButton.closest('.trainItem') !== chip) return {state:'filtered'};
            const before = shownRows();
            Object.assign(watch, {attempt, chip, grid, count:before.length,
                previous:new WeakMap(before.map(row => [row, text(row)]))});
        }
        if (clearing) watch.oldRows = shownRows().map(e => [e,text(e)]);
        watch.observer = new MutationObserver(records => {
            if (!monitoringFilter && !guardedClear && field.value !== watch.plate) return;
            for (const record of records) {
                const node = record.target.nodeType === 1 ? record.target : record.target.parentElement;
                const root = node?.closest('.grid[id]');
                const replaced = [...record.addedNodes].some(n => n.nodeType === 1 &&
                    (n.id === grid.id || n.querySelector('[id="' + grid.id + '"]')));
                const inRows = node?.closest(clearing ? '.gridBody' : '.gridBody,.gridContent');
                const replacedBody = clearing && root?.id === grid.id && [...record.addedNodes]
                    .some(n => n.nodeType === 1 && (n.matches('.gridBody') || n.querySelector('.gridBody')));
                if ((root?.id === grid.id && inRows) || replacedBody || replaced) {
                    if (guardedClear) watch.gridTouched = true;
                    if (!guardedClear || field.value === watch.plate) watch.changed = true;
                    if (monitoringFilter) watch.observer.disconnect();
                    break;
                }
            }
        });
        if (guardedClear) {
            const selectedTabs = () => [...document.querySelectorAll('#openedCell_cont .openedItem.select')]
                .filter(visible);
            const tabs = selectedTabs();
            const sameTab = () => tabs.length <= 1 && selectedTabs().length === tabs.length &&
                selectedTabs().every((tab, i) => tab === tabs[i]);
            const stillOwned = () => !watch.interrupted && field.isConnected && grid.isConnected &&
                closeButton.isConnected && document.getElementById(closeButton.id) === closeButton &&
                document.getElementById(grid.id) === grid &&
                field.closest('[id^="page"]') === form && field[searchMark] === activeSearch &&
                field.value === plate && interactive() && sameTab();
            const reject = event => {
                watch.interrupted = true;
                event.preventDefault();
                event.stopImmediatePropagation();
            };
            const start = event => {
                if (!event.isTrusted || !stillOwned()) reject(event);
                else watch.started = true;
            };
            const mouseDown = event => {
                if (!event.isTrusted || !watch.started || !stillOwned()) reject(event);
                else watch.mouseDown = true;
            };
            const click = event => {
                if (!event.isTrusted || !watch.started || watch.interrupted || !interactive() || !sameTab())
                    reject(event);
                else watch.clicked = true;
            };
            const edit = event => {
                if (!watch.started || field.value || event.isTrusted) watch.interrupted = true;
            };
            const takeover = event => {
                if (event.isTrusted && (event.type !== 'pointerdown' || watch.started ||
                    !closeButton.contains(event.target))) watch.interrupted = true;
            };
            if (registerClear) watch.hiddenChip = unique(filters());
            const events = registerClear ? ['pointerdown','keydown','beforeinput','wheel','visibilitychange'] : [];
            for (const event of events) document.addEventListener(event, takeover, true);
            const stopListening = () => {
                for (const event of events) document.removeEventListener(event, takeover, true);
            };
            const disarm = () => {
                closeButton.removeEventListener('pointerdown', start, true);
                closeButton.removeEventListener('mousedown', mouseDown, true);
                closeButton.removeEventListener('click', click, true);
            };
            const release = () => {
                watch.observer.disconnect();
                disarm();
                stopListening();
                field.removeEventListener('input', edit, true);
                if (field[mark] === watch) delete field[mark];
            };
            const noCommand = () => !watch.mouseDown && !watch.clicked && !watch.gridTouched && !gridBusy() && stillOwned();
            Object.assign(watch, {button:closeButton, previousValue:plate, sameTab, disarm, release, noCommand,
                registerClear, stopListening});
            closeButton.addEventListener('pointerdown', start, {capture:true,once:true});
            closeButton.addEventListener('mousedown', mouseDown, {capture:true,once:true});
            closeButton.addEventListener('click', click, {capture:true,once:true});
            field.addEventListener('input', edit, true);
        }
        watch.observer.observe(document.body,{childList:true,characterData:true,subtree:true});
        field[mark] = watch;
        return {state:'submit',native:!!nav};
    }
    if (!register && (field.value !== plate || !field[mark]?.changed || field[mark].plate !== plate))
        return {state:'loading'};
    const translate = {A:'А',B:'В',E:'Е',K:'К',M:'М',H:'Н',O:'О',P:'Р',C:'С',T:'Т',Y:'У',X:'Х'};
    const norm = s => s.toUpperCase().replace(/[ABEKMHOPCTYX]/g,c=>translate[c]).replace(/[\s-]/g,'');
    const vehiclePlate = s => {
        const hit=/^(\s*[АВЕКМНОРСТУХABEKMHOPCTYX][\s-]*\d{3}(?:[\s-]*[АВЕКМНОРСТУХABEKMHOPCTYX]){2}[\s-]*\d{2,3})(?=$|[\s,;/(-])/i.exec(s);
        return hit ? norm(hit[1]) : '';
    };
    const numberLookup = /^[0-9]{3}$/.test(plate);
    const rows = [], targets = [], pageKeys = [];
    const headerIds = columns.map(c=>c.getAttribute('colindex'));
    const tagged = headerIds.some(id=>id !== null);
    const checkedColumns = orderNumberLookup ? [num,date,car,km] : [num,date,car,km,reason,work,total];
    if ((register || orderNumberLookup) && tagged && checkedColumns.some(i=>i>=0 &&
            (!/^\d+$/.test(headerIds[i]) || headerIds.indexOf(headerIds[i]) !== headerIds.lastIndexOf(headerIds[i]))))
        return {state:'unsupported'};
    // VIN is optional in a saved list layout. Read only the visible cell under its own header.
    const vinValue = rowCells => {
        if (vin < 0) return null;
        let cell;
        if (tagged) {
            const id = headerIds[vin];
            if (!/^\d+$/.test(id) || headerIds.indexOf(id) !== headerIds.lastIndexOf(id)) return null;
            cell = unique(rowCells.filter(c=>c.getAttribute('colindex') === id));
        } else if (!rowCells.some(c=>c.hasAttribute('colindex'))) {
            cell = rowCells[vin];
        }
        return visible(cell) ? text(cell) : null;
    };
    let unread = false;
    const lines = [...body.children].filter(e=>e.classList.contains('gridLine') && visible(e)
        && !((register || orderNumberLookup) && e.classList.contains('gridLineEmpty')));
    if (nav && lines.length && !register && !highlighted()) return {state:'loading'};
    if ((register || orderNumberLookup) && [...body.children].some(e=>visible(e) && !e.matches('.gridLine,.gridLineEmpty')))
        return {state:'unsupported'};
    if ((register || orderNumberLookup) && lines.length && [...body.children].some(e=>visible(e) && e.classList.contains('gridLineEmpty')))
        return {state:'loading'};
    if (orderNumberLookup && [...body.children].some(e=>e.matches('.gridLine:not(.gridLineEmpty)') && !visible(e)))
        return {state:'partial'};
    if (nav && !lines.length && !(atStart && atEnd && (register
            ? shownRows().some(e=>e.classList.contains('gridLineEmpty'))
            : body.querySelector(':scope > .gridLineEmpty'))))
        return {state:'loading'};
    // A transient blank grid is not a negative result for a document.
    if (orderNumberLookup && !lines.length && (!nav || !visible(nav) || filters().length ||
            !shownRows().some(e=>!e.hidden && e.classList.contains('gridLineEmpty'))))
        return {state:'partial'};
    if (lines.length > 200) return {state:'partial'};
    for (const line of lines) {
        const rowCells = cells(line);
        let values = rowCells;
        if ((register || orderNumberLookup) && tagged) {
            // Native grids may omit off-screen columns. Join by the actual 1C
            // column index; a missing required cell cannot be treated as empty.
            const ids = values.map(c=>c.getAttribute('colindex'));
            if (ids.some(id=>!/^\d+$/.test(id)) || new Set(ids).size !== ids.length) return {state:'partial'};
            const byId = new Map(values.map((c,i)=>[ids[i],c]));
            values = headerIds.map(id=>byId.get(id));
        } else if ((register || orderNumberLookup) && values.some(c=>c.hasAttribute('colindex'))) return {state:'partial'};
        const get = i => i >= 0 && visible(values[i]) ? text(values[i]) : '';
        if (values.length !== columns.length) {unread=true; continue;}
        if ((register || orderNumberLookup) && checkedColumns.some(i=>i>=0 && !visible(values[i])))
            return {state:'partial'};
        const vehicle = vehiclePlate(get(car));
        if (orderNumberLookup) {
            const number = get(num), day = get(date);
            if (!vehicle || !number || number.length>40 || !/^\d{2}\.\d{2}\.\d{4} \d{1,2}:\d{2}:\d{2}$/.test(day))
                return {state:'partial'};
            rows.push({number,date:day,plate:vehicle,mileage:get(km)});
            targets.push(values[num]);
            continue;
        }
        if (numberLookup) {
            // A page can contain hits exclusively in other columns, or the
            // same car repeated for many repairs. Both still advance the list.
            const number = get(num), day = get(date);
            if (!visible(values[car]) || !number || !day) {unread=true; continue;}
            pageKeys.push([number,day,vehicle]);
            if (vehicle && vehicle.slice(1,4) === plate) rows.push(vehicle);
            continue;
        }
        if (!register && !vehicle) {unread=true; continue;}
        if (!register && vehicle !== plate) continue;
        if (register && !vehicle) {
            // Keep an identity for pagination even on a page of unsupported plates.
            rows.push({number:get(num),date:get(date),plate:''});
            continue;
        }
        const vinText = vinValue(rowCells);
        const row = {number:get(num),date:get(date),mileage:get(km),works:get(work),total:get(total),
            vin:vinText && /^[A-HJ-NPR-Z0-9]{17}$/i.test(vinText) ? vinText.toUpperCase() : null};
        if (register) {
            row.plate = vehicle;
            row.vinObserved = vinText !== null;
        }
        row.reason = reason >= 0 && visible(values[reason])
            ? get(reason).slice(0, 512).replace(/[\uD800-\uDBFF]$/, '') : null;
        if (!row.number || !row.date || row.number.length > 40 || row.date.length > 28 ||
            row.works.length > 240 || row.mileage.length > 16) {unread=true; continue;}
        rows.push(row);
        targets.push(values[num]);
    }
    const scrolled = [body, grid, ...grid.querySelectorAll('.gridContent')].some(e =>
        ['scroll','auto'].includes(getComputedStyle(e).overflowY) && e.scrollHeight > e.clientHeight + 2);
    const complete = !unread && !scrolled && lines.length < 200;
    const result = {state:'rows',rows,complete,atStart,atEnd};
    if (register) {
        const fields = {number:num,date,plate:car,mileage:km,works:work,total,reason,vin};
        result.headers = captions.filter(Boolean);
        result.columns = Object.fromEntries(Object.entries(fields).filter(([,i])=>i >= 0)
            .map(([field,i])=>[field,captions[i]]));
        result.title = orderTitle;
        result.prefix = prefix;
        const hidden = filters();  // Visible filters were rejected above.
        const removed = field[Symbol.for('zakaz.orderFilterRefresh')];
        result.hiddenFilters = hidden.length;
        result.staleToday = !!attempt && removed?.attempt !== attempt && hidden.length === 1 &&
            hidden[0].textContent.trim() === 'Сегодня';
        result.retainedToday = !!attempt && removed?.attempt === attempt && removed.changed &&
            hidden.length === 1 && hidden[0] === removed.chip && removed.grid === grid &&
            hidden[0].textContent.trim() === 'Сегодня' && rowsRefreshed(removed);
    }
    if (numberLookup) {
        // Only a page fingerprint crosses the frame for non-matching rows.
        const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(JSON.stringify(pageKeys)));
        result.pageId = Array.from(new Uint8Array(digest), x => x.toString(16).padStart(2, '0')).join('');
    }
    if (mode === 'first' || mode === 'next') {
        if (JSON.stringify(rows) !== JSON.stringify(expected) || (numberLookup && result.pageId !== expectedPage)) return null;
        return mode === 'first' ? (!atStart && first) || null : (!atEnd && next) || null;
    }
    if (mode !== 'open') return result;
    if (!complete || (orderNumberLookup && (!atStart || !atEnd)) || JSON.stringify(rows) !== JSON.stringify(expected)) return null;
    const target = targets[selected];
    if (!target || !visible(target) || target.querySelector('input,button,a,textarea,select,[contenteditable="true"]')) return null;
    return target;
}"""


# The catalog and the order journal share a search-control suffix. Only leave a
# positively identified, idle catalog, and bind the transition to the same 1C
# frame and selected application tab. No Playwright foreground click is needed.
_CATALOG_NAVIGATION = r"""() => {
    const show = e => e?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...e.getClientRects()].some(r => r.width && r.height);
    const all = (selector, root = document) => [...root.querySelectorAll(selector)].filter(show);
    const one = nodes => nodes.length === 1 ? nodes[0] : null;
    const clean = value => (value || '').replace(/\s+/g,' ').trim();
    const catalog = 'Номенклатура', orders = /^заказ-наряды?$/i;
    const tabBar = one(all('#openedCell_cont'));
    if (!tabBar) return null;
    const tabs = () => all('.openedItem.dots[id^="openedCell_cmd_"]', tabBar);
    const selected = () => all('.openedItem.select', tabBar);
    const labels = tab => {
        const captions = all(':scope > .openedItemTitle', tab);
        return [...(captions.length ? captions.map(node => node.innerText) : [tab.innerText]),
            tab.title, tab.getAttribute('aria-label')].map(clean).filter(Boolean);
    };
    const matching = () => tabs().filter(tab => labels(tab).some(label => orders.test(label)));
    const heading = () => one(all('.toplineBoxTitle'));
    const search = () => one(all('input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]'));
    const editing = e => e?.closest('input:not([type="button"]):not([readonly]),textarea,select,' +
        '[contenteditable]:not([contenteditable="false"]),[role="textbox"]');
    let interrupted = false;
    const blocked = () => interrupted || !tabBar.isConnected || one(all('#openedCell_cont')) !== tabBar ||
        all('#modalSurface,#authWindow,#editDropDown,[aria-modal="true"],[role="dialog"],' +
            'input[type="password"],input[id$="_Номер_i0"],input[id$="_ТС1_i0"],[contenteditable="true"]').length;
    const origin = one(selected()), originField = search();
    const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(originField?.id)?.[1];
    if (!origin || !tabs().includes(origin) || !prefix) return null;
    const local = suffix => one(all('[id="'+prefix+'_'+suffix+'"]'));
    const catalogGrid = local('Список');
    const cleanCatalog = () => {
        const title = heading();
        return !blocked() && !editing(document.activeElement) &&
            one(selected()) === origin && labels(origin).includes(catalog) &&
            labels(origin).every(label => label === catalog) &&
            title?.title === catalog && (!clean(title.innerText) || clean(title.innerText) === catalog) &&
            search() === originField && !originField.value && originField.type === 'text' &&
            !originField.disabled && !originField.readOnly && catalogGrid?.matches('.grid') &&
            local('Список') === catalogGrid && !catalogGrid.closest('[aria-busy="true"]') &&
            !catalogGrid.querySelector('[aria-busy="true"]') &&
            title.closest('[id^="page"]') === originField.closest('[id^="page"]') &&
            catalogGrid.closest('[id^="page"]') === originField.closest('[id^="page"]') &&
            !all('[id="'+prefix+'_СписокСостояниеПросмотра"] .trainItem,' +
                '[id^="'+prefix+'_Фильтр"].checkbox.select,.grid input').length &&
            !['ФильтрСклад_i0','ПоискПоШтрихкоду_i0'].some(id => local(id)?.value);
    };
    if (!cleanCatalog()) return null;
    const orderTabs = matching();
    if (orderTabs.length > 1 || orderTabs.some(tab => !labels(tab).every(label => orders.test(label))))
        return null;
    let target = orderTabs[0];
    const exact = (selector, title) => all(selector).filter(element => clean(element.innerText) === title);
    const service = () => one(exact('#themesCellLimiter .themeBox .themeBoxName', 'Автосервис'));
    const commands = () => all('.functionItem > .functionItemBox').filter(el => orders.test(clean(el.innerText)));
    const click = (node, stillSafe) => {
        if (!node || !stillSafe() ||
            node.closest(':disabled,[aria-disabled="true"],.disabled,[inert],a[href],label') ||
            node instanceof HTMLButtonElement && node.form && node.type === 'submit') return false;
        const rect = node.getBoundingClientRect();
        const options = {view:window, bubbles:true, cancelable:true, button:0, detail:1,
            clientX:rect.left + rect.width / 2, clientY:rect.top + rect.height / 2};
        const hit = document.elementFromPoint(options.clientX, options.clientY);
        if (!hit || !node.contains(hit)) return false;
        for (const [type, buttons] of [['pointerdown',1],['mousedown',1],['pointerup',0],
                ['mouseup',0],['click',0]]) {
            if (!show(node) || !stillSafe()) break;
            const event = type.startsWith('pointer')
                ? new PointerEvent(type, {...options, buttons, pointerId:1, pointerType:'mouse', isPrimary:true})
                : new MouseEvent(type, {...options, buttons});
            hit.dispatchEvent(event);
        }
        return true;
    };
    const events = ['pointerdown','click','keydown','beforeinput','input','change','wheel','visibilitychange'];
    const note = event => { if (event.isTrusted) interrupted = true; };
    for (const event of events) document.addEventListener(event, note, true);
    const menuState = () => !cleanCatalog() || matching().length || commands().length > 1 ? 'blocked' :
        commands().length === 1 ? 'ready' : 'wait';
    return {
        start: () => {
            if (target) return click(target, () => cleanCatalog() && one(matching()) === target) ? 'orders' : null;
            if (menuState() === 'ready') return 'menu';
            const theme = service();
            return click(theme, () => menuState() === 'wait' && service() === theme) ? 'menu' : null;
        },
        menuState,
        open: () => {
            const command = one(commands());
            return click(command, () => menuState() === 'ready' && one(commands()) === command);
        },
        state: () => {
            const matches = matching(), active = selected();
            if (blocked() || active.length > 1 || matches.length > 1 ||
                matches.some(tab => !labels(tab).every(label => orders.test(label))) ||
                (target && one(matches) !== target)) return {state:'blocked'};
            target ??= one(matches);
            if (active.some(tab => tab !== origin && tab !== target)) return {state:'blocked'};
            if (!target || active[0] !== target) return {state:'wait'};
            const title = heading(), field = search();
            if (title && title.title !== catalog && !orders.test(clean(title.title || title.innerText)))
                return {state:'blocked'};
            if (!title || !orders.test(clean(title.title || title.innerText)) || !field || field === originField)
                return {state:'wait'};
            if (title.closest('[id^="page"]') !== field.closest('[id^="page"]') ||
                (editing(document.activeElement) && document.activeElement !== field)) return {state:'blocked'};
            return {state:'field', id:field.id};
        },
        dispose: () => {
            for (const event of events) document.removeEventListener(event, note, true);
        },
    };
}"""


def _orders_from_catalog(page, frame, launcher, cancelled):
    from playwright.sync_api import Error as BrowserError

    error = "Не удалось безопасно перейти из «Номенклатуры» в список «Заказ-наряд»."
    navigation = None

    def wait_for(read, pending):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            _check_cancelled(cancelled)
            launcher.collect_report(page)
            state = read()
            if state != pending:
                return state
            page.wait_for_timeout(100)
        raise OrderListNotReady(error)

    try:
        navigation = frame.evaluate_handle(_CATALOG_NAVIGATION)
        _check_cancelled(cancelled)
        step = navigation.evaluate("nav => nav?.start()")
        if step == "menu":
            if wait_for(lambda: navigation.evaluate("nav => nav.menuState()"), "wait") != "ready":
                raise OneCReadError(error)
            _check_cancelled(cancelled)
            if not navigation.evaluate("nav => nav.open()"):
                raise OneCReadError(error)
        elif step != "orders":
            raise OneCReadError(error)

        def find_ready_field():
            state = navigation.evaluate("nav => nav.state()")
            if state["state"] == "blocked":
                raise OneCReadError(error)
            if state["state"] != "field" or not re.fullmatch(r"form\d+_\w+", state["id"]):
                return None
            field = frame.locator(f'input[id="{state["id"]}"]:visible')
            if field.count() == 1 and _scan(field, "", "navigationReady")["state"] in {"ready", "operatorSearch"}:
                if navigation.evaluate("nav => nav.state()") == state:
                    return field
            return None

        return wait_for(find_ready_field, None)
    except BrowserError:
        raise OneCReadError(error) from None
    finally:
        if navigation is not None:
            with suppress(BrowserError):
                try:
                    navigation.evaluate("nav => nav?.dispose()")
                finally:
                    navigation.dispose()


def _check_cancelled(cancelled):
    if cancelled.is_set():
        raise OneCReadError("Чтение истории 1С отменено. Отправьте госномер ещё раз.")


def _prefetch_list_state(page, field, cancelled, controls, filters):
    # A busy grid can finish rendering without another navigation or search.
    # Do not let a locator retarget an operator's new field or grid while waiting.
    search = field.element_handle(timeout=3500)
    try:
        scope = search.evaluate_handle("""field => {
            const grid = document.getElementById(field.id.split('_')[0] + '_Список');
            const form = field.closest('[id^="page"]');
            return () => field.isConnected && grid?.isConnected && document.getElementById(grid.id) === grid
                && field.closest('[id^="page"]') === form;
        }""")
        try:
            state = _scan(search, "", "identity")["state"]
            if state != "loading":
                return state, False
            deadline = time.monotonic() + _PREFETCH_GRID_WAIT
            while True:
                _check_cancelled(cancelled)
                if (not scope.evaluate("same => same()") or controls(_BLOCKED)
                        or len(controls(_SEARCH)) != 1 or filters.count()):
                    raise OneCReadError("Поле поиска или отбор в списке заказ-нарядов 1С изменились.")
                if state != "loading":
                    return state, True
                if time.monotonic() >= deadline:
                    raise OrderSearchGridLoading("Список заказ-нарядов 1С ещё загружается.")
                page.wait_for_timeout(100)
                state = _scan(search, "", "identity")["state"]
        finally:
            scope.dispose()
    finally:
        search.dispose()


def _list_field(page, launcher, cancelled, *, verify_filter_refresh=False, register_attempt=None,
                protect_search=False, home_transition=None, wait_for_ready=False, visible_only=False, reopened=None):
    _check_cancelled(cancelled)
    launcher.collect_report(page)

    def working_frames():
        return [frame for frame in page.frames if launcher.allowed_url(frame.url) and not launcher.login_url(frame.url)]

    def controls(selector):
        return [node for frame in working_frames() for node in frame.locator(selector).all()]

    def wait_for_controls(get_controls, seconds=8):
        until = time.monotonic() + seconds
        while time.monotonic() < until:
            _check_cancelled(cancelled)
            launcher.collect_report(page)
            if controls(_BLOCKED):
                raise OneCReadError("Закройте дополнительное окно 1С перед чтением заказ-нарядов.")
            nodes = get_controls()
            if nodes:
                return nodes
            page.wait_for_timeout(200)
        return []

    def order_fields():
        # The fleet directory uses the same native search field as repair orders.
        if controls('.toplineBoxTitle[title="Автомобили"]:visible'):
            return []
        return controls(_SEARCH)

    def ready_order_fields():
        fields = order_fields()
        if len(fields) == 1 and _scan(fields[0], "", "identity")["state"] not in {"ready", "operatorSearch"}:
            return []
        return fields

    if controls(_BLOCKED):
        raise OneCReadError("Закройте дополнительное окно 1С перед чтением заказ-нарядов.")
    catalogs = [frame for frame in working_frames() if frame.locator(_CATALOG).count()]
    if visible_only:
        if catalogs or len(order_fields()) != 1:
            raise OrderSearchGridLoading("После фонового PDF список заказ-нарядов 1С ещё не подтверждён.")
        fields = order_fields()
    elif home_transition is not None:
        # A dedicated reader owns a single transition. Never fall through to
        # the generic menu path after an ambiguous or delayed acknowledgement.
        if catalogs or controls(_SEARCH):
            raise OneCReadError("Изменилась начальная страница 1С.")
        home_transition()
        fields = wait_for_controls(ready_order_fields, seconds=20)
    elif catalogs:
        # A caller preparing to create an order is not a read-only recovery.
        if not (protect_search or register_attempt):
            raise OneCReadError("Откройте список «Заказ-наряд» в 1С перед созданием заказа.")
        try:
            if len(catalogs) != 1 or len(controls(_SEARCH)) != 1:
                raise OneCReadError("Не удалось однозначно определить активный список 1С.")
            fields = [_orders_from_catalog(page, catalogs[0], launcher, cancelled)]
        except OneCReadError as error:
            if register_attempt:
                error.register_stage = "catalog_navigation"
            raise
    else:
        fields = order_fields()
    if not fields and home_transition is None and not visible_only:
        captions = controls(".toplineBoxTitle:visible") or controls("#openedCell_cont .openedItem.select:visible")
        titles = [" ".join((node.get_attribute("title") or node.inner_text()).split()).casefold() for node in captions]
        if len(titles) > 1 or any(
            title not in _ORDER_TITLES | {"начальная страница", "автомобили"}
            and not _SAVED_CARD_TITLE.fullmatch(title) for title in titles
        ):
            raise OneCReadError("Не удалось безопасно перейти в список «Заказ-наряд» из открытой формы 1С.")
        tabs = [tab for tab in controls('#openedCell_cont .openedItem.dots[id^="openedCell_cmd_"]:visible')
                if tab.inner_text().strip().casefold() in _ORDER_TITLES]
        if not tabs:
            menu = [node for node in controls('#themesCellLimiter .themeBox .themeBoxName:visible')
                    if node.inner_text().strip() == "Автосервис"]
            if len(menu) == 1:
                menu[0].click(timeout=3500)
                tabs = wait_for_controls(lambda: [
                    node for node in controls('.functionItem > .functionItemBox:visible')
                    if node.inner_text().strip() == "Заказ-наряд"])
        if len(tabs) == 1:
            tabs[0].click(timeout=3500)
            fields = wait_for_controls(ready_order_fields)
    if len(fields) != 1:
        raise OneCReadError("Откройте список «Заказ-наряд» в 1С и повторите запрос истории.")
    field = fields[0]
    _check_cancelled(cancelled)
    if reopened is not None and not field.evaluate("(field, guard) => guard.owns(field)", reopened):
        raise OneCReadError("Изменилась повторно открытая форма списка заказ-нарядов.")
    if controls(_BLOCKED):
        raise OneCReadError("Закройте дополнительное окно 1С перед чтением заказ-нарядов.")
    if len(controls(_SEARCH)) != 1:
        raise OneCReadError("Не удалось однозначно определить активный список 1С.")
    prefix = field.get_attribute("id").split("_", 1)[0]
    filters = field.locator('xpath=ancestor::html').locator(f'[id="{prefix}_СписокСостояниеПросмотра"] .trainItem:visible')
    state, waited = (_prefetch_list_state(page, field, cancelled, controls, filters) if wait_for_ready
                     else (_scan(field, "", "identity")["state"], False))
    if state == "operatorSearch" and register_attempt:
        error = OneCReadError("Для полной сверки откройте список заказ-нарядов без поиска.")
        error.register_stage = "operator_search"
        raise error
    if state == "operatorSearch" and protect_search:
        error = OneCReadError("Снимите действующий поиск в списке заказ-нарядов 1С перед запросом.")
        error.order_search_stage = "unowned_search"
        raise error
    if state not in {"ready", "operatorSearch"}:
        raise OneCReadError("Не удалось определить колонки списка заказ-нарядов 1С.")
    chips = filters.all()
    if waited and chips:
        raise OneCReadError("Во время ожидания списка заказ-нарядов в 1С появился отбор.")
    if wait_for_ready and chips:
        raise OneCReadError("Фоновый поиск не снимает установленный в списке 1С отбор.")
    if len(chips) > 1 or any(chip.inner_text().strip() != "Сегодня" for chip in chips):
        raise OneCReadError("В списке 1С установлен дополнительный отбор. Снимите его для просмотра всей истории.")
    for chip in chips:
        _check_cancelled(cancelled)
        close = chip.locator('.trainClose[title="Закрыть"]:visible')
        if close.count() != 1:
            raise OneCReadError("Снимите отбор «Сегодня» в списке 1С для просмотра истории.")
        if register_attempt:
            # A locator may retarget a replacement chip between checking and clicking.
            button = close.element_handle(timeout=3500)
            try:
                watch = _scan(field, "", "watchFilter", attempt=register_attempt, closeButton=button,
                              reopened=reopened)
                if watch["state"] != "submit":
                    raise OneCReadError("Не удалось подтвердить единственный отбор «Сегодня» в 1С.")
                button.click(timeout=3500)
            finally:
                button.dispose()
        else:
            if verify_filter_refresh:
                _scan(field, "", "watchFilter")
            close.click(timeout=3500)
        chip.wait_for(state="hidden", timeout=5000)
        if verify_filter_refresh:
            deadline = time.monotonic() + 12
            while _scan(field, "", "filterRefreshed")["state"] != "ready":
                _check_cancelled(cancelled)
                if time.monotonic() >= deadline:
                    raise OneCReadError("1С не подтвердила обновление списка после снятия отбора.")
                page.wait_for_timeout(100)
    return field


def _candidate(row, plate):
    number, date = row["number"].strip(), row["date"].strip()
    if not _NUMBER.fullmatch(number):
        return None
    try:
        datetime.strptime(date, "%d.%m.%Y %H:%M:%S" if " " in date else "%d.%m.%Y")
    except ValueError:
        return None
    digits = "".join(row.get("mileage", "").split())
    mileage = int(digits) if re.fullmatch(r"[0-9]{1,9}", digits) else None
    works = row.get("works", "").strip()
    amount = "".join(row.get("total", "").split()).replace(",", ".")
    total = Decimal(amount) if re.fullmatch(r"-?[0-9]{1,15}(?:\.[0-9]{1,2})?", amount) else None
    raw_vin = row.get("vin")
    return OrderCandidate(number, date, plate, mileage, (works,) if works else (), total, reason=row.get("reason"),
                          vin=source_vin(raw_vin) if isinstance(raw_vin, str) else None)


def _scan(field, plate, mode, **options):
    return field.evaluate(_LIST, {"plate": plate, "mode": mode, **options})


def _wait_rows(page, launcher, field, plate, cancelled, before=None):
    deadline = time.monotonic() + (25 if before is None else 12)
    settle = 0.15 if before is not None and "pageId" in before else 0.5
    previous, since = None, 0
    while time.monotonic() < deadline:
        _check_cancelled(cancelled)
        current = _scan(field, plate, "read")
        if current["state"] == "rows" and current != before:
            if current != previous:
                since = time.monotonic()
            elif time.monotonic() - since >= settle:
                launcher.collect_report(page)
                return current
        elif current["state"] == "unsupported":
            raise OneCReadError("Во время поиска изменился список заказ-нарядов. Отправьте госномер ещё раз.")
        elif current["state"] == "partial":
            return {"rows": [], "state": "partial", "complete": False, "atStart": True, "atEnd": True}
        previous = current
        page.wait_for_timeout(160)
    raise OrderListNotReady("1С не подтвердила загрузку истории. Проверьте список заказ-нарядов и повторите запрос.")


def _control(field, plate, mode, current, selected=None):
    handle = field.evaluate_handle(_LIST, {"plate": plate, "mode": mode, "expected": current["rows"],
                                           "expectedPage": current.get("pageId"), "selected": selected})
    try:
        target = handle.as_element()
        if target is None:
            raise OneCReadError("Список заказов изменился. Запросите историю заново.")
        if mode == "open":
            target.dblclick(timeout=3500)
        else:
            target.click(timeout=3500)
    finally:
        handle.dispose()


def _clear_repeated_search(page, field, query, cancelled, *, guarded=False, register_clear=None):
    """Wait for the native filter to clear; a resumed guarded clear never clicks again."""
    detail = "1С не подтвердила снятие прежнего поиска по госномеру."
    stage = "native_clear_control"
    try:
        _check_cancelled(cancelled)
        if query is not None:
            if guarded:
                control = field.evaluate_handle("""field => {
                    const id = field.id.replace(/_i0$/, '_CLR');
                    const buttons = document.querySelectorAll('[id="'+id+'"]');
                    return buttons.length === 1 ? buttons[0] : null;
                }""")
                try:
                    button = control.as_element()
                    if button is None:
                        raise OneCReadError(detail)
                    if _scan(field, query, "watchClear", guardFocus=True, closeButton=button,
                             registerClear=register_clear)["state"] != "submit":
                        raise OneCReadError(detail)
                    try:
                        _check_cancelled(cancelled)
                        stage = "native_clear_click"
                        button.click(timeout=3500)
                    finally:
                        _scan(field, "", "disarmNativeClear")
                finally:
                    control.dispose()
            else:
                clear_id = field.get_attribute("id").removesuffix("_i0") + "_CLR"
                clear = field.locator("xpath=ancestor::html").locator(f'[id="{clear_id}"]:visible')
                if clear.count() != 1 or _scan(field, query, "watchClear")["state"] != "submit":
                    raise OneCReadError(detail)
                clear.click(timeout=3500)
        stage = "native_clear_wait"
        deadline = time.monotonic() + _SEARCH_CLEAR_WAIT
        ready_since = None
        while time.monotonic() < deadline:
            _check_cancelled(cancelled)
            finish = ready_since is not None and time.monotonic() - ready_since >= 0.3
            state = _scan(field, "", "searchCleared", guardFocus=True, finishClear=finish,
                          registerClear=register_clear)["state"] if guarded else (
                _scan(field, "", "searchCleared")["state"]
            )
            if state not in {"ready", "loading"}:
                raise OneCReadError(detail)
            if state == "ready":
                if finish:
                    return
                if ready_since is None:
                    ready_since = time.monotonic()
            else:
                ready_since = None
            page.wait_for_timeout(100)
        if guarded:
            _scan(field, "", "nativeClearTimedOut")
            raise OrderSearchGridLoading(detail)
        raise OneCReadError(detail)
    except Exception as error:
        if guarded:
            error.order_search_stage = stage
        if register_clear:
            with suppress(Exception):
                _scan(field, "", "endRegisterClear", registerClear=register_clear)
        raise


def _search_field(page, launcher, query, cancelled, *, verify_filter_refresh=False, refresh=False,
                  wait_for_ready=False, visible_only=False):
    stage = "list_prepare"
    search = None
    guard_focus = wait_for_ready
    detail = "Поле или текст поиска в списке заказ-нарядов 1С изменились. Повторите запрос."

    def confirm(text, *, focused=False, submit=False, all_selected=False):
        _check_cancelled(cancelled)
        mode = "submitSearch" if submit else "beforeSearch"
        if _scan(search, query, mode, expected=text, selected=focused, allSelected=all_selected,
                 guardFocus=guard_focus)["state"] != "ready":
            raise OneCReadError(detail)

    try:
        field = _list_field(page, launcher, cancelled, verify_filter_refresh=verify_filter_refresh, protect_search=True,
                            wait_for_ready=wait_for_ready, visible_only=visible_only)
        search = field.element_handle(timeout=3500)
        stage = "search_ownership"
        before = search.input_value()
        watch_mode = "watchFresh" if refresh else "watch"
        # A cancelled read can hand an in-flight clear to a different consumer
        # (save verification, recheck, PDF or prefetch). Never click it twice.
        if _scan(search, "", "nativeClearPending")["state"] == "pending":
            guard_focus = True
            _clear_repeated_search(page, search, None, cancelled, guarded=True)
            before = ""
            watch_mode = "watchFresh"
        if wait_for_ready and before and (before != query or refresh):
            _clear_repeated_search(page, search, before, cancelled, guarded=True)
            before = ""
            watch_mode = "watchFresh"
        watch = _scan(search, query, watch_mode, guardFocus=guard_focus)
        if watch["state"] == "clear":
            if not before or wait_for_ready:
                raise OneCReadError(detail)
            stage = "search_clear"
            guard_focus = True
            _clear_repeated_search(page, search, before, cancelled, guarded=True)
            before = ""
            watch = _scan(search, query, "watchFresh", guardFocus=True)
        if watch["state"] == "staleHighlight":
            stage = "native_clear_stale_grid"
            raise OrderSearchGridLoading("В списке 1С остались результаты прежнего поиска.")
        if watch["state"] in {"submit", "replace"}:
            stage = "search_focus"
            if guard_focus and before:
                raise OneCReadError(detail)
            confirm(before)
            search.click(timeout=3500)
            confirm(before, focused=True)
            if not guard_focus and not watch.get("native"):
                search.press("ControlOrMeta+a", timeout=3500)
                confirm(before, focused=True, all_selected=True)
                stage = "search_clear"
                search.press("Backspace", timeout=3500)
                if watch["state"] == "replace":
                    watch = _scan(search, query, "watchEmpty")
                    if watch["state"] != "submit":
                        raise OneCReadError(detail)
            stage = "search_type"
            confirm("", focused=True)
            search.type(query, delay=35, timeout=3500)
            if _scan(search, query, "ownSearch", selected=True)["state"] != "applied":
                raise OneCReadError(detail)
            if watch.get("native"):
                # The native toolbar debounces text input before accepting Enter.
                page.wait_for_timeout(850)
            stage = "search_submit"
            confirm(query, focused=True, submit=True)
            search.press("Enter", timeout=3500)
        elif watch["state"] == "operatorSearch":
            raise OneCReadError(detail)
        elif watch["state"] != "applied" or _scan(search, query, "ownSearch")["state"] != "applied":
            raise OneCReadError("Не удалось определить колонки списка заказ-нарядов 1С.")
    except Exception as error:
        if not hasattr(error, "order_search_stage"):
            error.order_search_stage = stage
        if not wait_for_ready:
            logger.info("1C order list search stopped (stage=%s, error=%s)",
                        error.order_search_stage, type(error).__name__)
        raise
    finally:
        if search is not None:
            search.dispose()
    return field


def _filtered_pages(page, launcher, plate, cancelled, *, number_lookup=False, refresh=False, wait_for_ready=False,
                    visible_only=False):
    canonical = validated_plate_query(plate) if number_lookup else validated_plate(plate)
    if canonical is None or canonical != plate or (number_lookup and not plate.isdigit()):
        raise OneCReadError("Укажите полный госномер автомобиля.")
    field = _search_field(page, launcher, plate, cancelled, refresh=refresh, wait_for_ready=wait_for_ready,
                          visible_only=visible_only)
    try:
        current = _wait_rows(page, launcher, field, plate, cancelled)
    except Exception as error:
        if wait_for_ready:
            error.order_search_stage = "search_results"
        raise
    if not current["atStart"]:
        _check_cancelled(cancelled)
        _control(field, plate, "first", current)
        current = _wait_rows(page, launcher, field, plate, cancelled, before=current)
        if not current["atStart"]:
            raise OneCReadError("Не удалось перейти к началу истории в 1С.")
    seen_pages = set()
    while True:
        _check_cancelled(cancelled)
        if number_lookup and current["complete"]:
            key = current["pageId"]
            if key in seen_pages:
                raise OneCReadError("Страницы списка 1С повторяются. Повторите поиск по госномеру.")
            seen_pages.add(key)
        yield field, current
        if current["atEnd"] or not current["complete"]:
            return
        _control(field, plate, "next", current)
        current = _wait_rows(page, launcher, field, plate, cancelled, before=current)


def _choices(rows, plate, complete):
    parsed = tuple(_candidate(row, plate) for row in rows)
    candidates = tuple(row for row in parsed if row is not None)
    result = OrderChoices(candidates, complete and None not in parsed)
    return OrderChoices(candidates, result.complete_for(plate))


def find_orders(page, launcher, plate, cancelled, *, refresh=False, wait_for_ready=False, visible_only=False):
    plate = normalize_plate(plate)
    accumulated = []
    for _, current in _filtered_pages(page, launcher, plate, cancelled, refresh=refresh, wait_for_ready=wait_for_ready,
                                      visible_only=visible_only):
        rows = current["rows"]
        if not current["complete"]:
            return OrderChoices((), False)
        # Native pages may overlap at the boundary. Only a suffix of the
        # preceding rows may recur at the beginning of the next page.
        overlap = next((n for n in range(min(len(accumulated), len(rows)), 0, -1)
                        if accumulated[-n:] == rows[:n]), 0)
        if rows and len(rows) == overlap and not current["atEnd"]:
            return OrderChoices((), False)
        accumulated.extend(rows[overlap:])
        if len(accumulated) > 5000:
            return OrderChoices((), False)
    return _choices(accumulated, plate, True)


def find_plates(page, launcher, query: str, cancelled) -> tuple[str, ...]:
    canonical = validated_plate_query(query)
    if canonical is None:
        raise OneCReadError("Для поиска укажите три цифры госномера и известные буквы.")
    # 1C searches displayed text literally. Using the central digits also
    # finds plates whose letters are Latin or separated in the register.
    digits = canonical[:3] if canonical[0].isdigit() else canonical[1:4]
    matches = set()
    for _, current in _filtered_pages(page, launcher, digits, cancelled, number_lookup=True):
        if not current["complete"]:
            raise OneCReadError("Не удалось прочитать весь список машин в 1С. Повторите поиск.")
        matches.update(plate for plate in current["rows"] if plate_matches_query(plate, canonical))
    return tuple(sorted(matches))


def _capture_prefetch_list(field):
    return field.evaluate_handle("""field => {
        const grid = document.getElementById(field.id.split('_')[0] + '_Список');
        const form = field.closest('[id^="page"]');
        const mark = Symbol.for('zakaz.orderListRead');
        const owner = field[mark];
        const value = field.value;
        const visible = el => el.checkVisibility({checkOpacity:true,checkVisibilityCSS:true});
        const selected = () => [...document.querySelectorAll('#openedCell_cont .openedItem.select')].filter(visible);
        const [tab] = selected();
        return {field, inspect() {
            const active = selected();
            if (!field.isConnected || !grid?.isConnected || document.getElementById(grid.id) !== grid ||
                field.closest('[id^="page"]') !== form || field.value !== value || field[mark] !== owner ||
                active.length > 1 || active.some(el => el !== tab)) return 'list_changed';
            const blocked = [...document.querySelectorAll(
                '#modalSurface,#editDropDown,[aria-modal="true"],[role="dialog"],[id$="_SpreadsheetDocument"]'
            )].some(visible);
            const foreignField = [...document.querySelectorAll(
                'input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]'
            )].some(el => el !== field && visible(el));
            const filter = [...document.querySelectorAll('[id="'+grid.id+'СостояниеПросмотра"] .trainItem')]
                .some(visible);
            const focus = document.activeElement;
            if (blocked || foreignField || filter ||
                (focus !== field && focus?.matches('input,textarea,select,[contenteditable="true"]')))
                return 'list_interrupted';
            return visible(field) && visible(grid) && (!tab || active[0] === tab) ? 'visible' : 'loading';
        }};
    }""")


def _wait_for_prefetch_return(page, scope, cancelled):
    # Inspect the original list only. A partial redraw is not a request to
    # navigate or to borrow a replacement field that happens to have the same ID.
    deadline = time.monotonic() + _PREFETCH_GRID_WAIT
    field = scope.get_property("field")
    try:
        while not cancelled.is_set():
            state = scope.evaluate("scope => scope.inspect()")
            if state == "visible":
                state = _scan(field, "", "identity")["state"]
                if state == "ready":
                    return "ready"
                if state == "operatorSearch":
                    return "list_ownership_lost"
            elif state != "loading":
                return state
            if time.monotonic() >= deadline:
                return "list_loading"
            page.wait_for_timeout(100)
        return "cancelled"
    finally:
        field.dispose()


def open_order(page, launcher, candidate, cancelled, *, expected_choices, prefetch=None):
    plate = normalize_plate(candidate.plate)
    if prefetch is not None:
        current = find_orders(page, launcher, plate, cancelled, wait_for_ready=True, visible_only=True)
    else:
        current = find_orders(page, launcher, plate, cancelled)
    if not current.complete or not expected_choices.complete or set(current.candidates) != set(expected_choices.candidates):
        raise OneCReadError("Список заказов изменился. Запросите историю заново.")
    if current.candidates.count(candidate) != 1:
        raise OneCReadError("Выбранный заказ больше не найден. Запросите историю заново.")
    _check_cancelled(cancelled)
    for field, chunk in _filtered_pages(page, launcher, plate, cancelled, wait_for_ready=prefetch is not None,
                                       visible_only=prefetch is not None):
        page_choices = _choices(chunk["rows"], plate, chunk["complete"])
        if not page_choices.complete or not set(page_choices.candidates).issubset(current.candidates):
            raise OneCReadError("Список заказов изменился. Запросите историю заново.")
        if candidate in page_choices.candidates:
            if prefetch is not None:
                prefetch.return_scope = _capture_prefetch_list(field)
                if prefetch.return_scope.evaluate("scope => scope.inspect()") != "visible":
                    prefetch.stage = "order_list_check"
                    raise OneCReadError("Изменился список заказ-нарядов перед открытием карточки.")
            return open_verified_row(page, launcher, field, plate, chunk, page_choices.candidates.index(candidate), cancelled)
    raise OneCReadError("Выбранный заказ больше не найден. Запросите историю заново.")


def find_single_order_number(page, launcher, order, cancelled, *, refresh=False):
    """Only a single fully visible search-result page can prove a match without paging by vehicle."""
    number = order.number
    if not re.fullmatch(r"[0-9]{11}", number) or " " not in order.date:
        raise OneCReadError("Нужны полный номер заказ-наряда и точное время.")
    field = _search_field(page, launcher, number, cancelled, verify_filter_refresh=True, refresh=refresh)
    chunk = _wait_rows(page, launcher, field, number, cancelled)
    if not (chunk["complete"] and chunk["atStart"] and chunk["atEnd"]):
        raise IncompleteOrderNumberResult("Результат поиска по номеру не полностью виден.")
    if not chunk["rows"]:
        raise OrderNumberNotVisible("Новый номер пока не появился в журнале 1С.")
    matches = [(index, row) for index, row in enumerate(chunk["rows"]) if row["number"] == number]
    if len(matches) != 1:
        raise NonUniqueOrderNumber("В журнале нет единственной строки с полным номером заказ-наряда.")
    index, row = matches[0]
    candidate = _candidate(row, row["plate"])
    if (candidate is None or candidate.plate != order.plate or not order.matches_heading(candidate.number, candidate.date)
            or (order.mileage is not None and candidate.mileage != order.mileage)):
        raise OrderNumberRowMismatch("Госномер, время или пробег строки журнала не совпал с выбранным заказом.")
    return field, chunk, index


def open_verified_row(page, launcher, field, query, chunk, index, cancelled):
    _check_cancelled(cancelled)
    _control(field, query, "open", chunk, index)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        _check_cancelled(cancelled)
        launcher.collect_report(page)
        if not field.is_visible():
            return
        page.wait_for_timeout(150)
    raise OneCReadError("Карточка выбранного заказа не открылась в 1С.")
