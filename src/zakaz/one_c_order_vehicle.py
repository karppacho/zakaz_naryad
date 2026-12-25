"""Verify the vehicle reference for a new order in the selected 1C base."""

from __future__ import annotations

import re
import time
from contextlib import contextmanager
from dataclasses import replace

from zakaz.one_c_fleet import (
    _GRID,
    _WATCH_ROWS,
    _click,
    _filter_state,
    _fleet_access,
    _fleet_field,
    _verified_chunks,
    _verify_filter,
)
from zakaz.one_c_list import _check_cancelled
from zakaz.one_c_search import FleetVehicle, validated_plate
from zakaz.one_c_worker import OneCReadError

_TAB = '#openedCell_cont .openedItem.dots[id^="openedCell_cmd_"]'
_ACTIVE = _TAB + ".select:visible"
_FLEET = '.toplineBoxTitle[title="Автомобили"]:visible'
_CLOSE = '.openedClose[title="Закрыть"]:visible'
_CARD_TAB_ID = re.compile(r"openedCell_cmd_[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}")
_CARD_LABELS = {
    "registration": ("госномер", "гос номер", "гос. номер", "государственный номер",
                     "государственный регистрационный номер", "регистрационный номер"),
    "model": ("модель", "модель тс"),
    "registration_certificate": ("стс", "свидетельство о регистрации", "свидетельство о регистрации тс"),
    "vin": ("vin", "идентификационный номер (vin)"),
    "division": ("подразделение", "подразделение тс"),
    "vehicle_status": ("статус тс",),
}
_UNCONFIRMED_CARD = "Не удалось подтвердить карточку автомобиля 1С по коду из справочника."
_CHANGED = "Справочник «Автомобили» изменился во время проверки карточки."

_READ_CARD = r"""(root, {prefix, labels}) => {
    const visible = node => node.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...node.getClientRects()].some(rect => rect.width && rect.height);
    const caption = node => node.innerText.replace(/\s+/g, ' ').trim().replace(/\s*:$/, '').toLowerCase();
    const controlId = node => node.htmlFor || node.id.replace(/#title_text$/, '') + '_i0';
    const names = [...root.querySelectorAll('label, [id$="#title_text"]')]
        .filter(node => (node.id.startsWith(prefix + '_') || node.htmlFor?.startsWith(prefix + '_'))
            && visible(node));
    const inputs = new Map();
    for (const node of root.querySelectorAll('input[id], textarea[id], select[id]')) {
        if (!node.id.startsWith(prefix + '_') || !visible(node)) continue;
        if (inputs.has(node.id)) return null;
        inputs.set(node.id, node.value.trim());
    }
    const fields = {};
    for (const [field, accepted] of Object.entries(labels)) {
        const ids = new Set(names.filter(node => accepted.includes(caption(node))).map(controlId));
        if (field === 'division') {
            for (const name of ['Подразделение', 'ПодразделениеТС']) {
                const id = prefix + '_' + name + '_i0';
                if (inputs.has(id)) ids.add(id);
            }
        }
        if (field === 'vehicle_status') {
            const id = prefix + '_СтатусТС_i0';
            if (inputs.has(id) && !names.some(node => controlId(node) === id && !accepted.includes(caption(node))))
                ids.add(id);
        }
        if ([...ids].some(id => !id.startsWith(prefix + '_'))) return null;
        const values = [...ids].filter(id => inputs.has(id));
        if (values.length > 1) return null;
        fields[field] = values.length ? inputs.get(values[0]) : null;
    }
    return fields;
}"""


class _OrderFleetScope:
    def __init__(self, launcher):
        self.launcher = launcher
        self.allowed_url = launcher.allowed_url
        self.login_url = launcher.login_url
        self.turn_unconfirmed = False
        self.search_guard = None

    def collect_report(self, page):
        self.launcher.collect_report(page)
        if self.search_guard and not self.search_guard.evaluate("guard => guard.owned()"):
            self.turn_unconfirmed = True
            raise OneCReadError(_CHANGED)
        if any(frame.locator('#modalSurface:visible, #editDropDown:visible, .toplineBoxTitle[title$="*"]:visible').count()
               for frame in page.frames if self.allowed_url(frame.url) and not self.login_url(frame.url)):
            raise OneCReadError("В 1С открыто окно или есть несохранённые изменения формы.")


def _document_key(page, scope):
    document = tuple((frame, frame.evaluate("() => performance.timeOrigin")) for frame in page.frames
                     if scope.allowed_url(frame.url) and not scope.login_url(frame.url))
    if not document:
        raise OneCReadError("Не удалось подтвердить открытый сеанс 1С для проверки автомобиля.")
    return document


def _tab_ids(root):
    return root.locator(_TAB).evaluate_all("tabs => tabs.map(tab => tab.id)")


def _card_identity(root, previous):
    active = root.locator(_ACTIVE)
    if active.count() != 1 or not (active.get_attribute("title") or "").endswith("(Список ТС)"):
        return None
    tab_id = active.get_attribute("id") or ""
    tabs = _tab_ids(root)
    if not _CARD_TAB_ID.fullmatch(tab_id) or tab_id in previous:
        return None
    if len(tabs) != len(previous) + 1 or set(tabs) != {*previous, tab_id}:
        return None
    files = root.locator('[id^="thpage_form"][id$="_ГруппаФайлы"]:visible')
    if files.count() != 1:
        return None
    match = re.fullmatch(r"thpage_(form\d+)_ГруппаФайлы", files.get_attribute("id") or "")
    if not match:
        return None
    prefix = match[1]
    code = root.locator(f'input[id="{prefix}_Код_i0"]:visible')
    if code.count() != 1:
        return None
    return tab_id, prefix, _card_code(code.input_value(timeout=1000))


def _change_search(page, scope, field, cancelled, query, *, clear=False):
    """Wait for the native grid itself, not just the input or the clear button."""
    _check_cancelled(cancelled)
    scope.collect_report(page)
    expected = "" if clear else query
    initial = _filter_state(field, query if clear else "")
    watch = field.evaluate_handle(_WATCH_ROWS)
    try:
        if not watch.evaluate("watch => !!watch"):
            raise OneCReadError(_CHANGED)
        if clear:
            clear_id = field.get_attribute("id").removesuffix("_i0") + "_CLR"
            control = field.locator("xpath=ancestor::html").locator(f'[id="{clear_id}"]:visible')
            if control.count() != 1 or field.input_value() != query:
                raise OneCReadError(_CHANGED)
            # Like the order register, the native clear control needs a full gesture.
            control.click(timeout=3500)
        else:
            field.click(timeout=3500)
            if field.input_value():
                raise OneCReadError(_CHANGED)
            field.press_sequentially(query, delay=35, timeout=3500)
            scope.search_guard = field.evaluate_handle("""(input, query) => {
                let changed = false;
                const edit = () => { changed = true; };
                input.addEventListener('input', edit);
                return {
                    owned: () => input.isConnected && !changed && input.value === query,
                    stop: () => input.removeEventListener('input', edit),
                };
            }""", query)
            # The web client's native search debounces keystrokes before Enter.
            page.wait_for_timeout(850)
            _check_cancelled(cancelled)
            scope.collect_report(page)
            if field.input_value() != query or _filter_state(field, query) != initial:
                raise OneCReadError(_CHANGED)
            field.press("Enter", timeout=3500)

        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            _check_cancelled(cancelled)
            scope.collect_report(page)
            current = field.input_value(timeout=1000)
            if current not in (query, expected):
                raise OneCReadError(_CHANGED)
            if current == expected and watch.evaluate("watch => watch.changed()"):
                if _filter_state(field, expected) != initial:
                    raise OneCReadError(_CHANGED)
                return
            page.wait_for_timeout(100)
        raise OneCReadError("1С не подтвердила поиск автомобиля или его сброс.")
    finally:
        watch.evaluate("watch => watch?.stop()")
        watch.dispose()


@contextmanager
def _vehicle_search(page, scope, field, cancelled, query):
    # Never clear a pre-existing query or take focus back after a concurrent edit.
    try:
        _change_search(page, scope, field, cancelled, query)
        yield
    finally:
        guard = scope.search_guard
        scope.search_guard = None
        scope.turn_unconfirmed = True
        if guard:
            try:
                if not cancelled.is_set() and field.count() == 1:
                    if not guard.evaluate("guard => guard.owned()"):
                        raise OneCReadError(_CHANGED)
                    _change_search(page, scope, field, cancelled, query, clear=True)
                    scope.turn_unconfirmed = False
            finally:
                guard.evaluate("guard => guard.stop()")
                guard.dispose()



def _card_code(value):
    return "".join(value.split())


def _read_vehicle_card(page, scope, field, cancelled, vehicle, chunk, query):
    expected_code = _card_code(vehicle.code)
    if sum(_card_code(row[0]) == expected_code for row in chunk["rows"]) != 1:
        raise OneCReadError(_UNCONFIRMED_CARD)
    handle = field.element_handle(timeout=1000)
    try:
        frame = handle.owner_frame()
    finally:
        handle.dispose()
    if frame is None:
        raise OneCReadError(_CHANGED)
    root = frame.locator("html")
    active = root.locator(_ACTIVE)
    if active.count() != 1 or active.get_attribute("title") != "Автомобили":
        raise OneCReadError(_CHANGED)
    if root.locator(_TAB + '[title*="(Список ТС)"]').count():
        raise OneCReadError("В 1С уже открыта карточка автомобиля. Закройте её для проверки реквизитов.")
    previous = _tab_ids(root)
    scope.collect_report(page)
    _check_cancelled(cancelled)
    _verify_filter(field, current=False, query=query)
    target = field.evaluate_handle(_GRID, {
        "action": "vehicle", "expected": chunk, "code": vehicle.code, "includeIdentity": True,
        "includeDivision": True, "current": False, "background": True, "query": query,
    })
    try:
        cell = target.as_element()
        if cell is None:
            raise OneCReadError(_CHANGED)
        cell.dblclick(timeout=3500)
    finally:
        target.dispose()

    until = time.monotonic() + 10
    while time.monotonic() < until:
        _check_cancelled(cancelled)
        scope.collect_report(page)
        identity = _card_identity(root, previous)
        if identity:
            break
        page.wait_for_timeout(100)
    else:
        raise OneCReadError(_UNCONFIRMED_CARD)

    tab_id, prefix, code = identity
    if code != expected_code:
        raise OneCReadError(_UNCONFIRMED_CARD)
    try:
        fields = root.evaluate(_READ_CARD, {"prefix": prefix, "labels": _CARD_LABELS})
        if fields is None:
            raise OneCReadError("Реквизиты открытой карточки автомобиля неоднозначны.")
        if fields["registration"] and validated_plate(fields["registration"]) != validated_plate(vehicle.registration):
            raise OneCReadError(_UNCONFIRMED_CARD)
        return fields
    finally:
        scope.collect_report(page)
        if _card_identity(root, previous) != identity:
            raise OneCReadError(_UNCONFIRMED_CARD)
        close = root.locator(f'{_ACTIVE}[id="{tab_id}"] {_CLOSE}')
        if close.count() != 1:
            raise OneCReadError("Не удалось закрыть открытую ботом карточку автомобиля.")
        _click(close, background=True)
        close.wait_for(state="hidden", timeout=3500)
        root.locator(_FLEET).wait_for(timeout=3500)
        if set(_tab_ids(root)) != set(previous):
            raise OneCReadError("Не удалось подтвердить возврат из карточки автомобиля в справочник.")


def _with_card_fields(vehicle, fields):
    values = {}
    for name in ("model", "registration_certificate", "vin", "division", "vehicle_status"):
        before, inside = getattr(vehicle, name), fields[name]
        if before and inside:
            separator = "" if name in ("registration_certificate", "vin") else " "
            if separator.join(before.split()).casefold() != separator.join(inside.split()).casefold():
                raise OneCReadError("Реквизиты автомобиля в справочнике и карточке различаются.")
        values[name] = inside if inside or before is None else before
    return replace(vehicle, **values)


def _origin_tab(page, scope):
    active = [node for frame in page.frames if scope.allowed_url(frame.url) and not scope.login_url(frame.url)
              for node in frame.locator(_ACTIVE).all()]
    if len(active) > 1:
        raise OneCReadError("Активная вкладка 1С неоднозначна.")
    return active[0].element_handle(timeout=1000) if active else None


def _restore_origin(page, scope, field, origin, cancelled):
    if origin is None or cancelled.is_set() or scope.turn_unconfirmed:
        return
    root = field.locator("xpath=ancestor::html")
    if root.locator(_FLEET).count() != 1:
        return
    scope.collect_report(page)
    if origin.evaluate("tab => tab.isConnected && !tab.classList.contains('select')"):
        _click(origin, background=True)


def _needs_card(vehicle, base):
    if not vehicle.model or not vehicle.registration_certificate or vehicle.vin is None:
        return True
    if base == "Beta":
        return not vehicle.vin
    division = " ".join((vehicle.division or "").split()).casefold()
    status = " ".join((vehicle.vehicle_status or "").split()).casefold()
    return not (division == "филиал б" or status == "служебная поездка" or division and status)


def _read_directory(page, scope, cancelled, base, plate):
    origin = _origin_tab(page, scope)
    field = None
    try:
        field = _fleet_field(page, scope, cancelled)
        # 1C matches literal text. The serial digits also find Latin and spaced
        # variants. Only the exact normalized plate, including region, can match.
        query = plate[1:4]
        with (_vehicle_search(page, scope, field, cancelled, query),
              _fleet_access(page, scope, field, cancelled, current=False, background=True, query=query)):
            options = dict(current=False, background=True, include_division=True, query=query)
            pages, exact = [], []
            for chunk, rows in _verified_chunks(page, scope, field, cancelled, **options):
                pages.append(chunk)
                exact.extend((row, chunk) for row in rows if validated_plate(row.registration) == plate)
                if len(exact) > 1:
                    break
            if len(exact) != 1:
                raise OneCReadError("В справочнике 1С нет единственной карточки с этим госномером.")
            vehicle, chunk = exact[0]
            if _needs_card(vehicle, base):
                if chunk is not pages[-1]:
                    # Check every page on the way back. A shifted result is unsafe to open.
                    replay = _verified_chunks(page, scope, field, cancelled, **options)
                    for index, (seen, _) in enumerate(replay):
                        if index >= len(pages) or seen != pages[index]:
                            raise OneCReadError(_CHANGED)
                        if pages[index] is chunk:
                            break
                    else:
                        raise OneCReadError(_CHANGED)
                fields = _read_vehicle_card(page, scope, field, cancelled, vehicle, chunk, query)
                vehicle = _with_card_fields(vehicle, fields)
            if not (vehicle.model and vehicle.registration_certificate):
                raise OneCReadError("Не удалось подтвердить модель и СТС автомобиля в 1С.")
            return vehicle
    finally:
        if origin is not None:
            try:
                if field is not None:
                    _restore_origin(page, scope, field, origin, cancelled)
            finally:
                origin.dispose()


def read_order_vehicle(browser, plate, cancelled) -> FleetVehicle:
    """Verify a full plate live, paging only inside the confirmed native search."""
    plate = validated_plate(plate)
    if plate is None:
        raise OneCReadError("Для проверки автомобиля нужен полный госномер с регионом.")
    base = browser.base
    if base not in ("Alpha", "Beta"):
        raise OneCReadError("Для проверки автомобиля требуется база Alpha или Beta.")
    _check_cancelled(cancelled)
    page = browser._page()
    scope = _OrderFleetScope(browser.launcher)
    scope.collect_report(page)
    document = _document_key(page, scope)
    vehicle = _read_directory(page, scope, cancelled, base, plate)
    _check_cancelled(cancelled)
    if scope.turn_unconfirmed or _document_key(page, scope) != document:
        raise OneCReadError(_CHANGED)
    return vehicle
