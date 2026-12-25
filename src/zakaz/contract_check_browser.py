"""Cooperative, read-only capture of the lists and cards in an open 1C session."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Generator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4
from weakref import ReferenceType, WeakKeyDictionary, ref

from .contract_check_source import (
    BASES,
    CONTRACT_COLUMNS,
    STATUS_COLUMNS,
    ContractGridCollector,
    ContractGridSeamError,
    ContractSourceError,
    GridWitness,
    _day,
    _direct_witness,
    _document_date,
    _tsv,
    contract_export_witness,
    normalize_contract_plate,
    verify_native_export_columns,
)
from .contract_drivers import DriverExport, verify_driver_export
from .one_c_export_columns import ORDER_COLUMN_STEP, select_order_columns

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from playwright.sync_api import Locator, Page

_HOST = "one-c.example.invalid:8443"
_WORKSPACE = "#themesCellLimiter:visible"
_LOGIN = 'input[type="password"]:visible, #authWindow:visible'
_MODAL = "#modalSurface:visible"
_TITLE = ".toplineBoxTitle:visible"
_LIST_GRID = '.grid[id$="_Список"]:visible'
_STATUS_TITLE = "Статусы ТС: Автомобили"
_CONTRACT_TITLE = "Договоры"
_DRIVER_COMMAND = "Водители"
_DRIVER_TITLES = ("Список водителей", "Водители")
# An opening expectation only, never a caption accepted on an existing tab.
_DRIVER_OPEN = "drivers"
_START_TITLES = ([], ["Начальная страница"], [_STATUS_TITLE], [_CONTRACT_TITLE])
_REPORT = 'textarea[id$="_TextDocument"]:visible'
_DOC_TYPE = 'input[id$="_DocumentTypeElement_i0"]:visible'
_EXPORT_CAPTION = re.compile(r"^Вывести\s+список(?:\s*(?:\.{3}|…))?$")
_EXCEL_CAPTION = re.compile(r"^\s*Сохранить\s+в\s+Excel\s*$", re.IGNORECASE)
_EXPORT_DIAGNOSTIC_REASONS = frozenset({
    "backdrop-ambiguous", "backdrop-shape", "caller-unconfirmed", "caller-changed", "caption-ambiguous",
    "caption-duplicate", "caption-foreign", "caption-hidden", "caption-missing", "caption-unreadable",
    "control-id", "control-tag", "control-ambiguous",
    "control-hidden", "control-missing", "control-scope", "control-shape", "dialog-mounted", "dialog-replaced",
    "form-container", "format-label", "frame-scope",
    "legacy-caption", "operator-input", "report-mounted", "report-hidden", "report-tag", "transition-empty",
    "report-binding", "report-reused", "report-origin", "report-tabs", "report-source",
    "report-body", "report-caption", "report-dirty", "report-focus",
})
_EXPORT_DIAGNOSTIC_TAGS = frozenset({"input", "textarea", "div", "span", "select", "other", "none", "multiple"})
_EXPORT_DIAGNOSTIC_SLOTS = frozenset({
    "none", "format", "cloud", "form", "label", "editor", "dropdown", "columns", "selection", "submit", "caption", "report",
})
_CARD_NUMBER = 'input[id$="_Номер_i0"]:visible'
_EXTENSION_FIELDS = ("N", "Продлен до")
_CLICK_MS = 850
_NATIVE_CLICK_MS = 4500
_RESTORE_SECONDS = 3.0
_FORM_SECONDS = 16
_DRIVER_FORM_SECONDS = _FORM_SECONDS
_REPORT_SECONDS = 95
_EXCEL_CHECK_SECONDS = 300  # Local streaming pass over expanded 1C worksheet XML.
_REPORT_SAMPLE_SECONDS = 0.15
# Unlike statuses, a journal can look valid while 1C is still appending rows.
_JOURNAL_SETTLE_SECONDS = 1.0
_GRID_SETTLE_SECONDS = 0.15
_SEARCH_DEBOUNCE_SECONDS = 0.85
_SEARCH_EDGES = ("В начало", "Следующая страница", "В конец")
_MAX_PAGES = 1000
_T = TypeVar("_T")
_NativeListTurn = Callable[[str, str, str, str], Generator[None, None, None]]
_NativeExportFormat = Callable[[str, str, str, str, str], Generator[None, None, None]]
_NativeExportCaption = Callable[[str, str, str, str, str], Generator[None, None, bool]]


class NativeExportNotDispatched(ContractSourceError):
    """The native helper positively confirmed that no format action was sent."""


class NativeExportRestoreError(ContractSourceError):
    """A submitted action may still be pending; do not navigate away from its source."""


class FleetOutputUnavailable(ContractSourceError):
    """The fleet menu was positively identified and dismissed before any export."""


class _DriverOutputUnavailable(ContractSourceError):
    """The owned drivers menu was checked and closed without starting an export."""


class _ExportDialogTimeout(ContractSourceError):
    """The format dialog did not become ready within the export budget."""


class _SearchResultTimeout(ContractSourceError):
    """The search did not produce the required confirmed result before the deadline."""


class _SearchUnapplied(ContractSourceError):
    """The original journal window settled without a proven search result."""


_NATIVE_TAB = "#openedCell_cont"
_NATIVE_HOME_ID = "openedCell_cmd_HOME"
_NATIVE_HOME = '#mainSurface.fullSize.IWeb #openedCell.openedHor.panelsBorder #openedCell_cmd_HOME.openedItem.openedHome'
_FORM_LEASE_JS = r"""({operation, token, exportSlot, gridId, requireOperatorInput, exportOrigin}) => {
    const key = Symbol.for('zakaz.contractFormLease');
    const hasBox = el => !!el && [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const visible = el => hasBox(el) && el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true});
    const all = (root, selector) => [...root.querySelectorAll(selector)];
    const shown = (selector) => all(document, selector).filter(visible);
    const clean = text => (text || '').replace(/\s+/g, ' ').trim();
    const one = (root, selector) => {
        const found = all(root, selector);
        return found.length === 1 ? found[0] : null;
    };
    const activeTab = '.openedItem.select, [role="tab"][aria-selected="true"]';
    const modal = () => shown('#modalSurface');
    const tabId = /^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i;
    const safeId = /^[a-z][a-z0-9_-]{1,100}$/i;
    const home = 'Начальная страница';
    const orderHeading = /^Заказ[-‐‑–—]наряд\s+№?\s*([0-9A-Za-zА-Яа-яЁё/-]{1,40})\s+от\s+(\d{2}\.\d{2}\.\d{4}(?: \d{1,2}:\d{2}:\d{2})?)$/i;
    const plate = /^[ABEKMHOPCTYXАВЕКМНОРСТУХ]\s*\d{3}\s*[ABEKMHOPCTYXАВЕКМНОРСТУХ]{2}\s*\d{2,3}(?=$|[\s,;/–—-])/i;
    const edit = el => el?.matches('input:not([type="button"],[type="submit"]),textarea,select,[contenteditable="true"]')
        && !el.readOnly && !el.disabled;
    const captions = tab => [tab.title, tab.getAttribute('aria-label'), tab.innerText].map(clean).filter(Boolean);
    const confirmedCaption = (tab, text) => captions(tab).length > 0 && captions(tab).every(value => value === text);
    // The exported document's caption is independent of the dialog's format.
    const reportTitles = new Set(['Список', 'Текстовый документ']);
    const journalTitles = ['Заказ-наряд', 'Заказ-наряды'];
    const journalTab = tab => {
        if (!tabId.test(tab?.id) || !tab.matches('.openedItem.dots.select')) return null;
        const label = clean(one(tab, ':scope > .openedItemTitle.dots')?.textContent);
        const extra = [tab.title, tab.getAttribute('aria-label')].map(clean).filter(Boolean);
        return journalTitles.includes(label) && extra.every(value => value === label) ? label : null;
    };
    const journalCaption = (node, label) => {
        const text = clean(node.innerText || node.textContent);
        return clean(node.title || text) === label && (!text || text === label);
    };
    const journalHeading = (label, visibleTitles) => {
        // The Alpha journal can show a copied caption while its native
        // title node is offscreen. Both must still identify the same page.
        const headings = all(document, '[id^="VW_page"][id$="headerTopLine_title"]')
            .filter(node => journalCaption(node, label));
        if (headings.length !== 1) return null;
        const title = headings[0];
        const id = /^VW_(page\d+)headerTopLine_title$/.exec(title.id)?.[1];
        const page = id && one(document, '[id="' + id + '"]');
        return visible(page) && page.contains(title)
            && visibleTitles.every(node => page.contains(node) && journalCaption(node, label)) ? title : null;
    };
    const statusMenuItems = '#editDropDown ol.eddList > li[listindex] .eddText';
    const statusValue = el => {
        if (!el?.matches('input:not([type="password"])') || !visible(el)) return false;
        const match = /^(form\d+)_([\p{L}\p{N}_]*ПользовательскиеНастройкиЭлемент\d+)Значение_i0$/u.exec(el.id);
        if (!match || one(document, '[id="' + el.id + '"]') !== el) return false;
        const label = one(document, '[id="' + match[1] + '_' + match[2] + 'Использование#title_text"]');
        const grid = one(document, '[id="' + match[1] + '_Список"].grid');
        const titles = shown('.toplineBoxTitle');
        return visible(label) && clean(label.innerText).replace(/:$/, '') === 'Статус'
            && visible(grid) && titles.length === 1 && clean(titles[0].title) === 'Статусы ТС: Автомобили';
    };
    const stockHome = () => {
        const surface = one(document, '[id="mainSurface"].fullSize.IWeb');
        const bar = surface && one(surface, '[id="openedCell"].openedHor.panelsBorder');
        const tab = bar && one(bar, '[id="openedCell_cmd_HOME"].openedItem.openedHome');
        const caption = tab && one(tab, '.openedHomeTitle');
        return visible(tab) && caption && clean(caption.textContent) === home ? {surface, bar, tab, caption} : null;
    };
    const captionTextPainted = (node, style) => {
        if (style.visibility !== 'visible') return false;
        for (let ancestor = node; ancestor; ancestor = ancestor.parentElement) {
            if (getComputedStyle(ancestor).clipPath !== 'none') return false;
        }
        const fill = style.webkitTextFillColor || style.color;
        if (/^rgb\(\d+, \d+, \d+\)$/.test(fill)) return true;
        // Use the browser's color parser and alpha channel for the effective fill.
        if (typeof OffscreenCanvas !== 'function') return false;
        const probe = new OffscreenCanvas(1, 1).getContext('2d');
        if (!probe) return false;
        probe.fillStyle = 'transparent';
        probe.fillStyle = fill;
        probe.fillRect(0, 0, 1, 1);
        return probe.getImageData(0, 0, 1, 1).data[3] > 0;
    };
    const textWithinTitle = (root, box) => {
        const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
        const range = document.createRange(), parts = [];
        for (let node = walker.nextNode(); node; node = walker.nextNode()) {
            if (!clean(node.nodeValue)) continue;
            let parent = node.parentElement;
            const style = getComputedStyle(parent);
            if (style.display === 'contents') {
                // Boxless wrappers can still render the text node. The text must
                // belong to a visible containing box.
                do { parent = parent.parentElement; }
                while (getComputedStyle(parent).display === 'contents');
            }
            if (!visible(parent)) continue;
            range.selectNodeContents(node);
            if (![...range.getClientRects()].some(rect => rect.width && rect.height
                && rect.left < Math.min(box.right, window.innerWidth) && rect.right > Math.max(box.left, 0)
                && rect.top < Math.min(box.bottom, window.innerHeight) && rect.bottom > Math.max(box.top, 0)))
                continue;
            if (!captionTextPainted(node.parentElement, style)) return null;
            parts.push(node.nodeValue);
        }
        return clean(parts.join(' '));
    };
    const exportCloud = '.cloud.panelsBorder.panelsShade';
    const exportControls = {
        dropdown: ['DocumentTypeElement_DLB', '.btn.zoomI.iDLB'], columns: ['CheckAll', '.press.pressCommand'],
        selection: ['OnlySelectedElement', '.checkbox.zoomI'], submit: ['Ok', '.press.pressCommand.pressDefault'],
    };
    const enabled = el => el?.matches(':not(.disabled):not(.pressDisabled):not(:disabled):not([aria-disabled="true"])');
    const formatVisible = (format, backdrops) => visible(format) || (
        backdrops.length === 1 && !backdrops[0].contains(format) && format.closest(exportCloud)
        && hasBox(format) && format.checkVisibility({checkVisibilityCSS:true})
    );
    const sameCaptionNodes = (before, after) => ['root', 'form', 'format', 'backdrop', 'label', 'heading']
        .every(field => before[field] === after[field])
        && Object.keys(exportControls).every(slot => before.controls[slot] === after.controls[slot]);
    const captionSignature = heading => {
        // Keep the witness tied to the same header tree and rendered CSS content.
        // This signature stays in the page and is never returned or logged.
        const nodes = [], walker = document.createTreeWalker(heading, NodeFilter.SHOW_ALL);
        for (let node = walker.currentNode; node; node = walker.nextNode()) nodes.push(node);
        const state = nodes.map(node => node.nodeType === Node.ELEMENT_NODE ? [
            node.getAttribute('class'), node.getAttribute('title'), node.getAttribute('aria-label'), visible(node),
            getComputedStyle(node, '::before').content, getComputedStyle(node, '::after').content,
        ] : node.nodeValue);
        return {nodes, state:JSON.stringify(state)};
    };
    const exportPanel = (format, backdrop, titles, reject = () => null) => {
        // Stock 1C draws its modal backdrop separately from the form window.
        if (!backdrop?.matches('.surface.surfaceBlack') || backdrop.childElementCount) return reject('backdrop-shape');
        const prefix = format.id.split('_')[0];
        const form = one(document, '[id="' + prefix + '_container"]');
        if (!form?.contains(format)) return reject('form-container');
        const cloud = form.closest(exportCloud);
        if (cloud) {
            const surface = backdrop.closest('#mainSurface.fullSize.IWeb');
            const frame = form.closest('.fullSize.IWeb');
            const content = form.closest('.absolute');
            if (!surface || cloud.closest('#mainSurface.fullSize.IWeb') !== surface || cloud.contains(backdrop)
                || !frame || !cloud.contains(frame) || !form.matches('.IWeb') || !frame.contains(content))
                return reject('frame-scope');
            const controls = {};
            const panel = {root:cloud, form, format, backdrop, controls, ready:false};
            const waiting = (reason, slot, node) => ({...panel, waiting:[reason, slot, node]});
            const label = one(document, '[id="' + prefix + '_DocumentTypeElement"]');
            if (!label?.matches('label') || !form.contains(label) || !label.contains(format)
                || !format.matches('input.editInput')) return reject('format-label');
            panel.label = label;
            // These wrappers may not generate CSS boxes. Prove rendering by the
            // heading and actual editor, not by requiring boxes on the wrappers.
            if (!visible(format)) {
                const fieldBox = format.getBoundingClientRect();
                let editor = format.parentElement;
                for (; editor && label.contains(editor); editor = editor.parentElement) {
                    if (!visible(editor)) continue;
                    const box = editor.getBoundingClientRect();
                    if (Math.max(box.left, fieldBox.left, 0) < Math.min(box.right, fieldBox.right, window.innerWidth)
                        && Math.max(box.top, fieldBox.top, 0) < Math.min(box.bottom, fieldBox.bottom, window.innerHeight)) break;
                }
                if (!label.contains(editor)) return waiting('control-hidden', 'editor', format.parentElement);
            }
            for (const [slot, [field, selector]] of Object.entries(exportControls)) {
                const found = all(document, '[id="' + prefix + '_' + field + '"]');
                if (found.length > 1) return reject('control-ambiguous', slot);
                if (!found.length) return waiting('control-missing', slot);
                const element = found[0];
                if (!form.contains(element) || (field === 'DocumentTypeElement_DLB' && !label.contains(element)))
                    return reject('control-scope', slot, element);
                if (!element.matches(selector)) return reject('control-shape', slot, element);
                controls[slot] = element;
            }
            const headings = all(frame, '.frameTopline .toplineBox');
            if (headings.length > 1) return reject('caption-ambiguous');
            const heading = headings[0];
            if (!heading) return waiting('caption-missing', 'caption');
            panel.heading = heading;
            const expected = 'Вывести список';
            const labels = [heading.title, heading.getAttribute('aria-label')];
            for (const copy of all(heading, '.toplineBoxTitle')) labels.push(copy.textContent, copy.title);
            // A stock client may omit the measurement copy, or leave it empty.
            // An existing copy can disprove the caption, but does not prove a rendered title.
            if (labels.map(clean).some(label => label && label !== expected)) return reject('caption-foreign');
            if (!visible(heading)) return waiting('caption-hidden', 'caption', heading);
            const box = heading.getBoundingClientRect();
            if (box.right <= 0 || box.left >= window.innerWidth || box.bottom <= 0 || box.top >= window.innerHeight)
                return waiting('caption-hidden', 'caption', heading);
            const caption = textWithinTitle(heading, box);
            if (caption === null) return waiting('caption-hidden', 'caption', heading);
            if (caption === expected + ' ' + expected) return reject('caption-duplicate');
            if (caption && caption !== expected) return reject('caption-foreign');
            return caption ? {...panel, ready:true} : waiting('caption-unreadable', 'caption', heading);
        }
        const headings = titles.filter(title => clean(title.title) === 'Вывод списка'
            && clean(title.innerText) === 'Вывод списка');
        if (headings.length !== 1) return reject('legacy-caption');
        for (let panel = form; panel && !panel.contains(backdrop); panel = panel.parentElement) {
            if (!panel.contains(headings[0])) continue;
            return titles.some(title => title !== headings[0] && panel.contains(title))
                ? reject('frame-scope') : {root:panel, form, format, ready:true};
        }
        return reject('frame-scope');
    };
    const exportDiagnostic = guard => {
        const formats = all(document, '[id$="_DocumentTypeElement_i0"]');
        const reportFields = all(document, '[id$="_TextDocument"]');
        const tag = nodes => {
            if (nodes.length !== 1) return nodes.length ? 'multiple' : 'none';
            const name = nodes[0].localName;
            return ['input', 'textarea', 'div', 'span', 'select'].includes(name) ? name : 'other';
        };
        const shape = (reason, slot = 'none', node = null) => [
            reason, tag(formats), tag(reportFields), slot,
            node === null ? null : hasBox(node),
            node === null ? null : node.checkVisibility({checkOpacity:true}),
            node === null ? null : node.checkVisibility({checkVisibilityCSS:true}),
        ];
        if (guard.interrupted) return shape('operator-input');
        if (guard.reportDenial) return shape(guard.reportDenial);
        const backdrops = modal(), shownFormats = formats.filter(format => formatVisible(format, backdrops));
        const reports = reportFields.filter(visible);
        if (backdrops.length > 1) return shape('backdrop-ambiguous');
        if (!shownFormats.length) {
            if (reports.length) return shape(reports.some(node => node.matches('textarea')) ? 'report-mounted' : 'report-tag');
            if (formats.length) return shape('control-hidden', 'format', formats.length === 1 ? formats[0] : null);
            if (reportFields.length) return shape('report-hidden', 'report', reportFields.length === 1 ? reportFields[0] : null);
            return shape(backdrops.length ? 'control-missing' : 'transition-empty');
        }
        if (shownFormats.length > 1 || formats.length > 1) return shape('control-ambiguous');
        const format = shownFormats[0];
        if (!format.matches('input')) return shape('control-tag', 'format', format);
        if (!/^form\d+_DocumentTypeElement_i0$/.test(format.id)) return shape('control-id');
        const backdrop = backdrops[0];
        if (!backdrop || backdrop.contains(format)) return shape('dialog-mounted');
        const bars = shown('[id="openedCell_cont"]'), titles = shown('.toplineBoxTitle');
        const selected = bars.length === 1 ? all(bars[0], activeTab).filter(visible) : [];
        if (selected.length !== 1 || !tabId.test(selected[0].id) || titles.length > 2) return shape('caller-unconfirmed');
        if (guard.exportCaller !== selected[0]) return shape('caller-changed');
        let failure;
        const panel = exportPanel(format, backdrop, titles, (...reason) => {failure = reason; return null;});
        if (!panel) return shape(...failure);
        const owned = guard.exportDialog;
        if (owned && (panel.root !== owned.root || panel.form !== owned.form || panel.format !== owned.format))
            return shape('dialog-replaced');
        if (!panel.ready) return shape(...panel.waiting);
        if (exportSlot === 'old-strict' && panel.controls) {
            const oldChecks = {
                format, cloud:panel.root, form:panel.form, label:panel.label, ...panel.controls,
            };
            const hidden = Object.entries(oldChecks).find(([, node]) => !visible(node));
            if (hidden) return shape('control-hidden', hidden[0], hidden[1]);
        }
        const requested = panel.controls?.[exportSlot];
        if (exportSlot === 'submit' && panel.controls && !visible(panel.controls.selection))
            return shape('control-hidden', 'selection', panel.controls.selection);
        if (requested && !visible(requested)) return shape('control-hidden', exportSlot, requested);
        return shape('dialog-mounted', requested ? exportSlot : 'format', requested || format);
    };
    const screen = () => {
        const bars = shown('[id="openedCell_cont"]'), titles = shown('.toplineBoxTitle');
        const selected = bars.length === 1 ? all(bars[0], activeTab).filter(visible) : [];
        const modals = modal();
        const dialogs = all(document, 'input[id$="_DocumentTypeElement_i0"]').filter(format => formatVisible(format, modals));
        const reports = shown('textarea[id$="_TextDocument"]');
        const numbers = shown('input[id$="_Номер_i0"]');
        if (dialogs.length === 1 && !reports.length && modals.length <= 1
            && /^form\d+_DocumentTypeElement_i0$/.test(dialogs[0].id)) {
            if (!modals.length || modals[0].contains(dialogs[0]))
                return ['dialog', dialogs[0].id, '', !!modals.length];
            if (selected.length === 1 && tabId.test(selected[0].id) && titles.length <= 2) {
                const panel = exportPanel(dialogs[0], modals[0], titles);
                if (panel) return [panel.ready ? 'dialog' : 'export_loading', dialogs[0].id, selected[0].id, true];
            }
        }
        if (modals.length === 1 && !dialogs.length && !reports.length)
            return ['loading', '', '', true];
        if (modals.length || dialogs.length || selected.length > 1) return null;
        const journal = !reports.length && journalTab(selected[0]);
        if (journal && journalHeading(journal, titles)) return ['tab', selected[0].id, journal, false];
        if (titles.length > 1) return null;
        const native = stockHome();
        if (native?.tab.classList.contains('select')) {
            const other = all(native.bar, activeTab).filter(el => el !== native.tab && visible(el));
            const title = clean(titles[0]?.title || titles[0]?.innerText);
            return native.surface.classList.contains('toplineHomeHide') && visible(native.caption)
                && !other.length && !reports.length && (!title || title === home)
                ? ['tab', native.tab.id, home, false] : null;
        }
        if (!selected.length && !titles.length && !reports.length) return ['loading', '', '', false];
        if (selected.length !== 1) return null;
        const title = clean(titles[0]?.title || titles[0]?.innerText);
        const id = selected[0].id;
        if (!reports.length && (!title || title === home) && id !== 'openedCell_cmd_HOME' && safeId.test(id)
            && confirmedCaption(selected[0], home)) return ['tab', id, home, false];
        if (titles.length !== 1 || !tabId.test(id) || !selected[0].matches('.openedItem.dots.select')
            || journalTitles.includes(title)) return null;
        if (reports.length === 1 && /^form\d+_TextDocument$/.test(reports[0].id))
            return ['report', id, reports[0].id, false];
        if (reports.length) return null;
        if (/^Договор(?:\s|$)/.test(title) && !title.endsWith('*') && numbers.length === 1)
            return ['card', id, clean(numbers[0].value), false];
        return ['tab', id, title, false];
    };
    const evidence = (tab, title, page, order) => {
        const matching = all(page, 'input[id$="_ТС1_i0"]').filter(field => /^(form\d+)_ТС1_i0$/.test(field.id));
        if (matching.length !== 1 || !plate.test(clean(matching[0].value))) return null;
        const field = matching[0];
        const prefix = field.id.split('_')[0];
        const root = one(page, '[id="' + prefix + '_container"]');
        if (!root || !root.contains(field)) return null;
        const label = clean(title.title);
        if (!orderHeading.test(label) || (order && order !== label)
            || (visible(title) && clean(title.innerText) && clean(title.innerText) !== label))
            return null;
        const caption = one(tab, ':scope > .openedItemTitle.dots');
        const badges = all(tab, ':scope > .openedItemNumber.dots');
        const match = orderHeading.exec(label);
        if (badges.length > 1 || (badges.length && clean(badges[0].textContent)
            && clean(badges[0].textContent) !== match[1])) return null;
        if (clean(caption?.textContent || tab.innerText) !== label) return null;
        if (clean(tab.title) !== label) {
            const verified = tab[Symbol.for('zakaz.verifiedSavedTab')];
            if (clean(tab.title) !== 'Заказ-наряд (создание)' || typeof verified !== 'function'
                || !verified()) return null;
        }
        const fields = all(page, 'input[id],textarea[id]:not([id$="_TextDocument"]),select[id]').filter(el =>
            el.id.startsWith(prefix + '_') && !['password','hidden','button','submit'].includes(el.type)
            && !/^(username|current-password|new-password|one-time-code)$/i.test(el.autocomplete || '')
        ).map(el => [el.id, el.value, el.checked ?? null]);
        const sections = all(page, '[id][role="tab"][aria-selected="true"], [id].pagesSwitchItem.select')
            .map(el => el.id);
        return JSON.stringify([label, prefix, fields, sections]);
    };
    const journalEvidence = (title, page, label, active) => {
        if (!journalCaption(title, label)) return null;
        const searches = all(page, 'input[id$="_ФормаКоманднаяПанельСписокСтрокаПоиска_i0"]');
        if (searches.length !== 1) return null;
        const search = searches[0];
        const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(search.id)?.[1];
        if (!prefix || search.type !== 'text' || (active && (!visible(search) || search.disabled || search.readOnly)))
            return null;
        const grid = one(page, '[id="' + prefix + '_Список"].grid');
        if (!grid || (active && !visible(grid))) return null;
        const header = one(grid, ':scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine');
        const body = one(grid, ':scope > .gridContent > .gridBody');
        if (!header || !body || (active && (!visible(header) || !visible(body)))) return null;
        const columns = all(header, ':scope > .gridBox').map(cell =>
            clean(cell.innerText || cell.textContent).toLowerCase().replace(/ё/g, 'е'));
        const hasColumn = labels => columns.filter(label => labels.includes(label)).length === 1;
        if (!hasColumn(['номер', 'номер документа'])
            || !hasColumn(['дата', 'дата документа', 'дата заказ-наряда'])
            || !hasColumn(['транспортное средство', 'автомобиль', 'тс', 'госномер', 'гос. номер', 'гос.номер']))
            return null;
        const filters = all(page, '[id="' + prefix + '_СписокСостояниеПросмотра"] .trainItem');
        return JSON.stringify([prefix, search.value, filters.map(filter => clean(filter.textContent))]);
    };
    const recoverySnapshot = () => {
        const workspace = one(document, '#themesCellLimiter');
        const stock = stockHome();
        const bar = stock?.bar || one(document, '#openedCell_cont');
        if (!visible(workspace) || !bar || shown('input[type="password"], #authWindow').length) return null;
        const tabs = all(bar, '.openedItem, [role="tab"]');
        const pages = shown('[id^="page"]').filter(node => /^page\d+$/.test(node.id));
        const dirty = '.modified,.dirty,[aria-invalid="true"]';
        const edits = root => [root.matches(dirty), ...all(root, dirty)];
        const controls = '.toplineBoxTitle, [id$="_container"], .grid, input:not([type="password"],[type="hidden"]),'
            + ' textarea:not([id$="_TextDocument"]), select, [contenteditable="true"], [aria-selected="true"],'
            + ' .pagesSwitchItem.select';
        const formData = pages.flatMap(root => {
            const fields = all(root, controls).flatMap(node => [node, node.id, node.value, node.checked]);
            return [root, root.id, clean(root.innerText), ...edits(root), ...fields];
        });
        // Keep the original node identities and field values inside the page; no form data leaves it.
        return [location.href, workspace, bar, stock?.surface, stock?.caption,
            ...tabs.flatMap(node => [node, node.id, node.title, node.getAttribute('aria-label'),
                clean(node.textContent), ...edits(node)]),
            ...formData,
        ];
    };
    if (operation === 'begin') {
        const active = screen();
        if (active?.[0] !== 'tab' || modal().length) return null;
        const tab = one(document, '[id="' + active[1] + '"]');
        if (!tab) return null;
        const tabTitle = tab.title, tabCaption = clean(tab.textContent), tabLabel = tab.getAttribute('aria-label');
        const nativeHome = tab.id === 'openedCell_cmd_HOME' && stockHome()?.tab === tab;
        const exportPrefix = exportOrigin?.[1];
        const nomenclature = active[2] === 'Номенклатура' && /^\/Alpha\/ru\/?$/i.test(location.pathname);
        const directory = active[2] === 'Автомобили' || nomenclature;
        const exportList = !!exportOrigin && active[2] === exportOrigin[0]
            && (directory || journalTitles.includes(active[2]))
            && /^form\d+$/.test(exportPrefix) && confirmedCaption(tab, active[2]);
        if (exportOrigin && !exportList) return null;
        const sourceGrid = exportList && one(document, '[id="' + exportPrefix + '_Список"].grid');
        if (exportList && !visible(sourceGrid)) return null;
        const ordinary = nativeHome || (([home, 'Статусы ТС: Автомобили', 'Договоры'].includes(active[2])
            || exportList && !journalTitles.includes(active[2])) && confirmedCaption(tab, active[2]));
        // Unlike the drivers tool, this directory is the lease's original tab.
        const directoryTool = exportList && directory ? {
            current:active, tab, body:sourceGrid, bodyId:sourceGrid.id,
            toolPage:sourceGrid.closest('.fullSize.IWeb'),
        } : null;
        const titles = shown('.toplineBoxTitle');
        const journal = journalTitles.includes(active[2]);
        if (journal && journalTab(tab) !== active[2]) return null;
        const title = journal ? journalHeading(active[2], titles) : titles[0];
        const pageId = /^VW_(page\d+)headerTopLine_title$/.exec(title?.id)?.[1];
        const page = pageId && one(document, '[id="' + pageId + '"]');
        if (exportList && nomenclature && (!visible(page) || !page.contains(sourceGrid)
            || (page.contains(document.activeElement) && edit(document.activeElement)))) return null;
        if (!ordinary && (!page || !visible(page) || !page.contains(title) || (page.contains(document.activeElement)
            && edit(document.activeElement)))) return null;
        const original = ordinary || (journal
            ? journalEvidence(title, page, active[2], true)
            : evidence(tab, title, page));
        if (!original) return null;
        let recovery = (nativeHome || page) && recoverySnapshot();
        let leftPage = false;
        const invalidateRecovery = () => { leftPage = true; };
        window[key]?.dispose();
        const eventNames = ['pointerdown','click','keydown','beforeinput','input','change'];
        const guard = {
            token, tab, active, allowed:null, interrupted:false,
            rejectedAction:null, operatorReturn:false,
            protectedPage: ordinary ? null : page,
            statusInput:null, statusCommit:null, statusFocus:null, searchFocus:null,
            exportCaller:null, exportGrid:null, exportGridId:null, exportDialog:null,
            nativeExportClick:null, nativeExportClicked:false,
            captionProbe:null, captionProbed:false, captionReceipt:null,
            // Keep the command's exact caller and tab set, including hidden tabs.
            initialTabs: new Set(all(document, '#openedCell_cont .openedItem').map(node => node.id)),
            pendingTool:null, tools:[],
            expectTool(el, expected) {
                if (!expected) return true;
                const report = expected[0] === 'report';
                if (!report && !(expected[0] === 'tab' && el.matches('.functionItem > .functionItemBox')))
                    return true; // Selecting an existing tab never conveys ownership.
                const current = guard.state(), bar = one(document, '#openedCell_cont');
                const from = report ? guard.exportFrom : current;
                if (!bar || guard.pendingTool || from?.[0] !== 'tab' || guard.card) return false;
                const caller = one(document, '[id="' + from[1] + '"].openedItem.select');
                if (!caller || (report ? current?.[0] !== 'dialog' || caller !== guard.exportCaller
                    || el.id !== current[1].split('_')[0] + '_Ok'
                    : !['Статусы ТС: Автомобили', 'Договоры', 'drivers'].includes(expected[1]))) return false;
                const tabs = all(bar, '.openedItem');
                guard.pendingTool = {command:el, report, from, bar, caller, tabs, ids:tabs.map(node => node.id),
                    label:expected[1]};
                return true;
            },
            unchangedTabs(t, extra) {
                return t.bar === one(document, '#openedCell_cont')
                    && one(document, '[id="' + t.from[1] + '"]') === t.caller
                    && all(t.bar, '.openedItem').length === t.tabs.length + extra
                    && t.tabs.every((node, i) => t.bar.contains(node) && node.id === t.ids[i]);
            },
            rememberBody(t) {
                const visibleHeading = shown('.toplineBoxTitle')[0];
                // A report may render a visible copy while its native page heading is hidden.
                const heading = t.report && visibleHeading ? journalHeading(t.label, [visibleHeading]) : visibleHeading;
                const pageId = /^VW_(page\d+)headerTopLine_title$/.exec(heading?.id)?.[1];
                const toolPage = pageId && one(document, '[id="' + pageId + '"]');
                const bodies = t.report ? shown('textarea[id="' + t.current[2] + '"]')
                    : shown('.grid[id$="_Список"]');
                const body = bodies[0];
                if (!visible(toolPage) || !toolPage.contains(heading) || !journalCaption(heading, t.label)
                    || bodies.length !== 1 || !toolPage.contains(body) || toolPage === guard.protectedPage
                    || (!t.report && !/^form\d+_Список$/.test(body.id))
                    || (t.report && !t.reused && t.previousBodies.some(([node, id]) => node === body || id === body.id))
                    || (t.body && (t.toolPage !== toolPage || t.bodyId !== body.id))) return false;
                Object.assign(t, {heading, visibleHeading, toolPage, body, bodyId:body.id});
                return true;
            },
            sameToolBody(t) {
                const {heading, visibleHeading, toolPage, body, bodyId} = t;
                return shown('.toplineBoxTitle')[0] === visibleHeading && visible(toolPage)
                    && toolPage.contains(visibleHeading)
                    && (!t.report || one(toolPage, '[id="VW_' + toolPage.id + 'headerTopLine_title"]') === heading)
                    && visible(body) && toolPage.contains(body) && one(document, '[id="' + bodyId + '"]') === body
                    && one(document, '[id="' + toolPage.id + '"]') === toolPage;
            },
            sameToolCaption(t) {
                const {tab, caption, heading, visibleHeading, label} = t;
                return one(tab, ':scope > .openedItemTitle') === caption && journalCaption(heading, label)
                    && (heading === visibleHeading || journalCaption(visibleHeading, label))
                    && clean(caption.textContent) === label && confirmedCaption(tab, label);
            },
            cleanTool(t) {
                const dirty = '.modified,.dirty,[aria-invalid="true"]';
                return ![t.body, t.toolPage, t.tab].some(node => node.matches(dirty)) && !t.tab.querySelector(dirty);
            },
            sameReportSource(t) {
                const source = t.sourceGrid;
                return confirmedCaption(t.caller, t.from[2]) && (!source || guard.ownsExportGrid(source.id, source.node));
            },
            safeToolFocus(t) {
                const focused = document.activeElement;
                if (!edit(focused)) return true;
                if (t.reused || guard.interrupted) return false;
                if (t.report) return focused === t.body;
                // After closing its own report, 1C restores focus to the status filter.
                // Never accept another editor, a replacement node or a changed filter.
                return focused === t.returnedStatus && guard.isLineFilter(t, focused);
            },
            isLineFilter(t, input) {
                if (t.label !== 'Статусы ТС: Автомобили' || !t.toolPage.contains(input)
                    || !statusValue(input) || !input.id.startsWith(t.bodyId.split('_')[0] + '_')
                    || clean(input.value) !== 'На линии' || input.matches('[aria-expanded="true"],.dirty,.modified')
                    || shown('#editDropDown').length) return false;
                const id = input.id.replace(/Значение_i0$/, 'Использование');
                const toggle = one(t.toolPage, '[id="' + id + '"]');
                return visible(toggle) && toggle.classList.contains('select');
            },
            reportRefusal(t) {
                if (!t?.report || !t.dispatched || t.sent || guard.pendingTool) return 'report-binding';
                if (t.reused) return 'report-reused';
                if (guard.interrupted || !guard.origin(false) || !guard.sameScreen(t.current)) return 'report-origin';
                if (!guard.unchangedTabs(t, 1)
                    || t.tab !== one(t.bar, '[id="' + t.current[1] + '"].openedItem.select')) return 'report-tabs';
                if (!guard.sameReportSource(t)) return 'report-source';
                if (!guard.sameToolBody(t)) return 'report-body';
                if (!guard.sameToolCaption(t)) return 'report-caption';
                if (!guard.cleanTool(t)) return 'report-dirty';
                return guard.safeToolFocus(t) ? null : 'report-focus';
            },
            ownsReport(t) {
                // Remember only the failed predicate, never a document value or DOM identifier.
                guard.reportDenial = guard.reportRefusal(t);
                return !guard.reportDenial;
            },
            refreshList() {
                // 1C can remount a list after a filter, page turn or confirmed return from a child.
                const t = guard.tools.at(-1);
                if (t && !t.report && !t.sent && !guard.interrupted && !modal().length
                    && t.tab.matches('.openedItem.select') && guard.sameScreen(t.current))
                    guard.rememberBody(t);
            },
            observeTool(current) {
                const t = guard.pendingTool;
                // The command and the newly opened list can have different names.
                // Bind one exact caption before checking the tab, body and caller.
                if (t && !t.report && t.label === 'drivers' && current?.[0] === 'tab'
                    && ['Список водителей', 'Водители'].includes(current[2])) t.label = current[2];
                if (!t || !current || (t.report ? current[0] !== 'report'
                    : current[0] !== 'tab' || current[2] !== t.label)) return true;
                const tab = one(t.bar, '[id="' + current[1] + '"].openedItem.select');
                if (!t.dispatched || !tab || !tabId.test(tab.id)) return false;
                const reused = t.tabs.includes(tab) && guard.unchangedTabs(t, 0);
                if (reused && !t.report) {
                    guard.pendingTool = null;
                    return true;
                }
                if (!reused && (t.tabs.includes(tab) || t.ids.includes(tab.id) || guard.initialTabs.has(tab.id)
                    || !guard.unchangedTabs(t, 1))) return false;
                const caption = one(tab, ':scope > .openedItemTitle');
                if (!caption) return false;
                const label = clean(caption.textContent);
                if (t.report) {
                    const heading = shown('.toplineBoxTitle')[0];
                    if (!reportTitles.has(label) || !heading || !journalCaption(heading, label)
                        || !confirmedCaption(tab, label) || !confirmedCaption(t.caller, t.from[2])) return false;
                } else if (label !== t.label) {
                    return false;
                }
                Object.assign(t, {tab, caption, current, label, reused});
                if (!guard.rememberBody(t)) return true;
                guard.tools.push(t);
                guard.pendingTool = null;
                return true;
            },
            toolTransition(current) {
                const t = guard.tools.at(-1);
                if (!t?.sent || guard.interrupted || modal().length || !guard.origin(false, true)) return false;
                const selected = all(t.bar, activeTab).filter(visible);
                // A close can detach its own tab first and select the caller on the next render.
                if (!current && !selected.length && !t.reused && !t.tab.isConnected
                    && !document.getElementById(t.current[1]) && guard.unchangedTabs(t, 0)
                    && visible(t.body) && visible(t.visibleHeading) && guard.safeToolFocus(t)) return true;
                return selected.length === 1 && selected[0] === t.caller && visible(t.body)
                    && (!current || (current[0] === t.current[0] && current[2] === t.current[2]));
            },
            finishTool() {
                const t = guard.tools.at(-1);
                if (guard.pendingTool) return 'pending';
                if (!t) return 'existing';
                if (!guard.safeToolFocus(t)) return 'focus';
                if (t.sent || guard.card || guard.interrupted || guard.allowed || !guard.origin(false)
                    || modal().length || !guard.unchangedTabs(t, t.reused ? 0 : 1)
                    || !guard.sameScreen(t.current)) return 'screen';
                const {tab, toolPage, body} = t;
                if (!guard.sameToolBody(t)) return 'body';
                if (!guard.sameToolCaption(t)) return 'caption';
                if (!guard.cleanTool(t)) return 'dirty';
                if ((!t.report && (!/^form\d+_Список$/.test(body.id) || shown('.grid[id$="_Список"]').length !== 1))
                    || toolPage === guard.protectedPage
                    || one(document, '[id="' + t.current[1] + '"]') !== tab
                    || !tab.matches('.openedItem.dots.select') || !enabled(tab)
                    || (t.report && !guard.sameReportSource(t))) return 'source';
                if (t.report && !t.reused && t.lastRead !== undefined
                    && (body.value !== t.lastRead || !guard.ownsReport(t))) return 'changed';
                // Returning from a reused text tab selects its caller without touching the close control.
                const target = t.reused ? t.caller : guard.closeControl(tab, toolPage);
                if (!visible(target) || !enabled(target) || (t.reused && !confirmedCaption(target, t.from[2])))
                    return 'close-control';
                t.sent = true;
                target.click();
                return t.from;
            },
            toolReturned() {
                const t = guard.tools.at(-1);
                if (!t?.sent || (!t.reused && (t.tab.isConnected || document.getElementById(t.current[1]))) || visible(t.body)
                    || guard.interrupted || modal().length || !guard.unchangedTabs(t, 0)
                    || !t.caller.matches('.openedItem.select') || !guard.sameScreen(t.from)) return false;
                guard.tools.pop();
                guard.refreshList();
                const list = guard.tools.at(-1);
                if (t.report && !t.reused && t.lastRead !== undefined && list?.tab === t.caller
                    && !list.report && guard.sameToolBody(list) && guard.sameToolCaption(list)) {
                    const filters = all(list.toolPage, 'input[id$="Значение_i0"]')
                        .filter(input => guard.isLineFilter(list, input));
                    list.returnedStatus = filters.length === 1 ? filters[0] : null;
                }
                return t.report ? 'report' : t.label;
            },
            closeControl(tab, owner) {
                const crosses = all(tab, ':scope > .ico.iHoverRound.openedClose');
                const header = one(document, '[id="VW_' + owner.id + 'headerTopLine_cmd_CloseButton"]');
                if (crosses.length > 1) return null;
                const close = visible(crosses[0]) ? crosses[0] : header;
                if (!visible(close) || !enabled(close)
                    || close.closest('[hidden],[inert],[aria-hidden="true"],:disabled,[aria-disabled="true"],.disabled')
                    || clean(close.title) !== 'Закрыть' || (close === header && !owner.contains(header))
                    || close.closest('form, a[href], [contenteditable="true"]')) return null;
                return close;
            },
            card:null,
            beginCard() {
                const list = guard.state(), bar = one(document, '#openedCell_cont');
                if (!bar || guard.card || list?.[0] !== 'tab' || list[2] !== 'Договоры') return false;
                const caller = one(bar, '[id="' + list[1] + '"].openedItem.select');
                if (!caller) return false;
                // Snapshot hidden as well as visible tabs before the first event of the double click.
                const tabs = all(bar, '.openedItem');
                guard.card = {bar, caller, list, tabs, ids:tabs.map(el => el.id),
                    numbers:all(document, 'input[id$="_Номер_i0"]')};
                return true;
            },
            cardTransition(current) {
                const c = guard.card;
                if (!c?.dispatched || (c.tab && !c.sent && !c.reused)
                    || guard.interrupted || modal().length || !guard.origin(false)
                    || c.bar !== one(document, '#openedCell_cont') || !c.bar.contains(c.caller)) return false;
                const selected = all(c.bar, activeTab).filter(visible);
                if (!current && c.sent && !selected.length && !c.tab.isConnected
                    && !document.getElementById(c.tabId) && visible(c.number) && visible(c.heading)
                    && !edit(document.activeElement)) return true;
                if (!current || selected.length !== 1) return false;
                // This only permits waiting while the previous body is still rendered.
                if (c.sent || c.reused) return selected[0] === c.caller && current[0] === 'card'
                    && current[2] === c.current[2] && visible(c.number) && visible(c.heading);
                return !c.tab && current[0] === 'tab' && current[2] === 'Договоры'
                    && tabId.test(selected[0].id) && !c.ids.includes(selected[0].id)
                    && all(c.bar, '.openedItem').filter(el => !c.tabs.includes(el)).length === 1;
            },
            cleanCard(tab, form, label) {
                const dirty = '.modified,.dirty,[aria-invalid="true"]';
                return /^Договор(?:\s|$)/.test(label) && !label.includes('*')
                    && !tab.matches(dirty) && !tab.querySelector(dirty) && !form.matches(dirty)
                    && !clean(tab.textContent).includes('*') && enabled(tab)
                    && [tab.title, tab.getAttribute('aria-label')].map(clean).every(text => !text || text === label);
            },
            bindCard(prefix) {
                const c = guard.card, current = guard.state();
                if (!c?.dispatched || c.tab || current?.[0] !== 'card' || !/^form\d+$/.test(prefix)
                    || !guard.origin(false) || !c.caller.isConnected || c.bar !== one(document, '#openedCell_cont'))
                    return false;
                const tab = one(c.bar, '[id="' + current[1] + '"].openedItem.select');
                const number = one(document, '[id="' + prefix + '_Номер_i0"]');
                if (!tab || !visible(number) || clean(number.value) !== current[2]) return false;
                const previous = c.ids.indexOf(tab.id);
                const added = all(c.bar, '.openedItem').filter(node => !c.tabs.includes(node));
                const reused = previous !== -1;
                if (reused ? (added.length || c.tabs[previous] !== tab)
                    : (added.length !== 1 || added[0] !== tab || c.numbers.includes(number))) return false;
                const heading = shown('.toplineBoxTitle')[0];
                const pageId = /^VW_(page\d+)headerTopLine_title$/.exec(heading?.id)?.[1];
                const cardPage = pageId && one(document, '[id="' + pageId + '"]');
                const form = one(document, '[id="' + prefix + '_container"]');
                const caption = one(tab, ':scope > .openedItemTitle');
                const label = clean(heading?.title);
                if (!caption || !visible(cardPage) || !cardPage.contains(heading)
                    || !form || !cardPage.contains(form) || !form.contains(number)
                    || !guard.cleanCard(tab, form, label)) return false;
                Object.assign(c, {tab, current, prefix, number, heading, cardPage, form, caption,
                    reused, label, tabId:tab.id, pageId});
                // Cancellation can occur after opening but before the first grid sample.
                c.grid = one(form, '[id="' + prefix + '_ПродлениеДоговоры"]');
                c.receipt = c.grid && guard.cardSnapshot(c.grid);
                return true;
            },
            cardSnapshot(grid) {
                const c = guard.card;
                if (!c?.form?.contains(grid) || !visible(grid) || grid.id !== c.prefix + '_ПродлениеДоговоры'
                    || grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')) return null;
                const fields = all(c.form, 'input[id]').filter(el => visible(el)
                    && /_(Номер|Дата|ТС|Водитель|Статус|НачалоДействия|ОкончаниеДействия(?:БезПродления)?)_i0$/.test(el.id));
                return JSON.stringify([fields.map(el => [el.id, el.value]), grid.innerText,
                    all(grid, '.gridLineEmpty').filter(visible).length]);
            },
            finishCard(prefix) {
                const c = guard.card;
                if (!c?.tab || c.sent || c.prefix !== prefix || !guard.sameScreen(c.current)
                    || !guard.origin(false) || guard.allowed || modal().length || guard.interrupted
                    || c.bar !== one(document, '#openedCell_cont') || !c.bar.contains(c.caller)
                    || c.caller.id !== c.list[1] || !c.bar.contains(c.tab)
                    || one(document, '[id="' + c.current[1] + '"]') !== c.tab) return false;
                const {tab, number, heading, cardPage, form, caption, label, pageId} = c;
                if (edit(document.activeElement) || !tab.matches('.openedItem.dots.select')
                    || c.tabs.some((node, i) => !c.bar.contains(node) || node.id !== c.ids[i])
                    || all(c.bar, '.openedItem').length !== c.tabs.length + (c.reused ? 0 : 1)
                    || !guard.cleanCard(tab, form, label) || clean(heading.title) !== label
                    || (clean(heading.innerText) && clean(heading.innerText) !== label)
                    || clean(caption.textContent) !== label
                    || one(tab, ':scope > .openedItemTitle') !== caption
                    || one(document, '[id="' + pageId + '"]') !== cardPage || !visible(cardPage)
                    || !cardPage.contains(heading) || !visible(heading) || !cardPage.contains(form)
                    || one(document, '[id="' + prefix + '_container"]') !== form
                    || one(document, '[id="' + prefix + '_Номер_i0"]') !== number
                    || !form.contains(number) || !visible(number) || clean(number.value) !== c.current[2]
                    || !c.receipt || c.receipt !== guard.cardSnapshot(c.grid)) return false;
                if (c.reused) return 'existing';
                const close = guard.closeControl(tab, cardPage);
                if (!close) return false;
                // One DOM click. Never hover, use a keyboard shortcut or answer a save/discard prompt.
                c.sent = true;
                close.click();
                return 'sent';
            },
            cardReturned() {
                const c = guard.card;
                if (!c?.tab || guard.interrupted || !guard.origin(false) || modal().length
                    || !guard.sameScreen(c.list) || c.bar !== one(document, '#openedCell_cont')
                    || one(c.bar, '[id="' + c.list[1] + '"].openedItem.select') !== c.caller) return false;
                if (c.reused ? !c.bar.contains(c.tab) : (!c.sent || c.tab.isConnected
                    || document.getElementById(c.tabId) || c.number.isConnected || c.form.isConnected)) return false;
                guard.card = null;
                guard.refreshList();
                return true;
            },
            ownsExportGrid(gridId, grid = guard.exportGrid) {
                if (!/^form\d+_Список$/.test(gridId) || grid?.id !== gridId) return false;
                const grids = all(document, '[id="' + gridId + '"]');
                return !grids.length || (grids.length === 1 && grids[0] === grid);
            },
            driverTool(caller) {
                const t = guard.tools.at(-1);
                return caller?.[0] === 'tab' && ['Список водителей', 'Водители'].includes(caller[2])
                    && t?.label === caller[2] && t.current[1] === caller[1] && !t.reused
                    && guard.sameToolBody(t) && guard.sameToolCaption(t) && guard.cleanTool(t)
                    && guard.unchangedTabs(t, 1) ? t : null;
            },
            excelTool(caller) {
                if (!directoryTool) return guard.driverTool(caller);
                return caller?.[0] === 'tab' && caller[1] === active[1] && caller[2] === active[2]
                    && guard.origin(false) && tab.matches('.openedItem.select')
                    && one(document, '[id="' + exportPrefix + '_Список"].grid') === sourceGrid
                    && visible(sourceGrid) ? directoryTool : null;
            },
            excelPicker() {
                const request = guard.excel;
                const tool = request?.tool;
                const masks = modal();
                if (!tool || masks.length !== 1 || !masks[0].matches('.surface.surfaceBlack')
                    || guard.excelTool(tool.current) !== tool || !tool.tab.matches('.openedItem.select')
                    || !guard.origin(false)) return null;
                const submit = one(document, '[id$="_ФормаОк"].press.pressCommand.pressDefault');
                const prefix = /^(form\d+)_ФормаОк$/.exec(submit?.id)?.[1];
                if (!prefix || prefix === tool.bodyId.split('_')[0] || request.previous.has(submit)) return null;
                const form = one(document, '[id="' + prefix + '_container"]');
                const frame = form?.parentElement?.closest('.fullSize.IWeb');
                if (!frame || frame === tool.toolPage || frame.id === 'mainSurface' || !form.contains(submit)
                    || form.contains(masks[0]) || form.querySelector('[aria-busy="true"]')) return null;
                const heading = one(frame, '.frameTopline .toplineBox');
                const expected = 'Выберите поля к выгрузке';
                if (!visible(heading)) return null;
                const labels = [heading.title, heading.getAttribute('aria-label'), heading.innerText];
                for (const copy of all(heading, '.toplineBoxTitle')) labels.push(copy.textContent, copy.title);
                const captions = labels.map(clean).filter(Boolean);
                if (!captions.length || captions.some(text => text !== expected)) return null;
                const button = name => one(document, '[id="' + prefix + '_' + name + '"]');
                const cancel = button('ФормаОтмена');
                const select = button('СписокРеквизитовВыбратьВсе');
                const clear = button('СписокРеквизитовСнятьВсе');
                if (![submit, cancel, select, clear].every(node => visible(node) && form.contains(node)
                        && node.matches('.press.pressCommand'))
                    || !/^ок$/i.test(clean(submit.innerText)) || clean(cancel.innerText) !== 'Отмена') return null;
                const panel = {frame, form, heading, submit, cancel, select, clear, mask:masks[0]};
                if (request.panel && Object.keys(panel).some(k => request.panel[k] !== panel[k])) return null;
                request.panel = panel;
                return ['excel_picker', prefix, tool.current[1], true];
            },
            state() {
                if (guard.interrupted) return null;
                const active = screen();
                if (guard.excel && active?.[0] === 'loading' && active[3])
                    return guard.excelPicker() || active;
                if (!active || !['dialog', 'export_loading'].includes(active[0])) return active;
                // A stock menu action binds the list. Never downgrade that proof
                // to the legacy standalone format input after a redraw.
                if (!active[2]) return guard.exportGrid || guard.exportDialog ? null : active;
                if (!guard.exportCaller || guard.exportCaller !== one(document, '[id="' + active[2] + '"]'))
                    return null;
                const format = one(document, '[id="' + active[1] + '"]');
                const panel = format && exportPanel(format, modal()[0], shown('.toplineBoxTitle'));
                const owned = guard.exportDialog;
                if (!panel || (owned && (panel.root !== owned.root || panel.form !== owned.form
                    || panel.format !== owned.format || (owned.heading && panel.heading !== owned.heading)))) return null;
                guard.exportDialog = panel;
                const receipt = guard.captionReceipt;
                if (receipt && !guard.sameCaptionSnapshot(receipt, panel)) return null;
                return panel.ready || (receipt && panel.waiting?.[0] === 'caption-unreadable')
                    ? ['dialog', active[1], active[2], active[3]] : ['loading', '', '', true];
            },
            sameCaptionSnapshot(snapshot, panel) {
                if (!panel.heading || !sameCaptionNodes(snapshot.panel, panel) || snapshot.caller !== guard.exportCaller
                    || snapshot.grid !== guard.exportGrid || !guard.ownsExportGrid(snapshot.grid.id)) return false;
                const signature = captionSignature(panel.heading);
                return signature.state === snapshot.signature.state && signature.nodes.length === snapshot.signature.nodes.length
                    && signature.nodes.every((node, index) => node === snapshot.signature.nodes[index]);
            },
            sameScreen(snapshot) {
                return JSON.stringify(guard.state()) === JSON.stringify(snapshot);
            },
            arm(el, mode) {
                if (guard.interrupted || (guard.protectedPage?.contains(el)
                    && !(exportList && ['direct_export_more', 'export_open'].includes(mode)))) return false;
                if (mode === 'direct_export_more') {
                    const id = exportPrefix + '_allActionsФормаКоманднаяПанель';
                    if (!exportList || !guard.origin(true) || !visible(sourceGrid)
                        || one(document, '[id="' + id + '"].press.pressCommand.pressMore') !== el) return false;
                } else if (mode === 'driver_export_more') {
                    const tool = guard.driverTool(screen());
                    const prefix = tool?.bodyId.split('_')[0];
                    if (!prefix || !tool.toolPage.contains(el) ||
                        one(tool.toolPage, '[id="' + prefix + '_allActionsФормаКоманднаяПанель"]'
                            + '.press.pressCommand.pressMore') !== el) return false;
                } else if (mode === 'directory_excel') {
                    const tool = guard.excelTool(screen());
                    const prefix = tool?.bodyId.split('_')[0];
                    if (!prefix || !visible(tool.body)) return false;
                    const moreId = prefix + '_allActionsФормаКоманднаяПанель';
                    const more = one(tool === directoryTool ? document : tool.toolPage,
                        '[id="' + moreId + '"].press.pressCommand.pressMore');
                    const popup = one(document, '[id="' + moreId + '_submenu"]');
                    const item = el.closest('.submenuBlock');
                    if (!visible(more) || !enabled(more) || !more.classList.contains('pressChecked')
                        || !visible(popup) || !item || !popup.contains(item) || !visible(item) || !enabled(item)
                        || item.closest('[aria-busy="true"],.disabled,.pressDisabled,[aria-disabled="true"]')
                        || !item.id.startsWith(prefix + '_popup_Форма')
                        || one(document, '[id="' + CSS.escape(item.id) + '"]') !== item
                        || one(item, '.submenuName') !== el) return false;
                    const matches = all(popup, '.submenuBlock .submenuName').filter(node =>
                        /^Сохранить в Excel$/i.test(clean(node.innerText)) && visible(node));
                    if (matches.length !== 1 || matches[0] !== el || guard.excel || modal().length) return false;
                    guard.excel = {tool, previous:new Set(all(document, '[id$="_ФормаОк"]'))};
                } else if (['picker_select', 'picker_submit', 'picker_cancel'].includes(mode)) {
                    if (!guard.excelPicker() || !enabled(el)) return false;
                    const request = guard.excel;
                    const key = mode.slice('picker_'.length);
                    if (request.panel[key] !== el || request.sent) return false;
                    if (key === 'select') {
                        if (request.selected) return false;
                        request.selected = true;
                    } else {
                        if (key === 'submit' && !request.selected) return false;
                        request.sent = key;
                    }
                } else if (mode === 'contract_search') {
                    if (!guard.contractSearch(el)) return false;
                } else if (mode === 'status_input') {
                    if (!statusValue(el)) return false;
                    guard.statusInput = {input:el};
                } else if (mode === 'status_dropdown') {
                    if (!el.id.endsWith('Значение_DLB') || edit(document.activeElement)
                        || shown('#editDropDown').length) return false;
                    const input = document.getElementById(el.id.slice(0, -4) + '_i0');
                    if (!statusValue(input)) return false;
                    guard.statusInput = {input, dropdown:el, previous:input.value};
                } else if (mode === 'status_option') {
                    const selection = guard.statusInput;
                    guard.statusInput = null;
                    const input = selection?.input;
                    const options = shown(selection?.dropdown ? statusMenuItems : '.eddText')
                        .filter(node => clean(node.innerText) === 'На линии');
                    if (!statusValue(input) || input.value !== (selection.dropdown ? selection.previous : 'На линии')
                        || (selection.dropdown && !visible(selection.dropdown))
                        || options.length !== 1 || options[0] !== el) {
                        guard.interrupted = true;
                        return false;
                    }
                    guard.statusCommit = input;
                } else if (mode === 'export_open') {
                    const caller = screen();
                    const drivers = guard.driverTool(caller);
                    if (caller?.[0] !== 'tab' || (!['Статусы ТС: Автомобили', 'Договоры'].includes(caller[2])
                        && !drivers && !(exportList && guard.origin(true)))
                        || !/^Вывести\s+список(?:\s*(?:\.{3}|…))?$/.test(clean(el.innerText))) return false;
                    let grid = null;
                    if (el.matches('.submenuName')) {
                        const item = el.closest('.submenuBlock');
                        const prefix = /^(form\d+)_popup_ФормаВывестиСписок$/.exec(item?.id)?.[1];
                        const popup = prefix && one(document,
                            '[id="' + prefix + '_allActionsФормаКоманднаяПанель_submenu"]');
                        if (!visible(popup) || !popup.contains(item)) return false;
                        if (nomenclature) {
                            const more = one(document, '[id="' + prefix + '_allActionsФормаКоманднаяПанель"]'
                                + '.press.pressCommand.pressMore.pressChecked');
                            if (!visible(more) || !enabled(more) || !visible(item) || !enabled(item)
                                || item.closest('[aria-busy="true"],.disabled,.pressDisabled,[aria-disabled="true"]')
                                || one(item, '.submenuName') !== el) return false;
                        }
                        grid = one(document, '[id="' + prefix + '_Список"].grid');
                        if (!visible(grid)) return false;
                    } else if (drivers && drivers.toolPage.contains(el)
                        && el.matches('.press.pressCommand') && !el.closest('.submenuBlock')) {
                        const prefix = drivers.bodyId.split('_')[0];
                        if (one(document, '[id="' + prefix + '_ФормаВывестиСписок"]') !== el
                            || shown('[id="' + prefix + '_allActionsФормаКоманднаяПанель_submenu"]').length)
                            return false;
                        grid = drivers.body;
                    } else if (exportList && directory
                        && one(document, '[id="' + exportPrefix + '_ФормаВывестиСписок"]') === el
                        && el.matches('.press.pressCommand') && !el.closest('.submenuBlock')
                        && !shown('[id="' + exportPrefix + '_allActionsФормаКоманднаяПанель_submenu"]').length) {
                        grid = sourceGrid;
                    }
                    if (exportList && grid !== sourceGrid) return false;
                    if (drivers && grid !== drivers.body) return false;
                    guard.exportCaller = one(document, '[id="' + caller[1] + '"]');
                    guard.exportFrom = caller;
                    if (!guard.exportCaller) return false;
                    guard.exportGrid = grid;
                    guard.exportGridId = grid?.id;
                    guard.captionProbe = guard.captionReceipt = null;
                    guard.captionProbed = false;
                    guard.nativeExportClicked = false;
                    guard.exportDialog = null;
                    guard.orderFieldsReady = null;
                } else if (mode === 'order_column' || mode === 'order_column_up') {
                    if (!exportList || !journal || guard.state()?.[0] !== 'dialog'
                        || !guard.exportDialog?.form.contains(el) || !visible(el) || !enabled(el)) return false;
                    const prefix = guard.exportDialog.format.id.split('_')[0] + '_';
                    const grid = one(guard.exportDialog.form, '[id="' + prefix + 'AvailableColumnsElement"].grid');
                    if (!grid) return false;
                    if (mode === 'order_column_up') {
                        const bar = one(grid, '[id="vertScroll_' + grid.id + '"].scroll.scrollV');
                        if (!bar || bar.closest('.grid') !== grid || el.closest('.scroll') !== bar
                            || one(bar, ':scope > .scrollArrow.scrollArrowBack') !== el
                            || el.matches('.scrollArrowNext') || el.closest('[inert],a,label,input,button,textarea,select'))
                            return false;
                    } else if (!(el.id === prefix + 'UnckeckAll' && el.matches('.press.pressCommand')
                        || grid.contains(el) && el.matches('.checkbox.zoomI,.scrollTrack'))) return false;
                    guard.orderFieldsReady = null;
                } else if (mode === 'direct_export_ok') {
                    if (!guard.directExportReady(el)) return false;
                } else if (mode === 'export_cancel') {
                    const dialog = guard.state();
                    const prefix = dialog?.[0] === 'dialog' && dialog[1].split('_')[0];
                    if (!prefix || !guard.exportDialog?.form.contains(el) || clean(el.innerText) !== 'Отмена'
                        || !visible(el) || !enabled(el)) return false;
                    const nativeCancel = guard.exportDialog.form.matches('.IWeb') && el.matches('.press.pressCommand');
                    if (el.id !== prefix + '_Cancel' && !nativeCancel) return false;
                } else if (mode) {
                    return false;
                } else if (guard.exportDialog?.form.isConnected && modal().length) {
                    const dialog = guard.state();
                    if (dialog?.[0] !== 'dialog' || !dialog[2]) return false;
                    const prefix = dialog[1].split('_')[0] + '_';
                    const control = guard.exportDialog.form.contains(el) &&
                        ['DocumentTypeElement_DLB', 'CheckAll', 'Ok'].some(field => el.id === prefix + field);
                    const option = el.matches(statusMenuItems) && clean(el.innerText) === 'Текстовый документ';
                    if ((!control && !option) || !visible(el) || !enabled(el)) return false;
                }
                guard.allowed = el;
                return true;
            },
            directExportReady(el) {
                const panel = guard.exportDialog;
                const selection = panel?.controls?.selection;
                return guard.state()?.[0] === 'dialog' && panel?.controls?.submit === el
                    && (!(exportList && journal) || guard.orderFieldsReady?.() === true)
                    && visible(selection) && selection.matches('.checkbox.zoomI:not(.select):not([aria-checked="true"])')
                    && panel.format.value === 'Текстовый документ';
            },
            releaseStatusFocus() {
                const focus = guard.statusFocus;
                guard.statusFocus = null;
                if (!focus || guard.interrupted || document.activeElement !== focus.target) return;
                if (visible(focus.previous)) focus.previous.focus({preventScroll:true});
                if (document.activeElement === focus.target) focus.target.blur();
            },
            contractSearch(el) {
                const active = guard.state();
                const prefix = /^(form\d+)_.*СтрокаПоиска_i0$/.exec(el.id)?.[1];
                if (active?.[0] !== 'tab' || active[2] !== 'Договоры' || !prefix
                    || !(el instanceof HTMLInputElement) || el.type !== 'text' || el.readOnly) return false;
                const fields = shown('input[id^="' + prefix + '_"][id*="СтрокаПоиска"]');
                return fields.length === 1 && fields[0] === el && visible(one(document, '[id="' + prefix + '_Список"].grid'));
            },
            releaseSearchFocus() {
                const focus = guard.searchFocus;
                guard.searchFocus = null;
                if (!focus || guard.interrupted || document.activeElement !== focus.target) return;
                if (visible(focus.previous)) focus.previous.focus({preventScroll:true});
                if (document.activeElement === focus.target) focus.target.blur();
            },
            disarm() {
                if (guard.allowed) guard.refreshList();
                if (guard.statusCommit) guard.releaseStatusFocus();
                if (guard.nativeExportClick) window.removeEventListener('click', guard.nativeExportClick);
                guard.nativeExportClick = null;
                guard.allowed = null;
                guard.statusCommit = null;
            },
            act(el, action, value, mode, verify = null) {
                if (action === 'fill') {
                    if (!(el instanceof HTMLInputElement) || el.type === 'password' || el.readOnly) return false;
                    if (mode === 'contract_search') {
                        const active = document.activeElement;
                        if (edit(active)) return false;
                        guard.searchFocus = {target:el, previous:active};
                        el.focus({preventScroll:true});
                        if (document.activeElement !== el || guard.interrupted || !guard.contractSearch(el)) return false;
                        el.value = value;
                        el.dispatchEvent(new InputEvent('input', {
                            bubbles:true, composed:true, inputType:value ? 'insertText' : 'deleteContentBackward',
                            data:value || null,
                        }));
                        return true;
                    }
                    if (guard.statusInput?.input === el) {
                        // 1C opens the status suggestions only for its active
                        // editor. Focus this verified DOM control, not the tab.
                        const active = document.activeElement;
                        if (edit(active)) return false;
                        guard.statusFocus = {target:el, previous:active};
                        el.focus({preventScroll:true});
                        if (document.activeElement !== el || guard.interrupted || !statusValue(el)) return false;
                    }
                    el.value = value;
                    el.dispatchEvent(new InputEvent('input', {bubbles:true, composed:true}));
                    return true;
                }
                if (action === 'press') {
                    const code = {Enter:13, End:35}[value];
                    if (!(el instanceof HTMLInputElement) || !code) return false;
                    if (mode === 'contract_search' && (guard.searchFocus?.target !== el
                        || document.activeElement !== el)) return false;
                    for (const type of ['keydown', 'keyup']) {
                        el.dispatchEvent(new KeyboardEvent(type, {
                            key:value, code:value, keyCode:code, which:code, bubbles:true, cancelable:true,
                        }));
                    }
                    return true;
                }
                if (action !== 'click' && action !== 'dblclick') return false;
                const {left, top, width, height} = el.getBoundingClientRect();
                const options = {view:window, bubbles:true, cancelable:true, composed:true, button:0,
                    clientX:left + width / 2, clientY:top + height / 2};
                const pointer = {pointerId:1, pointerType:'mouse', isPrimary:true};
                const count = action === 'dblclick' ? 2 : 1;
                if (count === 2 && !guard.beginCard()) return false;
                const format = guard.exportDialog?.format;
                const exportDropdown = format && el.id === format.id.replace(/_i0$/, '_DLB') && el.closest('label');
                for (let detail = 1; detail <= count; detail++) {
                    if (verify && !verify()) return false;
                    if (!el.isConnected) break;
                    el.dispatchEvent(new PointerEvent('pointerdown', {...options, ...pointer, buttons:1}));
                    if (el.isConnected) el.dispatchEvent(new MouseEvent('mousedown', {...options, buttons:1, detail}));
                    // Only a legacy typed lookup needs the input commit.
                    // The native dropdown applies its selected value itself.
                    if (guard.statusFocus && guard.statusCommit?.isConnected) {
                        guard.statusCommit.dispatchEvent(new Event('change', {bubbles:true}));
                    }
                    if (el.isConnected) el.dispatchEvent(new PointerEvent('pointerup', {...options, ...pointer, buttons:0}));
                    if (el.isConnected) el.dispatchEvent(new MouseEvent('mouseup', {...options, detail}));
                    if (el.isConnected) {
                        if (verify && !verify()) return false;
                        const click = new MouseEvent('click', {...options, detail});
                        if (!exportDropdown) {
                            const pending = guard.pendingTool;
                            if (pending?.command === el) {
                                if (guard.interrupted || !guard.unchangedTabs(pending, 0)
                                    || !pending.caller.matches('.openedItem.select')) return false;
                                if (pending.report) {
                                    if (guard.exportGridId) {
                                        const source = {id:guard.exportGridId, node:guard.exportGrid};
                                        if (!guard.ownsExportGrid(source.id, source.node)) return false;
                                        pending.sourceGrid = source;
                                    }
                                    // A newly selected tab can still contain an older, hidden document.
                                    pending.previousBodies = all(document, 'textarea[id$="_TextDocument"]')
                                        .map(node => [node, node.id]);
                                }
                                pending.dispatched = true;
                            }
                            el.dispatchEvent(click);
                            continue;
                        }
                        // Let 1C handle the click before suppressing the HTML label's
                        // default activation of the associated input.
                        const cancelLabel = event => {if (event === click) event.preventDefault();};
                        window.addEventListener('click', cancelLabel);
                        try {
                            el.dispatchEvent(click);
                        } finally {
                            window.removeEventListener('click', cancelLabel);
                        }
                    }
                }
                if (count === 2) {
                    if (!el.isConnected || guard.interrupted || !verify || !verify()) return false;
                    el.dispatchEvent(new MouseEvent('dblclick', {...options, detail:2}));
                    guard.card.dispatched = true;
                }
                return true;
            },
            origin(requireActive, allowRemount = false) {
                if (!visible(tab) || !tab.isConnected || one(document, '[id="' + active[1] + '"]') !== tab
                    || tab.title !== tabTitle || clean(tab.textContent) !== tabCaption || tab.getAttribute('aria-label') !== tabLabel
                    || (nativeHome && stockHome()?.tab !== tab)
                    || (modal().length && requireActive)) return false;
                if (exportList && requireActive
                    && (one(document, '[id="' + exportPrefix + '_Список"].grid') !== sourceGrid
                        || !visible(sourceGrid))) return false;
                if (exportList && nomenclature && requireActive
                    && (one(document, '[id="' + pageId + '"]') !== page || !page.contains(sourceGrid)
                        || (page.contains(document.activeElement) && edit(document.activeElement)))) return false;
                if (ordinary) return !requireActive || JSON.stringify(screen()) === JSON.stringify(active);
                const mounted = one(document, '[id="' + pageId + '"]');
                if (!mounted) return !requireActive && !document.getElementById(pageId)
                    && (allowRemount || !tab.classList.contains('select'));
                const currentTitle = one(mounted, '[id="VW_' + pageId + 'headerTopLine_title"]');
                if (!currentTitle) return false;
                const current = journal
                    ? journalEvidence(currentTitle, mounted, active[2], requireActive)
                    : evidence(tab, currentTitle, mounted, active[2]);
                if (current !== original) return false;
                return !requireActive || (visible(mounted) && JSON.stringify(screen()) === JSON.stringify(active)
                    && !(mounted.contains(document.activeElement) && edit(document.activeElement)));
            },
            recoverOrigin() {
                if (!recovery || leftPage || guard.allowed || !guard.origin(true) || edit(document.activeElement)
                    || shown('#editDropDown').length) return false;
                const current = recoverySnapshot();
                if (!current || current.length !== recovery.length
                    || !current.every((value, index) => value === recovery[index])) return false;
                guard.dispose(false);
                return true;
            },
            dispose(restoreFocus = true) {
                for (const event of eventNames) document.removeEventListener(event, mark, true);
                window.removeEventListener('pagehide', invalidateRecovery);
                recovery = null;
                if (restoreFocus) {
                    guard.disarm();
                    guard.releaseStatusFocus();
                    guard.releaseSearchFocus();
                } else if (guard.nativeExportClick) {
                    window.removeEventListener('click', guard.nativeExportClick);
                }
                guard.statusInput = null;
                guard.card = null;
                guard.tools = [];
                guard.pendingTool = null;
            },
        };
        function mark(event) {
            if (event.target === guard.statusCommit) return;
            if (guard.allowed?.contains(event.target)) {
                if (!guard.nativeExportClick) return;
                if (event.type === 'click' && !guard.nativeExportClicked) {
                    const active = guard.state();
                    if (active?.[0] === 'dialog' && active[2] && guard.origin(false)
                        && guard.exportDialog?.controls?.dropdown === guard.allowed && enabled(guard.allowed)
                        && hasBox(guard.allowed) && guard.allowed.checkVisibility({checkVisibilityCSS:true})
                        && !shown('#editDropDown').length) {
                        guard.nativeExportClicked = true;
                        return;
                    }
                }
                if (event.type === 'click') {
                    event.preventDefault();
                    event.stopImmediatePropagation();
                }
            }
            if (event.isTrusted || (page?.contains(event.target) && ['beforeinput','input','change'].includes(event.type))) {
                if (!guard.interrupted) guard.rejectedAction = event.type;
                guard.interrupted = true;
                if (event.isTrusted && event.type === 'click' && (tab.contains(event.target)
                    || event.target.closest?.('.openedItem .openedClose, [id$="headerTopLine_cmd_CloseButton"]')))
                    guard.operatorReturn = true;
            }
        }
        for (const event of eventNames) document.addEventListener(event, mark, true);
        window.addEventListener('pagehide', invalidateRecovery, {once:true});
        window[key] = guard;
        return active;
    }
    const guard = window[key];
    if (guard?.token !== token) return null;
    if (operation === 'recover_origin') {
        if ((requireOperatorInput && !guard.operatorReturn) || !guard.recoverOrigin()) return false;
        delete window[key];
        return true;
    }
    if (operation === 'origin') return guard.origin(true);
    if (operation === 'origin_exists') return guard.origin(false);
    if (operation === 'excel_no_response') {
        const request = guard.excel;
        const caller = screen();
        return !!request && !request.panel && !guard.interrupted && guard.origin(false)
            && !modal().length && !shown('[id$="_allActionsФормаКоманднаяПанель_submenu"]').length
            && guard.excelTool(caller) === request.tool;
    }
    if (operation === 'origin_transition') {
        // The tab selection can finish before 1C replaces the previous heading.
        // This authorizes waiting only. The original form must still pass origin(true).
        const bar = stockHome()?.bar || one(document, '#openedCell_cont');
        const selected = bar ? all(bar, activeTab).filter(visible) : [];
        return !guard.interrupted && guard.origin(false, true) && !modal().length
            && selected.length === 1 && selected[0] === guard.tab;
    }
    if (operation === 'state') {
        // Classify selection and body together. A redraw between two browser calls
        // must not turn a verified pending transition into a foreign screen.
        const current = guard.state();
        if (!guard.observeTool(current)) return null;
        return guard.cardTransition(current) || guard.toolTransition(current) ? ['loading', '', '', false] : current;
    }
    if (operation === 'tool_finish') return guard.finishTool();
    if (operation === 'tool_returned') return guard.toolReturned();
    if (operation === 'read_report') {
        const t = guard.tools.at(-1);
        if (!guard.ownsReport(t)) return null;
        // Check and read the very same node in one browser turn.
        const value = t.body.value;
        if (!guard.ownsReport(t)) return null;
        t.lastRead = value;
        return value;
    }
    if (operation === 'card_bind') return guard.bindCard(gridId);
    if (operation === 'card_finish') return guard.finishCard(gridId);
    if (operation === 'card_returned') return guard.cardReturned();
    if (operation === 'export_caption_start') {
        const current = screen();
        if (guard.captionProbed || current?.[0] !== 'export_loading' || !current[2]) return 'screen-ineligible';
        if (!guard.ownsExportGrid(gridId)) return 'grid-unconfirmed';
        if (!guard.origin(false) || !guard.state()) return 'ownership-unconfirmed';
        const panel = guard.exportDialog;
        if (!panel?.heading || panel.waiting?.[0] !== 'caption-unreadable') return 'caption-ineligible';
        guard.captionProbed = true;
        guard.captionProbe = {
            panel, caller:guard.exportCaller, grid:guard.exportGrid, signature:captionSignature(panel.heading),
            value:panel.format.value, focused:document.activeElement,
        };
        return [panel.format.id.split('_')[0], guard.exportCaller.id];
    }
    if (operation === 'export_caption_accept') {
        const current = screen(), reserved = guard.captionProbe;
        if (!reserved || !current?.[2] || !['dialog', 'export_loading'].includes(current[0])
            || !guard.origin(false) || !guard.state() || !guard.sameCaptionSnapshot(reserved, guard.exportDialog)
            || reserved.value !== guard.exportDialog.format.value
            || reserved.focused !== document.activeElement) return false;
        guard.captionReceipt = reserved;
        return true;
    }
    if (operation === 'export_caption_discard') guard.captionProbe = null;
    if (operation === 'export_native_ready' || operation === 'export_native_arm') {
        const active = guard.state();
        const dropdown = guard.exportDialog?.controls?.dropdown;
        if (!guard.ownsExportGrid(gridId)) return false;
        if (active?.[0] !== 'dialog' || !active[2] || !guard.origin(false) || guard.allowed
            || !dropdown?.isConnected || !hasBox(dropdown) || !dropdown.checkVisibility({checkVisibilityCSS:true})
            || visible(dropdown) || !enabled(dropdown) || shown('#editDropDown').length)
            return false;
        if (operation === 'export_native_ready') return true;
        guard.allowed = dropdown;
        guard.nativeExportClicked = false;
        // A native Invoke is a click on the verified control, not pointer or key input.
        // Prevent default label activation after the application's click handler.
        guard.nativeExportClick = event => {
            if (guard.allowed === dropdown && dropdown.contains(event.target)) event.preventDefault();
        };
        window.addEventListener('click', guard.nativeExportClick);
        return true;
    }
    if (operation === 'export_native_disarm') guard.disarm();
    if (operation === 'export_native_popup') {
        const active = guard.state();
        const confirmed = guard.nativeExportClicked && active?.[0] === 'dialog' && !!active[2] && guard.origin(false)
            && shown('#editDropDown').length === 1
            && shown(statusMenuItems).filter(option => clean(option.innerText) === 'Текстовый документ').length === 1;
        if (confirmed) guard.nativeExportClicked = false;
        return !!confirmed;
    }
    if (operation === 'export_diagnostic') return exportDiagnostic(guard);
    if (operation === 'rejected_action') return guard.rejectedAction;
    if (operation === 'release_search_focus') guard.releaseSearchFocus();
    if (operation === 'disallow_list_turn') guard.disarm();
    if (operation === 'dispose') guard.dispose();
    return true;
}"""
_FORM_LEASE_ACTION = r"""(el, {token, active, mode, action, value, expected}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    if (guard?.token !== token || !guard.origin(false) || !guard.sameScreen(active)
        || !el.isConnected || !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        || !el.matches(':not(.disabled):not(:disabled):not([aria-disabled="true"])')
        || !guard.arm(el, mode)) return false;
    try {
        const verify = mode === 'direct_export_ok' ? () => guard.directExportReady(el) : null;
        return guard.expectTool(el, expected) && guard.act(el, action, value, mode, verify);
    } finally {
        if (mode === 'direct_export_ok' && guard.pendingTool?.command === el && !guard.pendingTool.dispatched)
            guard.pendingTool = null;
        guard.disarm();
    }
}"""
_FLEET_MENU_CHECKS = frozenset({
    "workspace", "settling", "button", "popup-count", "popup-hidden", "busy", "possible-output",
    "sections", "item-count", *(f"section-{index}" for index in range(3)),
    *(f"item-{index}" for index in range(1, 24)),
})
_EXCEL_MENU_STATE = r"""menu => {
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width && rect.height);
    const matches = [...menu.querySelectorAll('.submenuBlock .submenuName')].filter(el =>
        visible(el) && /^\s*сохранить\s+в\s+excel\s*$/i.test(el.innerText));
    if (matches.length) return matches.length === 1 ? 'ready' : 'ambiguous';
    const hint = [...menu.querySelectorAll('[id],.submenuName,[title],[aria-label]')].some(el =>
        [el.id, el.textContent, el.title, el.getAttribute('aria-label')].some(text =>
            /сохранить\s*в\s*(excel|эксель)/i.test(text || '')));
    return hint ? 'unconfirmed' : 'absent';
}"""
_DIRECTORY_MENU_START = r"""(button, {prefix, nativeItem = false}) => {
    const visible = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width && rect.height);
    if (!button.classList.contains('pressChecked')) return 'button';
    const menus = document.querySelectorAll('[id="' + button.id + '_submenu"]');
    if (menus.length !== 1) return 'popup-count';
    const menu = menus[0];
    if (!visible(menu)) return 'popup-hidden';
    if (menu.closest('[aria-busy="true"]') || menu.querySelector('[aria-busy="true"]')) return 'busy';
    // Never equate a hidden, disabled or differently captioned output control with absence.
    const outputCaption = /вы(?:вести|грузить)\s+список/i;
    if (!nativeItem && ([...menu.querySelectorAll('[id]')].some(el => /вы(?:вести|грузить).*список/i.test(el.id)) ||
        outputCaption.test(menu.textContent) ||
        [...menu.querySelectorAll('[title], [aria-label]')].some(el =>
            outputCaption.test(el.getAttribute('title') ?? '') ||
            outputCaption.test(el.getAttribute('aria-label') ?? '')))) return 'possible-output';

"""
_DRIVER_MENU = _DIRECTORY_MENU_START + r"""
    const blocks = [...menu.querySelectorAll('.submenuBlock')].filter(visible);
    // Identify the standard commands across the beginning, settings and end
    // of the menu. Additional base-specific actions must never be invoked.
    const required = ['Изменить', 'Обновить', 'Найти', 'НастройкаСписка', 'ИзменитьФорму', 'Справка'];
    const commands = required.map(name => prefix + '_popup_Форма' + name);
    if (blocks.length < commands.length) return 'item-count';
    for (const [index, id] of commands.entries()) {
        const matches = blocks.filter(item => item.id === id);
        if (matches.length !== 1 || ![...matches[0].querySelectorAll('.submenuName')].some(visible))
            return 'item-' + (index + 1);
    }
    return 'confirmed';
}"""
_FLEET_MENU = _DIRECTORY_MENU_START + r"""
    // Only the three complete command sections seen in all three vehicle directories.
    // 1C can put other markup inside a command. Do not treat it as another menu item.
    const expected = [
        ['Изменить','Обновить','ПоискПоТекущемуЗначению','Найти','ОтменитьПоиск','ПолучитьНавигационнуюСсылку'],
        ['НастройкаСписка','ЗагрузитьНастройкиДинамическогоСписка',
         'СохранитьНастройкиДинамическогоСписка','СтандартныеНастройкиДинамическогоСписка'],
        ['КарточкаТС_all_sub','ИзменитьСтатусАктивности','УдалитьВыделенные','СоздатьОбновитьВАгрегаторе',
         'ЗагрузитьДанныеФГИСТакси','РегистрСведенийПробегиТСПробегиТС','ОплатитьЗадолженностьЦКАД',
         'ОплатитьЗадолженностьВТК','ОплатитьЗадолженностьМ7М5','ОплатитьЗадолженностьСМХ',
         'КоманднаяПанельСписокУправлениеПоиском_all_sub','ИзменитьФорму','Справка'],
    ];
    const sections = [...menu.querySelectorAll('.frameSubmenu .submenu')].filter(el =>
        !el.closest('.submenuBlock') && el.closest('.frameSubmenu').closest('[id$="_submenu"]') === menu);
    if (sections.length !== expected.length) return 'sections';
    const blocks = [...menu.querySelectorAll('.submenuBlock')].filter(visible);
    // When looking for Excel, a single, early text action does not prove that
    // the extension menu has loaded. Check the same surrounding commands too.
    if (nativeItem) {
        const matches = blocks.filter(item => item.id === prefix + '_popup_ФормаВывестиСписок');
        if (matches.length !== 1) return 'possible-output';
        blocks.splice(blocks.indexOf(matches[0]), 1);
    }
    if (blocks.length !== expected.flat().length) return 'item-count';
    let index = 0;
    for (const [section, commands] of expected.entries()) {
        for (const name of commands) {
            const item = blocks[index++];
            if (item.closest('.submenu') !== sections[section]) return 'section-' + section;
            const key = name.endsWith('_all_sub') ? '_Форма' : '_popup_Форма';
            if (item.id !== prefix + key + name) return 'item-' + index;
        }
    }
    return 'confirmed';
}"""
_NOMENCLATURE_MENU = _DIRECTORY_MENU_START + r"""
    // This directory has its own commands, not the three sections of the fleet menu.
    // Require a populated owned menu; never use its absence to authorize paging.
    return [...menu.querySelectorAll('.submenuBlock .submenuName')].some(visible) ? 'confirmed' : 'settling';
}"""
_EXPORT_CONTROL_VISIBLE = r"""el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
    [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0)"""
_LIST_TURN = r"""(control, {gridId, title, token, active, native}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    if (token && (guard?.token !== token || guard.interrupted || !guard.origin(false)
        || !guard.sameScreen(active) || guard.protectedPage?.contains(control))) return false;
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const grid = document.getElementById(gridId);
    if (!(control instanceof HTMLElement) || !control.isConnected || control.title !== title
        || !control.matches('.turn:not(.disabled):not(:disabled):not([aria-disabled="true"])')
        || control.closest('[id^="vertButtonScroll_"]')?.id !== 'vertButtonScroll_' + gridId
        || !grid?.matches('.grid') || !visible(grid) || !visible(control)
        || visible(document.getElementById('modalSurface'))) return false;
    if (native) return !!token && guard.arm(control, null);
    if (!token) {
        control.click();
        return true;
    }
    if (!guard.arm(control, null)) return false;
    try {
        return guard.act(control, 'click');
    } finally {
        guard.disarm();
    }
}"""

_LIST_SCROLL = r"""(grid, {gridId, token, active}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    if (token && (guard?.token !== token || guard.interrupted || !guard.origin(false)
        || !guard.sameScreen(active) || guard.protectedPage?.contains(grid))) return false;
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    if (document.getElementById(gridId) !== grid || !grid.matches('.grid') || !visible(grid)
        || grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')
        || visible(document.getElementById('modalSurface'))) return false;
    const bodies = [...grid.querySelectorAll('.gridBody')].filter(visible);
    if (bodies.length !== 1 || bodies[0].closest('.grid') !== grid) return false;
    const body = bodies[0];
    const {left, top, right, bottom} = body.getBoundingClientRect();
    const visibleHeight = Math.min(innerHeight, bottom) - Math.max(0, top);
    const clientX = (Math.max(0, left) + Math.min(innerWidth, right)) / 2;
    const clientY = Math.max(0, top) + visibleHeight / 2;
    const target = document.elementFromPoint(clientX, clientY);
    if (visibleHeight <= 0 || !body.contains(target) || (token && !guard.arm(body, null))) return false;
    try {
        target.dispatchEvent(new WheelEvent('wheel', {
            bubbles:true, cancelable:true, composed:true, view:window,
            deltaY:Math.max(1, Math.floor(visibleHeight / 2)), clientX, clientY,
        }));
        return true;
    } finally {
        if (token) guard.disarm();
    }
}"""

_GRID_READ = r"""(grid, request) => {
    const wanted = Array.isArray(request) ? request : request.fields;
    const search = Array.isArray(request) ? null : request.search;
    if (grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')) return null;
    const head = grid.querySelector('.gridHead:not(.gridFoot) .gridLine');
    const body = grid.querySelector('.gridBody');
    if (!head || !body) return null;
    const headers = [...head.querySelectorAll(':scope > .gridBox')].map(cell => [
        cell.innerText.trim(), cell.getAttribute('colindex')
    ]);
    const indices = wanted.map(name => {
        const columns = headers.filter(([title]) => name === title);
        return columns.length === 1 ? columns[0][1] : null;
    });
    const displayed = element => element.getClientRects().length > 0;
    const rows = [...body.querySelectorAll(':scope > .gridLine:not(.gridLineEmpty)')].filter(displayed);
    const values = rows.map(row => indices.map(index => {
        const cells = [...row.children].filter(entry => entry.getAttribute('colindex') === index);
        return cells.length === 1 && displayed(cells[0]) ? cells[0].innerText.trim() : null;
    }));
    const lease = window[Symbol.for('zakaz.contractFormLease')];
    if (lease?.card?.form && grid.id === lease.card.prefix + '_ПродлениеДоговоры') {
        lease.card.grid = grid;
        lease.card.receipt = lease.cardSnapshot(grid);
    }
    let target = null;
    if (request.expected) {
        const clean = value => value?.replace(/\s+/g, ' ').trim();
        const matching = values.flatMap((row, i) => row.every((cell, j) =>
            clean(cell) === request.expected[j]) ? [rows[i]] : []);
        const sameNumber = values.filter(row => clean(row[0]) === request.expected[0]);
        if (matching.length === 1 && sameNumber.length === 1) {
            target = [...matching[0].children].find(cell => cell.getAttribute('colindex') === indices[0]);
        }
    }
    return {
        indices, values, target,
        empty_marker: [...body.children].some(el => el.classList.contains('gridLineEmpty') && displayed(el)),
        clipped: body.scrollHeight > body.clientHeight + 1,
        search_marked: search !== null && rows.some(row =>
            [...row.querySelectorAll('.gridBoxText b span')].some(mark =>
                displayed(mark) && (search ? mark.innerText.trim() === search : !!mark.innerText.trim()))),
    };
}"""

_DIRECT_FORM_INFO = r"""(grid, fields) => {
    if (grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')) return null;
    const displayed = element => element.getClientRects().length > 0;
    const headers = [...grid.querySelectorAll('.gridHead:not(.gridFoot) > .gridLine')].filter(displayed);
    const bodies = [...grid.querySelectorAll('.gridBody')].filter(displayed);
    if (headers.length !== 1 || bodies.length !== 1) return null;
    const head = headers[0], body = bodies[0];
    const headerCells = [...head.querySelectorAll(':scope > .gridBox')];
    const columns = fields.map(field => {
        const cells = headerCells.filter(cell => cell.innerText.trim() === field);
        return cells.length === 1 ? cells[0].getAttribute('colindex') : null;
    });
    if (columns.some(index => !/^\d+$/.test(index || '')) || new Set(columns).size !== columns.length)
        return {error:'headers'};
    const rows = [...body.querySelectorAll(':scope > .gridLine:not(.gridLineEmpty)')].filter(displayed);
    const sample = rows.slice(0, 25).map(row => columns.map(index => {
        const cells = [...row.children].filter(cell => cell.getAttribute('colindex') === index && displayed(cell));
        return cells.length === 1 ? cells[0].innerText.trim() : null;
    }));
    return sample.length && sample.every(row => row.every(cell => cell !== null))
        ? {rows:sample} : null;
}"""

_DRIVER_FILTER_STATE = r"""grid => {
    const prefix = grid.id.replace(/_Список$/, '');
    const page = grid.closest('[id^="page"]');
    const owner = page && /^page\d+$/.test(page.id)
        ? page : grid.closest('[id="' + prefix + '_container"]');
    const all = (root, selector) => [...root.querySelectorAll(selector)];
    const displayed = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const scopedId = '[id^="' + prefix + '_"]';
    const candidates = all(document, 'input' + scopedId + '[id*="СтрокаПоиска"],'
        + 'textarea' + scopedId + '[id*="СтрокаПоиска"]');
    const visibleSearches = new Set(candidates.filter(displayed));
    // 1C can render the form and list command bars together. Both searches
    // belong to this list; even the inactive bar must have an empty value.
    const knownSearch = /^form\d+_(?:(?:Форма|Список)?КоманднаяПанельСписок|Список)СтрокаПоиска_i[01]$/;
    const searchIds = new Set(candidates.map(field => field.id));
    // The secondary toolbar's name depends on the configuration. Identify
    // its single inactive editor by its structure, never by its value alone.
    const [primary] = visibleSearches;
    const auxiliary = field => {
        if (candidates.length !== 2 || searchIds.size !== 2 || visibleSearches.size !== 1
            || primary === field || !knownSearch.test(primary.id) || !primary.id.endsWith('_i0')
            || !owner?.contains(primary) || !owner.contains(field)
            || field.tagName !== 'INPUT' || field.type !== 'text'
            || !/^form\d+_[\p{L}\p{N}_]*СтрокаПоиска_i0$/u.test(field.id)) return false;
        const id = field.id.slice(0, -3);
        const wrappers = all(owner, '[id="' + id + '"]');
        if (wrappers.length !== 1 || grid.contains(field)) return false;
        const [wrapper] = wrappers;
        const nativeEditor = wrapper.matches('label') && field.matches('input.editInput');
        const hasClearButton = all(wrapper, '[id="' + id + '_CLR"]').length === 1;
        return (nativeEditor || hasClearButton) && wrapper.contains(field)
            && !wrapper.contains(grid) && !wrapper.contains(primary);
    };
    const searchControls = new Map();
    let unknownSearches = 0;
    const unrecognized = [];
    for (const field of candidates) {
        if (!owner?.contains(field) || (!knownSearch.test(field.id) && !auxiliary(field))
            || !field.matches('input[type="text"],input[type="search"],input:not([type]),textarea')) {
            unknownSearches++;
            // Report structure, never the ID, caption or contents of an input.
            const role = field.id.slice(prefix.length + 1).split('СтрокаПоиска');
            const panel = /^(?:(?:Форма|Список)?КоманднаяПанель)?Список$/.test(role[0]);
            const suffix = /^_i\d$/.test(role[1]) ? role[1] : 'other';
            const type = ['text', 'search', 'hidden', 'textarea'].includes(field.type) ? field.type : 'other';
            const wrapper = field.closest('[id="' + CSS.escape(field.id.slice(0, -3)) + '"]');
            unrecognized.push([owner?.contains(field) ? 'own' : 'outside', displayed(field) ? 'shown' : 'hidden',
                panel ? 'panel' : 'other', suffix, type,
                !wrapper ? 'unwrapped' : displayed(wrapper) ? 'shown-wrapper' : 'hidden-wrapper',
                wrapper?.querySelectorAll('input,textarea').length ?? 0].join(':'));
            continue;
        }
        const id = field.id.slice(0, -3);
        if (!searchControls.has(id)) searchControls.set(id, []);
        searchControls.get(id).push(field);
    }

    const searchCount = searchControls.size + unknownSearches;
    let hiddenSearches = 0;
    for (const [id, fields] of searchControls) {
        const main = fields.filter(field => field.id === id + '_i0');
        const visible = fields.filter(field => visibleSearches.has(field));
        const [first, second] = fields;
        const wrapper = first.closest('[id="' + id + '"]') ?? first.parentElement;
        const sameWrapper = wrapper.id === id ? wrapper.contains(second) : wrapper === second?.parentElement;
        const paired = fields.length === 2 && first.tagName !== second.tagName
            && sameWrapper && !wrapper.contains(grid)
            && (main.length === 2 || (main.length === 1 && visible.length === 1 && visible[0] === main[0]));
        if (!(fields.length === 1 && main.length === 1) && !paired) unknownSearches++;
        else if (!visible.length) hiddenSearches++;
    }

    const marks = new Set(all(document, '[id="' + prefix + '_СписокСостояниеПросмотра"] .trainItem'));
    if (owner) all(owner, '.trainItem').filter(displayed).forEach(mark => marks.add(mark));

    // The enabled switch is evidence even if the form hides its label or value.
    const settings = scopedId + '[id*="ПользовательскиеНастройкиЭлемент"]';
    const toggles = all(document, settings + '[id$="Использование"]');
    const labels = all(document, settings + '[id$="Использование#title_text"]').filter(displayed);
    const technicalId = /^form\d+_[\p{L}\p{N}_]*ПользовательскиеНастройкиЭлемент\d+Использование$/u;
    const byId = new Map();
    for (const toggle of toggles) byId.set(toggle.id, (byId.get(toggle.id) || 0) + 1);

    const recognized = [], active = [];
    for (const toggle of toggles) {
        const aria = toggle.getAttribute('aria-checked');
        const selected = toggle.classList.contains('select');
        const checkbox = toggle.matches('input[type="checkbox"]');
        const checked = checkbox && toggle.checked;
        if (!owner?.contains(toggle) || !technicalId.test(toggle.id) || byId.get(toggle.id) !== 1
            || !(checkbox || toggle.matches('.check,.checkbox') || aria === 'true' || aria === 'false')
            || (aria !== null && aria !== 'true' && aria !== 'false')
            || (aria === 'false' && (selected || checked))
            || (checkbox && (toggle.indeterminate || (!checked && (selected || aria === 'true')))))
            continue;
        recognized.push(toggle);
        if (selected || checked || aria === 'true') active.push(toggle);
    }
    const unmatched = labels.filter(label => !byId.has(label.id.replace(/#title_text$/, '')));
    // Only structural numbers and predefined labels may leave the form.
    // Keep a recovery hint even if a later modal prevents the restore.
    const filterNames = new Set(['Водитель', 'Статус', 'Состояние', 'Подразделение', 'Подразделение ТС',
        'Условия работы', 'Вид остатка', 'Аккаунт по умолчанию', 'Подразделение водителя']);
    const hints = active.map(toggle => {
        const label = labels.filter(node => node.id === toggle.id + '#title_text' && owner.contains(node));
        const caption = label.length === 1 ? label[0].textContent.replace(/\s+/g, ' ').trim().replace(/:$/, '') : '';
        const number = /Элемент(\d+)Использование$/.exec(toggle.id)[1];
        return number + ':' + (filterNames.has(caption) ? caption : '—');
    });
    const state = {
        searches: searchCount, visibleSearches: visibleSearches.size, hiddenSearches, unknownSearches,
        unknownRoles: unrecognized.slice(0, 2).join(',') || '-',
        searchInputCount: candidates.filter(field => field.tagName === 'INPUT').length,
        searchTextareaCount: candidates.filter(field => field.tagName === 'TEXTAREA').length,
        hiddenSearchInputCount: candidates.filter(field => field.tagName === 'INPUT' && !visibleSearches.has(field)).length,
        hiddenSearchTextareaCount: candidates.filter(field => field.tagName === 'TEXTAREA' && !visibleSearches.has(field)).length,
        searchI1Companions: candidates.filter(field => field.id.endsWith('_i1')
            && searchIds.has(field.id.slice(0, -1) + '0')).length,
        marks: marks.size, active: active.length, visibleActive: active.filter(displayed).length,
        toggleIds: recognized.map(toggle => toggle.id).sort(),
        activeIds: active.map(toggle => toggle.id).sort(),
        filterHints: hints,
        unknown: toggles.length - recognized.length + unmatched.length,
    };

    let reason = 'ready';
    if (grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')) reason = 'loading';
    else if (!owner) reason = 'owner';
    else if (marks.size) reason = 'marks';
    else if (candidates.some(field => field.value !== '')) reason = 'filled';
    else if (visibleSearches.size > 1 || hiddenSearches > 1 || (unknownSearches && candidates.length > 1))
        reason = 'ambiguous';
    else if (unknownSearches) reason = 'search_control';
    else if (!visibleSearches.size) reason = 'missing';
    else if (state.unknown) reason = 'filter_control';
    else if (active.length) reason = 'active';
    return {...state, reason};
}"""

# Re-read the same owned grid in the dispatch turn. Do not copy filter values,
# emit native keystrokes, or act on a user tab, an old grid or a second switch.
_DRIVER_TOGGLE = r"""(grid, {token, active, target, controls, selected, original, phase}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    const inspect = (""" + _DRIVER_FILTER_STATE + r""");
    const el = document.getElementById(target);
    if (guard?.token !== token || guard.interrupted || !guard.sameScreen(active)) return 'refused';
    const t = guard.tools.at(-1);
    if (t?.driverFilters && t.body !== grid && !t.body.isConnected && t.toolPage.contains(grid))
        guard.refreshList();
    const owned = guard.driverTool(active);
    if (!owned || owned.body !== grid || !guard.origin(false)) return 'refused';
    // Keep the labels and editor values on this DOM lease only; do not log
    // them or send them to Python. A different setting must not be re-enabled.
    const signature = () => JSON.stringify(original.map(id => {
        const label = document.getElementById(id + '#title_text');
        const value = document.getElementById(id.replace(/Использование$/, 'Значение_i0'));
        return [id, label?.textContent ?? null, value?.value ?? null];
    }));
    if (phase === 'prepare') {
        const eligible = original.every(id => {
            const node = document.getElementById(id);
            return node && owned.toolPage.contains(node)
                && node.matches('.checkbox,.check,input[type="checkbox"],[role="checkbox"]')
                && !node.matches('.disabled,:disabled,[aria-disabled="true"]')
                && node.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
                && node.getClientRects().length;
        });
        if (!eligible || owned.driverFilters) return 'refused';
        owned.driverFilters = signature();
        return 'ready';
    }
    if (!owned.driverFilters || owned.driverFilters !== signature()) return 'refused';
    if (phase === 'confirm') return 'ready';
    const verify = () => {
        if (!guard || guard.token !== token || guard.interrupted || !guard.origin(false)
            || !guard.sameScreen(active) || !grid.isConnected || !el?.isConnected) return false;
        const tool = guard.driverTool(active);
        if (!tool || tool.body !== grid || !tool.toolPage.contains(el)
            || !el.matches('.checkbox,.check,input[type="checkbox"],[role="checkbox"]')
            || el.matches('.disabled,:disabled,[aria-disabled="true"]')
            || !el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
            || !el.getClientRects().length) return false;
        const state = inspect(grid);
        return state.reason === (selected.length ? 'active' : 'ready')
            && state.visibleActive === selected.length && state.toggleIds.includes(target)
            && JSON.stringify(state.toggleIds) === JSON.stringify(controls)
            && JSON.stringify(state.activeIds) === JSON.stringify(selected);
    };
    if (!verify() || !guard.arm(el, null)) return 'refused';
    try { return guard.act(el, 'click', null, null, verify) ? 'sent' : 'uncertain'; }
    finally { guard.disarm(); }
}"""

_DRIVER_FILTER_REASONS = {
    "loading": "форма загружается",
    "owner": "форма поиска не подтверждена",
    "marks": "есть метки отбора",
    "active": "включён отбор",
    "filled": "поиск заполнен",
    "missing": "поиск не появился",
    "ambiguous": "поиск неоднозначен",
    "search_control": "поле поиска не подтверждено",
    "filter_control": "состояние отбора не подтверждено",
}

_DRIVER_FORM_INFO = r"""grid => {
    if (grid.closest('[aria-busy="true"]') || grid.querySelector('[aria-busy="true"]')) return null;
    const displayed = el => el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const children = (root, selector) => [...root.querySelectorAll(selector)].filter(displayed);
    const clean = text => text.replace(/\s+/g, ' ').trim();
    const headers = children(grid, '.gridHead:not(.gridFoot) > .gridLine');
    const bodies = children(grid, '.gridBody');
    const failure = (error, columns = 0, groups = 0) => ({
        error, headerRows:headers.length, bodies:bodies.length, columns, groups,
    });
    if (!headers.length || !bodies.length) return failure('loading');
    if (headers.length > 2 || bodies.length !== 1) return failure('headers');
    const leaves = children(headers.at(-1), ':scope > .gridBox').map(cell => ({
        title:clean(cell.innerText), index:cell.getAttribute('colindex'), cell,
    }));
    if (!leaves.length) return failure('loading');
    if (leaves.some(({index}) => !/^\d+$/.test(index || ''))
        || new Set(leaves.map(({index}) => Number(index))).size !== leaves.length)
        return failure('headers', leaves.length);
    leaves.sort((a, b) => Number(a.index) - Number(b.index));

    const qualified = /^Работа с задолженностью\s*(?:[.:/→>]|->)\s*Комментарий$|^Комментарий\s*\(Работа с задолженностью\)$/i;
    const debtTitle = 'Работа с задолженностью → Комментарий';
    const groups = headers.length === 2 ? children(headers[0], ':scope > .gridBox') : [];
    const debtGroups = groups.filter(cell => clean(cell.innerText).toLowerCase() === 'работа с задолженностью');
    let grouped = false;
    if (debtGroups.length === 1) {
        const group = debtGroups[0];
        const covers = (header, {cell, index}) => {
            const start = header.getAttribute('colindex');
            const span = header.getAttribute('aria-colspan') ?? header.getAttribute('colspan');
            if (span !== null)
                return /^\d+$/.test(start || '') && /^[1-9]\d*$/.test(span)
                    && Number(start) <= Number(index) && Number(index) < Number(start) + Number(span);
            // Some 1C builds paint the group without an explicit DOM span.
            const parent = header.getBoundingClientRect(), leaf = cell.getBoundingClientRect();
            return parent.bottom <= leaf.top + 1 && parent.left <= leaf.left + 1 && leaf.right <= parent.right + 1;
        };
        const comments = leaves.filter(leaf => covers(group, leaf) && /^Комментарий$/i.test(leaf.title));
        if (comments.length === 1 && !groups.some(header => header !== group && covers(header, comments[0]))) {
            comments[0].title = debtTitle;
            grouped = true;
        }
    }
    const name = [/^Ф\.?\s*И\.?\s*О\.?$/i, /^Наименование водителя$/i, /^Наименование$/i, /^Водитель$/i]
        .map(label => leaves.filter(({title}) => label.test(title))).find(items => items.length);
    if (name?.length !== 1) return failure('name', leaves.length, debtGroups.length);
    const optional = [
        leaves.filter(({title}) => /^Код$/i.test(title)),
        leaves.filter(({title}) => /^Условия работы$/i.test(title)),
        leaves.filter(({title}) => qualified.test(title)),
    ];
    if (optional.some(items => items.length > 1)) return failure('headers', leaves.length, debtGroups.length);
    const columns = [...name, ...optional.flat()];
    const formHeaders = grouped && leaves.every(({title}, i) =>
        title && (!i || Number(leaves[i - 1].index) + 1 === Number(leaves[i].index)))
        ? leaves.map(({title}) => title) : [];
    const lines = children(bodies[0], ':scope > .gridLine:not(.gridLineEmpty)');
    // Only use a total when the grid explicitly numbers its column header
    // rows. A virtual viewport's DOM row count is not a directory total.
    const total = Number(grid.getAttribute('aria-rowcount'));
    const expected = grid.matches('[role="grid"],[role="treegrid"]')
        && Number.isSafeInteger(total) && total > headers.length
        && headers.every((line, i) => Number(line.getAttribute('aria-rowindex')) === i + 1)
        ? total - headers.length : null;
    const rows = lines.map(row => columns.map(({index}) => {
            const cells = children(row, ':scope > .gridBox[colindex="' + index + '"]');
            return cells.length === 1 ? cells[0].innerText.trim() : null;
        }));
    return rows.length && rows.every(row => row.every(cell => cell !== null))
        ? {columns:columns.map(({title}) => title), rows, formHeaders, expected}
        : failure('rows', leaves.length, debtGroups.length);
}"""

_CONTRACT_ROW_OPEN = r"""(grid, {token, active, prefix, fields, indices, expected, filtered, marked}) => {
    const guard = window[Symbol.for('zakaz.contractFormLease')];
    if (guard?.token !== token || !guard.origin(false) || active?.[0] !== 'tab'
        || active[2] !== 'Договоры' || guard.protectedPage?.contains(grid)) return false;
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const selected = () => {
        if (guard.interrupted || !guard.sameScreen(active) || !visible(grid)
            || grid.id !== prefix + '_Список' || !grid.matches('.grid')
            || document.getElementById(grid.id) !== grid || visible(document.getElementById('modalSurface'))) return null;
        const searches = [...document.querySelectorAll('input[id^="' + prefix + '_"][id*="СтрокаПоиска"]')]
            .filter(visible);
        const filters = document.querySelectorAll('[id^="' + prefix + '_"]' +
            '[id*="ПользовательскиеНастройкиЭлемент"][id$="Использование"].select, .trainItem');
        const search = filtered ? expected[0] : '';
        if (searches.length !== 1 || searches[0].value.trim() !== search || [...filters].some(visible)) return null;
        const page = (""" + _GRID_READ + r""")(grid, {fields, expected, search});
        if (!page || page.indices.some((index, i) => index !== indices[i]) || !visible(page.target)) return null;
        if (filtered) {
            const bars = [...document.querySelectorAll('[id="vertButtonScroll_' + grid.id + '"]')].filter(visible);
            if (bars.length !== 1 || page.values.length !== 1 || page.empty_marker || page.clipped
                || page.search_marked !== marked) return null;
            for (const title of ['В начало','Следующая страница','В конец']) {
                const buttons = [...bars[0].querySelectorAll('[title="' + title + '"]')].filter(visible);
                if (buttons.length !== 1 || !buttons[0].classList.contains('disabled')) return null;
            }
        }
        return page.target;
    };
    const target = selected();
    if (!target || !guard.arm(target, null)) return false;
    try {
        return guard.act(target, 'dblclick', null, null, () => selected() === target);
    } finally {
        if (guard.card && !guard.card.dispatched) guard.card = null;
        guard.disarm();
    }
}"""


@dataclass(frozen=True)
class BrowserContractExport:
    raw: bytes
    witness: GridWitness
    captured_at: datetime


class ContractJournalError(ContractSourceError):
    """The status export was verified, but a complete pair could not be collected."""

    def __init__(self, message: str, statuses: BrowserContractExport):
        super().__init__(message)
        self.statuses = statuses


@dataclass(frozen=True)
class BrowserContractLists:
    base: str
    statuses: BrowserContractExport
    contracts: BrowserContractExport
    drivers: DriverExport | None = None


@dataclass(frozen=True)
class _DirectoryExcelCommand:
    target: Locator


@dataclass(frozen=True)
class _DriverFormSample:
    columns: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    form_headers: tuple[str, ...]
    expected_count: int | None


class _DriverFormTimeout(ContractSourceError):
    """The owned directory did not finish loading within the form budget."""


_DirectFormRows = tuple[tuple[str, ...], ...]


@dataclass(frozen=True)
class _GridPage:
    indices: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    clipped: bool
    empty_marker: bool = False
    search_marked: bool = False


@dataclass
class _SearchWindow:
    """Decide whether it is safe to abandon search and reverify the entire journal."""

    original: _GridPage
    changed: bool = False
    conflicting: bool = False
    restored_since: float | None = None
    restored: bool = False

    def observe(self, page: _GridPage | None, *, bounded: bool) -> None:
        # A redraw may briefly expose an empty shell or a subset of the old rows.
        # Never discard evidence of a filtered result, another row or new columns.
        original = self.original
        if page is not None:
            different = page.rows != original.rows
            self.changed |= different
            if original.search_marked or page.search_marked or page.indices != original.indices:
                self.conflicting = True
            elif different:
                # Consuming the iterator preserves order and multiplicity. A number
                # already visible before Enter is not by itself a new search hit.
                remaining = iter(original.rows)
                if bounded or any(row not in remaining for row in page.rows):
                    self.conflicting = True
        if self.conflicting or not original.rows or page != original:
            self.restored_since = None
            self.restored = False
            return
        now = time.monotonic()
        if self.restored_since is None:
            self.restored_since = now
        self.restored = now - self.restored_since >= _GRID_SETTLE_SECONDS


@dataclass
class _GridTraversal:
    incremental: bool = False


@dataclass(frozen=True)
class _CardTarget:
    number: str
    document_date: str
    plate: str
    driver: str
    status: str
    starts_on: str
    ends_on: str

    @classmethod
    def from_evidence(cls, evidence: dict, base: str) -> _CardTarget:
        fields = ("number", "document_date", "status", "plate", "driver", "starts_on", "ends_on")
        if evidence.get("base") != base or any(
            not isinstance(evidence.get(field), str) or not evidence[field].strip() for field in fields
        ):
            raise ContractSourceError("Не подтверждены реквизиты строки для открытия договора")
        return cls.from_grid(tuple(_clean(evidence[key]) for key in fields))

    @classmethod
    def from_grid(cls, row: tuple[str, ...]) -> _CardTarget:
        number, document_date, status, plate, driver, starts_on, ends_on = row
        return cls(number, _document_date(document_date), normalize_contract_plate(plate), driver,
                   status, _day(starts_on) or "", _day(ends_on) or "")


@dataclass
class _OwnedUI:
    base: str
    search: tuple[str, str] | None = None
    search_needs_other_row: bool = False
    report: tuple[str, tuple[str, ...], str] | None = None
    card: tuple[str, _CardTarget] | None = None


_OWNED_UI: WeakKeyDictionary[Page, _OwnedUI] = WeakKeyDictionary()


def _clean(value: str) -> str:
    return " ".join(value.split())


def _exact(value: str) -> re.Pattern:
    return re.compile(r"^" + re.escape(value) + r"$")


def _address_matches(url: str, base: str) -> bool:
    try:
        address = urlsplit(url)
    except ValueError:
        return False
    return (
        address.scheme == "https"
        and address.netloc.lower() == _HOST
        and address.path.removesuffix("/").casefold() == f"/{base}/ru".casefold()
        and not address.query
    )


def contract_tab_state(page: Page, *, base: str) -> str:
    """Inspect an existing tab without selecting it or returning any page content."""
    try:
        if base not in BASES or page.is_closed():
            return "unrelated"
        url = page.url
        if not _address_matches(url, base):
            address = urlsplit(url)
            if (address.scheme == "https" and address.netloc.lower() == _HOST
                    and address.path.removesuffix("/").casefold() == f"/{base}/login/index".casefold()):
                return "login_required"
            return "unrelated"
        workspaces = page.locator(_WORKSPACE).count()
        if page.locator(_LOGIN).count():
            return "login_required"
        if not workspaces:
            return "workspace_loading"
        return "ready" if workspaces == 1 else "unreadable"
    except Exception:
        return "unreadable"


def contract_tab_signed_in(page: Page, *, base: str) -> bool:
    """Recognize the current 1C session without choosing any document or tab."""
    return contract_tab_state(page, base=base) == "ready"


def _action_timeout(action: str) -> int:
    # Native clicks wait for layout stabilization. A background 1C tab can
    # receive animation frames much more slowly than synchronous DOM reads.
    return _NATIVE_CLICK_MS if action in ("click", "dblclick") else _CLICK_MS


_LEASES: WeakKeyDictionary[Page, ReferenceType[ContractFormLease]] = WeakKeyDictionary()


@dataclass
class _DriverFilters:
    prefix: str
    title: str
    controls: tuple[str, ...]
    original: tuple[str, ...]
    current: tuple[str, ...]
    pending: tuple[str, ...] | None = None


class ContractFormLease:
    """Temporarily use the working tab and restore its positively identified starting form."""

    def __init__(
        self, page: Page, base: str, native_turn: _NativeListTurn | None = None,
        *, native_format: _NativeExportFormat | None = None, native_caption: _NativeExportCaption | None = None,
        export_origin: tuple[str, str] | None = None,
    ):
        self.page, self.base, self._token = page, base, uuid4().hex
        self._export_origin = export_origin
        self.native_turn = native_turn
        self.native_format = native_format
        self.native_caption = native_caption
        self._origin = self._run("begin")
        if not self._origin:
            raise ContractSourceError("Исходная форма 1С не подтверждена или в ней открыт ввод")
        self._current = self._origin
        self._expected: tuple[str, str] | None = None
        self._export_caller: list | None = None
        self._excel_caller: list | None = None
        self._caption_probe_started = False
        self._native_export_pending = False
        self._interrupted = False
        self._closing_tool = False
        self.allow_temporary_driver_filters = False
        self._driver_filters: _DriverFilters | None = None
        self._pending_card: _CardTarget | None = None
        self._bound_prefix: str | None = None
        self._card_close_started = False

    def _run(self, operation: str, *, export_slot: str = "", grid_id: str = "", require_operator_input: bool = False):
        if not contract_tab_signed_in(self.page, base=self.base):
            raise ContractSourceError("Рабочий сеанс нужной базы 1С недоступен")
        try:
            return self.page.evaluate(_FORM_LEASE_JS, {
                "operation": operation, "token": self._token, "exportSlot": export_slot, "gridId": grid_id,
                "requireOperatorInput": require_operator_input, "exportOrigin": self._export_origin,
            })
        except Exception:
            raise ContractSourceError("Не удалось проверить сохранность исходной формы 1С") from None

    def verify_origin(self) -> None:
        if self._native_export_pending:
            raise ContractSourceError("Результат штатного выбора формата 1С не подтверждён")
        if self._expected:
            self.before_step()
            if self._expected:
                raise ContractSourceError("Переход между формами 1С ещё не завершился")
        if not self._run("origin"):
            raise ContractSourceError("Верните исходную форму 1С без изменений")
        self._run("dispose")

    def verify_restored_origin(self) -> None:
        """Recheck a manually returned form, without resuming an interrupted export."""
        if self.driver_filters_pending:
            raise ContractSourceError("Не подтверждён возврат отборов водителей: требуется проверка настроек формы")
        if self._native_export_pending:
            raise ContractSourceError("Результат штатного выбора формата 1С не подтверждён")
        # A still-expected report could mount late even after the guard rejected a screen.
        require_operator_input = self._expected == ("report", "")
        if self._run("recover_origin", require_operator_input=require_operator_input) is not True:
            raise ContractSourceError("Верните исходную форму 1С без изменений")
        owned = _OWNED_UI.get(self.page)
        if owned:
            owned.report = None

    def at_origin(self) -> bool:
        return bool(self._run("origin"))

    def native_export_dialog(self) -> bool:
        return self._current[0] == "dialog" and bool(self._current[2])

    def native_export_format_id(self) -> str | None:
        return self._current[1] if self.native_export_dialog() else None

    def export_dialog_pending(self) -> bool:
        return self._expected == ("dialog", "")

    def read_native_export_caption(
        self, kind: str, grid_id: str, *, recovery: bool = False,
    ) -> Generator[None, None, None]:
        if self._caption_probe_started or not self.export_dialog_pending():
            return
        if not self.native_caption:
            if recovery:
                logger.info("Contract pilot %s: native caption probe unavailable", self.base)
            return
        subject = self._run("export_caption_start", grid_id=grid_id)
        if not isinstance(subject, list):
            if recovery:
                reason = subject if subject in (
                    "screen-ineligible", "grid-unconfirmed", "ownership-unconfirmed", "caption-ineligible",
                ) else "unavailable"
                logger.info("Contract pilot %s: native caption probe skipped reason=%s", self.base, reason)
            return
        self._caption_probe_started = True
        outcome = "interrupted"
        started = time.monotonic()
        try:
            if (not self._export_caller or len(subject) != 2
                    or not isinstance(subject[0], str) or not re.fullmatch(r"form\d+", subject[0])
                    or subject[1] != self._export_caller[1]):
                raise ContractSourceError("Не подтверждён владелец видимого заголовка вывода 1С")
            prefix, caller_id = subject
            logger.info("Contract pilot %s: native caption probe started recovery=%s", self.base, recovery)
            ready = yield from self.native_caption(self.base, kind, grid_id, prefix, caller_id)
            self.before_step()
            if not self.export_dialog_pending():
                outcome = "dom-confirmed"
            elif ready is True:
                if self._run("export_caption_accept") is not True:
                    outcome = "binding-changed"
                    raise ContractSourceError("Окно вывода изменилось при проверке видимого заголовка 1С")
                self.before_step()
                outcome = "confirmed"
            else:
                outcome = "unconfirmed"
        finally:
            logger.info("Contract pilot %s: native caption probe %s elapsed_s=%.2f",
                        self.base, outcome, time.monotonic() - started)
            self._run("export_caption_discard")

    def open_native_export_dropdown(self, kind: str, grid_id: str, prefix: str) -> Generator[None, None, None]:
        self.before_step()
        if (not self.native_format or not self.native_export_dialog()
                or self._current[1] != f"{prefix}_DocumentTypeElement_i0"
                or not self._run("export_native_arm", grid_id=grid_id)):
            raise ContractSourceError("Не подтверждена штатная команда выбора формата 1С")
        self._native_export_pending = True
        try:
            yield from self.native_format(self.base, kind, grid_id, prefix, self._current[2])
            self.before_step()
        except NativeExportNotDispatched:
            self._native_export_pending = False
            raise
        finally:
            self._run("export_native_disarm")

    def native_export_dropdown_ready(self, grid_id: str) -> bool:
        return bool(self.native_format and self._run("export_native_ready", grid_id=grid_id))

    def confirm_native_export_popup(self) -> None:
        if self._native_export_pending:
            self.before_step()
            if not self._run("export_native_popup"):
                raise ContractSourceError("Не подтверждён результат штатного выбора формата 1С")
            self._native_export_pending = False

    def log_export_diagnostic(self, stage: str, *, only_previous_gate: bool = False) -> None:
        slot = "old-strict" if only_previous_gate else {
            "кнопка выбора формата": "dropdown", "штатная кнопка выбора формата": "dropdown",
            "команда выбора всех столбцов в текстовом формате": "columns", "кнопка «ОК»": "submit",
        }.get(stage, "")
        try:
            observed = self._run("export_diagnostic", export_slot=slot)
        except ContractSourceError:
            observed = None
        reason, control, report, slot = "unavailable", "none", "none", "none"
        flags = (None, None, None)
        if (
            isinstance(observed, list) and len(observed) == 7
            and all(isinstance(value, str) for value in observed[:4])
            and observed[0] in _EXPORT_DIAGNOSTIC_REASONS
            and observed[1] in _EXPORT_DIAGNOSTIC_TAGS and observed[2] in _EXPORT_DIAGNOSTIC_TAGS
            and observed[3] in _EXPORT_DIAGNOSTIC_SLOTS
            and all(value is None or isinstance(value, bool) for value in observed[4:])
        ):
            reason, control, report, slot = observed[:4]
            flags = observed[4:]
        if only_previous_gate and reason != "control-hidden":
            return
        box, opacity, css = ("unknown" if value is None else "yes" if value else "no" for value in flags)
        logger.info(
            "Contract pilot %s: export stage=%s reason=%s format_tag=%s report_tag=%s "
            "slot=%s box=%s opacity_check=%s css_visibility_check=%s",
            self.base, stage, reason, control, report, slot, box, opacity, css,
        )

    def before_step(self) -> None:
        screen = self._run("state")
        interrupted = self._interrupted
        if (screen is None and not interrupted and self._expected == ("origin", "")
                and self._run("origin_transition") is True):
            return
        origin_exists = bool(screen and not interrupted and self._run("origin_exists"))
        if origin_exists:
            if self._expected:
                kind, label = self._expected
                if kind == "origin":
                    matched = screen == self._origin
                elif kind == "export_caller":
                    matched = screen == self._export_caller
                elif kind == "excel_caller":
                    matched = screen == self._excel_caller
                elif kind == "tab" and label == _DRIVER_OPEN:
                    matched = screen[0] == "tab" and screen[2] in _DRIVER_TITLES
                else:
                    matched = screen[0] == kind and (not label or screen[2] == label)
                if matched:
                    self._current, self._expected = screen, None
                    if kind == "dialog" and self.native_export_dialog():
                        self.log_export_diagnostic("previous-dialog-gate", only_previous_gate=True)
                    return
                if screen[0] == "loading":
                    return
                if kind == "report" and screen == self._export_caller:
                    return
            if screen == self._current:
                return
        self._interrupted = True
        if not interrupted:
            action = None
            if screen is None:
                try:
                    action = self._run("rejected_action")
                except ContractSourceError:
                    pass
            if action not in ("pointerdown", "click", "keydown", "beforeinput", "input", "change"):
                action = None
            logger.info(
                "Contract pilot %s: form guard stopped (screen=%s, expected=%s, origin=%s, event=%s)",
                self.base, screen[0] if screen else "unrecognized", self._expected[0] if self._expected else "same",
                "present" if origin_exists else "not confirmed", action or "none",
            )
            if self._expected and self._expected[0] in ("dialog", "report", "export_caller"):
                self.log_export_diagnostic(self._expected[0])
            elif self.native_export_dialog():
                self.log_export_diagnostic("active-dialog")
        raise ContractSourceError("Форма 1С изменилась вне подтверждённого действия сверки")

    def after_step(self) -> None:
        self.before_step()

    def read_owned_report(self) -> str | None:
        # The document can mount after the worker's pre-step check.
        self.before_step()
        if self._expected == ("report", ""):
            return None
        value = self._run("read_report")
        if not isinstance(value, str):
            raise ContractSourceError("Новый текстовый документ текущего списка 1С не подтверждён")
        return value

    def perform(
        self, target: Locator, action: str, *args: str,
        expected: tuple[str, str] | None = None, control_mode: str | None = None,
    ) -> None:
        self.before_step()
        if control_mode == "contract_search":
            if not ((action == "fill" and len(args) == 1) or (action == "press" and args == ("Enter",))):
                raise ContractSourceError("Действие поиска договора не подтверждено")
        elif control_mode and (control_mode, action, args) not in (
            ("status_input", "fill", ("На линии",)),
            ("status_dropdown", "click", ()), ("status_option", "click", ()),
            ("direct_export_more", "click", ()), ("direct_export_ok", "click", ()),
            ("driver_export_more", "click", ()), ("directory_excel", "click", ()),
            ("picker_select", "click", ()), ("picker_submit", "click", ()), ("picker_cancel", "click", ()),
        ):
            raise ContractSourceError("Действие выбора статуса 1С не подтверждено")
        mode = control_mode
        if expected and expected[0] in ("dialog", "export_caller"):
            mode = "export_open" if expected[0] == "dialog" else "export_cancel"
        # Playwright's device input activates the Chrome tab on Windows.
        # Evaluate the one verified control instead, without device or OS input.
        if not target.evaluate(
            _FORM_LEASE_ACTION,
            {"token": self._token, "active": self._current, "mode": mode, "expected": expected,
             "action": action, "value": args[0] if args else None},
            timeout=_CLICK_MS,
        ):
            raise ContractSourceError("Действие сверки в 1С прервано")
        if expected:
            if expected[0] == "excel_picker":
                self._excel_caller = self._current
            if expected[0] == "dialog":
                self._export_caller = self._current
                self._caption_probe_started = False
            self._expected = expected

    def excel_response(self, downloaded: bool) -> str | None:
        """A command can return the file directly or mount the field selector."""
        self.before_step()
        if self._current[0] == "excel_picker" and not self._expected:
            return "picker"
        if downloaded and self._current == self._excel_caller and self._run("state") == self._current:
            self._expected = None
            return "file"
        return None

    def picker_action(self, action: str) -> None:
        self.before_step()
        if (not self._excel_caller or self._current[0] != "excel_picker" or self._expected
                or self._current[2] != self._excel_caller[1]):
            raise ContractSourceError("Не подтверждён выбор полей выгрузки справочника")
        key = {"select": "СписокРеквизитовВыбратьВсе", "submit": "ФормаОк", "cancel": "ФормаОтмена"}[action]
        control = _one(self.page.locator(f'[id="{self._current[1]}_{key}"]:visible'),
                       "Не подтверждена команда выбора полей выгрузки справочника")
        self.perform(control, "click", control_mode=f"picker_{action}",
                     expected=None if action == "select" else ("excel_caller", ""))

    def order_column_step(self, action: str, expected=None, field: str | None = None):
        self.before_step()
        if self._current[0] != "dialog" or not self._export_origin:
            raise ContractSourceError("Не подтверждено окно выбора колонок заказ-нарядов.")
        return self.page.evaluate(ORDER_COLUMN_STEP, {
            "token": self._token, "active": self._current, "action": action,
            "expected": expected, "field": field,
        })

    def open_contract_row(
        self, grid: Locator, prefix: str, indices: tuple[str, ...], identity: tuple[str, ...],
        *, filtered: bool = False, marked: bool = False,
    ) -> None:
        self.before_step()
        if not grid.evaluate(
            _CONTRACT_ROW_OPEN,
            {"token": self._token, "active": self._current, "prefix": prefix,
             "fields": CONTRACT_COLUMNS, "indices": indices, "expected": identity,
             "filtered": filtered, "marked": marked},
            timeout=_CLICK_MS,
        ):
            raise ContractSourceError("Точная строка договора изменилась перед открытием")
        self._expected = ("card", identity[0])
        self._pending_card = _CardTarget.from_grid(identity)
        self._bound_prefix = None
        self._card_close_started = False

    def bind_card(self, prefix: str) -> None:
        self.before_step()
        if self._expected or self._current[0] != "card" or not self._run("card_bind", grid_id=prefix):
            raise ContractSourceError("Не подтверждена принадлежность вкладки договора")
        self._bound_prefix = prefix

    def close_card(self, prefix: str) -> bool:
        self.before_step()
        if self._card_close_started:
            raise ContractSourceError("Повторное закрытие карточки договора запрещено")
        self._card_close_started = True
        result = self._run("card_finish", grid_id=prefix)
        if result == "existing":
            return False
        if result != "sent":
            raise ContractSourceError("Безопасное закрытие вкладки договора не подтверждено")
        self._expected = ("tab", _CONTRACT_TITLE)
        return True

    def _restore_card(self, target: _CardTarget) -> None:
        source = _ContractPage(self.page, self.base, self.page.url.partition("#")[0])
        if self._current[0] == "card" and not self._card_close_started:
            prefix = self._bound_prefix
            if not prefix:
                number = _one(self.page.locator(_CARD_NUMBER), "Номер прерванной карточки не подтверждён")
                prefix = _form_prefix(number)
                self.bind_card(prefix)
            source._card_values(prefix, target)
            # Only finish the verified navigation. No extension data is accepted on cancellation.
            with closing(source._finish_card(prefix)) as steps:
                for _ in steps:
                    self.before_step()
                    self.page.wait_for_timeout(60)
            self.before_step()
        elif self._card_close_started and self._run("card_returned") is True:
            source._own.card = None
            self._pending_card = None
        else:
            raise ContractSourceError("Не подтверждён выход из прерванной карточки договора")

    @property
    def driver_filters_pending(self) -> bool:
        return self._driver_filters is not None

    def _driver_filter_action(self, saved: _DriverFilters, phase: str, target: str = "") -> str:
        self.before_step()
        grid = _one(self.page.locator(_LIST_GRID), "Нет единственной таблицы водителей")
        if not self.allow_temporary_driver_filters or _form_prefix(grid) != saved.prefix:
            raise ContractSourceError("Смена отборов в этой форме не разрешена")
        return grid.evaluate(_DRIVER_TOGGLE, {
            "token": self._token, "active": self._current, "target": target, "phase": phase,
            "controls": saved.controls, "selected": saved.current, "original": saved.original,
        }, timeout=_CLICK_MS)

    def _settle_driver_filters(self, saved: _DriverFilters) -> Generator[None, None, None]:
        until = time.monotonic() + _DRIVER_FORM_SECONDS
        stable_since = None
        while time.monotonic() < until:
            self.before_step()
            grid = self.page.locator(_LIST_GRID)
            if self._current[0] != "tab" or self._current[2] != saved.title:
                raise ContractSourceError("Сменилась форма при проверке отборов водителей")
            if grid.count() == 1 and _form_prefix(grid) == saved.prefix:
                state = grid.evaluate(_DRIVER_FILTER_STATE, timeout=_CLICK_MS)
                if state["reason"] in ("active", "ready") and tuple(state["toggleIds"]) == saved.controls:
                    enabled = tuple(state["activeIds"])
                    if enabled not in (saved.current, saved.pending):
                        raise ContractSourceError("Состав включённых отборов изменился вне сверки")
                    expected = saved.pending if saved.pending is not None else saved.current
                    if enabled == expected and state["visibleActive"] == len(enabled):
                        now = time.monotonic()
                        if stable_since is None:
                            stable_since = now
                        elif now - stable_since >= _GRID_SETTLE_SECONDS:
                            saved.current, saved.pending = enabled, None
                            return
                        yield
                        continue
            stable_since = None
            yield
        raise ContractSourceError("Изменение отборов водителей не подтверждено; повторное нажатие запрещено")

    def _toggle_driver_filter(self, saved: _DriverFilters, target: str) -> Generator[None, None, None]:
        if saved.pending is not None or target not in saved.original:
            raise ContractSourceError("Отборы водителей ещё не подтверждены")
        wanted = set(saved.current) ^ {target}
        saved.pending = tuple(key for key in saved.controls if key in wanted)
        receipt = self._driver_filter_action(saved, "toggle", target)
        if receipt != "sent":
            if receipt == "refused":  # guard stopped before dispatch
                saved.pending = None
            raise ContractSourceError("Не подтверждён переключатель отбора в собственной форме водителей")
        yield
        yield from self._settle_driver_filters(saved)

    def clear_driver_filters(self, title: str, prefix: str, state: dict) -> Generator[None, None, None]:
        active = tuple(state["activeIds"])
        if (self._driver_filters or state["reason"] != "active" or not active
                or len(active) != state["visibleActive"] or len(active) != state["active"]):
            raise ContractSourceError("Доступность включённых отборов водителей не подтверждена")
        saved = _DriverFilters(prefix, title, tuple(state["toggleIds"]), active, active)
        yield from self._settle_driver_filters(saved)
        if self._driver_filter_action(saved, "prepare") != "ready":
            raise ContractSourceError("Не все отборы водителей доступны для безопасного переключения")
        self._driver_filters = saved
        logger.info("Contract pilot %s: original driver filters before changes=%s of %d",
                    self.base, state.get("filterHints", []), len(saved.controls))
        for target in active:
            yield from self._toggle_driver_filter(saved, target)
        logger.info("Contract pilot %s: driver filters temporarily cleared: %d", self.base, len(active))

    def _restore_driver_filters(self) -> Generator[None, None, None]:
        saved = self._driver_filters
        if not saved:
            return
        yield from self._settle_driver_filters(saved)
        for target in reversed(saved.original):
            if target not in saved.current:
                yield from self._toggle_driver_filter(saved, target)
        if saved.current != saved.original or self._driver_filter_action(saved, "confirm") != "ready":
            raise ContractSourceError("Не подтверждено восстановление отборов водителей")
        self._driver_filters = None
        logger.info("Contract pilot %s: original driver filters verified: %d", self.base, len(saved.original))

    def close_tool(self) -> Generator[None, None, bool]:
        """Close a proven menu list or text export once, then verify its exact caller."""
        self.before_step()
        if not self._closing_tool:
            if self._driver_filters and self._current[0] == "tab":
                yield from self._restore_driver_filters()
            caller = self._run("tool_finish")
            if caller == "existing":
                return False
            if not isinstance(caller, list) or len(caller) != 4 or caller[0] != "tab":
                reasons = ("pending", "focus", "screen", "body", "caption", "dirty", "source", "changed", "close-control")
                logger.info("Contract pilot %s: tool close refused reason=%s",
                            self.base, caller if caller in reasons else "unknown")
                raise ContractSourceError("Безопасное закрытие служебной вкладки 1С не подтверждено")
            self._closing_tool = True
            self._expected = ("origin", "") if caller == self._origin else ("tab", caller[2])
        until = time.monotonic() + _FORM_SECONDS
        while time.monotonic() < until:
            self.before_step()
            returned = self._run("tool_returned") if not self._expected else None
            if returned in (_STATUS_TITLE, _CONTRACT_TITLE, *_DRIVER_TITLES, "report"):
                owned = _OWNED_UI.get(self.page)
                if owned and returned == _CONTRACT_TITLE:
                    # A new list may reuse the same form number. Its search is no longer ours.
                    owned.search = None
                    owned.search_needs_other_row = False
                if owned and returned == "report":
                    owned.report = None
                self._closing_tool = False
                return True
            yield
        raise ContractSourceError("Не подтверждён возврат после закрытия служебной вкладки 1С")

    def _restore_tools(self) -> None:
        # GeneratorExit can interrupt collection with a text export above its list.
        for _ in range(2):
            with closing(self.close_tool()) as steps:
                while True:
                    try:
                        next(steps)
                    except StopIteration as finished:
                        if not finished.value:
                            return
                        break
                    self.page.wait_for_timeout(60)

    def _cancel_export_dialog(self, active: list) -> None:
        if not self._export_caller or active[2] != self._export_caller[1]:
            raise ContractSourceError("Окно вывода списка не принадлежит текущей сверке")
        prefix = active[1].split("_", 1)[0]
        cancel = _one(
            self.page.locator(
                f'[id="{prefix}_Cancel"]:visible, [id="{prefix}_container"].IWeb .press.pressCommand:visible'
            ).filter(has_text=_exact("Отмена")),
            "Не подтверждена отмена вывода списка 1С",
        )
        self.perform(cancel, "click", expected=("export_caller", ""))
        until = time.monotonic() + _RESTORE_SECONDS
        while time.monotonic() < until:
            self.before_step()
            if not self._expected:
                return
            self.page.wait_for_timeout(60)
        raise ContractSourceError("1С не вернулась к списку после отмены вывода")

    def restore(self) -> None:
        started = time.monotonic()
        stage = "pending-transition"
        try:
            if self._native_export_pending:
                stage = "pending-native-dropdown"
                self.log_export_diagnostic("restore-native-dropdown-unconfirmed")
                raise ContractSourceError("Результат штатного выбора формата 1С не подтверждён")
            # A submitted export may still be mounting when the worker is cancelled.
            waiting_on_tool = self._closing_tool or self._expected == ("report", "") or self._pending_card is not None
            until = started + (_FORM_SECONDS if waiting_on_tool else _RESTORE_SECONDS)
            while self._expected and time.monotonic() < until:
                self.before_step()
                if self._expected:
                    self.page.wait_for_timeout(60)
            if (self._expected == ("excel_picker", "") and self._current == self._excel_caller
                    and self._run("excel_no_response") is True):
                # The command produced neither a download nor a modal. No replay:
                # restore only the original, still-owned directory and its filters.
                self._expected = None
            if self._expected:
                if self._expected[0] in ("dialog", "report", "export_caller"):
                    self.log_export_diagnostic("restore-" + self._expected[0])
                raise ContractSourceError("Переход между формами 1С ещё не завершился")
            stage = "check-current"
            self.before_step()
            if self._pending_card:
                stage = "close-card"
                self._restore_card(self._pending_card)
            active = self._run("state")
            if active and active[0] == "excel_picker":
                stage = "cancel-excel-picker"
                self.picker_action("cancel")
                until = time.monotonic() + _RESTORE_SECONDS
                while self._expected and time.monotonic() < until:
                    self.before_step()
                    if self._expected:
                        self.page.wait_for_timeout(60)
                if self._expected:
                    raise ContractSourceError("Не подтверждён возврат из выбора полей справочника")
                active = self._run("state")
            if active and active[0] == "dialog" and active[2]:
                stage = "cancel-export"
                self._cancel_export_dialog(active)
                self.before_step()
                active = self._run("state")
            if self._closing_tool or (active and active[0] in ("tab", "report")):
                stage = "close-tools"
                self._restore_tools()
                active = self._run("state")
            if self.at_origin():
                if self._driver_filters:
                    raise ContractSourceError("Не подтверждено восстановление отборов водителей")
                return
            if not active or active[0] == "loading" or active[3]:
                stage = "origin-unavailable"
                raise ContractSourceError("Возврат к исходной форме 1С сейчас недоступен")
            stage = "select-origin"
            origin_id = self._origin[1]
            selector = _NATIVE_HOME if origin_id == _NATIVE_HOME_ID else f'{_NATIVE_TAB} [id="{origin_id}"]'
            tab = _one(
                self.page.locator(f"{selector}:visible"),
                "Внутренняя вкладка исходной формы 1С не подтверждена",
            )
            self.perform(tab, "click", expected=("origin", ""))
            stage = "wait-origin"
            # Only the dispatched return can use the normal form redraw budget.
            until = time.monotonic() + _FORM_SECONDS
            while time.monotonic() < until:
                self.before_step()
                if not self._expected and self.at_origin():
                    return
                self.page.wait_for_timeout(60)
            stage = "origin-timeout"
            raise ContractSourceError("1С не вернулась к исходной форме")
        except Exception:
            logger.info(
                "Contract pilot %s: restoration stopped (stage=%s, expected=%s, guard=%s, elapsed=%.1fs)",
                self.base, stage, self._expected[0] if self._expected else "same",
                "interrupted" if self._interrupted else "not interrupted", time.monotonic() - started,
            )
            raise
        finally:
            _LEASES.pop(self.page, None)


def preserve_contract_form(
    page: Page, *, base: str, url: str, native_turn: _NativeListTurn | None = None,
    native_format: _NativeExportFormat | None = None, native_caption: _NativeExportCaption | None = None,
    export_origin: tuple[str, str] | None = None,
) -> ContractFormLease:
    if base not in BASES or not _address_matches(url, base) or urlsplit(url).fragment:
        raise ContractSourceError("Не подтверждён адрес рабочей базы 1С")
    old = _LEASES.get(page)
    if old and old():
        raise ContractSourceError("Текущая форма 1С уже используется сверкой")
    lease = ContractFormLease(page, base, native_turn, native_format=native_format, native_caption=native_caption,
                             export_origin=export_origin)
    _LEASES[page] = ref(lease)
    return lease


def _one(locator: Locator, message: str) -> Locator:
    if locator.count() != 1:
        raise ContractSourceError(message)
    return locator


def _browser_callsite(error: Exception) -> str:
    # Playwright's original exception can contain selectors and data. Keep
    # only code coordinates of this module, not traceback text or locals.
    sites = []
    trace = error.__traceback__
    while trace:
        if trace.tb_frame.f_globals is globals():
            sites.append(f"{trace.tb_frame.f_code.co_name}:{trace.tb_lineno}")
        trace = trace.tb_next
    return " > ".join(sites[-3:]) or "unknown"


def _locator_timeout(error: Exception) -> bool:
    try:
        from playwright.sync_api import TimeoutError as LocatorTimeout
    except ImportError:
        return False
    return isinstance(error, LocatorTimeout)


def _form_prefix(locator: Locator) -> str:
    value = locator.get_attribute("id", timeout=_CLICK_MS) or ""
    prefix = value.split("_", 1)[0]
    if not re.fullmatch(r"form\d+", prefix):
        raise ContractSourceError("Не подтверждён идентификатор формы 1С")
    return prefix


def _read_grid(
    grid: Locator, fields: tuple[str, ...], *, search: str | None = None, wait_for_render: bool = False,
) -> _GridPage | None:
    request = fields if search is None else {"fields": fields, "search": search}
    data = grid.evaluate(_GRID_READ, request, timeout=_CLICK_MS)
    if data is None:
        return None
    observed_indices = data["indices"]
    indices = tuple(value for value in observed_indices if value is not None or not wait_for_render)
    if (
        len(observed_indices) != len(fields)
        or any(not isinstance(value, str) or not re.fullmatch(r"\d+", value) for value in indices)
        or len(set(indices)) != len(indices)
    ):
        raise ContractSourceError("В списке 1С не подтверждены обязательные колонки")
    pending = len(indices) < len(fields)
    rows = []
    for row in data["values"]:
        cells = tuple(value for value in row if value is not None or not wait_for_render)
        if len(row) > len(fields) or any(not isinstance(value, str) for value in cells):
            raise ContractSourceError("Ячейка списка 1С прочитана не полностью")
        if len(cells) < len(fields):
            if not wait_for_render:
                raise ContractSourceError("Ячейка списка 1С прочитана не полностью")
            pending = True
        elif any(cells):
            rows.append(tuple(map(_clean, cells)))
    if pending:
        return None
    return _GridPage(
        indices, tuple(rows), data["clipped"], data.get("empty_marker") is True,
        data.get("search_marked") is True,
    )


def _matched_export(
    kind: str, raw: bytes, grid: GridWitness, *, log_mismatch: bool = True,
) -> BrowserContractExport:
    text = contract_export_witness(kind, raw)
    first_match = text.first_row_sha256 == grid.first_row_sha256
    last_match = text.last_row_sha256 == grid.last_row_sha256
    ordered_match = text.ordered_rows_sha256 == grid.ordered_rows_sha256
    if text.row_count != grid.row_count or not (first_match and last_match and ordered_match):
        if log_mismatch:
            same_rows = text.unordered_rows_sha256 == grid.unordered_rows_sha256
            logger.info(
                "Contract pilot: %s export does not match grid (text_rows=%d, grid_rows=%d, "
                "first_match=%s, last_match=%s, ordered_match=%s, same_rows=%s)",
                kind, text.row_count, grid.row_count, first_match, last_match, ordered_match, same_rows,
            )
        raise ContractSourceError(f"{kind}: текстовая выгрузка расходится с полным списком 1С")
    return BrowserContractExport(raw, grid, datetime.now(timezone.utc))


def _verified_direct_export(
    kind: str, text: str, captured_at: datetime, base: str, attempt_id: str, visible: _DirectFormRows,
) -> BrowserContractExport:
    raw = text.encode("utf-8")
    verify_native_export_columns(kind, raw, base=base)
    parsed = _tsv(kind, raw)
    witness = _direct_witness(kind, raw, parsed, base=base, attempt_id=attempt_id)
    if kind == "statuses":
        plate_field, *fields = STATUS_COLUMNS
        by_plate = {
            normalize_contract_plate(row[plate_field]): tuple(row[field] for field in fields)
            for row in parsed.rows
        }
        if "" in by_plate or len(by_plate) != len(parsed.rows):
            raise ContractSourceError("Выгрузка статусов содержит неподтверждённый или повторный госномер")
        if any(by_plate.get(normalize_contract_plate(row[0])) != row[1:] for row in visible):
            raise ContractSourceError("Выгрузка не совпала с видимыми строками статусов 1С")
    else:
        # The visible window can start anywhere. Match it in order without
        # treating its size or any grid metadata as the size of the journal.
        journal = tuple(tuple(row[field] for field in CONTRACT_COLUMNS) for row in parsed.rows)
        if not visible or not any(
            journal[i:i + len(visible)] == visible
            for i, row in enumerate(journal) if row == visible[0]
        ):
            raise ContractSourceError("Выгрузка не совпала с видимыми строками журнала 1С")
    return BrowserContractExport(raw, witness, captured_at)


class _ContractPage:
    def __init__(self, page: Page, base: str, url: str):
        if base not in BASES or not _address_matches(url, base) or urlsplit(url).fragment:
            raise ContractSourceError("Проверьте настроенный адрес базы 1С")
        self.page, self.base, self.url = page, base, url
        leased = _LEASES.get(page)
        self._lease = leased() if leased else None
        self._own = _OWNED_UI.get(page) or _OwnedUI(base)
        if self._own.base != base:
            raise ContractSourceError("Открытая вкладка ранее принадлежала другой базе 1С")
        _OWNED_UI[page] = self._own

    def _address(self) -> None:
        if self.page.is_closed() or not _address_matches(self.page.url, self.base):
            raise ContractSourceError("В открытой вкладке изменился адрес базы 1С")

    def _workspace(self) -> bool:
        self._address()
        if self.page.locator(_LOGIN).count() != 0:
            raise ContractSourceError("Войдите в нужную базу 1С в её открытой вкладке Chrome")
        return self.page.locator(_WORKSPACE).count() == 1

    def _app(self) -> None:
        if not self._workspace():
            raise ContractSourceError("Рабочая область нужной базы 1С недоступна")

    def _act(
        self, target: Locator, action: str = "click", *args: str,
        expected: tuple[str, str] | None = None, control_mode: str | None = None,
    ) -> None:
        if self._lease:
            self._lease.perform(target, action, *args, expected=expected, control_mode=control_mode)
        else:
            getattr(target, action)(*args, timeout=_action_timeout(action))

    def _await(
        self, probe: Callable[[], _T | None], message: str, *, seconds: float = _FORM_SECONDS,
        retry_locator_read: bool = False, failure: type[ContractSourceError] = ContractSourceError,
        card_step: str | None = None,
    ) -> Generator[None, None, _T]:
        until = time.monotonic() + seconds
        saw_timeout = False
        final_read = False
        while final_read or time.monotonic() < until:
            if self._workspace():
                try:
                    value = probe()
                except Exception as error:
                    if not retry_locator_read or not _locator_timeout(error):
                        raise
                    if not saw_timeout:
                        logger.info("Contract pilot %s: waiting for list locator (%s)",
                                    self.base, _browser_callsite(error))
                        saw_timeout = True
                else:
                    if value:
                        return value
            if final_read:
                break
            if card_step:
                paused = time.monotonic()
                if paused >= until:
                    break
            yield
            if card_step:
                resumed = time.monotonic()
                # Another operation can occupy the shared worker across the deadline.
                # Revalidate once on resume, without replaying input or resetting the budget.
                final_read = resumed >= until and resumed - paused >= 1.0
                if final_read:
                    logger.info("Contract pilot %s: final card read after pause (stage=%s, pause_s=%.1f)",
                                self.base, card_step, resumed - paused)
        if card_step:
            logger.info("Contract pilot %s: card wait expired (stage=%s, resumed=%s, locator_timeout=%s)",
                        self.base, card_step, final_read, saw_timeout)
        raise failure(message)

    def _titles(self) -> list[str]:
        return self.page.locator(_TITLE).evaluate_all("elements => elements.map(e => e.title)")

    def _list(self, title: str) -> Locator:
        self._app()
        if self._titles() != [title] or self.page.locator(f"{_DOC_TYPE}, {_REPORT}, {_MODAL}").count():
            raise ContractSourceError("В открытой вкладке базы изменилась форма списка 1С")
        return _one(self.page.locator(_LIST_GRID), "В форме 1С нет однозначного списка")

    def _list_ready(self, title: str) -> bool:
        return (
            self._titles() == [title] and self.page.locator(_LIST_GRID).count() == 1
            and not self.page.locator(f"{_DOC_TYPE}, {_REPORT}, {_MODAL}").count()
        )

    def _menu_surface(self) -> None:
        self._app()
        from_origin = self._lease and self._lease.at_origin()
        if (self._titles() not in _START_TITLES and not from_origin) or self.page.locator(
            f"{_MODAL}, {_DOC_TYPE}, {_REPORT}"
        ).count():
            raise ContractSourceError(
                "Откройте начальную страницу или журнал договоров в открытой вкладке базы 1С"
            )

    def _menu(self, section: str, entry: str, title: str) -> Generator[None, None, str]:
        self._menu_surface()
        target = self.page.locator(_WORKSPACE).get_by_text(section, exact=True)
        self._act(_one(target, "Раздел 1С не подтверждён"))
        yield
        item = self.page.locator(".functionItem > .functionItemBox:visible").filter(
            has_text=_exact(entry)
        )
        yield from self._await(lambda: item.count() == 1, "Команда списка 1С не появилась")
        self._menu_surface()
        self._act(_one(item, "Команда списка 1С неоднозначна"), expected=("tab", title))
        yield
        if title == _DRIVER_OPEN:
            return (yield from self._await(
                lambda: next((name for name in _DRIVER_TITLES if self._list_ready(name)), None),
                "Форма списка водителей 1С не открылась",
            ))
        yield from self._await(lambda: self._list_ready(title), "Форма списка 1С не открылась")
        return title

    def _tab(self, title: str) -> Generator[None, None, None]:
        self._app()
        if self._lease and self._own.report and self._own.report[2] == title:
            yield from self._lease.close_tool()
        if not self._list_ready(title):
            tab = self.page.locator("#openedCell_cont .openedItem:visible").filter(
                has_text=_exact(title)
            )
            self._act(_one(tab, "Вкладка списка 1С не подтверждена"), expected=("tab", title))
            yield
            yield from self._await(lambda: self._list_ready(title), "Вкладка списка 1С не открылась")
        self._list(title)

    def _active_report(self) -> tuple[str, tuple[str, ...]] | None:
        # 1C may redraw the report between count() and get_attribute(). Sample
        # cardinality and identity in the same DOM turn, without waiting on a
        # replacement. The caller still rejects changes to an owned report.
        ids = self.page.locator(_REPORT).evaluate_all("elements => elements.map(e => e.id)")
        if len(ids) != 1:
            return None
        element_id = ids[0]
        if not re.fullmatch(r"form\d+_TextDocument", element_id):
            raise ContractSourceError("Текстовая форма вывода списка 1С не подтверждена")
        return element_id, tuple(self._titles())

    def _recover_own_ui(self) -> Generator[None, None, None]:
        self._app()
        if self._own.report and self._active_report() == self._own.report[:2]:
            yield from self._tab(self._own.report[2])
            self._own.report = None
        if self._own.card and self.page.locator(_CARD_NUMBER).count() == 1:
            prefix, target = self._own.card
            number = self.page.locator(_CARD_NUMBER)
            if _form_prefix(number) == prefix and _clean(number.input_value(timeout=_CLICK_MS)) == target.number:
                self._card_values(prefix, target)
                yield from self._tab(_CONTRACT_TITLE)
                self._own.card = None
        if self._own.search and self._list_ready(_CONTRACT_TITLE):
            yield from self._reset_own_search()
        if self._titles() in _START_TITLES and not self.page.locator(f"{_MODAL}, {_DOC_TYPE}, {_REPORT}").count():
            self._own.card = None
            self._own.report = None

    def _status_controls(self, prefix: str) -> dict[str, tuple[Locator, Locator, bool, str]]:
        labels = self.page.locator(
            f'[id^="{prefix}_"][id*="ПользовательскиеНастройкиЭлемент"]'
            '[id$="Использование#title_text"]:visible'
        ).evaluate_all("elements => elements.map(e => [e.id, e.innerText])")
        controls = {}
        for key, label in labels:
            match = re.fullmatch(
                re.escape(prefix) + r"_([\w]*ПользовательскиеНастройкиЭлемент\d+)Использование#title_text",
                key,
            )
            name = _clean(label).rstrip(":")
            if not match or not name or name in controls:
                raise ContractSourceError("Не удалось однозначно определить отборы статусов")
            element = prefix + "_" + match[1]
            check = _one(self.page.locator(f'[id="{element}Использование"]:visible'),
                         "Не подтверждён переключатель отбора статусов")
            value = _one(self.page.locator(f'input[id="{element}Значение_i0"]:visible'),
                         "Не подтверждено значение отбора статусов")
            checked = self._selected(check)
            controls[name] = (check, value, checked, _clean(value.input_value(timeout=_CLICK_MS)))
        return controls

    @staticmethod
    def _selected(control: Locator) -> bool:
        css_class = control.get_attribute("class", timeout=_CLICK_MS)
        if not css_class:
            raise ContractSourceError("Состояние переключателя 1С не подтверждено")
        return "select" in css_class.split()

    def _line_filter(self, prefix: str) -> Generator[None, None, None]:
        def form_controls() -> dict[str, tuple[Locator, Locator, bool, str]]:
            if _form_prefix(self._list(_STATUS_TITLE)) != prefix:
                raise ContractSourceError("Форма статусов 1С сменилась во время чтения")
            controls = self._status_controls(prefix)
            if "Статус" not in controls or "Подразделение" not in controls:
                raise ContractSourceError("Не подтверждены отборы по статусу и подразделению")
            return controls

        def read_controls() -> Generator[None, None, dict[str, tuple[Locator, Locator, bool, str]]]:
            return (yield from self._await(
                form_controls, "Поля отбора статусов 1С не загрузились", retry_locator_read=True,
            ))

        controls = yield from read_controls()
        for name in controls:
            if name == "Статус":
                continue
            current_controls = yield from read_controls()
            if name not in current_controls:
                raise ContractSourceError("Состав отборов статусов 1С изменился")
            check, _, active, _ = current_controls[name]
            if active:
                self._act(check)
                yield
        current_controls = yield from read_controls()
        _, value, enabled, current = current_controls["Статус"]
        choose_status = current != "На линии"
        if not choose_status and enabled:
            # An earlier interrupted lookup can leave the typed caption without
            # applying the list option. Do not reuse it on an explicit empty page.
            def existing_page() -> _GridPage | None:
                grid = self._list(_STATUS_TITLE)
                if _form_prefix(grid) != prefix:
                    raise ContractSourceError("Форма статусов 1С сменилась во время чтения")
                if not self._filters_match("statuses", prefix):
                    return None
                page = _read_grid(grid, STATUS_COLUMNS)
                return page if page and (page.rows or page.empty_marker) else None

            snapshot = yield from self._await(
                existing_page, "Таблица отобранных статусов 1С не загрузилась", retry_locator_read=True,
            )
            choose_status = snapshot.empty_marker and not snapshot.rows
        if choose_status:
            input_id = yield from self._await(
                lambda: value.get_attribute("id", timeout=_CLICK_MS),
                "Не подтверждено поле выбора статуса 1С", retry_locator_read=True,
            )
            if not input_id.endswith("Значение_i0"):
                raise ContractSourceError("Не подтверждено поле выбора статуса 1С")
            dropdown = self.page.locator(f'[id="{input_id.removesuffix("_i0")}_DLB"]:visible')
            if dropdown.count() > 1:
                raise ContractSourceError("Кнопка выбора статуса неоднозначна")
            if enabled and not current:
                # A checked filter without a value is invalid. Leave it off
                # until 1C confirms an actual selection, even if lookup fails.
                current_controls = yield from read_controls()
                check, _, still_enabled, still_current = current_controls["Статус"]
                if not still_enabled or still_current:
                    raise ContractSourceError("Отбор статуса 1С изменился перед выбором")
                self._act(check)
                yield
                yield from self._await(
                    lambda: self._list_ready(_STATUS_TITLE) and not form_controls()["Статус"][2],
                    "Не удалось выключить отбор перед выбором статуса", retry_locator_read=True,
                )
                current_controls = yield from read_controls()
                _, value, _, _ = current_controls["Статус"]
            if dropdown.count():
                self._act(_one(dropdown, "Кнопка выбора статуса неоднозначна"), control_mode="status_dropdown")
                popup_items = "#editDropDown:visible ol.eddList > li[listindex] .eddText:visible"
            else:
                self._act(value, "fill", "На линии", control_mode="status_input")
                self._act(value, "press", "End")
                popup_items = ".eddText:visible"
            yield
            options = self.page.locator(popup_items).filter(has_text=_exact("На линии"))
            yield from self._await(
                lambda: self._list_ready(_STATUS_TITLE) and options.count() == 1,
                "Не удалось выбрать статус «На линии»",
            )
            self._list(_STATUS_TITLE)
            self._act(_one(options, "Вариант статуса неоднозначен"), control_mode="status_option")
            yield
            yield from self._await(
                lambda: self._list_ready(_STATUS_TITLE) and not options.count()
                and form_controls()["Статус"][3] == "На линии",
                "1С не сохранила выбранный статус «На линии»", retry_locator_read=True,
            )
        current_controls = yield from read_controls()
        check, _, active, _ = current_controls["Статус"]
        if not active:
            self._act(check)
            yield
        yield from self._await(
            lambda: self._list_ready(_STATUS_TITLE) and self._line_only(prefix),
            "В форме 1С не подтвердился единственный отбор «На линии»", retry_locator_read=True,
        )

    def _line_only(self, prefix: str) -> bool:
        controls = self._status_controls(prefix)
        return "Подразделение" in controls and {
            name: value for name, (_, _, active, value) in controls.items() if active
        } == {"Статус": "На линии"}

    def _search(self, prefix: str) -> Locator:
        return _one(self._search_fields(prefix), "Не подтверждено поле поиска журнала договоров")

    def _search_fields(self, prefix: str) -> Locator:
        return self.page.locator(f'input[id^="{prefix}_"][id*="СтрокаПоиска"]:visible')

    def _filters_match(self, kind: str, prefix: str, *, strict: bool = False) -> bool:
        fields = self._search_fields(prefix)
        field_count = fields.count()
        if field_count > 1 or self.page.locator(".trainItem:visible").count():
            return False
        if strict:
            if not self._empty_search(prefix):
                return False
        elif field_count == 1 and _clean(fields.input_value(timeout=_CLICK_MS)):
            return False
        if kind == "statuses":
            if not strict:
                return self._line_only(prefix)
            controls = self._status_controls(prefix)
            return {"Статус", "Подразделение", "На линии"} <= controls.keys() and {
                name: value for name, (_, _, active, value) in controls.items() if active
            } == {"Статус": "На линии"}
        return field_count == 1 and not any(
            state[2] for state in self._status_controls(prefix).values()
        )

    def _empty_search(self, prefix: str) -> bool:
        fields = self._search_fields(prefix)
        return (
            fields.count() == 1 and fields.input_value(timeout=_CLICK_MS) == ""
            and not self.page.locator(f'[id="{prefix}_СписокСостояниеПросмотра"] .trainItem').count()
        )

    def _assert_filters(self, kind: str, prefix: str) -> None:
        if not self._filters_match(kind, prefix):
            raise ContractSourceError("Фактические отборы списка 1С изменились")

    def _direct_form_info(self, kind: str, title: str, prefix: str) -> _DirectFormRows | None:
        grid = self._list(title)
        stage = f"{self.base}, {title}, проверка исходной формы"
        if _form_prefix(grid) != prefix:
            raise ContractSourceError(f"{stage}: форма изменилась")
        if not self._filters_match(kind, prefix, strict=True):
            raise ContractSourceError(f"{stage}: не подтверждены пустой поиск и нужные отборы")
        fields = CONTRACT_COLUMNS if kind == "contracts" else STATUS_COLUMNS
        info = grid.evaluate(_DIRECT_FORM_INFO, fields, timeout=_CLICK_MS)
        if info is None:
            return None
        if info.get("error") == "headers":
            raise ContractSourceError(f"{stage}: не подтверждены обязательные колонки")
        return tuple(tuple(map(_clean, row)) for row in info["rows"])

    def _scrollbar(self, grid_id: str) -> Locator:
        return self.page.locator(f'[id="vertButtonScroll_{grid_id}"]:visible')

    def _nav(self, grid_id: str, title: str) -> Locator:
        return _one(self._scrollbar(grid_id).locator(f'[title="{title}"]:visible'),
                    "Не подтверждено положение списка 1С")

    def _edge(self, grid_id: str, title: str) -> bool:
        css_class = self._nav(grid_id, title).get_attribute("class", timeout=_CLICK_MS)
        if css_class is None:
            raise ContractSourceError("Не подтверждена граница прокрутки списка 1С")
        return "disabled" in css_class.split()

    def _turn_list(self, grid_id: str, title: str) -> None:
        lease = self._lease
        if lease:
            lease.before_step()
        if not self._nav(grid_id, title).evaluate(
            _LIST_TURN, {
                "gridId": grid_id, "title": title,
                "token": lease._token if lease else None, "active": lease._current if lease else None,
            }, timeout=_CLICK_MS,
        ):
            raise ContractSourceError("Не подтверждена команда перелистывания списка 1С")

    def _collect_grid(
        self, kind: str, title: str, prefix: str, fields: tuple[str, ...], *,
        traversal: _GridTraversal | None = None,
        visit: Callable[[_GridPage], Generator[None, None, None]] | None = None,
        primary_rows: tuple[tuple[str, ...], ...] | None = None,
    ) -> Generator[None, None, GridWitness]:
        grid_id = f"{prefix}_Список"
        native_turn = self._lease.native_turn if self._lease else None
        row_offsets: dict[tuple[str, ...], list[int]] = {}
        for offset, row in enumerate(primary_rows or ()):
            row_offsets.setdefault(row, []).append(offset)

        type GridPosition = tuple[_GridPage, bool, bool, bool]

        class GridReturnedToStart(ContractSourceError):
            pass

        def signature(position: GridPosition) -> tuple:
            page, start, next_disabled, end = position
            return page.indices, page.rows, start, next_disabled, end

        def wait_page(
            message: str, *, previous: _GridPage | None = None, require_start: bool = False,
            beginning: GridPosition | None = None,
            accept: Callable[[GridPosition], bool] | None = None, seconds: float = _FORM_SECONDS,
        ) -> Generator[None, None, GridPosition]:
            last = None
            stable_since = 0.0

            def stable() -> GridPosition | None:
                nonlocal last, stable_since
                previous_signature, last = last, None
                grid = self._list(title)
                if _form_prefix(grid) != prefix:
                    raise ContractSourceError("Форма списка 1С сменилась во время чтения")
                self._assert_filters(kind, prefix)
                page = _read_grid(grid, fields)
                if not page or not page.rows or (previous and page.rows == previous.rows):
                    return None
                start = self._edge(grid_id, "В начало")
                next_disabled = self._edge(grid_id, "Следующая страница")
                end = self._edge(grid_id, "В конец")
                if require_start and not start:
                    return None
                position = page, start, next_disabled, end
                # Layout can fluctuate in a live 1C list without changing its
                # records or page boundaries. Compare the data, not clipping.
                last = signature(position)
                if beginning is not None and start and last != signature(beginning):
                    last = None
                    return None
                returned_to_start = beginning is not None and start
                # Give a transient redraw of the first page extra time to clear.
                settle_seconds = 1.0 if returned_to_start else _GRID_SETTLE_SECONDS
                now = time.monotonic()
                if last != previous_signature:
                    stable_since = now
                elif now - stable_since >= settle_seconds:
                    if returned_to_start:
                        raise GridReturnedToStart("Список 1С вернулся к подтверждённому началу во время чтения")
                    if accept is None or accept(position):
                        return position
                return None

            return (yield from self._await(stable, message, seconds=seconds, retry_locator_read=True))

        def matches_primary(position: GridPosition) -> bool:
            if primary_rows is None:
                return True
            page, at_start, _, at_end = position
            if at_start and at_end:
                return page.rows == primary_rows
            size = len(page.rows)
            if at_start or at_end:
                # The grid can traverse the TSV in either direction by prepending or appending pages.
                return page.rows in (primary_rows[:size], primary_rows[-size:])
            return any(
                primary_rows[offset:offset + size] == page.rows
                for offset in row_offsets.get(page.rows[0], ())
            )

        def confirm_primary(
            position: GridPosition, page_number: int, *, previous: _GridPage | None = None,
        ) -> Generator[None, None, GridPosition]:
            if matches_primary(position):
                return position
            stage = "чтение карточек" if visit is not None else "проверка полного журнала"
            message = f"{stage}: страница {page_number} расходится с первичным журналом 1С"
            logger.info("Contract pilot %s: %s. Повторное чтение той же страницы", self.base, message)
            return (yield from wait_page(
                message, previous=previous, require_start=position[1], seconds=1.5,
                accept=lambda observed: observed[1:] == position[1:] and matches_primary(observed),
            ))

        def jump_to_start(
            previous: _GridPage, *, recover: bool = False,
        ) -> Generator[None, None, GridPosition]:
            if recover and native_turn:
                yield from self._turn_native_list(kind, grid_id, "В начало", native_turn)
            else:
                self._turn_list(grid_id, "В начало")
            yield
            return (yield from wait_page(
                "Не подтверждено начало списка 1С", previous=previous, require_start=True,
            ))

        def walk(
            beginning: GridPosition, *, incremental: bool = False,
        ) -> Generator[None, None, GridWitness]:
            collector = ContractGridCollector(kind)
            current = beginning
            for page_number in range(1, _MAX_PAGES + 1):
                page, at_start, next_disabled, at_end = current
                if next_disabled != at_end:
                    raise ContractSourceError("Граница последней страницы 1С не подтверждена")
                collector.add_page(fields, page.rows, at_start=at_start, at_end=at_end)
                if visit is not None:
                    yield from visit(page)
                if page_number == 1 or page_number % 50 == 0:
                    logger.info("Contract pilot %s: %s grid page %d", self.base, kind, page_number)
                if at_end:
                    return collector.finish()
                grid = self._list(title)
                self._assert_filters(kind, prefix)
                if incremental and native_turn:
                    yield from self._turn_native_list(kind, grid_id, "Следующая страница", native_turn)
                elif incremental:
                    self._scroll_list(grid, grid_id)
                else:
                    self._turn_list(grid_id, "Следующая страница")
                yield
                current = yield from wait_page(
                    "Следующая страница списка 1С не открылась", previous=page, beginning=beginning,
                )
                current = yield from confirm_primary(current, page_number + 1, previous=page)
            raise ContractSourceError("Список 1С превысил допустимое число страниц")

        initial = yield from wait_page("В списке 1С отсутствуют читаемые строки")
        incremental = bool(traversal and traversal.incremental)
        if not initial[1]:
            initial = yield from jump_to_start(initial[0], recover=incremental)
        initial = yield from confirm_primary(initial, 1)
        if visit is not None:
            # A walk that opened a card cannot be replayed as if it were a pure read of the grid.
            return (yield from walk(initial, incremental=incremental))
        try:
            return (yield from walk(initial))
        except (ContractGridSeamError, GridReturnedToStart) as error:
            # Discard the failed walk and use the exact same independent proof
            # on a fresh pass with a different browser transport.
            returned_to_start = isinstance(error, GridReturnedToStart)
            logger.info(
                "Contract pilot %s: %s %s, restarting with %s",
                self.base, kind, "grid returned to start" if returned_to_start else "page seam unproven",
                "native UIA" if native_turn else "incremental scroll",
            )
            current = yield from wait_page(
                "Не подтверждено положение списка 1С", require_start=returned_to_start,
            )
            start = current if current[1] else (yield from jump_to_start(current[0], recover=True))
            if signature(start) != signature(initial):
                raise ContractSourceError("Начало списка 1С изменилось после перелистывания")
            witness = yield from walk(start, incremental=True)
            if traversal is not None:
                traversal.incremental = True
            return witness

    def _turn_native_list(
        self, kind: str, grid_id: str, title: str, native_turn: _NativeListTurn,
    ) -> Generator[None, None, None]:
        lease = self._lease
        if not lease:
            raise ContractSourceError("Не подтверждено владение формой для штатного перелистывания")
        lease.before_step()
        try:
            if not self._nav(grid_id, title).evaluate(_LIST_TURN, {
                "gridId": grid_id, "title": title, "token": lease._token,
                "active": lease._current, "native": True,
            }, timeout=_CLICK_MS):
                raise ContractSourceError("Не подтверждена штатная команда перелистывания списка 1С")
            yield from native_turn(self.base, kind, grid_id, "first" if title == "В начало" else "next")
        finally:
            lease._run("disallow_list_turn")

    def _scroll_list(self, grid: Locator, grid_id: str) -> None:
        lease = self._lease
        if lease:
            lease.before_step()
        if not grid.evaluate(_LIST_SCROLL, {
            "gridId": grid_id,
            "token": lease._token if lease else None,
            "active": lease._current if lease else None,
        }, timeout=_CLICK_MS):
            raise ContractSourceError("Не подтверждена команда прокрутки списка 1С")

    def _wait_export_target(
        self, locate: Callable[[], Locator | None], name: str,
        *, while_waiting: Callable[[], Generator[None, None, None]] | None = None,
        failure: type[ContractSourceError] = ContractSourceError,
    ) -> Generator[None, None, Locator]:
        def exact() -> Locator | None:
            target = locate()
            matches = target.count() if target is not None else 0
            if matches > 1:
                raise ContractSourceError(f"В выводе списка 1С цель неоднозначна: {name}")
            return target if matches == 1 else None

        message = f"В выводе списка 1С не появилась цель: {name}"
        try:
            for _ in self._await(exact, message, failure=failure):
                if while_waiting:
                    yield from while_waiting()
                yield
            target = exact()
            if target is None:
                raise ContractSourceError(message)
            return target
        except Exception:
            if self._lease:
                self._lease.log_export_diagnostic(name)
            raise

    def _download_directory_excel(
        self, target: Locator, kind: str, *, validate: Callable[[bytes], Future[_T]],
        recheck: Callable[[], Generator[None, None, None]],
    ) -> Generator[None, None, _T]:
        """One owned command and one download. Never retry after a click or a file error."""
        from .driver_download import read_directory_download

        log = {"drivers": "Contract pilot", "nomenclature": "1C nomenclature"}.get(kind, "1C fleet")
        events = []

        def receive(item):
            events.append(item)

        stage = "command"
        self.page.on("download", receive)
        try:
            logger.info("%s %s: %s Excel command", log, self.base, kind)
            self._act(target, control_mode="directory_excel", expected=("excel_picker", ""))
            yield
            stage = "response"
            response = yield from self._await(
                lambda: self._lease.excel_response(bool(events)),
                "1С не передала файл и не подтвердила окно выбора полей",
                seconds=_FORM_SECONDS,
            )
            if response == "picker":
                stage = "picker"
                if events:
                    raise ContractSourceError("Справочник 1С: файл появился до выбора полей")
                logger.info("%s %s: %s Excel field picker confirmed", log, self.base, kind)
                self._lease.picker_action("select")
                yield
                ready = time.monotonic() + 0.6
                while time.monotonic() < ready:
                    yield
                if events:
                    raise ContractSourceError("Справочник 1С: файл появился до подтверждения полей")
                self._lease.picker_action("submit")
                yield
            stage = "download"
            yield from self._await(
                lambda: bool(events) and self._lease.excel_response(True) == "file",
                "1С не передала файл после команды «Сохранить в Excel»",
                seconds=_REPORT_SECONDS,
            )
            if len(events) != 1:
                raise ContractSourceError("Справочник 1С: получено несколько загрузок вместо одной")
            yield from recheck()
            stage = "attachment"
            data = read_directory_download(self.page, events[0], self.base)
            logger.info("%s %s: %s Excel received, bytes=%d", log, self.base, kind, len(data))
            stage = "validation"
            future = validate(data)
            yield from self._await(future.done, "Превышено время проверки Excel справочника",
                                   seconds=_EXCEL_CHECK_SECONDS)
            yield from recheck()
            if len(events) != 1:
                raise ContractSourceError("Справочник 1С: получено несколько загрузок вместо одной")
            return future.result()
        except Exception as error:
            logger.info("%s %s: %s Excel failed at %s (%s)", log, self.base, kind, stage, type(error).__name__)
            raise
        finally:
            self.page.remove_listener("download", receive)

    def _directory_menu_item(
        self, kind: str, prefix: str, more: Locator, locate: Callable[[], Locator],
        source: Callable[[], None], toolbar: Locator, *, prefer_excel: bool,
    ) -> Generator[None, None, Locator | _DirectoryExcelCommand]:
        """Only an intact, settled menu can prove absence. A timeout cannot."""
        drivers = kind == "drivers"
        nomenclature = kind == "nomenclature"
        title, inspect = {
            "drivers": ("Водители", _DRIVER_MENU),
            "fleet": ("Автомобили", _FLEET_MENU),
            "nomenclature": ("Номенклатура", _NOMENCLATURE_MENU),
        }[kind]
        popup = self.page.locator(f'[id="{prefix}_allActionsФормаКоманднаяПанель_submenu"]:visible')
        since = None
        reason = "workspace"
        native_since = None

        def probe():
            nonlocal since, reason, native_since
            item = locate()
            if nomenclature and (prefer_excel or item.count()):
                state = more.evaluate(inspect, {"prefix": prefix, "nativeItem": True}, timeout=_CLICK_MS)
                if state != "confirmed":
                    native_since = None
                    reason = state
                    return None
            if prefer_excel and popup.count():
                # Read the hint and the exact caption in one DOM snapshot: the
                # extension can mount between any two Playwright round trips.
                status = popup.evaluate(_EXCEL_MENU_STATE, timeout=_CLICK_MS)
                if status == "ready":
                    excel = popup.locator(".submenuBlock .submenuName:visible").filter(has_text=_EXCEL_CAPTION)
                    return _DirectoryExcelCommand(_one(excel, "Неоднозначная команда «Сохранить в Excel»"))
                if status != "absent":
                    raise NativeExportRestoreError("Не подтверждена подпись команды «Сохранить в Excel»")
            if item.count():
                # The menu can render the standard action before the extension's Excel command.
                if prefer_excel:
                    if not (drivers or nomenclature):
                        state = more.evaluate(inspect, {"prefix": prefix, "nativeItem": True}, timeout=_CLICK_MS)
                        if state != "confirmed":
                            native_since = None
                            reason = state
                            return None
                    if native_since is None:
                        native_since = time.monotonic()
                    if time.monotonic() - native_since < 0.5:
                        return None
                return _one(item, "Неоднозначная команда «Вывести список» в справочнике 1С")
            native_since = None
            state = more.evaluate(inspect, {"prefix": prefix}, timeout=_CLICK_MS)
            if state != "confirmed":
                since = None
                reason = state
            elif since is None:
                since = time.monotonic()
                reason = "settling"
            elif time.monotonic() - since >= 0.5:
                return "missing"
            return None

        try:
            result = yield from self._await(probe, f"Не подтверждено меню вывода справочника «{title}»",
                                            seconds=_FORM_SECONDS, failure=NativeExportRestoreError)
        except NativeExportRestoreError:
            check = reason if isinstance(reason, str) and reason in _FLEET_MENU_CHECKS else "unknown"
            logger.info("1C %s menu not confirmed, check=%s", kind, check)
            raise
        if result != "missing":
            return result
        source()
        if more.evaluate(inspect, {"prefix": prefix}, timeout=_CLICK_MS) != "confirmed":
            raise NativeExportRestoreError(f"Изменилось меню справочника «{title}»")
        self._act(more, control_mode="driver_export_more" if drivers else "direct_export_more")
        yield
        def closed():
            return not popup.count() and more.evaluate(
                "el => !el.classList.contains('pressChecked')", timeout=_CLICK_MS,
            )

        yield from self._await(closed, f"Не закрыто меню справочника «{title}»",
                               seconds=_RESTORE_SECONDS, failure=NativeExportRestoreError)
        source()
        if toolbar.count():
            return _one(toolbar, "Неоднозначная кнопка вывода справочника 1С")
        if drivers:
            raise _DriverOutputUnavailable("В меню водителей нет команды «Вывести список»")
        if nomenclature:
            raise ContractSourceError("В меню номенклатуры нет подтверждённой команды «Вывести список»")
        raise FleetOutputUnavailable("В меню справочника нет команды «Вывести список»")

    def _output_command(self, kind: str, prefix: str, source: Callable[[], None], *,
                        export_origin: bool, require_stock: bool, prefer_excel: bool,
                        ) -> Generator[None, None, Locator | _DirectoryExcelCommand]:
        more_id = f"{prefix}_allActionsФормаКоманднаяПанель"
        origin_directory = export_origin and kind in ("fleet", "nomenclature") and self._lease is not None
        directory = origin_directory or (kind == "drivers" and self._lease is not None)
        if directory:
            source()
            if self.page.locator(f'[id="{more_id}_submenu"]:visible, [id="{more_id}"].pressChecked').count():
                raise NativeExportRestoreError("Меню справочника уже открыто")
            toolbar = self.page.locator(f'[id="{prefix}_ФормаВывестиСписок"]:visible')
            if origin_directory and toolbar.count() and (
                not prefer_excel or not self.page.locator(f'[id="{more_id}"]:visible').count()
            ):
                return _one(toolbar, "Неоднозначная кнопка вывода справочника 1С")

        def more_button() -> Locator:
            source()
            return self.page.locator(f'[id="{more_id}"]:visible')

        more = yield from self._wait_export_target(more_button, "команда «Ещё»")
        stock_menu = self._lease and bool(self.page.locator(
            f'[id="{more_id}"].press.pressCommand.pressMore:visible'
        ).count())
        if require_stock and not stock_menu:
            raise ContractSourceError("Не подтверждена штатная команда вывода исходного списка 1С")
        more_mode = "direct_export_more" if export_origin else None
        if kind == "drivers":
            more_mode = "driver_export_more"
        self._act(more, control_mode=more_mode)
        yield

        def export_item() -> Locator:
            source()
            if stock_menu:
                return self.page.locator(
                    f'[id="{more_id}_submenu"] [id="{prefix}_popup_ФормаВывестиСписок"].submenuBlock '
                    '.submenuName:visible'
                ).filter(has_text=_EXPORT_CAPTION)
            return self.page.get_by_text(_EXPORT_CAPTION).and_(self.page.locator(":visible"))

        if directory and stock_menu:
            return (yield from self._directory_menu_item(
                kind, prefix, more, export_item, source, toolbar, prefer_excel=prefer_excel,
            ))
        return (yield from self._wait_export_target(export_item, "команда «Вывести список»"))

    def _export(
        self, kind: str, title: str, prefix: str, witness: GridWitness | None = None,
        *, validate: Callable[[str, datetime], Future[_T]] | None = None,
        check_source: Callable[[], None] | None = None,
        download_excel: Callable[[Locator], Generator[None, None, _T]] | None = None,
        export_origin: bool = False,
        selected_columns: tuple[str, ...] = (), column_headers: tuple[str, ...] = (),
    ) -> Generator[None, None, BrowserContractExport | _T]:
        if kind == "nomenclature" and (self.base != "Alpha" or not export_origin or check_source is None):
            raise ContractSourceError("Исходный список номенклатуры Alpha не подтверждён")

        def source() -> None:
            if check_source:
                check_source()
                return
            if _form_prefix(self._list(title)) != prefix:
                raise ContractSourceError("Исходная форма вывода списка 1С изменилась")
            self._assert_filters(kind, prefix)

        item = yield from self._output_command(kind, prefix, source, export_origin=export_origin,
                                               require_stock=validate is not None,
                                               prefer_excel=download_excel is not None)
        if isinstance(item, _DirectoryExcelCommand):
            if not download_excel or kind not in ("drivers", "fleet", "nomenclature"):
                raise ContractSourceError("Отсутствует проверка Excel справочника")
            source()
            return (yield from download_excel(item.target))
        self._act(item, expected=("dialog", ""))
        yield

        native_kind = "driver_list" if kind == "drivers" and title == "Список водителей" else kind

        def format_control() -> Locator | None:
            if self._lease:
                if self._lease.export_dialog_pending():
                    return None
                element_id = self._lease.native_export_format_id()
                if element_id:
                    owner = element_id.split("_", 1)[0]
                    return self.page.locator(f'[id="{owner}_container"] input[id="{element_id}"]')
            return self.page.locator(_DOC_TYPE)

        def verify_visible_caption() -> Generator[None, None, None]:
            if self._lease:
                yield from self._lease.read_native_export_caption(native_kind, f"{prefix}_Список")

        try:
            document_type = yield from self._wait_export_target(
                format_control, "окно выбора формата", while_waiting=verify_visible_caption,
                failure=_ExportDialogTimeout,
            )
        except _ExportDialogTimeout:
            if self._lease:
                # A late proof may permit cancellation of the owned dialog. It
                # cannot extend the export budget or dispatch a format action.
                try:
                    yield from self._lease.read_native_export_caption(native_kind, f"{prefix}_Список", recovery=True)
                except Exception:
                    self._lease.log_export_diagnostic("restore-caption-probe")
            raise
        dialog = _form_prefix(document_type)
        native = self._lease and self._lease.native_export_dialog()

        def same_dialog() -> bool:
            self._app()
            count = document_type.count()
            if not count:
                return False
            if count != 1 or _form_prefix(document_type) != dialog:
                raise ContractSourceError("Окно вывода списка 1С изменилось")
            return True

        def control(field: str) -> Locator | None:
            target = f'[id="{dialog}_{field}"]:visible'
            if not native:
                return self.page.locator(target)
            owned = self.page.locator(f'[id="{dialog}_container"] {target}')
            if owned.count() == 1 and not owned.evaluate(_EXPORT_CONTROL_VISIBLE, timeout=_CLICK_MS):
                return None
            return owned

        def text_selected() -> bool:
            return same_dialog() and document_type.input_value(timeout=_CLICK_MS) == "Текстовый документ"

        if not text_selected():
            def dropdown_button() -> Locator | None:
                return control("DocumentTypeElement_DLB") if same_dialog() else None

            if native and self._lease.native_format:
                grid_id = f"{prefix}_Список"

                def dropdown_route() -> tuple[str, Locator | None] | None:
                    button = dropdown_button()
                    count = button.count() if button is not None else 0
                    if count > 1:
                        raise ContractSourceError("Кнопка выбора формата 1С неоднозначна")
                    if count == 1:
                        return "dom", button
                    if self._lease.native_export_dropdown_ready(grid_id):
                        return "native", None
                    return None

                try:
                    route, dropdown = yield from self._await(dropdown_route, "Кнопка выбора формата 1С не готова")
                    if route == "native":
                        yield from self._lease.open_native_export_dropdown(native_kind, grid_id, dialog)
                    else:
                        self._act(dropdown)
                except Exception:
                    self._lease.log_export_diagnostic("штатная кнопка выбора формата")
                    raise
            else:
                dropdown = yield from self._wait_export_target(dropdown_button, "кнопка выбора формата")
                self._act(dropdown)
            yield

            def text_option() -> Locator | None:
                if not same_dialog():
                    return None
                if native:
                    return self.page.locator("#editDropDown ol.eddList > li[listindex] .eddText:visible").filter(
                        has_text=_exact("Текстовый документ")
                    )
                return self.page.get_by_text("Текстовый документ", exact=True).and_(
                    self.page.locator(":visible")
                )

            option = yield from self._wait_export_target(text_option, "вариант «Текстовый документ»")
            if native:
                self._lease.confirm_native_export_popup()
            self._act(option)
            yield
        def approve_export() -> Locator | None:
            if not text_selected():
                return None
            only_selected = control("OnlySelectedElement")
            if only_selected is None:
                return None
            count = only_selected.count()
            if not count:
                return None
            if count != 1:
                raise ContractSourceError("Настройка «Только выделенные» неоднозначна")
            if self._selected(only_selected):
                raise ContractSourceError("Включён вывод только выделенных строк 1С")
            return control("Ok")

        if kind in ("orders", "orders_plural"):
            if not (export_origin and native and self._lease):
                raise ContractSourceError("Не подтверждено окно выбора колонок заказ-нарядов.")
            yield from self._wait_export_target(approve_export, "кнопка «ОК»")
            yield from select_order_columns(self._lease.order_column_step, column_headers, selected_columns)
        else:
            all_columns = yield from self._wait_export_target(
                lambda: control("CheckAll") if text_selected() else None,
                "команда выбора всех столбцов в текстовом формате",
            )
            self._act(all_columns)
            yield

        ok = yield from self._wait_export_target(approve_export, "кнопка «ОК»")
        self._act(ok, expected=("report", ""), control_mode="direct_export_ok" if validate else None)
        started = time.monotonic()
        yield

        def read_report() -> str | None:
            opened = self._active_report()
            if self._own.report and opened != self._own.report[:2]:
                raise ContractSourceError("Текстовая форма вывода списка 1С изменилась")
            if not opened:
                return None
            value = (self._lease.read_owned_report() if self._lease
                     else self.page.locator(_REPORT).input_value(timeout=_CLICK_MS))
            if value is None:
                return None
            self._own.report = (*opened, title)
            if self._active_report() != opened:
                raise ContractSourceError("Текстовая форма вывода списка 1С изменилась")
            return value if value.strip() else None

        if validate:
            return (yield from self._read_direct_report(kind, started, read_report, validate))
        return (yield from self._read_grid_matched_report(kind, started, read_report, witness))

    def _read_direct_report(
        self, kind: str, started: float, read_report: Callable[[], str | None],
        validate: Callable[[str, datetime], Future[_T]],
    ) -> Generator[None, None, _T]:
        until = started + _REPORT_SECONDS
        sample_after = started
        candidate = None
        pending: tuple[str, Future[_T]] | None = None
        failure: ContractSourceError | None = None
        try:
            while time.monotonic() <= until:
                # The worker still checks ownership at every yield. Avoid
                # copying the whole document again while the parser is busy.
                if pending and not pending[1].done():
                    yield
                    continue
                if time.monotonic() >= sample_after and self._workspace():
                    observed = read_report()
                    sampled_at = time.monotonic()
                    sample_after = sampled_at + _REPORT_SAMPLE_SECONDS
                    if observed != candidate:
                        candidate, pending, failure = observed, None, None
                        if kind != "statuses" and observed is not None:
                            sample_after = sampled_at + _JOURNAL_SETTLE_SECONDS
                    elif observed is not None:
                        if pending and pending[1].done():
                            submitted, result = pending
                            pending = None
                            if submitted == observed:
                                try:
                                    return result.result()
                                except ContractSourceError as error:
                                    failure = error
                        if not pending and not failure:
                            pending = observed, validate(observed, datetime.now(timezone.utc))
                yield
            if failure:
                raise failure
            raise ContractSourceError("Не подтверждён стабильный полный текст нового документа 1С")
        except Exception:
            logger.info("Contract pilot %s: %s direct text not verified after %.2f s",
                        self.base, kind, time.monotonic() - started)
            self._lease.log_export_diagnostic("direct-text-report")
            raise

    def _read_grid_matched_report(
        self, kind: str, started: float, read_report: Callable[[], str | None], witness: GridWitness,
    ) -> Generator[None, None, BrowserContractExport]:
        deadline = started + _REPORT_SECONDS
        sample_after = started
        first_text_at = None
        candidate = None
        rejected = False
        reason = "read-failed"
        try:
            # The first text may still be growing. Use one budget for the same report
            # and compare a candidate only after two spaced readings agree.
            while (now := time.monotonic()) <= deadline:
                if now >= sample_after and self._workspace():
                    observed = read_report()
                    sampled_at = time.monotonic()
                    if sampled_at > deadline:
                        break
                    sample_after = sampled_at + _REPORT_SAMPLE_SECONDS
                    if observed is not None and first_text_at is None:
                        first_text_at = sampled_at
                    if observed != candidate:
                        candidate, rejected = observed, False
                    elif observed is not None and not rejected:
                        try:
                            return _matched_export(kind, observed.encode("utf-8"), witness, log_mismatch=False)
                        except ContractSourceError:
                            rejected = True
                yield
            if first_text_at is None:
                reason = "no-text"
                raise ContractSourceError("1С не сформировала текстовую выгрузку")
            if candidate is None or not rejected:
                reason = "unstable"
                raise ContractSourceError("Не подтверждён стабильный текст выгрузки 1С")
            reason = "comparison-failed"
            return _matched_export(kind, candidate.encode("utf-8"), witness)
        except Exception:
            logger.info(
                "Contract pilot %s: %s text-report reason=%s elapsed_s=%.2f first_text_s=%s "
                "last_text_chars=%d grid_rows=%d",
                self.base, kind, reason, time.monotonic() - started,
                "none" if first_text_at is None else f"{first_text_at - started:.2f}",
                len(candidate or ""), witness.row_count,
            )
            if self._lease:
                self._lease.log_export_diagnostic("text-report")
            raise

    def _direct_list(
        self, kind: str, title: str, prefix: str, attempt_id: str, pool: ThreadPoolExecutor,
    ) -> Generator[None, None, BrowserContractExport]:
        started = time.monotonic()
        stage = f"{self.base}, {title}, контроль полноты"

        def form_info() -> _DirectFormRows | None:
            return self._direct_form_info(kind, title, prefix)

        before = yield from self._await(form_info, f"{stage}: исходный список 1С не готов", retry_locator_read=True)

        def check_source(current: _DirectFormRows | None) -> None:
            if current is None:
                raise ContractSourceError(f"{stage}: готовность исходного списка 1С изменилась")
            if current != before:
                raise ContractSourceError(f"{stage}: изменились видимые строки исходного списка 1С")

        def validate(text: str, captured_at: datetime) -> Future[BrowserContractExport]:
            return pool.submit(_verified_direct_export, kind, text, captured_at, self.base, attempt_id, before)

        try:
            export = yield from self._export(
                kind, title, prefix, validate=validate, check_source=lambda: check_source(form_info()),
            )
            yield from self._tab(title)
            self._own.report = None
            after = yield from self._await(
                form_info, f"{stage}: список 1С не готов после вывода", retry_locator_read=True,
            )
            check_source(after)
        except ContractSourceError as error:
            raise ContractSourceError(f"{self.base}, {title}, прямой вывод: {error}") from None
        logger.info(
            "Contract pilot %s: %s %d rows verified (%s), direct export elapsed_s=%.3f",
            self.base, kind, export.witness.row_count, export.witness.method, time.monotonic() - started,
        )
        return export

    def _driver_grid(
        self, prefix: str, attempt_id: str, before: _DriverFormSample,
        sample: Callable[[], _DriverFormSample | None],
    ) -> Generator[None, None, DriverExport]:
        """Only for a bot-owned directory without a native output command."""
        from .driver_grid import DriverGridAccumulator

        grid_id = prefix + "_Список"
        collector = DriverGridAccumulator(self.base, attempt_id)
        if len(before.columns) != 4:
            headings = {value.casefold() for value in before.columns[1:]}
            code = "код" in headings
            terms = "условия работы" in headings
            debt = len(headings) > int(code) + int(terms)
            raise ContractSourceError(
                "Без команды «Вывести список» нужны все столбцы на форме водителей "
                f"(код={int(code)}, условия работы={int(terms)}, комментарий по задолженности={int(debt)})"
            )

        def position(previous: _DriverFormSample | None = None, *, first: bool = False):
            last = None
            since = 0.0

            def stable():
                nonlocal last, since
                current = sample()
                if current is None or current == previous:
                    last = None
                    return None
                start, next_disabled, end = (self._edge(grid_id, name) for name in _SEARCH_EDGES)
                if next_disabled != end or (first and not start):
                    last = None
                    return None
                observed = current, start, end
                now = time.monotonic()
                if last != observed:
                    last, since = observed, now
                elif now - since >= _GRID_SETTLE_SECONDS:
                    return observed
                return None

            return (yield from self._await(
                stable, "Не подтверждены строки и границы страницы водителей",
                seconds=_DRIVER_FORM_SECONDS, retry_locator_read=True,
            ))

        def advance(page: _DriverFormSample, *, first: bool = False):
            if sample() != page:
                raise ContractSourceError("Справочник изменился до перелистывания")
            self._turn_list(grid_id, "В начало" if first else "Следующая страница")
            yield
            return (yield from position(page, first=first))

        initial = yield from position()
        if initial[0] != before:
            raise ContractSourceError("Список водителей изменился после проверки меню")
        if not initial[1]:
            initial = yield from advance(initial[0], first=True)
        page, start, end = initial
        for number in range(1, _MAX_PAGES + 1):
            collector.add(page.columns, page.rows, page.expected_count, at_start=start, at_end=end)
            if number == 1 or number % 50 == 0:
                logger.info("Contract pilot %s: drivers grid page %d", self.base, number)
            if end:
                if not start and (yield from advance(page, first=True)) != initial:
                    raise ContractSourceError("Первая страница водителей изменилась во время чтения")
                if sample() != initial[0]:
                    raise ContractSourceError("Справочник изменился после чтения")
                result = collector.finish(datetime.now(timezone.utc), witness=before.rows)
                logger.info("Contract pilot %s: drivers grid verified pages=%d rows=%d",
                            self.base, number, len(result.rows))
                return result
            page, start, end = yield from advance(page)
        raise ContractSourceError("Справочник водителей превысил допустимое число страниц")

    def _driver_list(self, attempt_id: str, pool: ThreadPoolExecutor) -> Generator[None, None, DriverExport]:
        existing = self.page.locator("#openedCell_cont .openedItemTitle")
        if any(existing.filter(has_text=_exact(name)).count() for name in _DRIVER_TITLES):
            raise ContractSourceError("справочник уже открыт в другой вкладке 1С")
        title = yield from self._menu(_DRIVER_COMMAND, _DRIVER_COMMAND, _DRIVER_OPEN)
        prefix = yield from self._await(
            lambda: _form_prefix(self._list(title)) if self._list_ready(title) else None,
            "не подтверждён идентификатор формы", retry_locator_read=True,
        )
        message = "не удалось прочитать видимые строки справочника"
        problem = message

        def form_sample() -> _DriverFormSample | None:
            nonlocal problem
            if self._titles() != [title] or self.page.locator(f"{_DOC_TYPE}, {_REPORT}, {_MODAL}").count():
                raise ContractSourceError("исходная форма справочника изменилась")
            grid = self.page.locator(_LIST_GRID)
            if not grid.count():
                problem = "видимый список справочника не появился"
                return None
            grid = _one(grid, "в форме справочника нет однозначного списка")
            if _form_prefix(grid) != prefix:
                raise ContractSourceError("исходная форма справочника изменилась")
            state = grid.evaluate(_DRIVER_FILTER_STATE, timeout=_CLICK_MS)
            reason = state["reason"]
            if reason != "ready":
                problem = (
                    "не подтверждены пустой поиск и отсутствие отборов: "
                    f"{_DRIVER_FILTER_REASONS[reason]} (полей поиска: {state['searches']}, "
                    f"видимых: {state['visibleSearches']}, "
                    f"скрытых: {state['hiddenSearches']}, неизвестных: {state['unknownSearches']}, "
                    f"тип: {state['unknownRoles']}, "
                    f"input/textarea: {state['searchInputCount']}/{state['searchTextareaCount']}, "
                    f"пар i1: {state['searchI1Companions']}, "
                    f"меток отбора: {state['marks']}, включённых отборов: {state['active']}, "
                    f"видимых включённых: {state['visibleActive']}, "
                    f"неподтверждённых отборов: {state['unknown']})"
                )
                if reason in {"active", "filled", "marks"}:
                    raise ContractSourceError(problem)
                return None
            problem = message
            info = grid.evaluate(_DRIVER_FORM_INFO, timeout=_CLICK_MS)
            if not info:
                return None
            if info.get("error"):
                issue = {
                    "name": "не подтверждена колонка ФИО / Наименование водителя",
                    "headers": "не удалось однозначно определить заголовки видимых столбцов",
                    "loading": "не загрузилась таблица справочника",
                    "rows": message,
                }[info["error"]]
                problem = (
                    f"{issue} (header_rows={info['headerRows']}, bodies={info['bodies']}, "
                    f"columns={info['columns']}, debt_groups={info['groups']})"
                )
                return None
            return _DriverFormSample(
                tuple(info["columns"]), tuple(tuple(row) for row in info["rows"]), tuple(info["formHeaders"]),
                info["expected"],
            )

        def wait_form() -> Generator[None, None, _DriverFormSample]:
            try:
                return (yield from self._await(
                    form_sample, message, seconds=_DRIVER_FORM_SECONDS, retry_locator_read=True,
                    failure=_DriverFormTimeout,
                ))
            except _DriverFormTimeout:
                raise ContractSourceError(problem) from None

        def initial_filters() -> dict | None:
            grid = self._list(title)
            if _form_prefix(grid) != prefix:
                raise ContractSourceError("Исходная форма справочника изменилась")
            state = grid.evaluate(_DRIVER_FILTER_STATE, timeout=_CLICK_MS)
            return None if state["reason"] == "loading" else state

        initial = yield from self._await(
            initial_filters, "форма загружается: нет подтверждения отборов (полей поиска: неизвестно)",
            seconds=_DRIVER_FORM_SECONDS, retry_locator_read=True,
        )
        if (initial["reason"] == "active" and initial["active"] == initial["visibleActive"]
                and self._lease and self._lease.allow_temporary_driver_filters):
            yield from self._lease.clear_driver_filters(title, prefix, initial)
        before = yield from wait_form()
        logger.info("Contract pilot %s: drivers form witness fields=%d grouped_headers=%d rows=%d",
                    self.base, len(before.columns), len(before.form_headers), len(before.rows))

        def check_source(current: _DriverFormSample | None) -> None:
            if current is None:
                raise ContractSourceError(problem)
            if current != before:
                raise ContractSourceError("изменились видимые столбцы или строки справочника")

        def validate(text: str, captured_at: datetime) -> Future[DriverExport]:
            return pool.submit(
                verify_driver_export, text, base=self.base, attempt_id=attempt_id, captured_at=captured_at,
                visible=before.rows, columns=before.columns, form_headers=before.form_headers,
                expected_count=before.expected_count,
            )

        def download_excel(target: Locator) -> Generator[None, None, DriverExport]:
            from .driver_excel import verify_driver_excel

            def recheck() -> Generator[None, None, None]:
                check_source((yield from wait_form()))

            def validate_excel(data: bytes) -> Future[DriverExport]:
                return pool.submit(
                    verify_driver_excel, data, base=self.base, attempt_id=attempt_id,
                    captured_at=datetime.now(timezone.utc), visible=before.rows, columns=before.columns,
                    form_headers=before.form_headers, expected_count=before.expected_count,
                )

            return self._download_directory_excel(target, "drivers", validate=validate_excel, recheck=recheck)

        try:
            export = yield from self._export(
                "drivers", title, prefix, validate=validate, check_source=lambda: check_source(form_sample()),
                download_excel=download_excel,
            )
        except _DriverOutputUnavailable:
            logger.info("Contract pilot %s: no list output command in drivers menu", self.base)
            return (yield from self._driver_grid(prefix, attempt_id, before, form_sample))
        if self._own.report is not None:
            yield from self._tab(title)
            self._own.report = None
        after = yield from wait_form()
        check_source(after)
        logger.info("Contract pilot %s: drivers %d rows verified", self.base, len(export.rows))
        return export

    def collect_lists(
        self, *, diagnostic_grid: bool = False, with_drivers: bool = False,
    ) -> Generator[None, None, BrowserContractLists]:
        if diagnostic_grid and with_drivers:
            raise ContractSourceError("Справочник Водители доступен только при прямом выводе")
        logger.info("Contract pilot %s: opening status list", self.base)
        yield from self._await(lambda: True, "Рабочая область нужной базы 1С не открылась")
        if diagnostic_grid:
            yield from self._recover_own_ui()
            return (yield from self._collect_lists())
        lease = self._lease
        if not lease:
            raise ContractSourceError("Прямой вывод требует подтверждённой исходной формы 1С")
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="contract-export-verify")
        attempt_id = uuid4().hex
        try:
            lists = yield from self._collect_lists(pool=pool, attempt_id=attempt_id)
            if not with_drivers:
                return lists
            try:
                yield from lease.close_tool()
                drivers = yield from self._driver_list(attempt_id, pool)
            except ContractSourceError as error:
                raise ContractSourceError(f"{self.base}, справочник Водители: {error}") from None
            return BrowserContractLists(lists.base, lists.statuses, lists.contracts, drivers)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _collect_lists(
        self, *, pool: ThreadPoolExecutor | None = None, attempt_id: str = "",
    ) -> Generator[None, None, BrowserContractLists]:
        def collect_list(
            kind: str, title: str, prefix: str, columns: tuple[str, ...],
        ) -> Generator[None, None, BrowserContractExport]:
            if pool:
                return (yield from self._direct_list(kind, title, prefix, attempt_id, pool))
            witness = yield from self._collect_grid(kind, title, prefix, columns)
            export = yield from self._export(kind, title, prefix, witness)
            logger.info("Contract pilot %s: %d %s rows verified", self.base, witness.row_count, kind)
            yield from self._tab(title)
            self._own.report = None
            return export

        self._menu_surface()
        if not self._list_ready(_STATUS_TITLE):
            yield from self._menu("Автопарк", "Статусы", _STATUS_TITLE)
        prefix = yield from self._await(
            lambda: _form_prefix(self._list(_STATUS_TITLE)),
            "Не подтверждён идентификатор формы статусов 1С", retry_locator_read=True,
        )
        if pool and not self._empty_search(prefix):
            raise ContractSourceError(f"{self.base}, {_STATUS_TITLE}: не подтверждён пустой поиск")
        yield from self._line_filter(prefix)
        statuses = yield from collect_list("statuses", _STATUS_TITLE, prefix, STATUS_COLUMNS)
        try:
            if self._lease:
                yield from self._lease.close_tool()
            yield from self._menu("Водители", "Договоры", _CONTRACT_TITLE)
            prefix = yield from self._await(
                lambda: _form_prefix(self._list(_CONTRACT_TITLE)),
                "Не подтверждён идентификатор журнала договоров 1С", retry_locator_read=True,
            )
            contracts = yield from collect_list("contracts", _CONTRACT_TITLE, prefix, CONTRACT_COLUMNS)
        except ContractSourceError as error:
            if not pool:
                raise
            raise ContractJournalError(str(error), statuses) from None
        return BrowserContractLists(self.base, statuses, contracts)

    def _contract_search_grid(self, prefix: str, expected_value: str) -> Locator:
        grid = self._list(_CONTRACT_TITLE)
        if _form_prefix(grid) != prefix:
            raise ContractSourceError("Журнал договоров сменился во время поиска")
        if _clean(self._search(prefix).input_value(timeout=_CLICK_MS)) != expected_value:
            raise ContractSourceError("В журнале договоров открыт сторонний поиск или изменилось поле поиска")
        return grid

    def _submit_contract_search(
        self, prefix: str, before: str, value: str,
    ) -> Generator[None, None, None]:
        yield from self._await(
            lambda: self._contract_search_grid(prefix, before),
            "Не подтверждён журнал перед изменением поиска", retry_locator_read=True,
        )
        try:
            self._act(self._search(prefix), "fill", value, control_mode="contract_search")
            # 1C's native list toolbar debounces input before accepting Enter.
            # Yield to the same worker/lease checks instead of blocking the browser thread.
            ready_at = time.monotonic() + _SEARCH_DEBOUNCE_SECONDS
            while time.monotonic() < ready_at:
                yield
                yield from self._await(
                    lambda: self._contract_search_grid(prefix, value),
                    "Не подтверждено значение поиска в журнале", retry_locator_read=True,
                )
            self._act(self._search(prefix), "press", "Enter", control_mode="contract_search")
        finally:
            if self._lease:
                self._lease._run("release_search_focus")
        yield

    def _open_card(self, target: _CardTarget) -> Generator[None, None, str]:
        yield from self._tab(_CONTRACT_TITLE)
        grid = self._list(_CONTRACT_TITLE)
        prefix = _form_prefix(grid)
        grid_id = f"{prefix}_Список"
        if self._own.search:
            yield from self._reset_own_search(require_other_row=True)
            grid = self._list(_CONTRACT_TITLE)
            if _form_prefix(grid) != prefix:
                raise ContractSourceError("Журнал договоров сменился при сбросе поиска")
        search = self._search(prefix)
        if _clean(search.input_value(timeout=_CLICK_MS)):
            raise ContractSourceError("В журнале договоров открыт сторонний поиск")
        self._assert_filters("contracts", prefix)

        def unfiltered() -> _GridPage | None:
            page = _read_grid(self._contract_search_grid(prefix, ""), CONTRACT_COLUMNS, search=target.number)
            return page if page and (page.rows or page.empty_marker) else None

        before = yield from self._await(unfiltered, "Не подтверждён журнал договоров перед поиском")
        self._own.search = (prefix, target.number)
        self._own.search_needs_other_row = bool(before.rows) and (
            len(before.rows) != 1 or before.rows[0][0] != target.number
        )

        reason = "submission_unfinished"
        applied = "unconfirmed"
        window = _SearchWindow(before)
        fallback_eligible = False
        visible_rows = result_rows = None
        exact_number = clipped = rows_changed = None
        edges: tuple[bool | None, ...] = (None, None, None)
        stable_page: _GridPage | None = None
        stable_since = 0.0

        def search_edge(title: str) -> bool | None:
            try:
                return self._edge(grid_id, title)
            except ContractSourceError:
                return None

        def exact_row() -> _GridPage | None:
            nonlocal reason, applied, visible_rows, result_rows, exact_number, clipped, rows_changed
            nonlocal edges, stable_page, stable_since
            reason = "form_or_input_changed"
            grid = self._contract_search_grid(prefix, target.number)
            reason = "grid_unavailable"
            page = _read_grid(grid, CONTRACT_COLUMNS, search=target.number)
            edges = tuple(search_edge(title) for title in _SEARCH_EDGES)
            clipped = page.clipped if page else None
            visible_rows = len(page.rows) if page else None
            exact_number = any(row[0] == target.number for row in page.rows) if page else None
            rows_changed = page.rows != before.rows if page else None
            rendered = bool(page and (page.rows or page.empty_marker))
            complete = rendered and all(edges) and not clipped
            result_rows = visible_rows if complete else None
            applied = "unconfirmed"
            if page and page.search_marked and not before.search_marked:
                applied = "highlighted"
            elif (
                result_rows == 1 and exact_number and rows_changed
                and self._own.search_needs_other_row and not before.search_marked
            ):
                # The native journal need not use the same search markup as orders.
                # Only a changed, bounded result with the exact number can independently prove it.
                applied = "bounded-result-changed"
            window.observe(page, bounded=complete)
            if not rendered:
                reason = "grid_unavailable"
            elif not complete:
                reason = "edges_unconfirmed"
            elif result_rows != 1:
                reason = "not_unique"
            elif not exact_number:
                reason = "number_mismatch"
            elif applied == "unconfirmed":
                reason = "search_not_proven"
            else:
                reason = "unstable"
            if reason != "unstable":
                stable_page = None
                return None
            now = time.monotonic()
            if page != stable_page:
                stable_page, stable_since = page, now
                return None
            if now - stable_since < _GRID_SETTLE_SECONDS:
                return None
            reason = "identity_changed"
            if _CardTarget.from_grid(page.rows[0]) != target:
                raise ContractSourceError("Реквизиты найденной строки договора изменились")
            reason = "verified"
            return page

        confirmed = False
        try:
            yield from self._submit_contract_search(prefix, "", target.number)
            try:
                row = yield from self._await(
                    exact_row, "По номеру не подтверждён единственный договор", failure=_SearchResultTimeout,
                )
            except _SearchResultTimeout as error:
                fallback_eligible = window.restored
                if fallback_eligible:
                    raise _SearchUnapplied(str(error)) from None
                raise
            confirmed = True
        finally:
            logger.info(
                "Contract pilot %s: card search confirmed=%s applied=%s rows_visible=%s rows_total=%s "
                "exact_number=%s start=%s next_disabled=%s end=%s clipped=%s rows_changed=%s reason=%s "
                "any_change=%s conflicting=%s fallback_eligible=%s",
                self.base, confirmed, applied, visible_rows, result_rows, exact_number,
                *edges, clipped, rows_changed, reason, window.changed, window.conflicting, fallback_eligible,
            )
        if self._lease:
            self._lease.open_contract_row(
                grid, prefix, row.indices, row.rows[0], filtered=True, marked=row.search_marked,
            )
        else:
            cell = grid.locator(f'.gridBody > .gridLine > [colindex="{row.indices[0]}"]:visible').filter(
                has_text=_exact(target.number)
            )
            self._act(_one(cell, "Номер договора не найден однозначно в строке"), "dblclick")
        yield
        return (yield from self._opened_card(target))

    def _opened_card(self, target: _CardTarget) -> Generator[None, None, str]:
        def card_prefix() -> str | None:
            titles = self._titles()
            number = self.page.locator(_CARD_NUMBER)
            if len(titles) != 1 or not re.match(r"^Договор(?:\s|$)", titles[0]) or number.count() != 1:
                return None
            observed = _clean(number.input_value(timeout=_CLICK_MS))
            if not observed:
                return None
            if observed != target.number:
                raise ContractSourceError("Открылась карточка другого договора")
            return _form_prefix(number)

        matched = yield from self._await(
            card_prefix, "Карточка нужного договора не открылась", retry_locator_read=True, card_step="open",
        )
        if self._lease:
            self._lease.bind_card(matched)
        self._own.card = (matched, target)
        return matched

    def _finish_card(self, prefix: str) -> Generator[None, None, None]:
        lease = self._lease
        if not lease or not lease.close_card(prefix):
            yield from self._tab(_CONTRACT_TITLE)
        else:
            yield
        if lease:
            yield from self._await(
                lambda: self._list_ready(_CONTRACT_TITLE) and lease._run("card_returned"),
                "Не подтверждён возврат к журналу после чтения договора", retry_locator_read=True,
                card_step="return-to-list",
            )
            lease._pending_card = None
        self._own.card = None

    def _collect_unfiltered_cards(
        self, targets: tuple[_CardTarget, ...], journal: BrowserContractExport,
        read_card: Callable[[_CardTarget, str], Generator[None, None, None]],
    ) -> Generator[None, None, None]:
        lease = self._lease
        if lease is None or journal.witness.method != "grid":
            raise ContractSourceError("Не подтверждён полный журнал для чтения договора без поиска")
        prefix = yield from self._await(
            lambda: _form_prefix(self._list(_CONTRACT_TITLE)),
            "Не подтверждена форма полного журнала", retry_locator_read=True,
        )
        yield from self._reset_own_search(require_other_row=journal.witness.row_count > 1)

        def full_journal() -> Locator:
            grid = self._contract_search_grid(prefix, "")
            self._assert_filters("contracts", prefix)
            return grid

        grid = yield from self._await(
            full_journal, "Не подтверждён полный журнал договоров", retry_locator_read=True,
        )

        primary_rows = tuple(
            tuple(row[field] for field in CONTRACT_COLUMNS) for row in _tsv("contracts", journal.raw).rows
        )
        traversal = _GridTraversal()
        witness = yield from self._collect_grid(
            "contracts", _CONTRACT_TITLE, prefix, CONTRACT_COLUMNS, traversal=traversal,
            primary_rows=primary_rows,
        )
        if witness != journal.witness:
            raise ContractSourceError("Полный журнал 1С изменился после выгрузки")
        _matched_export("contracts", journal.raw, witness)

        by_number: dict[str, list[tuple[str, ...]]] = {target.number: [] for target in targets}
        for identity in primary_rows:
            number = identity[0]
            if number in by_number:
                by_number[number].append(identity)
        pending: dict[tuple[str, ...], _CardTarget] = {}
        for target in targets:
            matches = by_number[target.number]
            if len(matches) != 1 or _CardTarget.from_grid(matches[0]) != target:
                raise ContractSourceError("Номер или реквизиты договора не подтверждены полным журналом")
            pending[matches[0]] = target

        def visit(page: _GridPage) -> Generator[None, None, None]:
            def same_page() -> bool:
                current = full_journal()
                restored = _read_grid(current, CONTRACT_COLUMNS)
                return bool(restored and restored.indices == page.indices and restored.rows == page.rows)

            for identity in page.rows:
                target = pending.get(identity)
                if target is None:
                    continue
                logger.info("Contract pilot %s: opening exact contract row from verified full journal", self.base)
                lease.open_contract_row(grid, prefix, page.indices, identity)
                yield
                card_prefix = yield from self._opened_card(target)
                yield from read_card(target, card_prefix)
                yield from self._await(
                    same_page, "Не восстановлена страница журнала после чтения договора", retry_locator_read=True,
                    card_step="check-list-page",
                )
                del pending[identity]

        observed = yield from self._collect_grid(
            "contracts", _CONTRACT_TITLE, prefix, CONTRACT_COLUMNS, traversal=traversal, visit=visit,
            primary_rows=primary_rows,
        )
        if observed != witness or pending:
            raise ContractSourceError("Полный журнал изменился при чтении карточек без поиска")

    def _card_values(
        self, prefix: str, target: _CardTarget, *, wait_for_fields: bool = False,
    ) -> tuple[str, Locator] | None:
        self._app()
        titles = self._titles()
        if (
            len(titles) != 1 or not re.match(r"^Договор(?:\s|$)", titles[0])
            or titles[0].endswith("*") or self.page.locator(_MODAL).count()
        ):
            raise ContractSourceError("В открытой вкладке базы изменилась карточка договора")

        def value(field: str, *, may_be_missing: bool = False) -> str:
            control = self.page.locator(f'input[id="{prefix}_{field}_i0"]:visible')
            count = control.count()
            if count == 0 and may_be_missing:
                return ""
            if count != 1:
                raise ContractSourceError("Реквизит карточки договора не подтверждён")
            return _clean(control.input_value(timeout=_CLICK_MS))

        if value("Номер") != target.number:
            raise ContractSourceError("Реквизиты карточки и найденной строки договора расходятся")
        driver = value("Водитель", may_be_missing=wait_for_fields)
        status = value("Статус", may_be_missing=wait_for_fields)
        start = value("НачалоДействия", may_be_missing=wait_for_fields)
        if ((driver and driver != target.driver) or (status and status != target.status)
                or (start and _day(start) != target.starts_on)):
            raise ContractSourceError("Реквизиты карточки и найденной строки договора расходятся")
        # A document moment and vehicle are already tied to the exact grid row.
        # These fields can also be present as editable-looking controls on some forms.
        card_date = value("Дата", may_be_missing=True)
        card_vehicle = value("ТС", may_be_missing=True)
        if card_date:
            normalized = _document_date(card_date)
            expected_date = target.document_date if " " in card_date or "T" in card_date else target.document_date[:10]
            observed_date = normalized if len(expected_date) > 10 else normalized[:10]
            if observed_date != expected_date:
                raise ContractSourceError("Дата карточки и найденной строки договора расходится")
        if card_vehicle and normalize_contract_plate(card_vehicle) != target.plate:
            raise ContractSourceError("ТС карточки и найденной строки договора расходится")
        end_field = value("ОкончаниеДействияБезПродления", may_be_missing=True) or value(
            "ОкончаниеДействия", may_be_missing=wait_for_fields,
        )
        if not (driver and status and start and end_field):
            if wait_for_fields:
                return None
            raise ContractSourceError("Реквизит карточки договора не подтверждён")
        end = _day(end_field)
        if not end:
            raise ContractSourceError("В карточке договора отсутствует окончание действия")
        extension = self.page.locator(f'.grid[id="{prefix}_ПродлениеДоговоры"]:visible')
        count = extension.count()
        if count == 0 and wait_for_fields:
            return None
        if count != 1:
            raise ContractSourceError("Таблица продлений карточки договора недоступна")
        return end, extension

    def _extensions(
        self, prefix: str, target: _CardTarget
    ) -> Generator[None, None, tuple[str, list[str]]]:
        grid_id = f"{prefix}_ПродлениеДоговоры"
        type ExtensionPosition = tuple[str, _GridPage, tuple[bool, bool, bool] | None]

        def wait_page(
            message: str, *, previous: _GridPage | None = None,
            expected_end: str | None = None, require_start: bool = False,
            confirm: ExtensionPosition | None = None,
        ) -> Generator[None, None, ExtensionPosition]:
            def read() -> ExtensionPosition | None:
                card = self._card_values(prefix, target, wait_for_fields=confirm is None)
                if card is None:
                    return None
                ends_on, grid = card
                if expected_end is not None and ends_on != expected_end:
                    raise ContractSourceError("Окончание действия менялось при чтении карточки")
                page = _read_grid(grid, _EXTENSION_FIELDS, wait_for_render=True)
                if page is None or bool(page.rows) == page.empty_marker:
                    return None
                if any(not number or not _day(day) for number, day in page.rows):
                    return None
                scrollbars = self._scrollbar(grid_id).count()
                if scrollbars > 1:
                    raise ContractSourceError("Перелистывание таблицы продлений неоднозначно")
                edges = None
                if scrollbars:
                    edges = (
                        self._edge(grid_id, "В начало"),
                        self._edge(grid_id, "Следующая страница"),
                        self._edge(grid_id, "В конец"),
                    )
                if not page.rows and (page.clipped or (edges is not None and not all(edges))):
                    return None
                if require_start and (edges is None or not edges[0]):
                    return None
                if previous is not None and (
                    not page.rows or edges is None or page.rows == previous.rows or page.indices != previous.indices
                ):
                    return None
                return ends_on, page, edges

            last = None
            stable_since = 0.0

            def stable() -> ExtensionPosition | None:
                nonlocal last, stable_since
                # A locator timeout breaks the consecutive observations, just like a blank grid.
                previous_sample, last = last, None
                current = read()
                if current is None:
                    return None
                if confirm is not None:
                    if current != confirm:
                        raise ContractSourceError("Изменились реквизиты или страница таблицы продлений договора")
                    return current
                now = time.monotonic()
                last = current
                if current != previous_sample:
                    stable_since = now
                elif now - stable_since >= _GRID_SETTLE_SECONDS:
                    return current
                return None

            return (yield from self._await(
                stable, message, retry_locator_read=True, card_step="confirm" if confirm else "extensions",
            ))

        ends_on, page, edges = yield from wait_page("Не подтверждено стабильное состояние таблицы продлений договора")
        if edges is not None and not edges[0]:
            self._turn_list(grid_id, "В начало")
            yield
            _, page, edges = yield from wait_page(
                "Не прочитано начало таблицы продлений договора", previous=page,
                expected_end=ends_on, require_start=True,
            )
        collected = list(page.rows)
        advanced = False
        for _ in range(_MAX_PAGES):
            if edges is None:
                if page.clipped:
                    raise ContractSourceError("Не подтверждён конец таблицы продлений договора")
                break
            _, next_disabled, at_end = edges
            if next_disabled != at_end:
                raise ContractSourceError("Не подтверждён конец таблицы продлений договора")
            if at_end:
                break
            before = page
            yield from wait_page("Не подтверждена страница таблицы продлений", confirm=(ends_on, page, edges))
            self._turn_list(grid_id, "Следующая страница")
            yield

            _, page, edges = yield from wait_page(
                "Таблица продлений не прокрутилась", previous=before, expected_end=ends_on,
            )
            if edges is None or edges[0]:
                raise ContractSourceError("Направление перелистывания таблицы продлений не подтверждено")
            overlap = [
                size for size in range(1, min(len(page.rows) - 1, len(before.rows)) + 1)
                if before.rows[-size:] == page.rows[:size]
            ]
            # At the verified end the visible window may shrink without adding rows.
            if (advanced and edges[1] and edges[2] and len(page.rows) < len(before.rows)
                    and page.rows == before.rows[-len(page.rows):]):
                overlap.append(len(page.rows))
            if len(overlap) != 1:
                raise ContractSourceError("Разрыв или неоднозначность между страницами продлений")
            collected.extend(page.rows[overlap[0]:])
            advanced = True
        else:
            raise ContractSourceError("Таблица продлений превысила допустимое число страниц")
        dates = []
        seen_numbers = set()
        for number, day in collected:
            extension = _day(day)
            if not number or number in seen_numbers or not extension:
                raise ContractSourceError("Не подтверждена строка таблицы продлений договора")
            seen_numbers.add(number)
            dates.append(extension)
        # A delayed final field read must not certify dates from an earlier rendering.
        yield
        yield from wait_page("Не подтверждена страница таблицы продлений", confirm=(ends_on, page, edges))
        return ends_on, dates

    def collect_cards(
        self, rows: Iterable[dict], *, journal: BrowserContractExport | None = None,
    ) -> Generator[None, None, list[dict]]:
        cards: dict[_CardTarget, dict] = {}
        targets = tuple(dict.fromkeys(_CardTarget.from_evidence(row, self.base) for row in rows))
        if targets:
            yield from self._recover_own_ui()
            grid = self._list(_CONTRACT_TITLE)
            self._assert_filters("contracts", _form_prefix(grid))
        if any(not target.plate for target in targets):
            raise ContractSourceError("Госномер строки договора не подтверждён")

        def read_card(target: _CardTarget, prefix: str) -> Generator[None, None, None]:
            ends_on, dates = yield from self._extensions(prefix, target)
            if target.ends_on not in (ends_on, max([ends_on, *dates])):
                raise ContractSourceError("Окончание действия в карточке и журнале расходится")
            yield from self._finish_card(prefix)
            cards[target] = {
                "base": self.base, "captured_at": datetime.now(timezone.utc).isoformat(),
                "form": "Договор", "extension_column": _EXTENSION_FIELDS[1],
                "extension_table_complete": True, "extension_dates": dates,
                "number": target.number, "document_date": target.document_date,
                "plate": target.plate, "driver": target.driver, "status": target.status,
                "starts_on": target.starts_on, "ends_on": ends_on,
            }
            if len(cards) == 1 or len(cards) % 25 == 0 or len(cards) == len(targets):
                logger.info("Contract pilot %s: %d of %d cards verified", self.base, len(cards), len(targets))

        for i, target in enumerate(targets):
            try:
                prefix = yield from self._open_card(target)
            except _SearchUnapplied:
                if journal is None or self._lease is None:
                    raise
                yield from self._collect_unfiltered_cards(targets[i:], journal, read_card)
                break
            yield from read_card(target, prefix)
        if cards:
            yield from self._reset_own_search(require_other_row=len(cards) > 1)
        return [cards[target] for target in targets]

    def _reset_own_search(self, *, require_other_row: bool = False) -> Generator[None, None, None]:
        def read_search() -> tuple[str, str]:
            prefix = _form_prefix(self._list(_CONTRACT_TITLE))
            return prefix, _clean(self._search(prefix).input_value(timeout=_CLICK_MS))

        own_search = self._own.search
        prefix, previous = yield from self._await(
            read_search, "Не удалось проверить поиск в журнале договоров", retry_locator_read=True,
        )
        if previous:
            if own_search != (prefix, previous):
                raise ContractSourceError("В журнале договоров открыт сторонний поиск")
            yield from self._submit_contract_search(prefix, previous, "")

        def reset_confirmed() -> bool:
            if not self._list_ready(_CONTRACT_TITLE):
                return False
            grid = self._list(_CONTRACT_TITLE)
            if _form_prefix(grid) != prefix:
                raise ContractSourceError("Журнал договоров сменился при сбросе поиска")
            value = _clean(self._search(prefix).input_value(timeout=_CLICK_MS))
            if value and own_search != (prefix, value):
                raise ContractSourceError("В журнале договоров открыт сторонний поиск")
            if not self._filters_match("contracts", prefix):
                return False
            if own_search is None:
                return True
            # The input may be empty while 1C still shows the previous one-row result.
            page = _read_grid(grid, CONTRACT_COLUMNS, search=own_search[1])
            if not page or page.search_marked or not (page.rows or page.empty_marker):
                return False
            if not (require_other_row or self._own.search_needs_other_row):
                return True
            if not page.rows:
                return False
            if len(page.rows) > 1 or page.rows[0][0] != own_search[1]:
                return True
            grid_id = f"{prefix}_Список"
            return self._scrollbar(grid_id).count() == 1 and (
                not self._edge(grid_id, "В начало") or not self._edge(grid_id, "Следующая страница")
            )

        yield from self._await(
            reset_confirmed, "Собственный поиск в журнале договоров не очистился", retry_locator_read=True,
        )
        self._own.search = None
        self._own.search_needs_other_row = False


_EXPORT_KINDS = {
    "Автомобили": "fleet", "Номенклатура": "nomenclature",
    "Заказ-наряд": "orders", "Заказ-наряды": "orders_plural",
}


def export_native_text(
    page: Page, *, base: str, title: str, prefix: str, check_source: Callable[[], None],
    validate: Callable[[str], _T], cancelled, native_format: _NativeExportFormat | None = None,
    native_caption: _NativeExportCaption | None = None,
    selected_columns: tuple[str, ...] = (), column_headers: tuple[str, ...] = (),
    validate_excel: Callable[[bytes], _T] | None = None,
) -> _T:
    """Read a verified list, optionally preferring a native workbook for a supported directory."""
    from .one_c_list import _check_cancelled

    _check_cancelled(cancelled)
    kind = _EXPORT_KINDS.get(title)
    if not kind or not re.fullmatch(r"form\d+", prefix):
        raise ContractSourceError("Исходный список штатной выгрузки 1С не подтверждён")
    if kind == "nomenclature" and base != "Alpha":
        raise ContractSourceError("Выгрузка номенклатуры доступна только в Alpha")
    directory = kind in ("fleet", "nomenclature")
    if validate_excel is not None and not directory:
        raise ContractSourceError("Проверка Excel доступна только для справочника автомобилей")
    if (directory and (selected_columns or column_headers)) or (
        not directory and (not column_headers or len(selected_columns) != 7)
    ):
        raise ContractSourceError("Не подтверждён набор колонок штатной выгрузки 1С.")
    check_source()
    url = f"https://{_HOST}/{base}/ru/"
    lease = preserve_contract_form(
        page, base=base, url=url, native_format=native_format, native_caption=native_caption,
        export_origin=(title, prefix),
    )
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="one-c-native-text")
    try:
        source = _ContractPage(page, base, url)

        def recheck() -> Generator[None, None, None]:
            # Let the shared lease observe the return from the field picker first.
            yield
            check_source()

        def download_excel(target: Locator) -> Generator[None, None, _T]:
            assert validate_excel is not None
            return source._download_directory_excel(
                target, kind, validate=lambda data: pool.submit(validate_excel, data), recheck=recheck,
            )

        with closing(source._export(
            kind, title, prefix,
            validate=lambda text, _: pool.submit(validate, text),
            check_source=check_source, export_origin=True,
            download_excel=download_excel if validate_excel is not None else None,
            selected_columns=selected_columns, column_headers=column_headers,
        )) as steps:
            while True:
                _check_cancelled(cancelled)
                lease.before_step()
                try:
                    next(steps)
                except StopIteration as finished:
                    lease.after_step()
                    result = finished.value
                    break
                lease.after_step()
                page.wait_for_timeout(60)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        try:
            lease.restore()
            lease.verify_origin()
        except Exception:
            raise NativeExportRestoreError("Не подтверждён возврат к исходной форме 1С после вывода списка.") from None
    _check_cancelled(cancelled)
    check_source()
    return result


def collect_contract_lists(
    page: Page, *, base: str, url: str, diagnostic_grid: bool = False, with_drivers: bool = False,
) -> Generator[None, None, BrowserContractLists]:
    """Capture a direct pair and optionally the driver directory in the same attempt."""
    try:
        return (yield from _ContractPage(page, base, url).collect_lists(
            diagnostic_grid=diagnostic_grid, with_drivers=with_drivers,
        ))
    except ContractSourceError:
        raise
    except Exception as error:
        if base in BASES:
            logger.info("Contract pilot %s: list operation failed (%s)", base, _browser_callsite(error))
        raise ContractSourceError("Сбор списков договора остановился в рабочей форме 1С") from None


def collect_contract_cards(
    page: Page, *, base: str, url: str, rows: Iterable[dict], journal: BrowserContractExport | None = None,
) -> Generator[None, None, list[dict]]:
    """Read the specific cards whose extension tables are needed for reconciliation."""
    try:
        return (yield from _ContractPage(page, base, url).collect_cards(rows, journal=journal))
    except ContractSourceError:
        raise
    except Exception as error:
        if base in BASES:
            logger.info("Contract pilot %s: card operation failed (%s)", base, _browser_callsite(error))
        raise ContractSourceError("Чтение карточки договора остановилось в рабочей форме 1С") from None
