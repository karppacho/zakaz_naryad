"""Reconcile a reserved 1C save by its exact register identity. No Create command here."""

from __future__ import annotations

import re
import time
from contextlib import suppress
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace

from zakaz.one_c_fill_evidence import is_completed_status
from zakaz.one_c_fill_form import FillResult, _check_open_orders, _NewForm
from zakaz.one_c_fill_rows import (
    _AddedRow,
    _matching_selected_row,
    _open_named_grid,
    _record_grid,
    _RowPending,
    _verify_section,
)
from zakaz.one_c_list import find_orders
from zakaz.one_c_save_rows import release_grids, same_rows
from zakaz.one_c_search import OrderCandidate, validated_plate
from zakaz.one_c_worker import OneCReadError, OneCUnavailableError


def timestamp(value: str | None) -> datetime:
    if value and re.fullmatch(r"[0-9]{2}\.[0-9]{2}\.[0-9]{4} [0-9]{1,2}:[0-9]{2}:[0-9]{2}", value):
        try:
            return datetime.strptime(value, "%d.%m.%Y %H:%M:%S")
        except ValueError:
            pass
    raise OneCReadError("Не подтверждены точные дата и время исходной записи. Проверьте заказ в 1С.")


def confirm_unsent_retry(browser, plan, evidence, cancelled):
    """Only for the owning worker's proof that the original click was never sent."""
    plate = plan.header.plate
    if (cancelled.is_set() or evidence.issue != "save_not_sent" or evidence.document_date
            or evidence.candidate_number or not plate or validated_plate(plate) != plate
            or evidence.planned_mileage != plan.header.mileage or not plan.header.recovered_plate_certificate):
        raise OneCReadError("Не подтверждено, что заказ можно внести заново.")
    moment = timestamp(evidence.before_click_document_date)
    _check_open_orders(browser._page(), browser.launcher)
    choices = find_orders(browser._page(), browser.launcher, plate, cancelled, refresh=True)
    numbers = {row.number for row in choices.candidates}
    if (cancelled.is_set() or not choices.complete_for(plate) or len(numbers) != len(choices.candidates)
            or any(not re.fullmatch(r"[0-9]{11}", n) for n in numbers)):
        raise OneCReadError("Не удалось проверить журнал на дубли. Бот не создавал заказ.")
    for row in choices.candidates:
        if (row.sort_key()[0].date() >= moment.date() or row.mileage == plan.header.mileage
                or (row.reason and row.reason.strip() == plan.header.reason.strip())):
            raise OneCReadError("По этой машине найден возможный дубль. Сверьте журнал 1С.")
    return frozenset(numbers)


def _identity(browser, plate, number, evidence, cancelled):
    date = evidence.document_date if number else evidence.before_click_document_date
    moment = timestamp(date)
    if evidence.before_click_document_date and timestamp(evidence.before_click_document_date) != moment:
        raise OneCReadError("Время присвоения номера отличается от времени исходной формы.")
    if number is None:
        # A manually supplied number is only a hint. It must not bypass a fresh,
        # complete plate search or select one of several plausible documents.
        if not (evidence.register_before_complete or evidence.candidate_number):
            raise OneCReadError("Нет подтверждения исходного журнала. Уточните номер в 1С.")
        choices = find_orders(browser._page(), browser.launcher, plate, cancelled, refresh=True)
        if not choices.complete_for(plate) or any(row.date == date[:10] for row in choices.candidates):
            raise OneCReadError("В журнале 1С не подтверждены все строки и точное время заказов.")
        matches = [row for row in choices.candidates if row.plate == plate and row.matches_heading(row.number, date)
                   and " " in row.date]
        if len(matches) != 1 or sum(row.number == matches[0].number for row in choices.candidates) != 1:
            raise OneCReadError("Не найден единственный заказ по госномеру и времени. Проверьте журнал 1С.")
        number = matches[0].number
    if not re.fullmatch(r"[0-9]{11}", number) or evidence.candidate_number not in (None, number):
        raise OneCReadError("Номер документа не совпал с данными исходной записи.")
    return OrderCandidate(number, date, plate)


def _read_grid(grid, candidates, lines, proofs, *, materials, plan):
    # Snapshot names and row numbers only after 1C has rendered the expected rows.
    deadline = time.monotonic() + 2
    while True:
        rows = grid.snapshot()
        if len(rows) >= len(lines) or time.monotonic() >= deadline:
            break
        grid.form.page.wait_for_timeout(80)
    if len(rows) != len(lines):
        raise OneCReadError(f"Вкладка «{grid.label}» содержит другое количество строк. Проверьте состав заказа.")
    added = []
    for index, (line, row) in enumerate(zip(lines, rows, strict=True)):
        name = row.get(grid.columns["name"], "")
        article = row.get(grid.columns.get("article"), "")
        if row.get("0") != str(index + 1) or not name or not _matching_selected_row(line, name, article):
            raise OneCReadError(f"На вкладке «{grid.label}» не совпала позиция {index + 1}.")
        added.append(_AddedRow.from_grid(plan, line, index, row, grid.columns))
    pending = []
    verified = _verify_section(grid, lines, added, [], pending, materials=materials)
    if not pending:
        _record_grid(grid, candidates, verified, proofs, pending)
    if pending:
        raise OneCReadError(f"Проверьте вкладку «{grid.label}». {pending[0]}.")


def verify_saved_grids(form, plan, check):
    """Match every visible row against the frozen plan, sealing even the empty tables."""
    target = SimpleNamespace(prefix=form.prefix, page_id=form.page_id, frame=form.frame, page=form.page, check=check)
    proofs = []
    for candidates, lines in (
        (("works",), plan.works),
        (("materials", "customer_materials"), plan.materials),
        (("sto_materials", "sto_on_customer_grid"), ()),
    ):
        try:
            grid = _open_named_grid(target, candidates)
            _read_grid(grid, candidates, lines, proofs, materials=candidates != ("works",), plan=plan)
        except _RowPending as exc:
            raise OneCReadError("Не удалось однозначно определить таблицу сохранённого заказа.") from exc
    check()
    general = form.frame.locator(f'[id="thpage_{form.prefix}_ОбщиеДанные"]:visible')
    if general.count() != 1:
        raise OneCReadError("Не удалось вернуться к общим данным сохранённого заказа.")
    general.click(timeout=3500)
    form.field("ПричинаОбращения").wait_for(state="visible", timeout=4500)
    check()
    if len(proofs) != 3 or not same_rows(form, proofs):
        raise OneCReadError("Состав заказа изменился во время повторной сверки.")
    return proofs


def _inspect(browser, order, plan, cancelled, authorize):
    from zakaz.one_c_recheck_card import inspect_recheck_card

    def inspect(page, opened, previous):
        active_page, frame, prefix = opened
        if active_page is not page or frame not in previous or not browser.launcher.allowed_url(frame.url):
            raise OneCReadError("Изменилась рабочая вкладка 1С.")
        raw = frame.evaluate(browser.document.DOCUMENT_READ_SCRIPT)
        heading = browser.document._identity(raw, history=True)
        tab_id = (raw.get("native_heading") or {}).get("tab_id")
        if (heading.get("identity_method") != "native_active_heading" or not heading.get("identity_verified")
                or heading["form_prefix"] != prefix or not order.matches_heading(heading["number"], heading["date"])
                or not re.fullmatch(r"openedCell_cmd_[a-fA-F0-9-]{36}", tab_id or "")
                or tab_id in previous[frame]):
            raise OneCReadError("Не подтверждена новая вкладка выбранного документа. Проверьте открытые заказы.")
        # A native layout can render children outside a zero-size container.
        # Identify the visible editor by its vehicle input, just as on initial fill.
        vehicle = frame.locator(f'[id="{prefix}_ТС1_i0"]:visible')
        try:
            vehicle.first.wait_for(state="visible", timeout=4500)
        except Exception as exc:
            raise OneCReadError("Не появилось поле ТС в открытом заказе. Проверьте вкладку общих данных.") from exc
        if vehicle.count() != 1 or cancelled.is_set():
            raise OneCReadError("Не удалось однозначно определить поле ТС открытого заказа.")
        page_id = vehicle.evaluate("""(field, id) => {
            const page = field.closest('[id^="page"]');
            const roots = page?.querySelectorAll('[id="' + id + '"]');
            return roots?.length === 1 && roots[0].contains(field) ? page.id : null;
        }""", prefix + "_container", timeout=1500)
        if not re.fullmatch(r"page\d+", page_id or ""):
            raise OneCReadError("Изменилась форма сохранённого документа.")
        form = _NewForm(page, frame, prefix, tab_id, page_id, cancelled)
        try:
            return inspect_recheck_card(browser, form, order, plan, authorize_repair=authorize)
        finally:
            with suppress(Exception):
                release_grids(form)

    return browser.read_saved_order_fields(order, None, cancelled, inspect_card=inspect)


def recheck_order(browser, plan, saved_number, control, cancelled):
    evidence = control.prior_evidence
    plate = plan.header.plate
    if (cancelled.is_set() or not evidence or not plate or validated_plate(plate) != plate
            or not plan.header.recovered_plate_certificate or not plan.header.mileage
            or plan.header.mileage != evidence.planned_mileage or evidence.held_form_token
            or evidence.closing_order_number or not (plan.write_requested or plan.legacy_write_marker)):
        raise OneCReadError("Проверьте машину, СТС, пробег и подтверждённую версию заказа.")
    try:
        page = browser._page()
    except OneCReadError as exc:
        if str(exc).startswith("Войдите в 1С"):
            raise OneCUnavailableError(str(exc)) from exc
        raise
    _check_open_orders(page, browser.launcher)
    order = _identity(browser, plate, saved_number, evidence, cancelled)
    if timestamp(order.date).date() != plan.header.date:
        raise OneCReadError("Дата документа не совпала с подтверждённым планом. Сверьте номер и дату в журнале 1С.")
    allowed = bool(saved_number and evidence.recheck_manual and not evidence.repair_started and plan.supplier_pdf)
    granted = False

    def authorize():
        nonlocal granted
        if granted or cancelled.is_set() or not allowed:
            return False
        granted = control.permit(replace(evidence, candidate_number=order.number)) is True
        return granted and not cancelled.is_set()

    observed, repaired = _inspect(browser, order, plan, cancelled, authorize if allowed else None)
    if granted != repaired or cancelled.is_set():
        raise OneCReadError("Результат исправления не подтверждён. Повторите сверку без изменения заказа.")
    if repaired:
        # Only a separate, newly opened card can prove that the values persisted.
        _check_open_orders(browser._page(), browser.launcher)
        observed, changed = _inspect(browser, order, plan, cancelled, None)
        if changed:
            raise OneCReadError("Не удалось подтвердить результат исправления после повторного открытия.")
    if cancelled.is_set() or observed.mileage != plan.header.mileage or not is_completed_status(observed.status):
        raise OneCReadError("Не подтверждены пробег или статус «Ремонт завершен» в записанном заказе.")
    verified = replace(evidence, document_date=order.date, readback_mileage=observed.mileage,
                       readback_status=observed.status, issue=None, failure_stage=None,
                       repair_started=evidence.repair_started or repaired)
    return FillResult((), (), saved_number=order.number, save_evidence=verified)
