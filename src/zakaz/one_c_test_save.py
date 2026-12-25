"""Record a verified new order with the standalone native 1C Save command."""

from __future__ import annotations

import logging
import re
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

from zakaz.one_c_fill import FillPlan
from zakaz.one_c_fill_evidence import (
    SaveControl,
    SavedReadback,
    SaveEvidence,
    is_completed_status,
    observed_mileage,
)
from zakaz.one_c_fill_form import (
    _SUPPLIER_EMPTY_REFERENCES,
    AdditionalWindow,
    FillResult,
    _additional_window,
    _fill_fields,
    _header_checks,
    _NewForm,
    _read_order_status,
    _read_vehicle,
    _supplier_financial_values,
    _supplier_references_empty,
)
from zakaz.one_c_fill_maintenance import (
    MAINTENANCE_MARKS,
    MAINTENANCE_MARKS_MATCH,
    maintenance_marks_match,
)
from zakaz.one_c_fill_rows import _open_named_grid
from zakaz.one_c_save_rows import SEALED_GRID, capture_grid, release_grids, same_rows
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError, SaveRegisterError

logger = logging.getLogger(__name__)

_READBACK_SECONDS = 8
_UNCERTAIN = "После команды «Записать» результат записи не подтверждён. Сверьте документ в 1С."
_DATE_WITH_SECONDS = r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}:[0-9]{2}:[0-9]{2}"
_EXACT_FORM_DATE = re.compile(_DATE_WITH_SECONDS)
_MILEAGE_AMOUNT = r"(?:[0-9]{1,10}|[0-9]{1,3}(?: [0-9]{3}){1,3})"
_NATIVE_MILEAGE_REFUSAL = re.compile(
    rf"Пробег ({_MILEAGE_AMOUNT}) км\. на дату ({_DATE_WITH_SECONDS})"
    rf" не может (?:быть )?меньше предыдущего пробега ({_MILEAGE_AMOUNT}) км\. с датой от ({_DATE_WITH_SECONDS})\.?"
)

_HELD_FORM_ISSUE = "held_mileage_form_unconfirmed"
_HELD_FORM_PENDING = "Не удалось подтвердить прежнюю форму 1С. Новый заказ не создавался."
_HELD_FORM = r"""({tabId, pageId, prefix, token, early}) => {
    const key = Symbol.for('zakaz.heldMileageForm');
    const tab = document.getElementById(tabId), page = document.getElementById(pageId);
    const root = document.getElementById(prefix + '_container');
    const title = document.getElementById('VW_' + pageId + 'headerTopLine_title');
    const mileage = document.getElementById(prefix + '_Пробег_i0');
    const dateField = document.getElementById(prefix + '_Дата_i0'), dateValue = dateField?.value;
    const clean = text => (text || '').replace(/\s+/g,' ').trim();
    const creation = 'Заказ-наряд (создание)';
    const draft = text => [creation, creation + ' *'].includes(clean(text).replace(/\s*\*$/, ' *'));
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const numberId = prefix + '_Номер_i0';
    const isNumber = node => node?.id === numberId || node?.matches?.('.openedItemNumber');
    const numeric = value => Boolean(clean(value).replace(/^0+$/, ''));
    const fieldState = (omitMileage = false) => [...root.querySelectorAll('input:not([type="hidden"]),textarea,select')]
        .map(el => [el, omitMileage && el === mileage ? null : el.value, el.checked]);
    const gridState = () => [...root.querySelectorAll('.grid[id^="' + prefix + '_"]')]
        .map(grid => [grid, [...grid.querySelectorAll('.gridBody .gridBoxText')].map(e => clean(e.textContent)).join('\u0000')]);
    const same = (left, right) => left.length === right.length &&
        left.every((row, i) => row.every((value, j) => value === right[i][j]));
    const selected = () => [...document.querySelectorAll('#openedCell_cont .openedItem.select')].filter(visible);
    const valid = () => {
        if (invalid || !visible(tab) || !visible(page) || !visible(title) || !visible(mileage) ||
            document.getElementById(tabId) !== tab || document.getElementById(pageId) !== page ||
            document.getElementById(prefix + '_container') !== root || selected().length !== 1 || selected()[0] !== tab ||
            !page.contains(root) || !page.contains(title) || !root.contains(mileage) ||
            !page.contains(dateField) || dateField.value !== dateValue ||
            !draft(tab.title) || !draft(title.title) || (clean(title.innerText) && !draft(title.innerText)) ||
            visible(document.getElementById('modalSurface'))) return false;
        const captions = [...tab.querySelectorAll(':scope > .openedItemTitle')].filter(visible);
        const numbers = [...page.querySelectorAll('[id="' + numberId + '"]')];
        return captions.length <= 1 && (!captions.length || draft(captions[0].innerText)) &&
            numbers.length <= 1 && numbers.every(el => !numeric(el.value)) &&
            [...tab.querySelectorAll(':scope > .openedItemNumber')].every(el => !clean(el.textContent));
    };
    let invalid = false, begun = false;
    if (!valid()) return false;
    const fields = fieldState(), stableFields = fieldState(true), grids = gridState();
    const containingNumber = node => node?.closest?.('[id="' + numberId + '"],.openedItemNumber');
    const hasNumber = el => isNumber(el) && numeric(el.value ?? el.textContent);
    const inspect = records => {
        for (const record of records) {
            const node = record.target.nodeType === 1 ? record.target : record.target.parentElement;
            if ((node === tab || node === title) && record.attributeName === 'title' && !draft(record.oldValue)) invalid = true;
            if (containingNumber(node) && (numeric(record.oldValue) || hasNumber(containingNumber(node)) ||
                [...record.addedNodes, ...record.removedNodes].some(n => numeric(n.textContent)))) invalid = true;
            if ([...record.addedNodes, ...record.removedNodes].some(n => n.nodeType === 1 &&
                (hasNumber(n) || [...n.querySelectorAll('[id="' + numberId + '"],.openedItemNumber')].some(hasNumber))))
                invalid = true;
        }
    };
    const observer = new MutationObserver(inspect);
    const changes = {childList:true, characterData:true, characterDataOldValue:true, subtree:true,
        attributes:true, attributeFilter:['title','value'], attributeOldValue:true};
    observer.observe(tab, changes);
    observer.observe(page, changes);
    const guard = event => {
        if (!event.isTrusted) return;
        if (!begun || (!early && ['beforeinput','input','change','paste','drop'].includes(event.type) &&
            event.target !== mileage)) invalid = true;
    };
    const listeners = new AbortController();
    for (const name of ['beforeinput','input','change','keydown','pointerdown','paste','drop'])
        page.addEventListener(name, guard, {capture:true, signal:listeners.signal});
    const old = tab[key];
    old?.drop(old.token, false);
    const drain = () => inspect(observer.takeRecords());
    const seal = {
        token,
        begin(wanted) {
            drain();
            if (wanted !== token || begun || !valid() || !same(fields, fieldState()) || !same(grids, gridState()))
                return false;
            begun = true;
            return true;
        },
        active(wanted, field = null) {
            drain();
            return wanted === token && begun && (!field || field === mileage) && valid() &&
                (early || (same(stableFields, fieldState(true)) && same(grids, gridState())));
        },
        drop(wanted, releaseRows) {
            if (wanted !== token) return;
            observer.disconnect();
            listeners.abort();
            if (releaseRows) {
                const tableKey = Symbol.for('zakaz.verifiedOrderTables');
                for (const seal of page[tableKey]?.values() || []) seal.control.abort();
                delete page[tableKey];
            }
            delete tab[key];
            if (page[key] === seal) delete page[key];
        }
    };
    tab[key] = page[key] = seal;
    return true;
}"""

# Only the native message grid belonging to this editor can prove refusal.
# The same warning is also displayed in a floating balloon outside the editor.
_WATCH_MILEAGE_REFUSAL = r"""({page, root, tab, title, prefix, mileageId, values, clean}) => {
    const creation = 'Заказ-наряд (создание)';
    const dirty = creation + ' *';
    const caption = value => clean(value).replace(/\s*\*$/, ' *');
    const isCreation = value => [creation, dirty].includes(caption(value));
    const pageId = page.id, tabId = tab.id;
    const titleId = 'VW_' + pageId + 'headerTopLine_title';
    const mileage = document.getElementById(mileageId);
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const owned = (selector, node) => {
        const nodes = [...document.querySelectorAll(selector)].filter(visible);
        return nodes.length === 1 && nodes[0] === node;
    };
    const tabCaption = () => {
        const captions = [...tab.querySelectorAll(':scope > .openedItemTitle.dots')].filter(visible);
        return captions.length === 1 ? caption(captions[0].innerText) : '';
    };
    const unnumbered = () => {
        const fields = [...page.querySelectorAll('[id="' + prefix + '_Номер_i0"]')];
        return fields.length <= 1 && fields.every(el => /^(?:0+)?$/.test(clean(el.value)))
            && [...tab.querySelectorAll(':scope > .openedItemNumber')].every(el => !clean(el.textContent));
    };
    const sameField = ([id, field, value]) => {
        if (id === mileageId) return true;
        if (value !== null) return page.contains(field) && owned('[id="' + id + '"]', field) && field.value === value;
        const fields = [...page.querySelectorAll('[id="' + id + '"]')];
        return fields.length <= 1 && fields.every(el => !clean(el.value));
    };
    const sameDraft = () =>
        tab.id === tabId && owned('#openedCell_cont .openedItem.dots.select', tab) && isCreation(tab.title)
        && isCreation(tabCaption()) && title?.id === titleId && owned('.toplineBoxTitle', title)
        && isCreation(title.title) && (!clean(title.innerText) || caption(title.innerText) === caption(title.title))
        && owned('[id="' + pageId + '"]', page) && root.id === prefix + '_container' && page.contains(root)
        && page.contains(title) && root.contains(mileage) && owned('[id="' + mileageId + '"]', mileage)
        && !visible(document.getElementById('modalSurface')) && unnumbered() && values.every(sameField);
    if (!sameDraft()) return null;

    const gridSelector = '[id="VW_' + pageId + 'messageCell"].messages ' +
        '[id="VW_' + pageId + 'messageDiv"].gridHL .gridBody';
    const messageGrids = () => [...page.querySelectorAll(gridSelector)]
        .filter(grid => grid.closest('[id^="page"]') === page);
    const rows = grid => [...grid.querySelectorAll(':scope > .gridLine[id^="msg"]')];
    const labels = row => [...row.querySelectorAll('.gridBox .gridBoxText')];
    const presentations = el => [clean(el.textContent), clean(el.innerText)];
    // Include hidden messages in the baseline: revealing a stale row proves nothing.
    const before = new Set(messageGrids().flatMap(rows).flatMap(labels).flatMap(presentations));
    let invalidated = false;
    const hasForeignHeading = changes => changes.some(change => !isCreation(change.oldValue));
    const hadNumberedHeading = new MutationObserver(changes => {
        invalidated ||= hasForeignHeading(changes);
    });
    for (const node of [tab, title])
        hadNumberedHeading.observe(node, {attributes:true, attributeFilter:['title'], attributeOldValue:true});
    return {
        stop: () => hadNumberedHeading.disconnect(),
        read: () => {
            invalidated ||= hasForeignHeading(hadNumberedHeading.takeRecords()) || !sameDraft();
            if (invalidated || caption(title.title) !== dirty || tabCaption() !== dirty
                || !root.contains(mileage.closest('.inputsBox.markIncomplete'))) return null;
            const grids = messageGrids().filter(visible);
            if (grids.length !== 1) return null;
            const shown = rows(grids[0]).filter(visible);
            if (shown.length !== 1) return null;
            const text = labels(shown[0]).filter(visible);
            if (text.length !== 1) return null;
            const [plain, message] = presentations(text[0]);
            return message && !before.has(plain) && !before.has(message) ? [message, mileage.value] : null;
        }
    };
}"""


class SaveClickNotSent(FillResult):
    """The browser returned before calling the native click, even if a permit was granted."""


class SaveMileageRejected(FillResult):
    """The native editor explicitly refused this Save; the same new order remains unsaved."""


class SaveUnconfirmed(OneCReadError):
    """The native command may have run; retain observations even if confirmation failed."""

    def __init__(self, detail: str, evidence: SaveEvidence, saved_number: str | None = None):
        super().__init__(detail)
        self.evidence = evidence
        self.saved_number = saved_number

    @property
    def receipt_detail(self) -> str:
        # Stage-specific browser diagnostics are durable evidence, not receipt copy.
        return _UNCERTAIN if self.evidence.failure_stage and self.evidence.issue != _HELD_FORM_ISSUE else str(self)


@dataclass(frozen=True)
class _HeldMileageForm:
    token: str
    form: _NewForm
    plan: FillPlan
    result: FillResult
    proofs: tuple[dict, ...]
    baseline: frozenset[str] | None
    early: bool


def _lost_mileage_form(evidence):
    return SaveUnconfirmed(_HELD_FORM_PENDING, replace(
        evidence, issue=_HELD_FORM_ISSUE, failure_stage="held_form_resume", mileage_rejected=False,
    ))


def _held_action(held, action, *, release_rows=False):
    return held.form.frame.evaluate("""([id, pageId, token, action, releaseRows]) => {
        const key = Symbol.for('zakaz.heldMileageForm');
        const seal = document.getElementById(id)?.[key] ?? document.getElementById(pageId)?.[key];
        return (action === 'drop' ? seal?.drop(token, releaseRows) : seal?.[action](token)) ?? false;
    }""", [held.form.tab_id, held.form.page_id, held.token, action, release_rows])


def drop_held_mileage_form(browser, token: str) -> None:
    """Release our matching seal without closing, editing or selecting the 1C form."""
    held = getattr(browser, "_held_mileage_form", None)
    if held is None or held.token != token:
        return
    browser._held_mileage_form = None
    with suppress(Exception):
        _held_action(held, "drop", release_rows=True)


def held_mileage_form_open(browser) -> bool:
    """Protect a waiting editor without selecting, opening or closing anything."""
    held = getattr(browser, "_held_mileage_form", None)
    if held is None:
        return False
    try:
        form = held.form
        if not (form.page.is_closed() or form.frame.is_detached()
                or not form.frame.locator(f'[id="{form.tab_id}"]').count()):
            return True
    except Exception:
        return True
    drop_held_mileage_form(browser, held.token)
    return False


def _hold_mileage_form(browser, form, plan, result, proofs, baseline, *, early=False):
    token = uuid4().hex
    evidence = result.save_evidence
    try:
        form.check()
        field = form.field("Дата")
        shown = field.input_value(timeout=1000) if field.count() == 1 and field.is_visible() else None
        exact_date = None
        if _EXACT_FORM_DATE.fullmatch(shown or ""):
            if datetime.strptime(shown, "%d.%m.%Y %H:%M:%S").date() == plan.header.date:
                exact_date = shown
        if (_EXACT_FORM_DATE.fullmatch(evidence.before_click_document_date or "")
                and evidence.before_click_document_date != exact_date):
            raise OneCReadError(_HELD_FORM_PENDING)
        if (form.vehicle_selection is None or _read_vehicle(form) != form.vehicle_selection
                or (not early and not same_rows(form, proofs))
                or not form.frame.evaluate(_HELD_FORM, dict(tabId=form.tab_id, pageId=form.page_id,
                                                          prefix=form.prefix, token=token, early=early))):
            raise OneCReadError(_HELD_FORM_PENDING)
    except Exception as exc:
        raise _lost_mileage_form(evidence) from exc
    result = replace(result, save_evidence=replace(evidence, held_form_token=token, before_click_document_date=exact_date))
    browser._held_mileage_form = _HeldMileageForm(token, form, plan, result, tuple(proofs), baseline, early)
    return result


def _early_mileage_refusal(form, result, proofs):
    return (not proofs and form.rejected_mileage is not None and result.save_evidence is not None
            and result.save_evidence.failure_stage == "заполнение пробега"
            and result.pending == ("1С не приняла введённый пробег.",))


def _filled_mileage_refusal(result, proofs):
    return (len(proofs) == 3 and result.save_evidence is not None and result.save_evidence.mileage_rejected
            and result.pending == ("Пробег — значение изменилось при перечитывании формы",))


def _set_held_mileage(held, mileage):
    form = held.form
    field = form.field("Пробег").element_handle(timeout=1000)
    try:
        def verify():
            form.check()
            if not field.evaluate("""(el, [tab, token]) => document.getElementById(tab)
                ?.[Symbol.for('zakaz.heldMileageForm')]?.active(token, el)""", [form.tab_id, held.token]):
                raise OneCReadError(_HELD_FORM_PENDING)

        verify()
        if not field.is_editable():
            raise OneCReadError(_HELD_FORM_PENDING)
        field.press("ControlOrMeta+a", timeout=1000)
        verify()
        field.press("Backspace", timeout=1000)
        verify()
        cleared = field.input_value()
        field.press("Home" if "," in cleared or "." in cleared else "End", timeout=1000)
        field.type(str(mileage), timeout=1000)
        verify()
        entered = observed_mileage(field.input_value()) == mileage
        field.press("Tab", timeout=1000)
        verify()
        observed = field.input_value()
        if entered:
            form.observe_mileage_replacement(form.field("Пробег"), observed, mileage)
        return entered and observed_mileage(observed) == mileage
    finally:
        with suppress(Exception):
            field.dispose()


def _resume_mileage_form(browser, plan, control, cancelled, close_when_finished):
    previous = control.prior_evidence
    held = getattr(browser, "_held_mileage_form", None)
    if not control.retain_mileage_form or held is None or held.token != previous.held_form_token:
        raise _lost_mileage_form(previous)

    browser._held_mileage_form = None
    form = held.form
    form.cancelled = cancelled
    mileage = plan.header.mileage
    expected_plan = replace(held.plan, header=replace(held.plan.header, mileage=mileage))
    if expected_plan.supplier_pdf and plan.pdf_mileage_adjustment is None:
        # A manual reply supersedes the PDF's mileage provenance, not any 1C field besides mileage.
        expected_plan = replace(expected_plan, pdf_mileage_adjustment=None)
    try:
        if (cancelled.is_set() or not mileage or mileage <= 0 or expected_plan != plan or
                not _held_action(held, "begin")):
            raise _lost_mileage_form(previous)
        form.check()
        if _read_vehicle(form) != form.vehicle_selection:
            raise _lost_mileage_form(previous)
        form.rejected_mileage = None
        proofs = list(held.proofs)
        evidence = SaveEvidence(mileage, status_after_selection=form.status_after_selection,
                                status_after_fill=form.status_after_fill, closed_order_number=form.closed_order_number,
                                closed_order_verified_only=form.closed_order_verified_only)
        if held.early:
            result = _fill_fields(form, plan, row_proofs=proofs, resume_filled=held.result.filled)
            result = replace(result, save_evidence=replace(
                result.save_evidence or evidence, closed_order_number=form.closed_order_number,
                closed_order_verified_only=form.closed_order_verified_only,
            ))
            if _early_mileage_refusal(form, result, proofs):
                return _hold_mileage_form(browser, form, plan, result, proofs, held.baseline, early=True)
            if _filled_mileage_refusal(result, proofs):
                return _hold_mileage_form(browser, form, plan, result, proofs, held.baseline)
            if result.pending:
                raise _lost_mileage_form(previous)
        else:
            if not _verified_header(form, held.plan, exclude_mileage=True) or not same_rows(form, proofs):
                raise _lost_mileage_form(previous)
            if not _set_held_mileage(held, mileage):
                if form.rejected_mileage is not None:
                    result = FillResult(held.result.filled, held.result.pending, save_evidence=replace(
                        evidence, mileage_rejected=True, one_c_mileage=form.rejected_mileage,
                    ))
                    return _hold_mileage_form(browser, form, plan, result, proofs, held.baseline)
                raise _lost_mileage_form(previous)
            result = FillResult((*held.result.filled, "Пробег"), (), save_evidence=evidence)
        result = _save_filled_form(browser, form, plan, result, control, proofs, close_when_finished,
                                   held.baseline, held_token=held.token)
        if result.pending and not result.saved_number and not (
            result.save_evidence and result.save_evidence.held_form_token
        ):
            raise _lost_mileage_form(previous)
        return result
    except SaveUnconfirmed:
        raise
    except Exception as exc:
        raise _lost_mileage_form(previous) from exc
    finally:
        with suppress(Exception):
            _held_action(held, "drop", release_rows=True)


def _expected_record_maintenance(plan: FillPlan) -> bool | None:
    if plan.supplier_pdf and plan.target_base == "Alpha":
        return plan.header.maintenance
    return None


def _verified_header(form, plan, *, exclude_mileage=False, exclude_status=False, check_total=True,
                     observe_mileage_replacement=False):
    vehicle = form.vehicle_selection
    if vehicle is None or vehicle.presentation[0] != plan.header.plate:
        return None
    expected_maintenance = _expected_record_maintenance(plan)
    if expected_maintenance is not None and not maintenance_marks_match(form.frame, form.prefix, expected_maintenance):
        return None
    values = {}
    if plan.supplier_pdf:
        if not _supplier_references_empty(form):
            return None
        values.update({f"{form.prefix}_{suffix}_i0": None for suffix in _SUPPLIER_EMPTY_REFERENCES})
        if check_total:
            values.update(_supplier_financial_values(form))
    for _label, suffix, matches in _header_checks(plan.header, vehicle):
        if exclude_mileage and suffix == "Пробег":
            continue
        if exclude_status and suffix == "СтатусЗаявки":
            continue
        field = form.field(suffix)
        if field.count() != 1:
            return None
        value = field.input_value(timeout=1000)
        if not matches(value) and not (
            observe_mileage_replacement and suffix == "Пробег"
            and (mileage := observed_mileage(value)) and mileage != plan.header.mileage
        ):
            return None
        values[f"{form.prefix}_{suffix}_i0"] = value
    if check_total:
        total = form.total_presentation()
        if total is None or total[2] != plan.payable_total:
            return None
        values[total[0]] = total[1]
    return values


def _save_command(form):
    scope = form.frame.locator(f'[id="{form.page_id}"]:visible')
    command = scope.locator(f'[id="{form.prefix}_ФормаЗаписать"]:visible')
    if (command.count() == 1 and command.is_enabled()
            and command.inner_text(timeout=1000).strip() == "Записать"
            and not command.locator('[aria-disabled="true"], [disabled]').count()):
        return command.element_handle(timeout=1000)
    return None


def _unchanged_command(command, form, expected, proofs, *, existing_heading=None, planned_mileage=None,
                       held_token=None, expected_maintenance: bool | None = None) -> bool | str:
    """Seal the native click or return the isolated mileage readback without sealing it."""
    mileage_id = f"{form.prefix}_Пробег_i0" if planned_mileage is not None else None
    mileage_matches_plan = mileage_id is None or observed_mileage(expected[mileage_id]) == planned_mileage
    return command.evaluate("""(el, [tabId, pageId, prefix, expected, proofs, heading,
                                    mileageId, matchesPlan, held, marks, expectedMaintenance]) => {
        const sameGrid = """ + SEALED_GRID + """;
        const maintenanceMatches = """ + MAINTENANCE_MARKS_MATCH + """;
        const watchMileageRefusal = """ + _WATCH_MILEAGE_REFUSAL + """;
        const page = document.getElementById(pageId), root = document.getElementById(prefix + '_container');
        if (!page || !root) return false;
        const tab = document.getElementById(tabId);
        const values = Object.entries(expected).map(([id, value]) => [id, document.getElementById(id), value]);
        const visible = node => {
            if (!node || getComputedStyle(node).visibility !== 'visible') return false;
            const rect = node.getBoundingClientRect();
            return rect.width > 0 && rect.height > 0;
        };
        const titles = () => [...page.querySelectorAll('.toplineBoxTitle')].filter(visible);
        const title = titles()[0];
        const clean = text => (text || '').replace(/\\s+/g,' ').trim();
        const sameHeading = (value, expected) => [expected, expected + ' *'].includes(clean(value).replace(/\\s*\\*$/, ' *'));
        const valid = (skipMileage = false) => el.isConnected && page.contains(el) && page.contains(root) && page.contains(title)
            && el.id === prefix + '_ФормаЗаписать' && el.innerText.trim() === 'Записать'
            && !el.closest('.disabled, [disabled], [aria-disabled="true"]')
            && tab?.matches('.openedItem.select')
            && sameHeading(tab.title, heading || 'Заказ-наряд (создание)')
            && (!held || tab[Symbol.for('zakaz.heldMileageForm')]?.active(held))
            && [...document.querySelectorAll('#openedCell_cont .openedItem.select')].filter(visible).length === 1
            && sameHeading(title.title, heading || 'Заказ-наряд (создание)')
            && visible(tab) && visible(title) && titles().length === 1 && !visible(document.getElementById('modalSurface'))
            && values.every(([id,field,value]) => {
                if (skipMileage && id === mileageId) return true;
                if (value !== null) return page.contains(field) && field.value === value;
                const inputs = page.querySelectorAll('[id="' + id + '"]');
                return inputs.length === 0 || (inputs.length === 1 && inputs[0].value?.trim() === '');
            })
            && (expectedMaintenance === null || maintenanceMatches([prefix, marks, expectedMaintenance]))
            && proofs.every(grid => sameGrid(page, prefix, grid));
        // A mileage-only change can be reported, but must never arm the command.
        const mileage = values.find(([id]) => id === mileageId);
        if (mileage && (!matchesPlan || mileage[1]?.value !== mileage[2])) {
            const uniqueVisible = (id, node) => page.contains(node) && visible(node)
                && [...page.querySelectorAll('[id="' + id + '"]')].filter(visible).length === 1;
            const field = mileage[1];
            if (field === document.activeElement || !uniqueVisible(el.id, el) || !valid(true)
                || !values.every(([id, node, value]) => value === null || uniqueVisible(id, node))) return false;
            return field.value;
        }
        if (!valid()) return false;
        // Swallow only a stale event targeting this command, before the native handler runs.
        let armed = false;
        const receipt = {state:'waiting', arm:() => {
            if (!valid() || receipt.state !== 'waiting') return false;
            armed = true;
            return true;
        }};
        const guard = ev => {
            if (!el.contains(ev.target)) return;
            if (armed && ev.isTrusted && receipt.state === 'waiting' && valid()) {
                receipt.state = 'accepted';
                if (!heading && mileageId) {
                    // This is the last sample before the native command handles the trusted event.
                    // A diagnostics failure must not change the delivery of an approved click.
                    try {
                        receipt.mileageRefusal = watchMileageRefusal({page, root, tab, title, prefix, mileageId,
                            values, clean});
                    } catch {}
                }
                return;
            }
            if (receipt.state === 'waiting') receipt.state = 'blocked';
            ev.preventDefault();
            ev.stopImmediatePropagation();
        };
        window.addEventListener('click', guard, true);
        el[Symbol.for('zakaz.saveReceipt')] = receipt;
        el[Symbol.for('zakaz.saveClickCleanup')] = () => {
            window.removeEventListener('click', guard, true);
            receipt.mileageRefusal?.stop();
            delete el[Symbol.for('zakaz.saveReceipt')];
            delete el[Symbol.for('zakaz.saveClickCleanup')];
        };
        return true;
    }""", [form.tab_id, form.page_id, form.prefix, expected, proofs, existing_heading, mileage_id, mileage_matches_plan,
            held_token, MAINTENANCE_MARKS, expected_maintenance])


def _saved_creation_heading(form, *, confirmed_number=None):
    # Alpha keeps the original tab tooltip after Save. Its displayed caption
    # and the title of the active document change together to the assigned number.
    caption = form.frame.evaluate("""([tabId, pageId, prefix, confirmed]) => {
        const visible = el => el?.getBoundingClientRect().width > 0 &&
            el.getBoundingClientRect().height > 0 && getComputedStyle(el).visibility === 'visible';
        const get = (root, selector) => [...root.querySelectorAll(selector)].filter(visible);
        const clean = text => (text || '').replace(/\\s+/g, ' ').trim();
        const page = document.getElementById(pageId), tab = document.getElementById(tabId);
        const tabs = get(document, '#openedCell_cont .openedItem.dots.select');
        const titles = get(document, '.toplineBoxTitle');
        if (!visible(page) || !page.contains(document.getElementById(prefix + '_container')) ||
            tabs.length !== 1 || tabs[0] !== tab || tab.title !== 'Заказ-наряд (создание)' ||
            titles.length !== 1 || !page.contains(titles[0]) || titles[0].id !== 'VW_' + pageId + 'headerTopLine_title')
            return null;
        const title = titles[0], shown = clean(title.title);
        const captions = get(tab, ':scope > .openedItemTitle.dots');
        const badges = [...tab.querySelectorAll(':scope > .openedItemNumber.dots')];
        if (captions.length !== 1 || badges.length !== 1 || clean(badges[0].textContent) ||
            clean(captions[0].innerText) !== shown || clean(tab.innerText) !== shown ||
            (clean(title.innerText) && clean(title.innerText) !== shown)) return null;
        if (confirmed && shown.match(/^Заказ-наряд\\s+№?\\s*([^ ]+)\\s+от\\s+/)?.[1] === confirmed) {
            const caption = captions[0], tabText = clean(tab.textContent);
            const dirty = () => { unchanged = false; };
            let unchanged = true;
            // Switching documents uses the tab bar outside this page. Any
            // subsequent interaction inside the verified order invalidates the receipt.
            for (const event of ['beforeinput','input','change','keydown','pointerdown','click'])
                page.addEventListener(event, dirty, {capture:true, once:true});
            tab[Symbol.for('zakaz.verifiedSavedTab')] = () => {
                const mounted = document.getElementById(pageId);
                return unchanged && tab.id === tabId && tab.title === 'Заказ-наряд (создание)' &&
                    tab.contains(caption) && clean(caption.textContent) === shown && clean(tab.textContent) === tabText &&
                    clean(title.title) === shown && page.contains(title) &&
                    (mounted === page || (!mounted && !tab.classList.contains('select')));
            };
        }
        return shown;
    }""", [form.tab_id, form.page_id, form.prefix, confirmed_number])
    match = re.fullmatch(r"Заказ-наряд\s+№?\s*([0-9A-Za-zА-Яа-яЁё/-]{1,40})\s+от\s+"
                         r"(\d{2}\.\d{2}\.\d{4}(?: \d{1,2}:\d{2}:\d{2})?)", caption or "")
    return ({"number": match[1], "date": match[2], "semantic": True, "tab_id": form.tab_id}
            if match else None)


def _saved_identity(browser, form, plan):
    if form.frame.locator("#modalSurface:visible").count():
        return None
    root = form.frame.locator(f'[id="{form.page_id}"]:visible [id="{form.prefix}_container"]')
    if root.count() != 1:
        return None
    raw = form.frame.evaluate(browser.document.DOCUMENT_READ_SCRIPT)
    native = raw.get("native_heading")
    if native == "conflict" and raw.get("form_prefix") == form.prefix:
        native = _saved_creation_heading(form)
        raw["native_heading"] = native
    if not isinstance(native, dict) or native.get("tab_id") != form.tab_id:
        return None
    try:
        identity = browser.document._identity(raw, history=True)
    except browser.document.DocumentReadBlocked:
        return None
    number = identity["number"]
    if (identity["form_prefix"] != form.prefix or identity["date"].split()[0] != plan.header.date.strftime("%d.%m.%Y")
            or not re.search(r"[1-9]", number)):
        return None
    number_field = form.field("Номер")
    if number_field.count() and (number_field.count() != 1 or number_field.input_value(timeout=1000).strip() != number):
        return None
    return OrderCandidate(number, identity["date"], plan.header.plate)


@contextmanager
def _timed_stage(stage: str) -> Iterator[None]:
    started = time.perf_counter()
    try:
        yield
    finally:
        logger.info("1C order stage timing (stage=%s, elapsed_ms=%.0f)", stage,
                    (time.perf_counter() - started) * 1000)


def save_new_test_order(browser, plan: FillPlan, *, authorize_save: Callable[[], bool], cancelled=None,
                        close_when_finished=False) -> FillResult:
    cancelled = cancelled or threading.Event()
    control = authorize_save if isinstance(authorize_save, SaveControl) else None
    previous = control.prior_evidence if control else None
    if previous and previous.held_form_token:
        return _resume_mileage_form(browser, plan, control, cancelled, close_when_finished)
    if held_mileage_form_open(browser):
        return FillResult((), ("В 1С открыт заказ, который ждёт уточнения пробега.",))
    if not plan.header.reason.strip():
        return FillResult((), ("Не указана причина обращения",))
    if not (plan.write_requested or plan.legacy_write_marker):
        return FillResult((), ("План не подтверждён для записи",))
    if not is_completed_status(plan.header.status):
        return FillResult((), ("Статус заказ-наряда не подтверждён для записи",))
    if not plan.supplier_pdf and not plan.works and not (
        plan.verified_zero_photo and plan.target_base == "Alpha" and plan.payable_total == 0
        and plan.write_requested and not plan.source_warnings
    ):
        return FillResult((), ("Проверьте работы, цены и артикулы по фото: нулевой заказ не подтверждён.",))
    closed_order = previous.closed_order_number if previous else None
    verified_only = previous.closed_order_verified_only if previous else False
    if previous and previous.closing_order_number:
        from zakaz.one_c_open_order import confirm_interrupted_closure

        try:
            closed_order = confirm_interrupted_closure(browser, plan.header, previous, cancelled, control.checkpoint)
            verified_only = True
        except OneCReadError as exc:
            return FillResult((), (str(exc),), save_evidence=previous)
        except Exception:
            return FillResult((), ("Не удалось перечитать старый заказ в 1С. Бот не повторит запись.",),
                              save_evidence=previous)
    baseline = None
    read_register = getattr(browser, "snapshot_orders_before_save", None)
    if previous and previous.issue == "save_not_sent":
        from zakaz.one_c_recheck import confirm_unsent_retry

        try:
            baseline = confirm_unsent_retry(browser, plan, previous, cancelled)
        except OneCReadError as exc:
            return FillResult((), (str(exc),), save_evidence=previous)
    elif plan.header.plate and read_register:
        with _timed_stage("register_before"), suppress(Exception):
            baseline = read_register(plan.header.plate, cancelled)
    with _timed_stage("open_form"):
        form = _NewForm.open(browser, cancelled=cancelled)
    if control:
        from zakaz.one_c_open_order import resolve_open_order

        form.closed_order_number = closed_order
        form.closed_order_verified_only = verified_only
        if (plan.header.plate and plan.header.mileage and plan.payable_total is not None
                and not plan.source_warnings):
            form.resolve_open_order = lambda form, window, chosen: resolve_open_order(
                form, window, chosen, plan.header, control.checkpoint,
            )
    if close_when_finished or (control and control.retain_mileage_form):
        with suppress(Exception):
            form.remember_owned_tab()
    try:
        result = _fill_and_save(browser, form, plan, authorize_save, close_when_finished, baseline)
    finally:
        if getattr(browser, "_held_mileage_form", None) is None:
            with suppress(Exception):
                release_grids(form)
    if result.save_evidence and result.save_evidence.held_form_token:
        return result
    if close_when_finished and isinstance(result, SaveMileageRejected):
        return _verify_mileage_refusal_in_register(form, plan.header.plate, result, read_register, baseline)

    saw_window = result.save_evidence is not None and result.save_evidence.window_step is not None
    if close_when_finished and not result.tab_closed and not saw_window and form.close_owned_tab(
        saved_number=result.saved_number,
    ):
        return replace(result, tab_closed=True)
    return result


def _verify_mileage_refusal_in_register(form, plate, result, read_register, baseline):
    """Release our unsaved editor, then prove no order appeared in the refreshed register."""
    possible_save = replace(result.save_evidence, mileage_rejected=False, one_c_mileage=None,
                            issue="native_mileage_rejection_unconfirmed", failure_stage="refusal_register")
    if baseline is None or read_register is None:
        raise SaveUnconfirmed(f"{_UNCERTAIN} Нет полного списка заказов до команды записи.", possible_save)
    with _timed_stage("refusal_close"):
        if form.cancelled.is_set() or not form.close_owned_tab():
            raise SaveUnconfirmed(f"{_UNCERTAIN} Не подтверждено закрытие своей незаписанной формы.",
                                  replace(possible_save, failure_stage="refusal_close"))
    with _timed_stage("refusal_register"):
        try:
            refreshed = read_register(plate, form.cancelled)
        except Exception as exc:
            # Keep the failing reader, not its error text (which can include order data).
            reader = next((frame.name for frame in reversed(traceback.extract_tb(exc.__traceback__))
                           if frame.filename.replace("\\", "/").endswith(("/one_c_list.py", "/one_c_worker.py"))), None)
            logger.info("1C refusal register read failed (reader=%s, error=%s)", reader, type(exc).__name__)
            raise SaveUnconfirmed(f"{_UNCERTAIN} Не удалось обновить журнал заказов после отказа по пробегу.",
                                  possible_save) from exc
    if form.cancelled.is_set() or refreshed is None or refreshed != baseline:
        logger.info("1C refusal register not confirmed (cancelled=%s, before=%d, after=%s)",
                    form.cancelled.is_set(), len(baseline), len(refreshed) if refreshed is not None else "incomplete")
        raise SaveUnconfirmed(f"{_UNCERTAIN} Свежий журнал не подтвердил неизменный список заказов по госномеру.",
                              possible_save)
    return replace(result, tab_closed=True)


def _fill_and_save(browser, form, plan, authorize_save, close_when_finished, baseline):
    proofs = []
    with _timed_stage("fill_form"):
        result = _fill_fields(form, plan, row_proofs=proofs)
    if form.closing_order_number or form.closed_order_number:
        result = replace(result, save_evidence=replace(
            result.save_evidence or SaveEvidence(plan.header.mileage),
            closing_order_number=form.closing_order_number, closed_order_number=form.closed_order_number,
            closed_order_verified_only=form.closed_order_verified_only,
        ))
    if result.pending:
        if isinstance(authorize_save, SaveControl) and authorize_save.retain_mileage_form:
            early = _early_mileage_refusal(form, result, proofs)
            if early or _filled_mileage_refusal(result, proofs):
                return _hold_mileage_form(browser, form, plan, result, proofs, baseline, early=early)
        return result
    if not plan.header.plate or not plan.header.mileage or plan.payable_total is None:
        return replace(result, pending=("Для записи требуются госномер, пробег и итог",))
    return _save_filled_form(browser, form, plan, result, authorize_save, proofs, close_when_finished, baseline)


def _save_filled_form(browser, form, plan, result, authorize_save, proofs, close_when_finished, baseline,
                      *, held_token=None):
    form.step = "проверка перед записью"
    try:
        form.check()
        header_before_trial = _verified_header(form, plan, observe_mileage_replacement=True)
        if not header_before_trial:
            evidence = replace(result.save_evidence or SaveEvidence(plan.header.mileage),
                               failure_stage="before_click", before_click_status=_read_order_status(form))
            return replace(result, pending=("Реквизиты или итог изменились перед записью",), save_evidence=evidence)
        if (len(proofs) != 3 or len({proof["name"] for proof in proofs}) != 3
                or not same_rows(form, proofs)):
            return replace(result, pending=("Не удалось подтвердить строки работ и материалов перед записью",))
        command = _save_command(form)
    except AdditionalWindow as exc:
        return replace(result, pending=(str(exc),), save_evidence=exc.evidence(
            result.save_evidence or SaveEvidence(plan.header.mileage)))
    except OneCReadError as exc:
        return replace(result, pending=(str(exc),))
    except Exception:
        return replace(result, pending=("Не удалось подтвердить новую форму перед записью",))
    if command is None:
        return replace(result, pending=("В новой форме недоступна команда «Записать»",))
    mileage_before_trial = observed_mileage(header_before_trial[f"{form.prefix}_Пробег_i0"])
    with _timed_stage("save_and_readback"):
        try:
            return _save_once(browser, form, plan, result, command, authorize_save, proofs, close_when_finished,
                              baseline, mileage_before_trial=mileage_before_trial, held_token=held_token)
        finally:
            with suppress(Exception):
                command.evaluate("el => el[Symbol.for('zakaz.saveClickCleanup')]?.()")
                command.dispose()


def _save_once(browser, form, plan, result, command, authorize_save, proofs, close_when_finished, baseline,
               *, mileage_before_trial, held_token=None):
    control = authorize_save if isinstance(authorize_save, SaveControl) else None
    evidence = replace(result.save_evidence or SaveEvidence(plan.header.mileage),
                       register_before_complete=baseline is not None, failure_stage="before_click")
    expected_maintenance = _expected_record_maintenance(plan)
    mileage_id = f"{form.prefix}_Пробег_i0"
    try:
        form.check()
        command.click(trial=True, timeout=1500)
        expected = _verified_header(form, plan, observe_mileage_replacement=True)
        if not expected:
            evidence = replace(evidence, before_click_status=_read_order_status(form))
            return replace(result, pending=("Реквизиты или итог изменились перед записью",), save_evidence=evidence)
        evidence = replace(evidence,
                           before_click_document_date=expected[f"{form.prefix}_Дата_i0"],
                           before_click_status=expected[f"{form.prefix}_СтатусЗаявки_i0"])
        # A rerender must never redirect the native click to a different order.
        form.check()
        sealed = _unchanged_command(command, form, expected, proofs, planned_mileage=plan.header.mileage,
                                    held_token=held_token, expected_maintenance=expected_maintenance)
        if isinstance(sealed, str):
            field = form.field("Пробег")
            if field.count() == 1 and field.input_value(timeout=1000) == sealed:
                form.observe_mileage_replacement(field, sealed, plan.header.mileage)
            if form.rejected_mileage is not None:
                evidence = replace(evidence, mileage_rejected=True, one_c_mileage=form.rejected_mileage)
                filled = tuple(label for label in result.filled if label != "Пробег")
                rejected = replace(result, filled=filled, pending=("1С не приняла введённый пробег.",),
                                   save_evidence=evidence)
                if control and control.retain_mileage_form:
                    return _hold_mileage_form(browser, form, plan, rejected, proofs, baseline)
                return rejected
        if sealed is not True:
            return replace(result, pending=("Команда или данные формы изменились перед записью",))
        # A previously changed value does not become eligible for writing by reverting during the trial.
        if mileage_before_trial != plan.header.mileage:
            return replace(result, pending=("Реквизиты или итог изменились перед записью",), save_evidence=evidence)
        if form.cancelled.is_set():
            raise OneCReadError("Пробное заполнение отменено.")
        evidence = replace(evidence, before_click_mileage=observed_mileage(expected[mileage_id]))
        permitted = control.permit(evidence) if control else authorize_save()
        if not permitted:
            return SaveClickNotSent(result.filled, ("Очередь не подтвердила запись этой версии черновика",),
                                   save_evidence=evidence)
    except SaveUnconfirmed:
        raise
    except AdditionalWindow as exc:
        return SaveClickNotSent(result.filled, (str(exc),), save_evidence=exc.evidence(evidence))
    except OneCReadError as exc:
        return SaveClickNotSent(result.filled, (str(exc),), save_evidence=evidence)
    except Exception:
        return SaveClickNotSent(result.filled, ("Не удалось подтвердить новую форму и разрешение на запись",),
                               save_evidence=evidence)
    from playwright.sync_api import Error as BrowserError

    try:
        if form.cancelled.is_set() or not command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')].arm()"):
            return SaveClickNotSent(result.filled, ("Данные или активная форма изменились перед отправкой команды.",),
                                   save_evidence=evidence)
    except BrowserError as exc:
        raise SaveUnconfirmed(f"{_UNCERTAIN} Потеряна связь при активации кнопки записи.", evidence) from exc

    receipt = "unknown"
    order = None
    contradicted = False
    evidence = replace(evidence, failure_stage="native_response")
    problem = "Не удалось прочитать присвоенный номер в заголовке той же формы."
    try:
        # A timeout can follow native delivery. Never re-click, even on a lost response.
        try:
            command.click(timeout=1500, no_wait_after=True)
        except BrowserError:
            pass
        with suppress(BrowserError):
            receipt = command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')]?.state")
        if receipt == "blocked":
            raise OneCReadError("Проверка данных остановила событие на кнопке записи.")
        deadline = time.monotonic() + _READBACK_SECONDS
        while not form.cancelled.is_set() and time.monotonic() < deadline:
            if window := _additional_window(form.frame, "ответ на команду записи"):
                raise window
            assigned = _saved_identity(browser, form, plan)
            if assigned and (baseline is not None and assigned.number in baseline):
                raise OneCReadError("Полученный номер уже присутствовал в журнале до записи.")
            if (assigned and _EXACT_FORM_DATE.fullmatch(evidence.before_click_document_date or "")
                    and not assigned.matches_heading(assigned.number, evidence.before_click_document_date)):
                raise OneCReadError("Дата и время полученного заказа отличаются от новой формы.")
            seen_vehicle = _read_vehicle(form) if assigned else None
            contradicted |= seen_vehicle is not None and seen_vehicle != form.vehicle_selection
            if assigned and seen_vehicle == form.vehicle_selection:
                order = assigned
                evidence = replace(evidence, document_date=order.date, failure_stage="response_validation",
                                   issue="readback_unconfirmed")
                _checkpoint(control, evidence, order)
                response = _form_readback(form)
                evidence = replace(evidence, response_mileage=response.mileage, response_status=response.status)
                if response.status and not is_completed_status(response.status):
                    evidence = replace(evidence, issue="response_status_mismatch")
                elif expected_maintenance is not None:
                    # Check the expected repair marks before reporting a mileage discrepancy.
                    evidence = replace(evidence, issue="maintenance_unconfirmed")
                elif evidence.mileage_discrepancy:
                    evidence = replace(evidence, issue="response_mileage_mismatch")
                _checkpoint(control, evidence, order)
                if not _verified_header(form, plan, exclude_mileage=True, exclude_status=True):
                    problem = "В полученной карточке не подтверждены реквизиты или итог."
                    break
                problem = "Не удалось повторно подтвердить состав строк в полученной карточке."
                if _read_saved_rows(browser, form, plan, order, proofs):
                    return _finish_readback(browser, form, result, order, evidence, control, close_when_finished,
                                            expected_maintenance=expected_maintenance)
                break
            if receipt == "accepted":
                # Observe continuity even before 1C has rendered a message.
                with suppress(BrowserError):
                    _read_mileage_refusal(command)
            form.page.wait_for_timeout(150)
        if order is None and not contradicted and receipt == "accepted" and not form.cancelled.is_set():
            with suppress(BrowserError):
                rejected = _mileage_refusal_evidence(_read_mileage_refusal(command), evidence)
                if rejected:
                    filled = tuple(label for label in result.filled if label != "Пробег")
                    refusal = SaveMileageRejected(filled, ("1С не приняла введённый пробег.",), save_evidence=rejected)
                    if control and control.retain_mileage_form:
                        return _hold_mileage_form(browser, form, plan, refusal, proofs, baseline)
                    return refusal
            evidence = replace(evidence, failure_stage="register_preconditions")
            return _recover_from_register(browser, form, plan, result, proofs, evidence, control, baseline)
    except SaveUnconfirmed:
        raise
    except OneCReadError as exc:
        if isinstance(exc, AdditionalWindow):
            evidence = exc.evidence(evidence)
        if isinstance(exc, SaveRegisterError):
            evidence = replace(evidence, failure_stage=exc.stage)
        problem = str(exc) if str(exc) != _UNCERTAIN else problem
    except Exception:
        pass
    if order and evidence.mileage_discrepancy and evidence.issue == "response_mileage_mismatch":
        return replace(result, saved_number=order.number, save_evidence=evidence)
    event = ("Браузер подтвердил событие на кнопке записи." if receipt == "accepted"
             else "Браузер не подтвердил доставку события на кнопку записи.")
    raise SaveUnconfirmed(f"{_UNCERTAIN} {event} {problem}", evidence, order.number if order else None)


def _read_mileage_refusal(command):
    return command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')]?.mileageRefusal?.read()")


def _mileage_refusal_evidence(response, evidence: SaveEvidence) -> SaveEvidence | None:
    if not response:
        return None
    message, field = response
    match = _NATIVE_MILEAGE_REFUSAL.fullmatch(message)
    if not match:
        return None
    attempted, attempted_date, previous, previous_date = match.groups()
    attempted_mileage = observed_mileage(attempted)
    previous_mileage = observed_mileage(previous)
    response_mileage = observed_mileage(field)
    form_date = evidence.before_click_document_date
    if (attempted_mileage is None or previous_mileage is None
            or not 0 < attempted_mileage < previous_mileage
            or attempted_mileage != evidence.planned_mileage or attempted_mileage != evidence.before_click_mileage
            or response_mileage not in (attempted_mileage, previous_mileage)
            or not _EXACT_FORM_DATE.fullmatch(form_date or "")):
        return None
    timestamp = "%d.%m.%Y %H:%M:%S"
    try:
        if not (datetime.strptime(previous_date, timestamp) < datetime.strptime(attempted_date, timestamp)
                == datetime.strptime(form_date, timestamp)):
            return None
    except ValueError:
        return None
    return replace(evidence, issue="native_mileage_rejected", window_text=message,
                   mileage_rejected=True, one_c_mileage=previous_mileage, response_mileage=response_mileage)


def automatic_mileage_minimum(evidence: SaveEvidence) -> int | None:
    """Only reuse the explicit minimum from a proven native refusal, not a changed field."""
    minimum, planned = evidence.one_c_mileage, evidence.planned_mileage
    if (not evidence.held_form_token or evidence.automatic_mileage_minimum is not None
            or minimum is None or planned is None or not 1 <= minimum - planned <= 1000
            or minimum > 999_999_999):
        return None
    refusal = _mileage_refusal_evidence(
        (evidence.window_text or "", str(evidence.response_mileage)), evidence,
    )
    return minimum if refusal and refusal.one_c_mileage == minimum else None


def _recover_from_register(browser, form, plan, result, proofs, evidence, control, baseline):
    open_saved = getattr(browser, "open_saved_order_at", None)
    date = evidence.before_click_document_date
    # No number in the native response: a date without seconds cannot identify a document.
    if (open_saved is None or baseline is None
            or not _EXACT_FORM_DATE.fullmatch(date or "")):
        raise SaveRegisterError(
            "register_preconditions", "Для сверки с журналом нет полного списка до записи или точного времени формы.")
    if window := _additional_window(form.frame, "проверка перед сверкой с журналом"):
        raise window
    with open_saved(plan.header.plate, date, baseline, form.cancelled) as (reopened, candidate):
        try:
            reopened.vehicle_selection = form.vehicle_selection
            order = _saved_identity(browser, reopened, plan)
            if not (order and candidate.number not in baseline and candidate.matches_heading(candidate.number, date)
                    and candidate.matches_heading(order.number, order.date)
                    and _read_vehicle(reopened) == form.vehicle_selection
                    and _verified_header(reopened, plan, exclude_mileage=True, exclude_status=True, check_total=False)):
                raise SaveRegisterError("register_identity", "Карточка из журнала не подтвердила новый заказ.")
            evidence = replace(evidence, document_date=order.date, failure_stage="register_validation",
                               issue="readback_unconfirmed")
            _checkpoint(control, evidence, order)
            try:
                if (_read_saved_rows(browser, reopened, plan, order, proofs)
                        and _saved_identity(browser, reopened, plan) == order):
                    return _finish_verified_readback(result, order, evidence, control, _form_readback(reopened))
            except SaveUnconfirmed:
                raise
            except Exception as exc:
                raise SaveUnconfirmed(f"{_UNCERTAIN} Не удалось проверить строки заказа из журнала.",
                                      evidence, order.number) from exc
            raise SaveUnconfirmed(f"{_UNCERTAIN} Не подтвердились строки или итог заказа из журнала.",
                                  evidence, order.number)
        finally:
            with suppress(Exception):
                release_grids(reopened)


def _form_readback(form) -> SavedReadback:
    from playwright.sync_api import Error as BrowserError

    def read(suffix):
        with suppress(BrowserError):
            field = form.field(suffix)
            if field.count() == 1:
                return field.input_value(timeout=1000).strip() or None
        return None

    return SavedReadback(observed_mileage(read("Пробег")), _read_order_status(form))


def _checkpoint(control, evidence, order):
    if control:
        try:
            if control.checkpoint(evidence, order.number):
                return
        except Exception as exc:
            raise SaveUnconfirmed(_UNCERTAIN, evidence, order.number) from exc
        raise SaveUnconfirmed(_UNCERTAIN, evidence, order.number)


def _finish_readback(browser, form, result, order, evidence, control, close_when_finished, *, expected_maintenance):
    evidence = replace(evidence, failure_stage="readback")
    closed = close_when_finished and form.close_owned_tab(saved_number=order.number)
    try:
        options = {"expected_maintenance": expected_maintenance} if expected_maintenance is not None else {}
        observed = browser.read_saved_order_fields(order, form.vehicle_selection, form.cancelled, **options)
    except Exception as exc:
        if expected_maintenance is None and evidence.mileage_discrepancy and evidence.issue == "response_mileage_mismatch":
            return replace(result, saved_number=order.number, save_evidence=evidence, tab_closed=closed)
        raise SaveUnconfirmed(f"{_UNCERTAIN} Не удалось повторно прочитать сохранённую форму.",
                              evidence, order.number) from exc
    return _finish_verified_readback(result, order, evidence, control, observed, closed=closed)


def _finish_verified_readback(result, order, evidence, control, observed, *, closed=False):
    evidence = replace(evidence, readback_mileage=observed.mileage, readback_status=observed.status,
                       failure_stage="readback")
    problem = None
    if not is_completed_status(observed.status):
        issue = "readback_status_mismatch" if observed.status else "readback_status_unconfirmed"
        problem = "После повторного открытия не подтверждён статус «Ремонт завершён»."
    elif evidence.issue == "response_status_mismatch":
        issue = evidence.issue
        problem = "Ответ формы после записи не подтвердил статус «Ремонт завершён»."
    elif observed.mileage is None:
        issue = "readback_mileage_unconfirmed"
        problem = "Не удалось прочитать пробег сохранённого заказа."
    else:
        issue = "readback_mileage_mismatch" if evidence.mileage_discrepancy else None
    evidence = replace(evidence, issue=issue, failure_stage=evidence.failure_stage if issue else None)
    _checkpoint(control, evidence, order)
    if problem:
        raise SaveUnconfirmed(f"{_UNCERTAIN} {problem}", evidence, order.number)
    return replace(result, saved_number=order.number, save_evidence=evidence, tab_closed=closed)


def _read_saved_rows(browser, form, plan, order, proofs):
    release_grids(form)

    def check():
        if form.cancelled.is_set() or _saved_identity(browser, form, plan) != order:
            raise OneCReadError(_UNCERTAIN)

    # Opening a tab only reads its table. The identity guard used before each
    # navigation accepts exactly the document number assigned to our new form.
    saved = SimpleNamespace(prefix=form.prefix, frame=form.frame, page=form.page, check=check)
    for proof in proofs:
        grid = _open_named_grid(saved, proof["candidates"])
        if grid.name != proof["name"]:
            return False
        deadline = time.monotonic() + 3
        stable_since = None
        while time.monotonic() < deadline:
            check()
            complete = not grid.root.locator(".scrollV:visible .scrollArrow:not(.disabled):visible").count()
            if complete and same_rows(form, [proof], live=True):
                if stable_since is None:
                    stable_since = time.monotonic()
                if time.monotonic() - stable_since >= 0.25:
                    if not capture_grid(form, proof):
                        return False
                    break
            else:
                stable_since = None
            form.page.wait_for_timeout(80)
        else:
            return False
    check()
    general = form.frame.locator(f'[id="thpage_{form.prefix}_ОбщиеДанные"]:visible')
    if general.count() != 1:
        return False
    general.click(timeout=3500)
    form.field("ПричинаОбращения").wait_for(state="visible", timeout=4500)
    check()
    if not (_verified_header(form, plan, exclude_mileage=True, exclude_status=True) and same_rows(form, proofs)
            and _saved_identity(browser, form, plan) == order):
        return False
    counts = form.frame.evaluate(browser.document.DOCUMENT_READ_SCRIPT).get("tab_counts", {})
    for kind, count in (("works", len(plan.works)), ("customer_materials", len(plan.materials)), ("sto_materials", 0)):
        if counts.get(kind) and counts[kind] != [count]:
            return False
    _saved_creation_heading(form, confirmed_number=order.number)
    return True
