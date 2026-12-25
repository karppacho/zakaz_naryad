"""Resolve the native open-order question without replacing the new draft."""

import logging
import re
import time
from contextlib import suppress

from playwright.sync_api import Error as BrowserError

from zakaz.domain import normalize_vehicle_model
from zakaz.one_c_fill_evidence import SaveEvidence, is_completed_status
from zakaz.one_c_fill_form import (
    _OPEN_ORDER_DOM,
    _OPEN_ORDER_PROMPT,
    _TABS,
    _additional_window,
    _check_open_orders,
    _labeled_general_field,
    _NewForm,
    _read_vehicle,
    _vehicle_presentation,
    _VehicleSelection,
)
from zakaz.one_c_search import OrderCandidate
from zakaz.one_c_worker import OneCReadError

logger = logging.getLogger(__name__)

_STATUS = "Ремонт завершен"
_MODAL = "#modalSurface:visible"
_OPEN_ORDER_CLICK = r"""(modal, {shown, pattern, tabId, pageId, formId, token}) => {
""" + _OPEN_ORDER_DOM + r"""
    const snapshot = modal[questionKey];
    if (!token || snapshot?.token !== token) return {reason: 'question_snapshot_changed'};
    const questions = snapshot.questions.map(ref => ref.deref());
    const [question] = questions;
    const sameQuestions = () => modal[questionKey] === snapshot &&
        questions.every(q => active(q) && q.parentElement === snapshot.parent.deref() && clean(q.innerText) === shown &&
            (snapshot.panel ? owner(q) === snapshot.panel.deref() : !owner(q)));
    if (!sameQuestions()) return {reason: 'question_changed'};
    const compact = text => clean(text).replace(/\s+/g, '');
    const nativeChoice = '.press.pressButton,.press.pressCommand';
    const choices = 'button,a,[role="button"],input[type="button"],input[type="submit"],' +
        'input[type="reset"],input[type="image"],' + nativeChoice;
    const declaredDialog = question.closest(dialogs);
    const enabled = el => !el.closest(':disabled,[aria-disabled="true"],.disabled');
    const page = snapshot.page?.deref(), form = snapshot.form?.deref();
    const modals = () => [...document.querySelectorAll('#modalSurface')].filter(active);
    const tab = snapshot.tab?.deref();
    const sameForm = () => {
        if (!active(page) || document.getElementById(pageId) !== page) return false;
        const forms = page.querySelectorAll(`[id="${formId}"]`);
        return forms.length === 1 && forms[0] === form;
    };
    const draftSelected = () => {
        const selected = selectedTabs();
        return tab?.id === tabId && selected.length === 1 && selected[0] === tab;
    };
    if (!draftSelected()) return {reason: 'draft_tab_changed'};
    if (!sameForm()) return {reason: 'draft_form_changed'};
    if (modals().length !== 1 || modals()[0] !== modal) return {reason: 'backdrop_changed'};

    const anotherQuestionVisible = () => {
        const openingWord = shown.split(' ', 1)[0];
        const orderQuestion = new RegExp(pattern);
        const texts = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
        for (let node = texts.nextNode(); node; node = texts.nextNode()) {
            const text = clean(node.nodeValue);
            if (!text || (!text.includes(openingWord) && !openingWord.startsWith(text))) continue;
            const parent = node.parentElement;
            if (!active(parent) || questions.some(q => q.contains(parent))) continue;
            // A second panel can reuse the same backdrop, with the wording split across elements.
            for (let container = parent; container && !questions.some(q => container.contains(q)); container = container.parentElement) {
                if (active(container) && orderQuestion.test(clean(container.innerText))) return true;
            }
        }
        return false;
    };
    const anotherNativeDialogVisible = panel => {
        const answersByPanel = new Map();
        for (const control of document.querySelectorAll(choices)) {
            if (!active(control) || panel.contains(control) || page.contains(control)) continue;
            const answer = clean(control.innerText || control.value);
            if (answer !== 'Да' && answer !== 'Нет') continue;
            for (let parent = control.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
                if (parent.contains(panel) || parent.contains(page)) break;
                if (!nativePanel(parent) && !parent.matches('.cloud.panelsBorder')) continue;
                const answers = answersByPanel.get(parent) ?? new Set();
                answers.add(answer);
                if (answers.size === 2) return true;
                answersByPanel.set(parent, answers);
            }
        }
        return false;
    };
    const ownsDialog = panel => {
        if (snapshot.panel && panel !== snapshot.panel.deref()) return false;
        if (!active(panel) || panel.contains(page) || (declaredDialog && !declaredDialog.contains(panel))) return false;
        if (modal.contains(panel)) return true;
        if (panel.contains(modal)) return false;
        return panel.matches(dialogs) || nativePanel(panel);
    };
    let shape = {panels: 0, controls: 0, nativeControls: 0, roots: 0, enabled: 0, headers: 0};
    const readChoices = (panel, observeShape = false) => {
        if (!ownsDialog(panel) || !sameQuestions() ||
            questions.some(q => !panel.contains(q) || q.closest(dialogs) !== declaredDialog))
            return null;
        const controls = [...panel.querySelectorAll(choices)].filter(active);
        const enabledControls = controls.filter(el => enabled(el) && el.closest(dialogs) === declaredDialog);
        const roots = controls.filter(el => !controls.includes(el.parentElement.closest(choices)));
        const headers = [...panel.querySelectorAll('.frameTopline .toplineBox')].filter(active);
        if (observeShape) shape = {
            panels: shape.panels + 1, controls: controls.length, roots: roots.length,
            nativeControls: controls.filter(el => el.matches(nativeChoice)).length,
            enabled: enabledControls.length, headers: headers.length,
        };
        if (roots.length !== 2 || enabledControls.length !== controls.length) return null;
        const target = wrapper => {
            const nested = controls.filter(el => el !== wrapper && wrapper.contains(el));
            if (!nested.length) return wrapper;
            // Some native controls wrap one real button. Both must show the same answer.
            if (nested.length !== 1 || !wrapper.matches(nativeChoice) || wrapper.matches('button,a') ||
                !nested[0].matches('button,[role="button"]') || nested[0].matches('a') ||
                clean(nested[0].innerText) !== clean(wrapper.innerText))
                return null;
            return nested[0];
        };
        const yesRoot = roots.find(el => clean(el.innerText) === 'Да');
        const noRoot = roots.find(el => clean(el.innerText) === 'Нет');
        const yes = yesRoot && target(yesRoot);
        const no = noRoot && target(noRoot);
        if (!yes || !no || getComputedStyle(yes).pointerEvents === 'none' ||
            getComputedStyle(no).pointerEvents === 'none') return null;
        // aria-hidden/transparent copies can still be present in panel.innerText.
        const copies = snapshot.copies.map(ref => ref.deref()).filter(q =>
            q && panel.contains(q) && !active(q) && clean(q.innerText) === shown);
        const caption = headers.length === 1 && ['1С:Предприятие', 'Вопрос'].includes(clean(headers[0].innerText))
            ? headers : [];
        const parts = [...questions, ...copies, ...roots, ...caption].sort(
            (a, b) => a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1,
        );
        if (compact(panel.innerText) !== parts.map(el => compact(el.innerText)).join('')) return null;
        return {yes, no, yesRoot, noRoot};
    };
    for (let panel = question.parentElement; panel && panel !== document.body; panel = panel.parentElement) {
        const buttons = readChoices(panel, true);
        if (!buttons) continue;
        const {yes, no, yesRoot, noRoot} = buttons;
        const key = Symbol.for('zakaz.openOrderClick');
        if (yes[key]) return {reason: 'confirmation_already_armed'};
        const receipt = {clicked: false};
        const otherDialogVisible = () => [...document.querySelectorAll(dialogs)].some(
            dialog => active(dialog) && !dialog.contains(panel),
        ) || anotherNativeDialogVisible(panel);
        receipt.ready = () => {
            const currentModals = modals();
            const currentButtons = readChoices(panel);
            return !receipt.clicked && !receipt.blocked && draftSelected() && sameForm() && currentModals.length === 1
                && currentModals[0] === modal && currentButtons?.yes === yes && currentButtons.no === no
                && currentButtons.yesRoot === yesRoot && currentButtons.noRoot === noRoot
                && !otherDialogVisible() && !anotherQuestionVisible();
        };
        const guard = event => {
            const path = event.composedPath();
            const ownsTarget = path.includes(yesRoot);
            // A replacement panel can receive pointerup/mouseup outside the old event path.
            if (!ownsTarget && (!receipt.started || receipt.clicked)) return;
            if (!ownsTarget || !path.includes(yes) || !event.isTrusted || !receipt.ready()) {
                receipt.blocked = true;
                event.preventDefault();
                event.stopImmediatePropagation();
                return;
            }
            if (event.type === 'pointerdown') receipt.started = true;
            if (event.type === 'click') receipt.clicked = true;
        };
        const events = ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'];
        for (const type of events) window.addEventListener(type, guard, true);
        receipt.clear = () => {
            for (const type of events) window.removeEventListener(type, guard, true);
            delete yes[key];
        };
        yes[key] = receipt;
        return yes;
    }
    return {reason: 'answer_buttons_unverified', shape};
}"""
_UNKNOWN_MODELS = {
    "", "-", "—", "?", "Н/Д", "N/A", "UNKNOWN", "НЕИЗВЕСТНО", "НЕИЗВЕСТНА",
    "НЕ УКАЗАНО", "НЕ УКАЗАНА", "НЕ ОПРЕДЕЛЕНО", "НЕ ОПРЕДЕЛЕНА",
}


def _caption(value):
    return " ".join((value or "").split())


def _selected(frame):
    return frame.locator(f"{_TABS}.select:visible")


def _root(frame, page_id, *, allow_loading=False):
    fields = frame.locator(f'[id="{page_id}"]:visible [id$="_ТС1_i0"]:visible')
    count = fields.count()
    if allow_loading and not count:
        return None
    if count == 1:
        prefix = fields.get_attribute("id").partition("_")[0]
        if re.fullmatch(r"form\d+", prefix):
            return prefix
    raise OneCReadError("Не подтверждены поля карточки заказ-наряда.")


class _ExistingOrderForm(_NewForm):
    """Use the native reference picker but bind every operation to this older order."""

    def __init__(self, draft, prefix, tab_id, page_id, heading, presentation):
        super().__init__(draft.page, draft.frame, prefix, tab_id, page_id, draft.cancelled)
        self.heading = heading
        self.presentation = presentation
        self.expected_model = ""
        self.step = "изменение статуса старого заказ-наряда"

    def _check_identity(self, *, allow_picker=False):
        if _additional_window(self.frame, self.step):
            raise OneCReadError("1С открыла дополнительное окно при изменении старого заказа.")
        self.captions()
        self.prefix = _root(self.frame, self.page_id)
        field = self.field("ТС1")
        if field.count() != 1 or _vehicle_presentation(field.input_value()) != self.presentation:
            raise OneCReadError("Машина в старом заказе не совпала с выбранной для нового заказа.")
        if self.expected_model:
            self.model_value()

    def model_value(self):
        field = self.field("Модель")
        if field.count() != 1:
            raise OneCReadError("Не удалось подтвердить модель машины старого заказа в 1С.")
        value = field.input_value()
        if self.expected_model and normalize_vehicle_model(value) != self.expected_model:
            raise OneCReadError("Модель машины старого заказа в 1С не совпала с подтверждённой моделью нового заказа.")
        return value

    def captions(self):
        tab = _selected(self.frame)
        scope = self.frame.locator(f'[id="{self.page_id}"]:visible')
        title = scope.locator(".toplineBoxTitle:visible")
        if (tab.count() != 1 or tab.get_attribute("id") != self.tab_id or title.count() != 1):
            raise OneCReadError("Активная карточка старого заказа изменилась.")
        tab_caption = tab.locator(":scope > .openedItemTitle:visible")
        texts = tuple(filter(None, map(_caption, (
            tab.get_attribute("title"), title.get_attribute("title"), title.inner_text(timeout=750),
            tab_caption.inner_text(timeout=750) if tab_caption.count() == 1 else tab.inner_text(timeout=750),
        ))))
        if (not texts or any(text not in (self.heading, self.heading + " *") for text in texts)
                or not tab.get_attribute("title") or not title.get_attribute("title")):
            raise OneCReadError("Номер или дата открытого заказа не совпали с вопросом 1С.")
        return texts

    def status_suffix(self, *, allow_open_general=False):
        self.check()
        if allow_open_general and self.field("СтатусЗаявки").count() == 0:
            general = self.frame.locator(f'[id="thpage_{self.prefix}_ОбщиеДанные"]:visible')
            if general.count() == 1 and _caption(general.inner_text()) == "Общие данные":
                general.click(timeout=1500)
                self.check()
        field = self.field("СтатусЗаявки")
        if field.count() == 1:
            return "СтатусЗаявки"
        field_id, _ = _labeled_general_field(self, "Статус заказ-наряда")
        return field_id.removeprefix(self.prefix + "_").removesuffix("_i0")


def _expected_old_model(draft, header, presentation):
    oil_model = normalize_vehicle_model(header.material_vehicle_model)
    if oil_model and oil_model in _UNKNOWN_MODELS:
        raise OneCReadError("Не подтверждена модель автомобиля, по которой подобрано масло.")
    # A typed plate or a model left there from before the pick confirms nothing.
    draft._check_identity(allow_modal=True)
    selected = _read_vehicle(draft)
    before = draft.vehicle_model_before_choice
    current_model = ""
    if (selected is not None and selected.presentation == presentation and before is not None
            and selected.model not in _UNKNOWN_MODELS and selected.model != normalize_vehicle_model(before)):
        current_model = selected.model
    if oil_model and current_model and current_model != oil_model:
        raise OneCReadError("Модель выбранной машины в 1С не совпала с моделью подбора масла. Бот не менял старый заказ.")
    if re.fullmatch(r"[0-9]{10}", presentation[1]):
        return oil_model
    if not current_model:
        raise OneCReadError("1С не подтвердила модель выбранной машины. Бот не менял старый заказ.")
    plan_model = normalize_vehicle_model(header.model)
    if not oil_model and plan_model not in _UNKNOWN_MODELS and plan_model != current_model:
        raise OneCReadError("Модель выбранной машины в 1С не совпала с моделью в плане. Бот не менял старый заказ.")
    return current_model


def _open_old_card(draft, window, presentation):
    frame = draft.frame
    parameters = dict(shown=window.shown, pattern=_OPEN_ORDER_PROMPT.pattern, tabId=draft.tab_id,
                      pageId=draft.page_id, formId=f"{draft.prefix}_container", token=window.question_token)
    modal = frame.locator(_MODAL)
    deadline = time.monotonic() + 3.5
    while True:
        if draft.cancelled.is_set():
            raise OneCReadError("Заполнение отменено до открытия старого заказа.")
        draft._check_identity(allow_modal=True)
        if modal.count() != 1:
            logger.info("1C open order confirmation declined (reason=backdrop_changed)")
            raise window
        handle = modal.evaluate_handle(_OPEN_ORDER_CLICK, parameters, timeout=500)
        button = handle.as_element()
        if button:
            break
        try:
            diagnostic = handle.json_value()
        finally:
            handle.dispose()
        reason = diagnostic["reason"]
        if reason != "answer_buttons_unverified" or time.monotonic() >= deadline:
            if shape := diagnostic.get("shape"):
                logger.info("1C open order confirmation declined (reason=%s, panels=%d, controls=%d, "
                            "native_controls=%d, roots=%d, enabled=%d, headers=%d)", reason, shape["panels"],
                            shape["controls"], shape["nativeControls"], shape["roots"], shape["enabled"], shape["headers"])
            else:
                logger.info("1C open order confirmation declined (reason=%s)", reason)
            raise window
        draft.page.wait_for_timeout(75)

    # A click timeout does not justify clicking a confirmation again.
    try:
        old_tabs = set(frame.locator(_TABS).evaluate_all("els => els.map(el => el.id)"))
        draft._check_identity(allow_modal=True)
        if modal.count() != 1 or not button.evaluate("el => el[Symbol.for('zakaz.openOrderClick')]?.ready()"):
            logger.info("1C open order confirmation declined (reason=confirmation_changed_before_click)")
            raise window
        if draft.cancelled.is_set():
            raise OneCReadError("Заполнение отменено до нажатия «Да».")
        with suppress(BrowserError):
            button.click(timeout=1800)
        if not button.evaluate("el => el[Symbol.for('zakaz.openOrderClick')]?.clicked"):
            logger.info("1C open order confirmation declined (reason=confirmation_click_unconfirmed)")
            raise window
        logger.info("1C open order confirmation clicked")
    finally:
        with suppress(BrowserError):
            button.evaluate("el => el[Symbol.for('zakaz.openOrderClick')]?.clear()")
        button.dispose()
    deadline = time.monotonic() + 6
    opening_card = None
    order = OrderCandidate(window.open_order_number, window.open_order_date, presentation[0])
    heading_prefix = f"Заказ-наряд {order.number} от "
    while not draft.cancelled.is_set() and time.monotonic() < deadline:
        tab = _selected(frame)
        if frame.locator(_MODAL).count() == 0 and tab.count() == 1:
            tab_id = tab.get_attribute("id")
            if opening_card is not None and tab_id != opening_card[0]:
                raise OneCReadError("Активная вкладка старого заказа изменилась во время загрузки.")
            if tab_id != draft.tab_id:
                if tab_id in old_tabs:
                    raise OneCReadError("1С переключилась на уже открытую вкладку. Бот её не менял.")
                title = frame.locator(".toplineBoxTitle:visible")
                if title.count() == 1:
                    page_id = title.evaluate("el => el.closest('[id^=page]')?.id", timeout=750)
                    if re.fullmatch(r"page\d+", page_id or "") and page_id != draft.page_id:
                        heading = _caption(tab.get_attribute("title")).removesuffix(" *")
                        if (not heading.startswith(heading_prefix)
                                or not order.matches_heading(order.number, heading.removeprefix(heading_prefix))):
                            raise OneCReadError("Номер или дата открытого заказа не совпали с вопросом 1С.")
                        if opening_card is not None and (page_id, heading) != opening_card[1:]:
                            raise OneCReadError("Активная карточка старого заказа изменилась во время загрузки.")
                        opening_card = (tab_id, page_id, heading)
                        # The tab and heading can appear before the vehicle field. Never wait through
                        # inconsistent tab/heading/vehicle values, only through missing fields.
                        prefix = _root(frame, page_id, allow_loading=True)
                        card = _ExistingOrderForm(draft, prefix, tab_id, page_id, heading, presentation)
                        if prefix is not None:
                            card.check()
                            return card
                        card.captions()
        draft.page.wait_for_timeout(100)
    raise OneCReadError("1С не подтвердила открытие старого заказа из вопроса.")


def _save_status(card, draft, window, mileage, expected_model, checkpoint):
    from zakaz.one_c_test_save import _save_command, _unchanged_command

    # Let read-only navigation expose the fields before requiring the model for edits.
    suffix = card.status_suffix(allow_open_general=True)
    card.expected_model = expected_model
    card.check()
    if is_completed_status(card.field(suffix).input_value()):
        raise OneCReadError("В старом заказе уже стоит «Ремонт завершен». Бот его не перезаписывал.")
    if not card.select_reference(suffix, _STATUS, is_completed_status):
        raise OneCReadError("В старом заказе не удалось выбрать «Ремонт завершен».")
    suffix = card.status_suffix()
    fields = {f"{card.prefix}_{name}_i0": card.field(name).input_value() for name in (suffix, "ТС1")}
    if _vehicle_presentation(fields[f"{card.prefix}_ТС1_i0"]) != card.presentation:
        raise OneCReadError("Машина в старом заказе не совпала с выбранной для нового заказа.")
    if not is_completed_status(fields[f"{card.prefix}_{suffix}_i0"]) or not any(
        text.endswith(" *") for text in card.captions()
    ):
        raise OneCReadError("Не подтверждено изменение статуса старого заказа до записи.")
    command = _save_command(card)
    if command is None:
        raise OneCReadError("В старом заказе недоступна команда «Записать».")
    try:
        command.click(trial=True, timeout=1500)
        model = card.model_value()
        if card.expected_model:
            fields[f"{card.prefix}_Модель_i0"] = model
        if not _unchanged_command(command, card, fields, (), existing_heading=card.heading):
            raise OneCReadError("Старый заказ изменился перед записью.")
        number = window.open_order_number
        evidence = SaveEvidence(mileage, closing_order_number=number, closing_order_date=window.open_order_date,
                                closing_order_certificate=card.presentation[1],
                                closing_order_model=normalize_vehicle_model(model))
        if not checkpoint(evidence, None):
            raise OneCReadError(f"Очередь не разрешила запись старого заказ-наряда {number}. Проверьте его в 1С.")
        draft.closing_order_number = number
        card.check()
        if card.cancelled.is_set() or not command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')].arm()"):
            raise OneCReadError("Старая карточка изменилась до нажатия «Записать».")
        with suppress(BrowserError):
            command.click(timeout=1500, no_wait_after=True)
        if command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')]?.state") != "accepted":
            raise OneCReadError("Не подтверждено нажатие «Записать» в старом заказе.")
        deadline = time.monotonic() + 8
        while not card.cancelled.is_set() and time.monotonic() < deadline:
            card.check()
            if all(text == card.heading for text in card.captions()):
                if not is_completed_status(card.field(card.status_suffix()).input_value()):
                    break
                draft.closing_order_number, draft.closed_order_number = None, number
                if not checkpoint(SaveEvidence(mileage, closed_order_number=number), None):
                    raise OneCReadError("Очередь не подтвердила сохранение результата смены статуса.")
                logger.info("1C previous order status saved")
                return
            card.page.wait_for_timeout(120)
        raise OneCReadError("1С не подтвердила запись статуса старого заказа.")
    finally:
        with suppress(BrowserError):
            command.evaluate("el => el[Symbol.for('zakaz.saveClickCleanup')]?.()")
        command.dispose()


def resolve_open_order(draft, window, chosen, header, checkpoint):
    number = window.open_order_number
    if draft.closing_order_number or draft.closed_order_number:
        raise OneCReadError("1С снова предлагает открыть незакрытый заказ. Бот не будет повторять смену статуса.")
    draft_tab = draft.frame.locator(f'[id="{draft.tab_id}"]').element_handle(timeout=750)
    original = None
    phase = "vehicle_identity"
    try:
        presentation = _vehicle_presentation(chosen)
        expected_model = _expected_old_model(draft, header, presentation)
        phase = "open_old_card"
        # Keep the question's own references across the old card, even after the modal disappears.
        original = draft.frame.locator(_MODAL).evaluate_handle(
            "modal => modal[Symbol.for('zakaz.openOrderQuestion')]", timeout=750,
        )

        def verify_return():
            if not draft_tab.evaluate("""(tab, {snapshot, token, pageId, formId}) => {
                if (!tab.isConnected || snapshot?.token !== token || snapshot.tab?.deref() !== tab) return false;
                const page = document.getElementById(pageId);
                if (!page || snapshot.page?.deref() !== page) return false;
                const roots = page.querySelectorAll(`[id="${formId}"]`);
                return roots.length === 1 && roots[0] === snapshot.form?.deref();
            }""", dict(snapshot=original, token=window.question_token, pageId=draft.page_id,
                       formId=f"{draft.prefix}_container")):
                draft._close_token = None
                raise OneCReadError("Исходная форма нового заказа изменилась. Заполнение остановлено.")

        card = _open_old_card(draft, window, presentation)
        phase = "save_old_status"
        _save_status(card, draft, window, header.mileage, expected_model, checkpoint)
        phase = "return_to_draft"
        card.remember_owned_tab()
        if not card.close_owned_tab(saved_number=number):
            raise OneCReadError("Статус сохранён, но 1С не закрыла вкладку старого заказа.")
        verify_return()
        if draft.frame.locator(_MODAL).count():
            raise OneCReadError("1С открыла окно вместо возврата к новому заказу.")
        if not draft_tab.evaluate("el => el.classList.contains('select')"):
            draft_tab.click(timeout=1500)
        verify_return()
        if _root(draft.frame, draft.page_id) != draft.prefix:
            draft._close_token = None
            raise OneCReadError("Поля исходного заказа изменились. Заполнение остановлено.")
        draft.check()
    except OneCReadError as exc:
        logger.info("1C open order resolution stopped (phase=%s, error=%s)", phase, type(exc).__name__)
        raise
    except BrowserError as exc:
        logger.info("1C open order resolution stopped (phase=%s, error=%s)", phase, type(exc).__name__)
        raise OneCReadError(f"Не удалось завершить обработку старого заказ-наряда {number}. Проверьте форму 1С.") from exc
    finally:
        if original is not None:
            original.dispose()
        draft_tab.dispose()


def confirm_interrupted_closure(browser, header, prior, cancelled, checkpoint):
    """Check a possibly delivered old Save by reading its exact document, never by repeating it."""
    number, date, plate = prior.closing_order_number, prior.closing_order_date, header.plate
    if not (date and plate and prior.closing_order_model is not None and prior.closing_order_certificate is not None):
        raise OneCReadError("Недостаточно данных для сверки старого заказа. Бот не повторит запись.")
    _check_open_orders(browser._page(), browser.launcher)
    order = OrderCandidate(number, date, plate)
    vehicle = _VehicleSelection((plate, prior.closing_order_certificate), prior.closing_order_model)
    observed = browser.read_saved_order_fields(order, vehicle, cancelled)
    if not is_completed_status(observed.status):
        raise OneCReadError("Старый заказ не завершён в 1С. Проверьте его; бот не повторит запись.")
    if not checkpoint(SaveEvidence(header.mileage, closed_order_number=number, closed_order_verified_only=True), None):
        raise OneCReadError("Очередь не подтвердила результат сверки старого заказа.")
    return number
