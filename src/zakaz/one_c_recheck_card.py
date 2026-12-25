"""Verify an opened saved order and, when permitted, complete its empty PDF fields."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from zakaz.domain import normalize_vehicle_model
from zakaz.one_c_fill import FillPlan, supplier_references_match
from zakaz.one_c_fill_evidence import SavedReadback, observed_mileage
from zakaz.one_c_fill_form import (
    _SUPPLIER_EMPTY_REFERENCES,
    _header_checks,
    _labeled_general_field,
    _named,
    _NewForm,
    _read_vehicle,
    _supplier_financial_values,
    _supplier_references_empty,
)
from zakaz.one_c_save_rows import same_rows
from zakaz.one_c_search import OrderCandidate, validated_plate
from zakaz.one_c_test_save import _save_command, _unchanged_command
from zakaz.one_c_worker import OneCReadError

if TYPE_CHECKING:
    from playwright.sync_api import ElementHandle

    from zakaz.one_c_worker import _BrowserSession


_HEADING = re.compile(r"Заказ-наряд\s+№?\s*([0-9]{11})\s+от\s+(\d{2}\.\d{2}\.\d{4} \d{1,2}:\d{2}:\d{2})")
_REPAIRABLE = {
    "Склад": "warehouse",
    "СтанцияТехОбслуживания": "station",
    "СтатусЗаявки": "status",
    "Пробег": "mileage",
    "ПричинаОбращения": "reason",
}
_MAINTENANCE_MARKS = {"ТО", "Техническое Обслуживание"}
_SAVE_UNCONFIRMED = (
    "1С получила команду «Записать», но дозаполнение не подтверждено. Проверьте этот заказ-наряд в 1С."
)
_CARD_STATE = r"""(root, [tabId, pageId]) => {
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true}) &&
        [...el.getClientRects()].some(rect => rect.width > 0 && rect.height > 0);
    const one = (scope, selector) => {
        const nodes = [...scope.querySelectorAll(selector)].filter(visible);
        return nodes.length === 1 ? nodes[0] : null;
    };
    const page = document.getElementById(pageId);
    const bar = one(document, '[id="openedCell_cont"]');
    const tab = bar && one(bar, '.openedItem.dots.select');
    const title = one(document, '.toplineBoxTitle');
    if (!root.isConnected || !visible(page) || !page.contains(root) ||
        page.querySelectorAll('[id="' + root.id + '"]').length !== 1 ||
        tab?.id !== tabId || title?.id !== 'VW_' + pageId + 'headerTopLine_title' ||
        !page.contains(title) || [...document.querySelectorAll('#modalSurface')].some(visible)) return null;
    const caption = one(tab, ':scope > .openedItemTitle');
    const normalize = value => (value || '').replace(/\s+/g,' ').trim();
    const titles = [tab.title, caption?.innerText, title.title];
    if (normalize(title.innerText)) titles.push(title.innerText);
    const strip = value => normalize(value).replace(/\s*\*$/, '');
    const atSecond = value => strip(value).replace(/ (\d):(?=\d{2}:\d{2}$)/, ' 0$1:');
    const heading = strip(title.title);
    if (!heading || titles.some(value => atSecond(value) !== atSecond(heading))) return null;
    const badges = [...tab.querySelectorAll(':scope > .openedItemNumber')].filter(visible);
    const number = heading.match(/^Заказ-наряд\s+№?\s*(\d{11})\s+от\s+/)?.[1];
    if (badges.length) {
        if (badges.length !== 1 || normalize(badges[0].innerText) !== number ||
            normalize(tab.innerText) !== normalize(caption.innerText) + ' ' + number) return null;
    } else {
        if (atSecond(tab.innerText) !== atSecond(heading)) return null;
        titles.push(tab.innerText);
    }
    return {heading, dirty: titles.some(value => normalize(value).endsWith('*'))};
}"""
_MATCH_FIELDS = r"""(root, [pageId, expected]) => {
    const page = document.getElementById(pageId);
    return root.isConnected && page?.contains(root) && Object.entries(expected).every(([id, value]) => {
        const nodes = page.querySelectorAll('[id="' + id + '"]');
        if (value === null && nodes.length === 0) return true;
        return nodes.length === 1 && root.contains(nodes[0]) &&
            (value === null ? nodes[0].value?.trim() === '' : nodes[0].value === value);
    });
}"""
_REPAIR_MARKS = """root => [...root.querySelectorAll('.chipsItem')].map(e =>
    e.querySelector('.chipsTitle')?.textContent.trim() === e.title.trim() ? e.title.trim() : null).sort()
"""


@dataclass(frozen=True)
class _HeaderRead:
    values: dict[str, str | None]
    missing: dict[str, str]
    marks: tuple[str, ...]
    observed: SavedReadback


class _RecheckForm(_NewForm):
    """Keep the saved tab and document root fixed throughout native form operations."""

    def __init__(self, browser: _BrowserSession, form: _NewForm, order: OrderCandidate, root: ElementHandle):
        super().__init__(form.page, form.frame, form.prefix, form.tab_id, form.page_id, form.cancelled)
        self.browser, self.order, self.root = browser, order, root
        self.scope = form.frame.locator(f'[id="{form.page_id}"]:visible [id="{form.prefix}_container"]')
        self.step = "проверка сохранённого заказ-наряда"
        self.heading = self.state()[0]

    def field(self, suffix):
        return self.scope.locator(f'[id="{self.prefix}_{suffix}_i0"]:visible')

    def state(self) -> tuple[str, bool]:
        if self.cancelled and self.cancelled.is_set():
            raise OneCReadError("Проверка сохранённого заказ-наряда отменена.")
        if self.browser._page() is not self.page:
            raise OneCReadError("Во время проверки сменилась страница 1С.")
        state = self.root.evaluate(_CARD_STATE, [self.tab_id, self.page_id])
        match = _HEADING.fullmatch(state["heading"]) if state else None
        if not match or not self.order.matches_heading(*match.groups()):
            raise OneCReadError("Не подтверждены активная карточка, номер и дата заказ-наряда в 1С.")
        return state["heading"], state["dirty"]

    def _check_identity(self, *, allow_picker=False):
        if self.state()[0] != self.heading:
            raise OneCReadError("Изменился заголовок проверяемого заказ-наряда в 1С.")

    def repair_marks(self) -> tuple[str, ...]:
        root = self.scope.locator(f'[id="{self.prefix}_ТипыРемонтов"]')
        count = root.count()
        if count == 0:
            return ()
        marks = root.evaluate(_REPAIR_MARKS) if count == 1 else [None]
        if not all(marks) or len(marks) != len(set(marks)):
            raise OneCReadError("В заказ-наряде не удалось подтвердить отметки ремонта.")
        return tuple(marks)


def _validate_target(order: OrderCandidate, plan: FillPlan) -> None:
    header = plan.header
    try:
        day = datetime.strptime(order.date, "%d.%m.%Y %H:%M:%S").date()
    except ValueError:
        raise OneCReadError("Для точной сверки нужна дата заказ-наряда со временем записи.") from None
    if day != header.date or not re.fullmatch(r"[0-9]{11}", order.number) or not int(order.number):
        raise OneCReadError("Номер или дата записи не соответствуют проверяемому заказ-наряду.")
    if not validated_plate(order.plate) or validated_plate(order.plate) != validated_plate(header.plate):
        raise OneCReadError("Госномер для проверки не совпадает с планом заказ-наряда.")
    if not re.fullmatch(r"[0-9]{10}", header.recovered_plate_certificate or "") or not normalize_vehicle_model(
        header.model
    ):
        raise OneCReadError("Для уверенной сверки нужны СТС и модель из подтверждённой привязки автомобиля.")
    if (header.mileage is None or header.mileage <= 0 or not header.reason.strip()
            or not header.status or plan.payable_total is None):
        raise OneCReadError("В исходном заказе отсутствуют пробег, причина обращения или итог для сверки.")
    if plan.supplier_pdf and (
        plan.works or plan.materials or plan.supplier_materials or plan.payable_total != 0
        or header.operation != "Ремонт на своем СТО" or not supplier_references_match(plan)
        or header.contractor or header.contract or header.price_type
    ):
        raise OneCReadError("План заполнения PDF «ДЕМОСЕРВИС» не соответствует профилю записи.")


def _read_header(form: _RecheckForm, plan: FillPlan) -> _HeaderRead:
    form.check()
    header, order = plan.header, form.order
    vehicle = _read_vehicle(form)
    if vehicle is None or vehicle.presentation != (validated_plate(header.plate), header.recovered_plate_certificate):
        raise OneCReadError("В заказ-наряде не совпали транспортное средство или СТС.")
    if vehicle.model != normalize_vehicle_model(header.model):
        raise OneCReadError("В заказ-наряде не совпала модель автомобиля.")

    values = {}
    number_field = form.scope.locator(f'[id="{form.prefix}_Номер_i0"]')
    if number_field.count():
        if number_field.count() != 1 or number_field.input_value(timeout=1000).strip() != order.number:
            raise OneCReadError("В реквизитах заказ-наряда не подтверждён номер.")
        values[f"{form.prefix}_Номер_i0"] = number_field.input_value(timeout=1000)
    missing = {}
    status = None
    for label, suffix, matches in _header_checks(header, vehicle):
        field = form.field(suffix)
        field_id = f"{form.prefix}_{suffix}_i0"
        if suffix == "СтатусЗаявки" and field.count() == 0:
            field_id, field = _labeled_general_field(form, label)
            suffix = field_id.removeprefix(form.prefix + "_").removesuffix("_i0")
        if field.count() != 1:
            raise OneCReadError(f"В заказ-наряде недоступно поле «{label}».")
        value = field.input_value(timeout=1000)
        if suffix == "Дата":
            shown = " ".join(value.split())
            if shown != order.date.split()[0] and not order.matches_heading(order.number, shown):
                raise OneCReadError("В реквизитах заказ-наряда не совпала дата внесения.")
        if not matches(value):
            repair_field = _REPAIRABLE.get(suffix)
            if (plan.supplier_pdf and repair_field and getattr(header, repair_field) != ""
                    and not value.strip() and field.is_editable()):
                missing[suffix] = label
            else:
                raise OneCReadError(f"В заказ-наряде не совпало поле «{label}».")
        values[field_id] = value
        if label == "Статус заказ-наряда":
            status = value.strip() or None

    if plan.supplier_pdf:
        if not _supplier_references_empty(form):
            raise OneCReadError("В заказ-наряде из PDF заполнены контрагент или договор.")
        values.update({f"{form.prefix}_{suffix}_i0": None for suffix in _SUPPLIER_EMPTY_REFERENCES})
        values.update(_supplier_financial_values(form))
    total = form.total_presentation()
    if total is None or total[2] != plan.payable_total:
        raise OneCReadError("В заказ-наряде не подтверждён итог.")
    values[total[0]] = total[1]
    marks = form.repair_marks()
    actual_maintenance = _MAINTENANCE_MARKS.intersection(marks)
    if actual_maintenance != (_MAINTENANCE_MARKS if header.maintenance else set()):
        raise OneCReadError("В заказ-наряде не совпали отметки ТО.")
    if not form.root.evaluate(_MATCH_FIELDS, [form.page_id, values]):
        raise OneCReadError("В заказ-наряде изменились проверяемые реквизиты или найдены дубли полей.")
    form.check()
    return _HeaderRead(values, missing, marks, SavedReadback(observed_mileage(values[f"{form.prefix}_Пробег_i0"]), status))


def _complete_field(form: _RecheckForm, plan: FillPlan, suffix: str) -> bool:
    from playwright.sync_api import Error as BrowserError

    form.check()
    field = form.field(suffix)
    if field.count() != 1 or field.input_value(timeout=1000).strip():
        raise OneCReadError("Поле заказ-наряда изменилось перед дозаполнением.")
    element = field.element_handle(timeout=1000)
    try:
        # A focus handler may populate the field after the initial read.
        element.evaluate("""(field, [root, tabId, pageId]) => {
            const state = """ + _CARD_STATE + """;
            let started = false, blocked = false;
            const guard = ev => {
                if (ev.target !== field) return;
                if (!blocked && state(root, [tabId, pageId]) && root.contains(field) &&
                    (started || !field.value.trim())) {
                    started = true;
                    return;
                }
                blocked = true;
                ev.preventDefault();
                ev.stopImmediatePropagation();
            };
            window.addEventListener('beforeinput', guard, true);
            field[Symbol.for('zakaz.recheckField')] = {
                edited: () => started && !blocked,
                cleanup: () => window.removeEventListener('beforeinput', guard, true),
            };
        }""", [form.root, form.tab_id, form.page_id])
        if suffix == "Пробег":
            completed = form.number(suffix, plan.header.mileage)
        elif suffix == "ПричинаОбращения":
            completed = form.reason(plan.header.reason)
        else:
            expected = getattr(plan.header, _REPAIRABLE[suffix])
            completed = form.select_reference(suffix, expected, lambda value: _named(value, expected))
        return completed and element.evaluate("el => el[Symbol.for('zakaz.recheckField')].edited()")
    finally:
        with suppress(BrowserError):
            element.evaluate("el => el[Symbol.for('zakaz.recheckField')]?.cleanup()")
            element.dispose()


def _save_repaired(form: _RecheckForm, plan: FillPlan, verified: _HeaderRead, proofs: list[dict]) -> SavedReadback:
    from playwright.sync_api import Error as BrowserError

    form.check()
    command = _save_command(form)
    if command is None:
        raise OneCReadError("В заказ-наряде недоступна команда «Записать».")

    dispatched = accepted = False
    try:
        command.click(trial=True, timeout=1500)
        # Reuse the native Save receipt. Strengthen it for an existing card with
        # the same DOM root and the exact tab caption, even on the click event.
        command.evaluate("""(button, [root, tabId, pageId, heading, marks, markId, expected]) => {
            const state = """ + _CARD_STATE + """;
            const matches = """ + _MATCH_FIELDS + """;
            const readMarks = """ + _REPAIR_MARKS + """;
            const guard = ev => {
                if (!button.contains(ev.target)) return;
                const current = state(root, [tabId, pageId]);
                const markNodes = root.querySelectorAll('[id="' + markId + '"]');
                const currentMarks = markNodes.length === 1 ? readMarks(markNodes[0]) : [];
                if (current?.heading === heading && current.dirty && markNodes.length <= 1 &&
                    JSON.stringify(currentMarks) === JSON.stringify(marks) && matches(root, [pageId, expected])) return;
                ev.preventDefault();
                ev.stopImmediatePropagation();
            };
            window.addEventListener('click', guard, true);
            button[Symbol.for('zakaz.recheckClickCleanup')] = () => window.removeEventListener('click', guard, true);
        }""", [form.root, form.tab_id, form.page_id, form.heading, verified.marks, f"{form.prefix}_ТипыРемонтов",
                verified.values])
        if not _unchanged_command(command, form, verified.values, proofs, existing_heading=form.heading):
            raise OneCReadError("Заказ-наряд изменился перед записью дозаполненных полей.")
        form.check()
        if not command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')].arm()"):
            raise OneCReadError("Заказ-наряд изменился перед нажатием «Записать».")
        if form.cancelled and form.cancelled.is_set():
            raise OneCReadError("Дозаполнение заказ-наряда отменено до нажатия «Записать».")
        dispatched = True
        with suppress(BrowserError):
            command.click(timeout=1500, no_wait_after=True)
        accepted = command.evaluate("el => el[Symbol.for('zakaz.saveReceipt')]?.state") == "accepted"
        if not accepted:
            raise OneCReadError("Не подтверждено нажатие «Записать» в проверяемом заказ-наряде.")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            heading, dirty = form.state()
            if heading == form.heading and not dirty:
                after = _read_header(form, plan)
                if not after.missing and same_rows(form, proofs):
                    return after.observed
                break
            form.page.wait_for_timeout(120)
        raise OneCReadError(_SAVE_UNCONFIRMED)
    except BrowserError:
        if dispatched:
            message = _SAVE_UNCONFIRMED if accepted else (
                "Результат попытки «Записать» не подтверждён. Проверьте этот заказ-наряд в 1С."
            )
            raise OneCReadError(message) from None
        raise
    except OneCReadError as exc:
        if accepted and str(exc) != _SAVE_UNCONFIRMED:
            raise OneCReadError(_SAVE_UNCONFIRMED) from None
        raise
    finally:
        with suppress(BrowserError):
            command.evaluate("""el => {
                el[Symbol.for('zakaz.saveClickCleanup')]?.();
                el[Symbol.for('zakaz.recheckClickCleanup')]?.();
            }""")
            command.dispose()


def inspect_recheck_card(
    browser: _BrowserSession,
    form: _NewForm,
    order: OrderCandidate,
    plan: FillPlan,
    *,
    authorize_repair: Callable[[], bool] | None = None,
) -> tuple[SavedReadback, bool]:
    """Read the exact saved card and report whether it was written once for independent readback."""
    from playwright.sync_api import Error as BrowserError

    from zakaz.one_c_recheck import verify_saved_grids

    _validate_target(order, plan)
    if not re.fullmatch(r"form\d+", form.prefix) or not re.fullmatch(r"page\d+", form.page_id):
        raise OneCReadError("Не распознана нативная форма сохранённого заказ-наряда.")
    root = None
    try:
        scope = form.frame.locator(f'[id="{form.page_id}"]:visible [id="{form.prefix}_container"]')
        if scope.count() != 1:
            raise OneCReadError("В активной вкладке нет единственной карточки заказ-наряда.")
        root = scope.element_handle(timeout=1000)
        card = _RecheckForm(browser, form, order, root)
        if card.state()[1]:
            raise OneCReadError("В открытом заказ-наряде есть несохранённые изменения.")
        proofs = verify_saved_grids(card, plan, card.check)
        baseline = _read_header(card, plan)
        if card.state()[1] or not same_rows(card, proofs):
            raise OneCReadError("Карточка заказ-наряда изменилась во время чтения.")
        if not baseline.missing:
            return baseline.observed, False
        if authorize_repair is None or authorize_repair() is not True:
            missing = ", ".join(f"«{name}»" for name in baseline.missing.values())
            raise OneCReadError(f"В заказ-наряде пустые поля {missing}. Бот не менял документ.")
        if _read_header(card, plan) != baseline or card.state()[1] or not same_rows(card, proofs):
            raise OneCReadError("Карточка заказ-наряда изменилась перед дозаполнением.")

        before = baseline
        for suffix, label in baseline.missing.items():
            if not _complete_field(card, plan, suffix):
                raise OneCReadError(f"Не удалось подтвердить дозаполнение поля «{label}».")
            after = _read_header(card, plan)
            field_id = f"{card.prefix}_{suffix}_i0"
            if (after.missing != {name: label for name, label in before.missing.items() if name != suffix}
                    or after.marks != before.marks
                    or any(value != after.values.get(field) for field, value in before.values.items() if field != field_id)
                    or not same_rows(card, proofs)):
                raise OneCReadError(f"Заказ-наряд изменился при дозаполнении поля «{label}».")
            before = after

        if not card.state()[1]:
            raise OneCReadError("1С не подтвердила изменение пустых полей заказ-наряда перед записью.")
        return _save_repaired(card, plan, before, proofs), True
    except BrowserError:
        raise OneCReadError("Не удалось подтвердить состояние открытого заказ-наряда в 1С.") from None
    finally:
        if root is not None:
            with suppress(BrowserError):
                root.dispose()
