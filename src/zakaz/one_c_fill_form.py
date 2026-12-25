"""Populate an explicitly new order in the native 1C editor for inspection."""

from __future__ import annotations

import logging
import re
import threading
import time
import traceback
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from pathlib import Path
from uuid import uuid4

from zakaz.domain import normalize_vehicle_model
from zakaz.one_c_fill import FillPlan, supplier_references_match
from zakaz.one_c_fill_evidence import SaveEvidence, observed_mileage
from zakaz.one_c_fill_maintenance import select_maintenance
from zakaz.one_c_fill_rows import (
    _LOOKUP_BACKDROP,
    AmbiguousMaterialReference,
    fill_rows,
    remove_automatic_maintenance_rows,
)
from zakaz.one_c_list import _list_field
from zakaz.one_c_search import validated_plate
from zakaz.one_c_worker import OneCFillWaiting, OneCReadError
from zakaz.work_match import AmbiguousWorkReference

_TITLE = "Заказ-наряд (создание)"
_TABS = '#openedCell_cont .openedItem.dots[id^="openedCell_cmd_"]'
_UNSAVED_ORDER = re.compile(r"Заказ-наряд\s*\(создание\)\s*\*?|Заказ-наряд(?:\s|№).*\*", re.I)
_VEHICLE_SELECTION_STEP = "выбор транспортного средства"
_OPEN_ORDER_PROMPT = re.compile(
    r"Существует\s+незакрытый\s+заказ-наряд\s+Заказ-наряд\s+([0-9]{11})\s+от\s+"
    r"([0-9]{2}\.[0-9]{2}\.[0-9]{4}\s+[0-9]{1,2}:[0-9]{2}:[0-9]{2})[.,]?\s*[оО]ткрыть\s+его\?"
)
_CLOSE_BUTTON = ":scope > .ico.iHoverRound.openedClose"
_CLOSE_OWN_FORM = r"""({tabId, pageId, prefix, token, number, action, selector}) => {
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const clean = text => (text || '').replace(/\s+/g,' ').trim();
    const active = el => visible(el) && !el.closest('[hidden],[inert],[aria-hidden="true"],[id$="measurementDiv" i]');
    const enabled = el => active(el) && !el.closest(':disabled,[aria-disabled="true"],.disabled');
    const tab = document.getElementById(tabId), page = document.getElementById(pageId);
    const titles = page && [...page.querySelectorAll('.toplineBoxTitle')].filter(visible);
    const selected = [...document.querySelectorAll('#openedCell_cont .openedItem.select')].filter(visible);
    if (selected.length !== 1 || selected[0] !== tab || tab[Symbol.for('zakaz.orderFormOwner')] !== token ||
        !visible(page) || titles.length !== 1 ||
        !page.contains(document.getElementById(prefix + '_container'))) return false;
    const title = clean(titles[0].title);
    const creation = 'Заказ-наряд (создание)';
    const caption = tab.querySelector(':scope > .openedItemTitle');
    if (number) {
        const match = /^Заказ-наряд\s+№?\s*(\S+)\s+от\s+\d{2}\.\d{2}\.\d{4}(?: \d{1,2}:\d{2}:\d{2})?$/.exec(title);
        const saved = tab[Symbol.for('zakaz.verifiedSavedTab')];
        if (match?.[1] !== number || (clean(tab.title) !== title &&
            !(tab.title === creation && typeof saved === 'function' && saved() === true))) return false;
        if (caption && clean(caption.innerText) !== title) return false;
    } else {
        const isCreation = text => [creation, creation + ' *'].includes(clean(text).replace(/\s*\*$/, ' *'));
        if (!isCreation(title) || !isCreation(tab.title) || (caption && !isCreation(caption.innerText))) return false;
        const numbers = [...page.querySelectorAll('[id="' + prefix + '_Номер_i0"]')];
        if (numbers.length > 1 || numbers.some(el => !/^(?:0+)?$/.test(clean(el.value))) ||
            [...tab.querySelectorAll(':scope > .openedItemNumber')].some(el => clean(el.textContent))) return false;
    }
    const modals = [...document.querySelectorAll('#modalSurface')].filter(visible);
    const receiptKey = Symbol.for('zakaz.orderFormClose');
    const choices = 'button,a,[role="button"],.press.pressButton';
    const discardLabels = ['Нет','Не сохранять','Закрыть без сохранения'];
    const isDiscard = el => discardLabels.includes(clean(el.innerText));
    if (action === 'discard') {
        const receipt = tab[receiptKey], [modal] = modals;
        if (receipt?.token !== token || receipt.discarded || number || modals.length !== 1 || !active(modal) ||
            (receipt.modal && receipt.modal !== modal)) return false;
        receipt.modal = modal;
        // 1C may render the prompt and choices in a floating panel above a separate backdrop.
        const isDialog = panel => {
            if (!active(panel) || panel.contains(page)) return false;
            if (modal.contains(panel)) return true;
            if (panel.contains(modal)) return false;
            if (panel.matches('dialog,[role="dialog"],[role="alertdialog"]')) return true;
            const style = getComputedStyle(panel);
            return ['absolute', 'fixed'].includes(style.position) &&
                (style.boxShadow !== 'none' || parseFloat(style.borderTopWidth) > 0);
        };
        const saveChanges = /^сохранить (?:(?:внес[её]нные|сделанные) )?(?:изменения|данные)\s*\?$/i;
        const changedData = /^данные (?:были )?изменены[.!]? сохранить(?: (?:изменения|данные))?\s*\?$/i;
        const matches = [];
        for (const button of document.querySelectorAll(choices)) {
            if (!isDiscard(button) || !enabled(button) || receipt.preexisting.has(button)) continue;
            for (let panel = button.parentElement; panel && panel !== document.body; panel = panel.parentElement) {
                if (!isDialog(panel)) continue;
                const controls = [...panel.querySelectorAll(choices)].filter(active);
                if (controls.filter(isDiscard).length !== 1) continue;
                const labels = controls.map(el => clean(el.innerText));
                if (new Set(labels).size !== labels.length ||
                    labels.some(label => !['Да','Сохранить','Отмена',...discardLabels].includes(label))) continue;
                const suffix = new RegExp('\\s*' + labels.join('\\s*') + '$');
                const text = clean(panel.innerText);
                if (!suffix.test(text)) continue;
                const prompt = text.replace(suffix, '').trim();
                if (!saveChanges.test(prompt) && !changedData.test(prompt)) continue;
                matches.push(button);
                break;
            }
        }
        if (matches.length !== 1) return false;
        receipt.discarded = true;
        matches[0].click();
        return true;
    }
    if (modals.length || tab[receiptKey]?.token === token) return false;
    const menus = [...document.querySelectorAll('#editDropDown')].filter(active);
    if (action === 'dismissMissing') {
        const field = document.activeElement;
        if (number || menus.length !== 1 || field?.id !== prefix + '_ТС1_i0' ||
            !page.contains(field) || !enabled(field) || menus[0].querySelector(choices + ',[listindex]') ||
            !/^(?:[«"]?[^!?]{1,24}[»"]? )?не найдено\.?$/i.test(clean(menus[0].innerText))) return false;
        // Blur only this draft's failed vehicle lookup. Escape or another tab click
        // can instead reach the underlying document once 1C hides the popup.
        field.blur();
        return true;
    }
    if (menus.length) return false;
    const buttons = [...tab.querySelectorAll(selector)].filter(enabled);
    if (buttons.length !== 1) return false;
    const preexisting = number ? null :
        new Set([...document.querySelectorAll(choices)].filter(el => isDiscard(el) && active(el)));
    tab[receiptKey] = {token, preexisting};
    buttons[0].click();
    return true;
}"""
logger = logging.getLogger(__name__)


def _key(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


def _named(value: str, expected: str) -> bool:
    return _key(re.sub(r"\s+\([0-9 ]+\)$", "", value.strip())) == _key(expected)


_CERTIFICATE_PRESENTATION = re.compile(
    r"(?P<plate>.+?)(?:\s*[-–—]\s*|\s+(?=СТС\b))"
    r"(?:СТС\s*[:№]?\s*)?(?P<certificate>[0-9](?:\s*[0-9]){9})",
    re.I,
)
_REFERENCE_UNAPPLIED = object()


def _vehicle_presentation(value: str) -> tuple[str | None, str]:
    value = value.strip()
    if match := _CERTIFICATE_PRESENTATION.fullmatch(value):
        return validated_plate(match["plate"]), "".join(match["certificate"].split())
    plate, *details = re.split(r"\s+[-–—]\s+", value, maxsplit=1)
    return validated_plate(plate), _key(details[0]) if details else ""


@dataclass(frozen=True)
class _VehicleSelection:
    presentation: tuple[str | None, str]
    model: str


@dataclass(frozen=True)
class FillResult:
    filled: tuple[str, ...]
    pending: tuple[str, ...]
    saved_number: str | None = None
    tab_closed: bool = False
    save_evidence: SaveEvidence | None = None


class AdditionalWindow(OneCReadError):
    def __init__(self, step: str, shown: str, open_order_number: str | None = None,
                 open_order_date: str | None = None, *, question_token: str | None = None):
        super().__init__("1С открыла дополнительное окно. Проверьте его в Chrome.")
        self.step = step
        self.shown = shown
        self.open_order_number = open_order_number
        self.open_order_date = open_order_date
        self.question_token = question_token

    def evidence(self, before: SaveEvidence) -> SaveEvidence:
        return replace(before, issue="additional_window",
                       window_step=self.step, window_text=self.shown or None,
                       open_order_number=self.open_order_number)


_OPEN_ORDER_DOM = r"""
    const clean = text => (text || '').replace(/\s+/g, ' ').trim();
    const active = el => el?.isConnected && !el.closest('[hidden],[inert],[aria-hidden="true"],[id$="measurementDiv" i]')
        && el.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(rect => rect.width && rect.height);
    const dialogs = 'dialog,[role="dialog"],[role="alertdialog"],[aria-modal="true"]';
    const selectedTabs = () => [...document.querySelectorAll('#openedCell_cont .openedItem.select')].filter(active);
    const questionKey = Symbol.for('zakaz.openOrderQuestion');
    const nativePanel = p => {
        const style = getComputedStyle(p);
        return ['absolute', 'fixed'].includes(style.position) &&
            (style.boxShadow !== 'none' || parseFloat(style.borderTopWidth) > 0);
    };
    const owner = el => {
        for (let p = el.parentElement; p && p !== document.body && p !== modal; p = p.parentElement) {
            if (p.matches(dialogs) || nativePanel(p)) return p;
        }
        return null;
    };
"""

# Playwright's :visible also matches transparent and off-screen sizing copies.
# Only identical text in the same actual panel can represent one question.
_READ_OPEN_ORDER = r"""(matches, {modal, token, pageId, formId}) => {
""" + _OPEN_ORDER_DOM + r"""
    const questions = matches.filter(active);
    const counts = {matches: matches.length, active: questions.length};
    if (!active(modal)) return {...counts, reason: 'backdrop_changed'};
    if (!questions.length) return {...counts, reason: 'no_matching_question'};
    const text = clean(questions[0].innerText);
    const panel = owner(questions[0]);
    if (questions.length > 1 && (!panel || questions.some(q =>
        q.parentElement !== questions[0].parentElement || owner(q) !== panel || clean(q.innerText) !== text)))
        return {...counts, reason: 'ambiguous_question'};
    // Keep identities, not selectors that could silently rebind to another dialog.
    const tabs = selectedTabs();
    const page = pageId && document.getElementById(pageId);
    const forms = page?.querySelectorAll(`[id="${formId}"]`);
    modal[questionKey] = {
        token, tab: tabs.length === 1 ? new WeakRef(tabs[0]) : null,
        page: page && new WeakRef(page), form: forms?.length === 1 ? new WeakRef(forms[0]) : null,
        panel: panel && new WeakRef(panel), parent: new WeakRef(questions[0].parentElement),
        questions: questions.map(q => new WeakRef(q)),
        copies: matches.filter(q => !active(q) && clean(q.innerText) === text).map(q => new WeakRef(q)),
    };
    return {...counts, text};
}"""


def _open_order_question(frame):
    # Playwright's text engine joins some adjacent block children without
    # their rendered line breaks. Validate their rendered text separately.
    pattern = _OPEN_ORDER_PROMPT.pattern.replace(r"\s+", r"\s*")
    return frame.get_by_text(re.compile(rf"^\s*{pattern}\s*$")).and_(frame.locator(":visible"))


def _additional_window(frame, step: str, *, draft_identity: tuple[str, str] | None = None) -> AdditionalWindow | None:
    from playwright.sync_api import Error as BrowserError

    modal = frame.locator("#modalSurface:visible")
    count = modal.count()
    if not count:
        return None
    shown = ""
    reason = "ambiguous_backdrop"
    if count == 1:
        try:
            if step == _VEHICLE_SELECTION_STEP:
                question = _open_order_question(frame)
                # The native backdrop can render before the question, which
                # can live in a separate panel rather than in the backdrop.
                original_backdrop = modal.element_handle(timeout=500)
                try:
                    token = uuid4().hex
                    page_id, prefix = draft_identity or (None, None)
                    parameters = dict(modal=original_backdrop, token=token, pageId=page_id,
                                      formId=f"{prefix}_container" if prefix else None)
                    deadline = time.monotonic() + 2.4
                    while True:
                        result = question.evaluate_all(_READ_OPEN_ORDER, parameters)
                        if result.get("reason") != "no_matching_question" or time.monotonic() >= deadline:
                            break
                        frame.page.wait_for_timeout(75)
                    if result["matches"] > 1:
                        logger.info("1C vehicle question nodes (matched=%d, active=%d, result=%s)",
                                    result["matches"], result["active"], result.get("reason", "one_question"))
                    if modal.count() != 1 or not modal.evaluate(
                        "(el, original) => el === original", original_backdrop, timeout=500,
                    ):
                        reason = "backdrop_changed"
                    elif "reason" in result:
                        reason = result["reason"]
                    else:
                        text = result["text"]
                        if match := _OPEN_ORDER_PROMPT.fullmatch(text):
                            return AdditionalWindow(step, text, *match.groups(), question_token=token)
                        reason = "question_text_mismatch"
                finally:
                    original_backdrop.dispose()
            if modal.count() == 1:
                shown = " ".join(modal.inner_text(timeout=500).split())[:280]
        except BrowserError:
            reason = "dialog_unreadable"
    if step == _VEHICLE_SELECTION_STEP:
        logger.info("1C vehicle selection dialog not identified (reason=%s)", reason)
    return AdditionalWindow(step, shown)


def _check_open_orders(page, launcher):
    for frame in page.frames:
        if not launcher.allowed_url(frame.url):
            continue
        if window := _additional_window(frame, "до открытия новой формы"):
            raise window
        captions = frame.locator(f"{_TABS}, .toplineBoxTitle:visible").evaluate_all(
            """nodes => nodes.flatMap(node => {
                const checked = node[Symbol.for('zakaz.verifiedSavedTab')];
                return typeof checked === 'function' && checked() ? [] : [node.title, node.textContent];
            })"""
        )
        if any(_UNSAVED_ORDER.fullmatch(" ".join((caption or "").split())) for caption in captions):
            raise OneCReadError("В Chrome уже открыта несохранённая форма заказ-наряда. Закройте её после проверки.")


class _NewForm:
    def __init__(self, page, frame, prefix, tab_id, page_id, cancelled=None):
        self.page, self.frame, self.prefix, self.tab_id = page, frame, prefix, tab_id
        self.page_id = page_id
        self.cancelled = cancelled
        self.vehicle_selection: _VehicleSelection | None = None
        self.vehicle_choice: str | None = None
        self.vehicle_model_before_choice: str | None = None
        self.resolve_open_order = None
        self.closing_order_number: str | None = None
        self.closed_order_number: str | None = None
        self.closed_order_verified_only = False
        self._close_token: str | None = None
        self.step = "открытие формы"
        self.failure_stage: str | None = None
        self.status_after_selection: str | None = None
        self.status_after_fill: str | None = None
        self.status_reference_unapplied = False
        self.rejected_mileage: int | None = None

    @staticmethod
    def _prepare_create(browser, cancelled):
        page = browser._page()
        _check_open_orders(page, browser.launcher)
        search = _list_field(page, browser.launcher, cancelled)
        handle = search.element_handle()
        try:
            frame = handle.owner_frame()
        finally:
            handle.dispose()
        prefix = search.get_attribute("id").partition("_")[0]
        if not re.fullmatch(r"form\d+", prefix):
            raise OneCReadError("Не удалось определить список заказ-нарядов.")
        old_tabs = set(frame.locator(_TABS).evaluate_all("els=>els.map(e=>e.id)"))
        old_forms = set(frame.locator('[id$="_ТС1_i0"]').evaluate_all("els=>els.map(e=>e.id)"))
        create = frame.locator(f'a[id="{prefix}_ФормаСоздать"]:visible')
        if create.count() != 1 or create.inner_text().strip() != "Создать" or not create.is_enabled():
            raise OneCReadError("В списке заказ-нарядов недоступна команда «Создать».")
        _check_open_orders(page, browser.launcher)
        return page, frame, create, old_tabs, old_forms

    @classmethod
    def open(cls, browser, cancelled=None):
        cancelled = cancelled or threading.Event()
        try:
            page, frame, create, old_tabs, old_forms = cls._prepare_create(browser, cancelled)
        except OneCReadError as exc:
            raise OneCFillWaiting(str(exc)) from None
        except Exception as exc:
            logger.info("Could not prepare the 1C order list (%s)", type(exc).__name__)
            raise OneCFillWaiting("Проверьте вход в 1С и откройте список заказ-нарядов.") from None
        if cancelled.is_set():
            raise OneCFillWaiting("Пробное заполнение отменено до открытия формы.")
        # A timed-out click can already have been delivered to 1C.
        create.click(timeout=4000)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            tab = frame.locator(f'{_TABS}.select[title="{_TITLE}"]:visible')
            vehicle = frame.locator('[id$="_ТС1_i0"]:visible')
            if tab.count() == vehicle.count() == 1:
                tab_id = tab.get_attribute("id")
                form_prefix = vehicle.get_attribute("id").partition("_")[0]
                page_id = vehicle.evaluate("e=>e.closest('[id^=page]')?.id")
                if (tab_id not in old_tabs and form_prefix + "_ТС1_i0" not in old_forms
                        and re.fullmatch(r"form\d+", form_prefix)
                        and re.fullmatch(r"page\d+", page_id or "")):
                    form = cls(page, frame, form_prefix, tab_id, page_id, cancelled)
                    form.check()
                    return form
            page.wait_for_timeout(100)
        raise OneCReadError("1С не открыла новую форму заказ-наряда. Проверьте доступ к созданию.")

    def check(self, *, allow_picker=False):
        if self.cancelled and self.cancelled.is_set():
            raise OneCReadError("Пробное заполнение отменено.")
        self._check_identity(allow_picker=allow_picker)

    def _check_identity(self, *, allow_picker=False, allow_modal=False):
        tab = self.frame.locator(f'[id="{self.tab_id}"].openedItem.select:visible')
        scope = self.frame.locator(f'[id="{self.page_id}"]:visible')
        title = scope.locator(".toplineBoxTitle:visible")
        if allow_picker:
            title = scope.locator(f'[id="VW_{self.page_id}headerTopLine_title"]:visible')
        root = scope.locator(f'[id="{self.prefix}_container"]')
        if (tab.count() != 1 or not re.fullmatch(rf"{re.escape(_TITLE)}(?:\s*\*)?", tab.get_attribute("title") or "")
                or root.count() != 1 or title.count() != 1
                or not re.fullmatch(rf"{re.escape(_TITLE)}(?:\s*\*)?", title.get_attribute("title") or "")):
            raise OneCReadError("Активная форма изменилась. Пробное заполнение остановлено.")
        if not (allow_picker or allow_modal) and (
            window := _additional_window(self.frame, self.step, draft_identity=(self.page_id, self.prefix))
        ):
            raise window

    def remember_owned_tab(self) -> None:
        self.check()
        token = uuid4().hex
        self.frame.locator(f'[id="{self.tab_id}"].openedItem.select:visible').evaluate(
            "(tab, token) => { tab[Symbol.for('zakaz.orderFormOwner')] = token; }", token, timeout=1000,
        )
        self._close_token = token

    def close_owned_tab(self, *, saved_number: str | None = None) -> bool:
        if self._close_token is None or self.cancelled.is_set():
            return False
        tab = self.frame.locator(f'[id="{self.tab_id}"]')
        editor = self.frame.locator(f'[id="{self.page_id}"]:visible')
        modal = self.frame.locator("#modalSurface:visible")
        parameters = dict(tabId=self.tab_id, pageId=self.page_id, prefix=self.prefix, token=self._close_token,
                          number=saved_number, action="close", selector=_CLOSE_BUTTON)
        try:
            lookup = self.frame.locator("#editDropDown:visible")
            if not saved_number and lookup.count():
                if self.cancelled.is_set() or not self.frame.evaluate(
                    _CLOSE_OWN_FORM, {**parameters, "action": "dismissMissing"}
                ):
                    return False
                lookup.wait_for(state="hidden", timeout=1200)
                if self.cancelled.is_set() or modal.count():
                    return False
            if tab.is_visible() and not tab.locator(_CLOSE_BUTTON).is_visible():
                tab.hover(timeout=800)
                tab.locator(_CLOSE_BUTTON).wait_for(state="visible", timeout=800)
            if self.cancelled.is_set() or not self.frame.evaluate(_CLOSE_OWN_FORM, parameters):
                return False
            discarded = False
            deadline = time.monotonic() + 2
            while not self.cancelled.is_set() and time.monotonic() < deadline:
                if not tab.count() and not editor.count() and not modal.count():
                    return True
                if not discarded and modal.count():
                    if saved_number:
                        return False
                    # The modal backdrop can arrive before its prompt or buttons.
                    discarded = self.frame.evaluate(_CLOSE_OWN_FORM, {**parameters, "action": "discard"})
                    if discarded:
                        deadline = time.monotonic() + 2
                self.page.wait_for_timeout(75)
        except Exception as exc:
            logger.info("1C owned order tab cleanup unavailable (%s)", type(exc).__name__)
        return False

    def field(self, suffix):
        return self.frame.locator(f'[id="{self.prefix}_{suffix}_i0"]:visible')

    def order_total(self) -> Decimal | None:
        self.check()
        total = self.total_presentation()
        return total[2] if total is not None else None

    def total_presentation(self) -> tuple[str, str, Decimal] | None:
        label = self.frame.locator(f'[id^="{self.prefix}_"][id$="#title_text"]:visible').filter(
            has_text=re.compile(r"^\s*Итого\s*:?\s*$", re.I),
        )
        if label.count() != 1:
            return None
        field_id = label.get_attribute("id").removesuffix("#title_text")
        field = self.frame.locator(f'[id="{field_id}_i0"]:visible')
        if field.count() != 1:
            return None
        value = field.input_value()
        total = _money_value(value)
        return (field_id + "_i0", value, total) if total is not None else None

    def _leave_reference_editor(self, field, *, restore=None):
        """Dismiss this lookup's temporary popup and commit the native focus change."""
        from playwright.sync_api import Error as BrowserError

        self.check()
        menu = self.frame.locator("#editDropDown:visible")
        # A 1C lookup can keep its transparent click-away surface after hiding
        # its list. The modal surface and the application's main surface are separate.
        surface = self.frame.locator(_LOOKUP_BACKDROP + ":visible")
        if field.count() == 1:
            owns_focus = field.evaluate("e=>e === e.ownerDocument.activeElement")
            if restore is not None and field.input_value() != restore:
                if not owns_focus:
                    raise OneCReadError("Изменилось активное поле. Проверьте выбор справочника в новой форме.")
                field.fill(restore)
            if owns_focus and surface.count() == 1:
                # Click only the backdrop itself, outside any menu items.
                backdrop = None
                try:
                    backdrop = surface.element_handle(timeout=500)
                    point = backdrop.evaluate("""e=>{
                        const r=e.getBoundingClientRect();
                        for (const x of [2,r.width-2]) for (const y of [2,r.height-2]) {
                            if (e.ownerDocument.elementFromPoint(r.left+x,r.top+y) === e) return {x,y};
                        }
                        return null;
                    }""")
                    if point:
                        self.check()
                        backdrop.click(position=point, timeout=1800)
                except BrowserError:
                    self.check()
                    if surface.count():
                        raise OneCReadError("1С не закрыла выбор справочника. Проверьте поле в новой форме.") from None
                finally:
                    if backdrop is not None:
                        backdrop.dispose()
            if field.count() == 1 and field.evaluate("e=>e === e.ownerDocument.activeElement"):
                # Escape on a closing dropdown reaches the underlying document
                # and opens the save dialog. Blur leaves the reference editor.
                field.blur()
        end = time.monotonic() + 2
        while time.monotonic() < end:
            self.check()
            if not menu.count() and not surface.count():
                if restore is None or not field.count() or field.input_value() == restore:
                    return
                break
            self.page.wait_for_timeout(80)
        raise OneCReadError("1С не закрыла выбор справочника. Проверьте поле в новой форме.")

    def _bind_own_station_form(self, previous, *, status=None, original_status=None, presentation=None):
        """Confirm the own-station operation or status, including a native form rebuild."""
        deadline = time.monotonic() + 6
        while time.monotonic() < deadline:
            if self.cancelled and self.cancelled.is_set():
                raise OneCReadError("Пробное заполнение отменено.")
            selected = self.frame.locator(f"{_TABS}.select:visible")
            if selected.count() != 1 or selected.get_attribute("id") != self.tab_id:
                raise OneCReadError("При выборе своего СТО изменилась активная вкладка 1С.")
            title = selected.get_attribute("title") or ""
            if title != _TITLE and (status is None or not re.fullmatch(rf"{re.escape(_TITLE)}\s*\*", title)):
                raise OneCReadError("Во вкладке больше нет нового заказ-наряда.")
            if status is not None and (window := _additional_window(self.frame, self.step)):
                raise window
            vehicle = self.frame.locator('[id$="_ТС1_i0"]:visible')
            if vehicle.count() == 1:
                identity = vehicle.get_attribute("id")
                prefix = identity.partition("_")[0]
                page_id = vehicle.evaluate("e=>e.closest('[id^=page]')?.id")
                same_form = status is not None and prefix == self.prefix and page_id == self.page_id
                rebuilt = (identity not in previous and re.fullmatch(r"form\d+", prefix) and page_id == self.page_id
                           and not self.frame.locator(f'[id="{self.prefix}_container"]:visible').count())
                if same_form or rebuilt:
                    form = self if same_form else _NewForm(self.page, self.frame, prefix, self.tab_id, page_id,
                                                           self.cancelled)
                    form.check()
                    operation = form.field("ТипОперации")
                    status_confirmed = True
                    if status is not None:
                        status_field = form.field("СтатусЗаявки")
                        status_confirmed = (bool(presentation and presentation[0])
                                            and _vehicle_presentation(vehicle.input_value()) == presentation
                                            and status_field.count() == 1 and _named(status_field.input_value(), status))
                        if status_confirmed and self.vehicle_selection is not None:
                            model = form.field("Модель")
                            status_confirmed = (model.count() == 1
                                                and normalize_vehicle_model(model.input_value())
                                                == self.vehicle_selection.model)
                        if same_form and status_confirmed:
                            status_confirmed = not self.frame.locator("#editDropDown:visible").count()
                            if status_confirmed:
                                self._leave_reference_editor(status_field)
                                status_confirmed = _status_matches(_read_order_status(form), status)
                    if (operation.count() == 1 and _key(operation.input_value()) == "ремонт на своем сто"
                            and status_confirmed and _supplier_references_empty(form)):
                        self.prefix, self.page_id = prefix, page_id
                        return True
            self.page.wait_for_timeout(100)
        if original_status is not None:
            self.check()
            status_field = self.field("СтатусЗаявки")
            if status_field.count() == 1 and status_field.input_value(timeout=1000).strip() == original_status:
                self._leave_reference_editor(status_field)
                if status_field.count() == 1 and status_field.input_value(timeout=1000).strip() == original_status:
                    return _REFERENCE_UNAPPLIED
        raise OneCReadError("Не удалось подтвердить новую форму после выбора своего СТО.")

    def select_reference(self, suffix, query, matches, *, supplier_status=False, retry_vehicle=False,
                         photo_status_editor=None, photo_retry_context=None):
        """Use only one matching value from the native list opened for this field."""
        selected = _NewForm._select_reference_once(
            self, suffix, query, matches, supplier_status=supplier_status, photo_status_editor=photo_status_editor,
            photo_retry_context=photo_retry_context,
        )
        if retry_vehicle and selected is _REFERENCE_UNAPPLIED:
            selected = _NewForm._select_reference_once(self, suffix, query, matches, native_typing=True)
        if supplier_status or photo_status_editor is not None:
            self.status_reference_unapplied = selected is _REFERENCE_UNAPPLIED
        return False if selected is _REFERENCE_UNAPPLIED else selected

    def _select_reference_once(self, suffix, query, matches, *, supplier_status=False, native_typing=False,
                               photo_status_editor=None, photo_retry_context=None):
        from playwright.sync_api import Error as BrowserError

        self.check()
        field = self.field(suffix)
        if not query or field.count() != 1 or not field.is_editable():
            return False
        if photo_status_editor is not None and not field.evaluate("(field, original) => field === original",
                                                                  photo_status_editor):
            return False
        menu = self.frame.locator("#editDropDown:visible")
        if menu.count() and not field.evaluate("e=>e === e.ownerDocument.activeElement"):
            raise OneCReadError("В 1С открыт выбор другого поля. Проверьте новую форму.")
        original = field.input_value()
        if suffix == "ТС1" and menu.count():
            self._leave_reference_editor(field, restore=original)
        grid_reference = suffix in {
            "НеисправностиИРаботыРабота", "ЗапчастиИМатериалыНоменклатура",
            "ЗапчастиИМатериалыСобственныеНоменклатура",
        }
        # A prefilled vehicle label does not prove that the full plate is unique in the catalogue.
        if (suffix != "ТС1" and not grid_reference and not menu.count() and matches(original)
                and not field.evaluate("e=>e === e.ownerDocument.activeElement")):
            self._leave_reference_editor(field)
            return field.count() == 1 and matches(field.input_value())
        own_station = (suffix == "ТипОперации" and _key(query) == "ремонт на своем сто" and not matches(original))
        own_status = supplier_status and suffix == "СтатусЗаявки" and not matches(original)
        presentation = _vehicle_presentation(self.field("ТС1").input_value()) if own_status else None
        if own_status and self.vehicle_selection is not None and presentation != self.vehicle_selection.presentation:
            raise OneCReadError("Транспортное средство изменилось перед выбором статуса заказ-наряда.")
        previous_forms = (set(self.frame.locator('[id$="_ТС1_i0"]').evaluate_all("els=>els.map(e=>e.id)"))
                          if own_station or own_status else set())
        # Even a 1C enumeration can omit a value from its initial DLB menu.
        # Typing the full presentation opens the native filtered suggestions.
        if native_typing:
            # Re-enter the complete plate through the native input events after closing the first list.
            field.fill("")
            field.press_sequentially(query, delay=45)
        else:
            field.fill(query)
            field.press("End")
            field.press("Space")
            field.press("Backspace")
        enumeration = suffix in {"ТипОперации", "СтатусЗаявки"}
        try_full_list_at = time.monotonic() + 2
        deadline = time.monotonic() + 3.5
        work_cell = suffix == "НеисправностиИРаботыРабота"
        ambiguous = interrupted = False
        chosen = None
        previous, since = None, 0.0
        while time.monotonic() < deadline:
            self.check()
            options = menu.locator("ol.eddList > li[listindex] .eddText:visible")
            texts = options.all_inner_texts()
            if texts != previous:
                previous, since = texts, time.monotonic()
            if time.monotonic() - since < 0.22:
                self.page.wait_for_timeout(75)
                continue
            candidates = [i for i, value in enumerate(texts)
                          if _key(value) not in {"показать все", "создать", "добавить"} and matches(value)]
            if not candidates and enumeration and time.monotonic() >= try_full_list_at:
                enumeration = False
                if not field.evaluate("e=>e === e.ownerDocument.activeElement"):
                    interrupted = True
                    break
                button = self.frame.locator(f'[id="{self.prefix}_{suffix}_DLB"]:visible')
                if button.count() == 1:
                    self._leave_reference_editor(field, restore=original)
                    self.check()
                    button.click(timeout=3500)
                    previous = None
                    deadline = time.monotonic() + 3.5
                    continue
            if len(candidates) == 1:
                # From this point a click may have reached 1C even if Playwright loses its receipt.
                interrupted = True
                pos = candidates[0]
                text = texts[pos]
                element = None
                try:
                    element = options.nth(pos).element_handle(timeout=700)
                    if element and element.inner_text() == text:
                        element.evaluate("""(e, [expectedOptions, modelId, statusEditor, retry])=>{
                            const hit=Symbol.for('zakaz.previewReferenceClick');
                            e[hit]={clicked:false, modelBefore:null, statusOwned:false};
                            e.addEventListener('click', ev=>{
                                const doc = e.ownerDocument;
                                const statusOwned = statusEditor === doc.activeElement;
                                if (retry && (!statusOwned ||
                                    !statusEditor.closest(retry.scope) || !doc.querySelector(retry.tab) ||
                                    Object.entries(retry.fields).some(([selector, value]) => {
                                        const fields = doc.querySelectorAll(selector);
                                        return fields.length !== 1 || fields[0].value !== value;
                                    })
                                )) {
                                    e[hit].unsafeStatusRetry = true;
                                    ev.preventDefault();
                                    ev.stopImmediatePropagation();
                                    return;
                                }
                                if (expectedOptions) {
                                    const options = [...(e.closest('#editDropDown')
                                        ?.querySelectorAll('ol.eddList > li[listindex] .eddText') ?? [])]
                                        .filter(node=>node.getBoundingClientRect().width > 0 &&
                                            node.getBoundingClientRect().height > 0 &&
                                            getComputedStyle(node).visibility === 'visible');
                                    if (options.length !== expectedOptions.length ||
                                        options.some((node, i)=>node.innerText !== expectedOptions[i])) {
                                        ev.preventDefault();
                                        ev.stopImmediatePropagation();
                                        return;
                                    }
                                }
                                let modelBefore = null;
                                if (ev.isTrusted && modelId) {
                                    const fields = e.ownerDocument.querySelectorAll('[id="' + modelId + '"]');
                                    const model = fields[0];
                                    if (fields.length === 1 && model.getClientRects().length &&
                                        getComputedStyle(model).visibility === 'visible') modelBefore = model.value;
                                }
                                e[hit]={clicked:ev.isTrusted, modelBefore, statusOwned};
                            }, {once:true,capture:true});
                        }""", [texts if suffix == "ТС1" or own_status or photo_status_editor is not None else None,
                                 f"{self.prefix}_Модель_i0" if suffix == "ТС1" and self.resolve_open_order else None,
                                 photo_status_editor, photo_retry_context])
                        try:
                            element.click(timeout=3500)
                        except BrowserError:
                            # Playwright can time out after the DOM received the
                            # click. Inspect this exact node before deciding.
                            if not (own_station or own_status or suffix == "ТС1"):
                                self.check()
                        receipt = element.evaluate("e=>e[Symbol.for('zakaz.previewReferenceClick')]")
                        if receipt.get("unsafeStatusRetry"):
                            raise OneCReadError("Изменилась форма или машина при повторном выборе статуса.")
                        if receipt["clicked"]:
                            if own_station or own_status:
                                return self._bind_own_station_form(previous_forms, status=query if own_status else None,
                                                                   original_status=original.strip() if own_status else None,
                                                                   presentation=presentation)
                            chosen = text
                            if suffix == "ТС1":
                                self.vehicle_choice = text
                                self.vehicle_model_before_choice = receipt["modelBefore"]
                        break
                except BrowserError:
                    self.check()
                    break
                finally:
                    if element:
                        element.dispose()
            if len(candidates) > 1:
                ambiguous = True
                break
            self.page.wait_for_timeout(100)
        if grid_reference:
            # Only the row adapter can finish editing a grid cell: the native
            # lookup can reopen until its row regains focus. It checks the
            # committed reference in the cell and discards unresolved rows.
            self.check()
            if chosen is None and field.count() and field.input_value() != original:
                if not field.evaluate("e=>e === e.ownerDocument.activeElement"):
                    raise OneCReadError("Изменился редактор строки. Проверьте новую форму.")
                field.fill(original)
            if ambiguous:
                if work_cell:
                    raise AmbiguousWorkReference()
                raise AmbiguousMaterialReference()
            return chosen
        if chosen is None:
            self._leave_reference_editor(field, restore=original)
            if photo_status_editor is None and not (ambiguous or interrupted):
                return _REFERENCE_UNAPPLIED
            return False
        end = time.monotonic() + 2
        while time.monotonic() < end:
            self.check()
            if not menu.count():
                field = self.field(suffix)
                if photo_status_editor is not None and (
                    field.count() != 1 or not field.evaluate("(field, original) => field === original",
                                                             photo_status_editor)
                ):
                    return False
                self._leave_reference_editor(field)
                field = self.field(suffix)
                if field.count() != 1:
                    return False
                shown = field.input_value()
                if not matches(shown):
                    if photo_status_editor is not None and receipt["statusOwned"] and original.strip() and shown == original:
                        return self._settle_photo_status(photo_status_editor, original, matches, end)
                    return False
                return chosen if suffix == "ТС1" else True
            self.page.wait_for_timeout(75)
        self._leave_reference_editor(field, restore=original)
        return False

    def _settle_photo_status(self, editor, original, matches, deadline):
        # A late native update may still apply the first click after the list closes.
        while True:
            self.check()
            field = self.field("СтатусЗаявки")
            if (self.frame.locator(f"#editDropDown:visible, {_LOOKUP_BACKDROP}:visible").count()
                    or field.count() != 1 or not field.evaluate(
                        "(field, original) => field === original && field !== field.ownerDocument.activeElement", editor,
                    )):
                return False
            shown = field.input_value()
            if matches(shown):
                return True
            if shown != original:
                return False
            if time.monotonic() >= deadline:
                return _REFERENCE_UNAPPLIED
            self.page.wait_for_timeout(75)

    def number(self, suffix, value, *, observe_mileage_rejection=False):
        self.check()
        field = self.field(suffix)
        if field.count() != 1 or not field.is_editable():
            return False
        field.press("ControlOrMeta+a")
        field.press("Backspace")
        # 1C leaves the fixed fractional part in an empty quantity or price.
        # At End the next digit would land in the cents instead of the whole part.
        cleared = field.input_value()
        field.press("Home" if "," in cleared or "." in cleared else "End")
        digits = format(Decimal(value), "f")
        if "." in digits:
            digits = digits.rstrip("0").rstrip(".")
        field.press_sequentially(digits.replace(".", ","))
        confirmed_entry = (
            observe_mileage_rejection and observed_mileage(cleared) != value
            and observed_mileage(field.input_value()) == value
            and field.evaluate("el => el === el.ownerDocument.activeElement")
        )
        field.press("Tab")
        self.check()
        if not field.count():
            return suffix.startswith(("НеисправностиИРаботы", "ЗапчастиИМатериалы"))
        shown = field.input_value()
        if confirmed_entry:
            self.observe_mileage_replacement(field, shown, value)
        try:
            return Decimal("".join(shown.split()).replace(",", ".")) == value
        except InvalidOperation:
            return False

    def observe_mileage_replacement(self, field, shown, planned):
        actual = observed_mileage(shown)
        # A visible value in the same card after leaving the editor is evidence.
        # Missing/garbled values or an active editor do not prove a rejection.
        if (actual is not None and actual > 0 and actual != planned and field.is_visible()
                and field.evaluate("el => el !== el.ownerDocument.activeElement")
                and self.vehicle_selection is not None and _read_vehicle(self) == self.vehicle_selection):
            self.check()
            self.rejected_mileage = actual

    def reason(self, text):
        field = self.field("ПричинаОбращения")
        self.check()
        if not text or field.count() != 1 or not field.is_editable():
            return False
        field.fill(text)
        field.press("ControlOrMeta+End")
        field.press("Space")
        field.press("Backspace")
        field.press("Tab")
        self.check()
        return field.input_value() == text


def fill_new_form(browser, plan: FillPlan, *, cancelled=None) -> FillResult:
    if plan.supplier_pdf and (issues := tuple(issue.message for issue in plan.issues if issue.field == "mileage")):
        return FillResult((), issues)
    form = _NewForm.open(browser, cancelled=cancelled)
    return _fill_fields(form, plan)


def _fill_fields(form, plan: FillPlan, *, row_proofs=None, resume_filled=()) -> FillResult:
    filled, pending = list(resume_filled), []
    window = None
    try:
        _fill_fields_into(form, plan, filled, pending, row_proofs)
    except Exception as exc:
        if row_proofs is None and not isinstance(exc, AdditionalWindow):
            raise
        cause = exc.__cause__ or exc
        locations = [
            f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
            for frame in traceback.extract_tb(cause.__traceback__)
            if Path(frame.filename).parent.name == "zakaz"
        ]
        logger.warning("1C form fill interrupted (%s, verified=%d, at %s)",
                       type(cause).__name__, len(filled), " > ".join(locations))
        reason = str(exc) if isinstance(exc, OneCReadError) else "1С прервала заполнение новой формы"
        pending.insert(0, reason)
        if isinstance(exc, AdditionalWindow):
            window = exc
    evidence = None
    if row_proofs is not None or window:
        evidence = SaveEvidence(plan.header.mileage, failure_stage=(form.failure_stage or form.step) if pending else None,
                                status_after_selection=form.status_after_selection, status_after_fill=form.status_after_fill)
        if form.rejected_mileage is not None:
            evidence = replace(evidence, mileage_rejected=True, one_c_mileage=form.rejected_mileage)
        if window:
            evidence = window.evidence(evidence)
        if pending:
            logger.info("1C form declined before Save (stage=%s, status_after_selection=%s, status_after_fill=%s)",
                        evidence.failure_stage, _status_matches(form.status_after_selection, plan.header.status),
                        _status_matches(form.status_after_fill, plan.header.status))
    return FillResult(tuple(filled), tuple(pending), save_evidence=evidence)


def _read_order_status(form) -> str | None:
    from playwright.sync_api import Error as BrowserError

    try:
        field = form.field("СтатусЗаявки")
        if field.count() == 1:
            return field.input_value(timeout=1000).strip() or None
    except BrowserError:
        pass
    return None


def _status_matches(shown: str | None, expected: str) -> bool:
    return shown is not None and _named(shown, expected)


def _read_vehicle(form) -> _VehicleSelection | None:
    vehicle, model = form.field("ТС1"), form.field("Модель")
    if vehicle.count() != 1 or model.count() != 1:
        return None
    return _VehicleSelection(_vehicle_presentation(vehicle.input_value()), normalize_vehicle_model(model.input_value()))


def _select_order_status(form, status, vehicle, *, supplier_pdf):
    form.check()
    field = form.field("СтатусЗаявки")
    if field.count() != 1:
        return False
    original_field = field.element_handle(timeout=1000)
    if original_field is None:
        return False
    try:
        original = original_field.input_value(timeout=1000).strip()
        retry_context = None
        for attempt in range(2):
            if _read_vehicle(form) != vehicle:
                raise OneCReadError("Транспортное средство изменилось при выборе статуса заказ-наряда.")
            selected = form.select_reference("СтатусЗаявки", status, lambda value: _named(value, status),
                                             supplier_status=supplier_pdf,
                                             photo_status_editor=None if supplier_pdf else original_field,
                                             photo_retry_context=retry_context)
            form.check()
            if _read_vehicle(form) != vehicle:
                raise OneCReadError("Транспортное средство изменилось при выборе статуса заказ-наряда.")
            if selected:
                return _status_matches(_read_order_status(form), status)
            if attempt or not form.status_reference_unapplied or field.count() != 1:
                return False
            # Retry only on the same editor after 1C has left the original status in place.
            if not original_field.evaluate("""(e, [rootId, pageId, editorId])=>e.isConnected && e.id === editorId &&
                e.closest('[id="' + rootId + '"]')?.closest('[id="' + pageId + '"]') &&
                e.getClientRects().length > 0 && getComputedStyle(e).visibility === 'visible' &&
                e !== e.ownerDocument.activeElement""",
                                           [f"{form.prefix}_container", form.page_id, f"{form.prefix}_СтатусЗаявки_i0"]):
                return False
            if original_field.input_value(timeout=1000).strip() != original:
                return False
            if not supplier_pdf:
                scope = f'[id="{form.page_id}"] [id="{form.prefix}_container"]'
                retry_context = {
                    "scope": scope,
                    "tab": f'[id="{form.tab_id}"].openedItem.select',
                    "fields": {f'{scope} [id="{form.prefix}_{suffix}_i0"]': form.field(suffix).input_value()
                               for suffix in ("ТС1", "Модель")},
                }
        return False
    finally:
        original_field.dispose()


def _select_vehicle(form, header, *, can_resolve_open_order=True) -> _VehicleSelection | None:
    if not header.plate:
        return None
    form.step = _VEHICLE_SELECTION_STEP
    form.vehicle_choice = None
    form.vehicle_model_before_choice = None
    expected_certificate = header.recovered_plate_certificate

    def matches_vehicle(value):
        plate, certificate = _vehicle_presentation(value)
        return plate == header.plate and (not expected_certificate or certificate == expected_certificate)

    try:
        chosen = form.select_reference("ТС1", header.plate, matches_vehicle, retry_vehicle=bool(expected_certificate))
        if (can_resolve_open_order and form.resolve_open_order
                and form.vehicle_choice and matches_vehicle(form.vehicle_choice)):
            from playwright.sync_api import TimeoutError as BrowserTimeout

            # The accepted click can dismiss the vehicle list before 1C opens the native question.
            try:
                form.frame.locator("#modalSurface:visible").first.wait_for(state="visible", timeout=1000)
            except BrowserTimeout:
                pass
        form.check()
    except AdditionalWindow as window:
        chosen = form.vehicle_choice
        if not window.open_order_number:
            raise
        if not can_resolve_open_order:
            logger.info("1C recognized open order question not handled (reason=operation_unconfirmed)")
            raise
        if not form.resolve_open_order:
            logger.info("1C recognized open order question not handled (reason=resolution_not_authorized)")
            raise
        if not (chosen and matches_vehicle(chosen)):
            logger.info("1C recognized open order question not handled (reason=vehicle_selection_unconfirmed)")
            raise
        form.resolve_open_order(form, window, chosen)
        # Some layouts leave the attempted reference unapplied after returning from the old order.
        restored = _read_vehicle(form)
        if restored is None or restored.presentation != _vehicle_presentation(chosen):
            expected = _vehicle_presentation(chosen)
            chosen = form.select_reference("ТС1", header.plate, lambda value: _vehicle_presentation(value) == expected)
    if not chosen:
        if expected_certificate:
            raise OneCReadError("Не удалось однозначно выбрать машину 1С по полному номеру и СТС.")
        return None
    selected = _read_vehicle(form)
    if selected is None:
        raise OneCReadError("Не удалось подтвердить выбранный автомобиль в новой форме 1С.")
    chosen_presentation = _vehicle_presentation(chosen)
    if expected_certificate and selected.presentation[1] != expected_certificate:
        raise OneCReadError("СТС выбранной машины в 1С отличается от карточки, по которой восстановлен госномер. "
                            "Проверьте автомобиль перед записью.")
    if (selected.presentation[0] != header.plate
            or chosen_presentation[1] and selected.presentation != chosen_presentation):
        raise OneCReadError("Транспортное средство изменилось после выбора в справочнике 1С.")
    expected_model = normalize_vehicle_model(header.material_vehicle_model)
    if expected_model and selected.model != expected_model:
        raise OneCReadError("Модель автомобиля в 1С отличается от модели, по которой подобрано масло. "
                            "Проверьте масло и подготовьте заказ повторно.")
    return selected


def _fill_fields_into(form, plan, filled, pending, row_proofs):
    header = plan.header

    def record(label, verified):
        (filled if verified else pending).append(label)

    def choice(label, suffix, name):
        form.step = label
        if suffix == "СтатусЗаявки" and (plan.supplier_pdf or (plan.target_base == "Alpha" and row_proofs is not None)):
            ok = _select_order_status(form, name, form.vehicle_selection, supplier_pdf=plan.supplier_pdf)
        else:
            ok = form.select_reference(suffix, name, lambda s: _named(s, name))
        record(label, ok)
        return ok

    if plan.supplier_pdf and (
        plan.works or plan.materials or plan.supplier_materials or plan.payable_total != 0
        or not supplier_references_match(plan)
        or header.operation != "Ремонт на своем СТО" or header.contractor or header.contract
    ):
        raise OneCReadError("План PDF ДЕМОСЕРВИС устарел. Подготовьте заказ к записи повторно.")
    if filled:
        # A held early refusal stopped before any work/material rows were entered.
        # Re-read the completed portion; selecting a vehicle again can reset its dependants.
        form.rejected_mileage = None
        form.failure_stage = None
        form.check()
        vehicle = form.vehicle_selection
        if vehicle is None or _read_vehicle(form) != vehicle:
            raise OneCReadError("Изменилась машина в открытой форме. Бот не продолжил заполнение.")
        for label, suffix, matches in _header_checks(header, vehicle):
            if label in filled:
                field = form.field(suffix)
                if field.count() != 1 or not matches(field.input_value()):
                    raise OneCReadError("Изменились реквизиты открытой формы. Бот не продолжил заполнение.")
    else:
        operation_selected = choice("Тип операции", "ТипОперации", header.operation)
        if plan.supplier_pdf and not operation_selected:
            raise OneCReadError("Не удалось выбрать в новой форме ремонт на своём СТО.")
        vehicle = form.vehicle_selection = _select_vehicle(form, header, can_resolve_open_order=bool(operation_selected))
        record("Транспортное средство", vehicle is not None)
        if vehicle is None:
            return
        filled.append("Модель автомобиля")
        if not plan.supplier_pdf:
            if choice("Контрагент", "Контрагент", header.contractor):
                choice("Договор", "ДоговорКонтрагента", header.contract)
            else:
                pending.append("Договор — требуется выбор контрагента")
            choice("Тип цен", "ТипЦен", header.price_type)
        if not choice("Статус заказ-наряда", "СтатусЗаявки", header.status):
            form.failure_stage = "выбор статуса"
        if row_proofs is not None:
            form.status_after_selection = _read_order_status(form)
        if plan.supplier_pdf:
            for label, suffix, name in _warehouse_and_station(header):
                if plan.target_base == "Beta":
                    form.step = label
                    form.check()
                    field = form.field(suffix)
                    record(label, field.count() == 1 and field.input_value(timeout=1000) == "")
                else:
                    choice(label, suffix, name)
        form.step = "проверка даты"
        date_field = form.field("Дата")
        form.check()
        record("Дата внесения", date_field.count() == 1 and
               date_field.input_value().split(" ")[0] == header.date.strftime("%d.%m.%Y"))
    form.step = "заполнение пробега"
    mileage_filled = bool(header.mileage and form.number(
        "Пробег", header.mileage, observe_mileage_rejection=row_proofs is not None and not pending,
    ))
    if form.rejected_mileage is not None:
        form.failure_stage = form.step
        pending.append("1С не приняла введённый пробег.")
        return
    record("Пробег", mileage_filled)
    form.step = "заполнение причины обращения"
    record("Причина обращения", form.reason(header.reason))
    if header.maintenance:
        form.step = "проверка отметок ТО"
        # 1C may add a paid maintenance job and workshop oil when ТО is selected.
        source_prices_complete = (
            bool(plan.works) and plan.payable_total == sum(work.amount for work in plan.works)
            and all(issue.code == "review_required" or issue.code.endswith("_unmapped") for issue in plan.issues)
        )
        if plan.supplier_pdf or header.service_without_separate_charge or source_prices_complete:
            maintenance = remove_automatic_maintenance_rows(form, lambda: select_maintenance(form), pending)
        else:
            maintenance = select_maintenance(form)
        record("Отметки ТО и «Техническое Обслуживание»", maintenance)
    if not plan.supplier_pdf and not choice("Склад", "Склад", header.warehouse):
        # Vehicle, contractor and maintenance can refresh the default warehouse.
        # Retry on the general page before opening either materials grid.
        if not form.select_reference("Склад", header.warehouse, lambda s: _named(s, header.warehouse)):
            return
        pending.remove("Склад")
        filled.append("Склад")
    if _read_vehicle(form) != vehicle:
        raise OneCReadError("Транспортное средство или модель изменились перед заполнением работ и материалов.")
    form.step = "заполнение работ и материалов"
    pending_before_rows = len(pending)
    if row_proofs is None:
        fill_rows(form, plan, filled, pending)
    else:
        fill_rows(form, plan, filled, pending, row_proofs=row_proofs)
    if len(pending) > pending_before_rows and form.failure_stage is None:
        form.failure_stage = form.step
    form.check()
    form.step = "итоговая проверка формы"
    general = form.frame.locator(f'[id="thpage_{form.prefix}_ОбщиеДанные"]:visible')
    general.click(timeout=3500)
    form.field("ПричинаОбращения").wait_for(state="visible", timeout=4500)
    form.check()
    if row_proofs is not None:
        form.status_after_fill = _read_order_status(form)
    if plan.supplier_pdf and not _supplier_references_empty(form):
        pending.append("Для ремонта по PDF контрагент и договор должны быть пустыми.")
    if plan.supplier_pdf:
        _supplier_financial_values(form)
    # Selecting a vehicle or supplier can refresh dependent fields asynchronously.
    # Use the final presentations from the reopened general tab in the report.
    for label, suffix, matches in _header_checks(header, vehicle):
        if label not in filled:
            continue
        field = form.field(suffix)
        shown = field.input_value() if field.count() == 1 else None
        if shown is None or not matches(shown):
            if suffix == "Пробег" and shown is not None and row_proofs is not None and not pending:
                form.observe_mileage_replacement(field, shown, header.mileage)
            filled.remove(label)
            pending.append(label + " — значение изменилось при перечитывании формы")
    if plan.payable_total is not None:
        total = form.order_total()
        if total == plan.payable_total:
            filled.append("Итого в форме 1С")
        elif total is None:
            pending.insert(0, "Итого — не удалось прочитать сумму в форме 1С")
        else:
            shown = f"{total:,.2f}".replace(",", " ").replace(".", ",")
            expected = f"{plan.payable_total:,.2f}".replace(",", " ").replace(".", ",")
            pending.insert(0, f"Итого в 1С {shown} ₽, к внесению {expected} ₽")
    pending.extend(plan.source_warnings)


_SUPPLIER_EMPTY_REFERENCES = ("Контрагент", "ДоговорКонтрагента")


def _money_value(value):
    try:
        result = Decimal("".join(value.split()).replace(",", "."))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def _labeled_general_field(form, label):
    scope = form.frame.locator(f'[id="{form.page_id}"]:visible')
    words = r"\s+".join(map(re.escape, label.split()))
    caption = scope.locator(f'[id^="{form.prefix}_"][id$="#title_text"]:visible').filter(
        has_text=re.compile(rf"^\s*{words}\s*:?\s*$", re.I),
    )
    if caption.count() != 1:
        raise OneCReadError(f"В новой форме 1С не удалось определить поле «{label}».")
    field_id = caption.get_attribute("id").removesuffix("#title_text") + "_i0"
    field = scope.locator(f'[id="{field_id}"]:visible')
    if field.count() != 1:
        raise OneCReadError(f"В новой форме 1С не удалось прочитать поле «{label}».")
    return field_id, field


def _supplier_financial_values(form):
    """Bind the zero amounts and empty write-off field to this document's native captions."""
    values = {}
    for label in (
        "Предварительная стоимость", "Стоимость работ", "Стоимость материалов заказчика",
        "Стоимость материалов СТО", "Стоимость материалов СТО без скидок и наценок", "Списание",
    ):
        field_id, field = _labeled_general_field(form, label)
        value = field.input_value(timeout=1000)
        matches = not value.strip() if label == "Списание" else _money_value(value) == 0
        if not matches:
            raise OneCReadError(f"Значение поля «{label}» не соответствует заказу из PDF.")
        values[field_id] = value
    return values


def _supplier_references_empty(form):
    page = form.frame.locator(f'[id="{form.page_id}"]:visible')
    return page.count() == 1 and page.evaluate("""(page, ids) => ids.every(id => {
        const fields = page.querySelectorAll('[id="' + id + '"]');
        return fields.length === 0 || (fields.length === 1 && fields[0].value?.trim() === '');
    })""", [f"{form.prefix}_{suffix}_i0" for suffix in _SUPPLIER_EMPTY_REFERENCES])


def _warehouse_and_station(header):
    return (
        ("Склад", "Склад", header.warehouse),
        ("СТО", "СтанцияТехОбслуживания", header.station),
    )


def _header_checks(header, vehicle):
    reference_fields = (
        ("Тип операции", "ТипОперации", header.operation),
        ("Контрагент", "Контрагент", header.contractor),
        ("Договор", "ДоговорКонтрагента", header.contract),
        *_warehouse_and_station(header),
        ("Тип цен", "ТипЦен", header.price_type),
        ("Статус заказ-наряда", "СтатусЗаявки", header.status),
    )
    checks = [(label, suffix, lambda value, n=name: value == "" if n == "" else _named(value, n))
              for label, suffix, name in reference_fields if name is not None]
    checks.extend((
        ("Транспортное средство", "ТС1", lambda v: _vehicle_presentation(v) == vehicle.presentation),
        ("Модель автомобиля", "Модель", lambda v: normalize_vehicle_model(v) == vehicle.model),
        ("Дата внесения", "Дата", lambda v: v.partition(" ")[0] == header.date.strftime("%d.%m.%Y")),
        ("Пробег", "Пробег", lambda v: "".join(v.split()) == str(header.mileage)),
        ("Причина обращения", "ПричинаОбращения", lambda v: v == header.reason),
    ))
    return checks
