"""Manager-facing keyboards; internal field paths stay inside callbacks and FSM."""
import re

from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from zakaz.domain import Draft
from zakaz.oil_store import PhotoVehicleRequired, photo_vehicle_needs_confirmation


class DraftEdit(StatesGroup):
    value = State()


SCALARS = {
    "km": ("mileage", "Пробег", "Введите пробег в километрах, например: 123450."),
    "plate": ("plate", "Госномер", "Введите госномер с регионом, например: М501ОТ797."),
    "model": ("model", "Модель", "Введите марку и модель автомобиля."),
    "vin": ("vin", "VIN", "Введите VIN — 17 символов."),
    "total": ("total", "Итого", "Введите итоговую сумму в рублях."),
    "number": ("source_number", "Номер документа", "Введите номер исходного заказ-наряда."),
}
WORK_FIELDS = {
    "n": ("name", "Название", "Введите название работы."),
    "q": ("quantity", "Количество", "Введите количество операций."),
    "p": ("price", "Цена", "Введите цену в рублях или выберите способ оплаты кнопкой на карточке."),
    "a": ("amount", "Сумма", "Введите сумму строки в рублях."),
    "d": ("performed", "Выполнена?", "Работа выполнена?"),
    "c": ("part_codes", "Артикулы", "Введите артикулы через запятую."),
}
MATERIAL_FIELDS = {
    "c": ("article", "Артикул", "Введите артикул материала."),
    "q": ("quantity", "Расход", "Введите расход материала, например: 1 или 4,5."),
    "u": ("unit", "Единица", "Введите единицу измерения, например: шт или л."),
}

FIELD_CHOICES = {
    "performed": (("Да", "y", "да"), ("Нет", "n", "нет")),
    "part_codes": (("Убрать артикулы", "x", "[]"),),
    "price": (("Включено в другую работу", "i", "включено"), ("Вернуть исходную цену", "s", "отдельно")),
}


def field_choices_keyboard(record, code, path):
    base = f"{record.id}:{record.version}:{code}"
    key = path.rsplit(".", 1)[-1]
    choices = FIELD_CHOICES.get(key, ())
    rows = [[_button(label, f"ev:{base}:{choice}")] for label, choice, _ in choices]
    if key in {"part_codes", "price"}:
        rows.append([_button("Ввести артикулы" if key == "part_codes" else "Ввести цену", f"et:{base}")])
    rows.append([_button("Отмена", f"ex:{base}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data)


def editor_keyboard(record):
    base = f"{record.id}:{record.version}"
    rows = [[_button(SCALARS[a][1], f"ef:{base}:{a}"),
             _button(SCALARS[b][1], f"ef:{base}:{b}")]
            for a, b in (("km", "plate"), ("model", "vin"), ("total", "number"))]
    rows.append([_button("Работы", f"es:{base}:w:0"), _button("Материалы", f"es:{base}:m:0")])
    if record.content.uncertainties:
        rows.append([_button("Неоднозначности", f"ef:{base}:notes")])
    rows.append([_button("Готово", f"done:{record.id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def rows_keyboard(record, kind: str, offset: int):
    items = record.content.works if kind == "w" else record.content.materials
    if kind not in {"w", "m"} or offset < 0 or (offset >= len(items) and offset != 0):
        raise ValueError("Неизвестная страница")
    base = f"{record.id}:{record.version}"
    rows = [[_button(f"{i + 1}. {items[i].name[:45]}", f"er:{base}:{kind}:{i}")]
            for i in range(offset, min(offset + 8, len(items)))]
    nav = []
    if offset:
        nav.append(_button("← Назад", f"es:{base}:{kind}:{max(0, offset - 8)}"))
    if offset + 8 < len(items):
        nav.append(_button("Далее →", f"es:{base}:{kind}:{offset + 8}"))
    if nav:
        rows.append(nav)
    rows.append([_button("К полям документа", f"edit:{base}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def row_keyboard(record, kind: str, index: int):
    items = record.content.works if kind == "w" else record.content.materials
    if kind not in {"w", "m"} or index < 0 or index >= len(items):
        raise ValueError("Неизвестная строка")
    fields = WORK_FIELDS if kind == "w" else MATERIAL_FIELDS
    base = f"{record.id}:{record.version}"
    buttons = [_button(label, f"ef:{base}:{kind}{index}{code}")
               for code, (_, label, _) in fields.items()]
    if kind == "m" and not record.content.is_supplier_pdf:
        source_work = items[index].source_work
        if source_work is not None and 0 <= source_work < len(record.content.works):
            buttons[0] = _button("Артикулы исходной работы", f"ef:{base}:w{source_work}c")
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    rows.append([_button("К списку", f"es:{base}:{kind}:{index // 8 * 8}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def field_spec(code: str, draft: Draft):
    if code == "model" and photo_vehicle_needs_confirmation(draft):
        raise PhotoVehicleRequired()
    if code in SCALARS:
        return SCALARS[code]
    match = re.fullmatch(r"([wm])(\d+)([nqpadcu])", code)
    if not match:
        raise ValueError("Неизвестное поле")
    kind, raw_index, suffix = match.groups()
    index = int(raw_index)
    items = draft.works if kind == "w" else draft.materials
    fields = WORK_FIELDS if kind == "w" else MATERIAL_FIELDS
    if index >= len(items) or suffix not in fields:
        raise ValueError("Неизвестное поле")
    field, label, prompt = fields[suffix]
    path = f"{'work' if kind == 'w' else 'material'}.{index + 1}.{field}"
    return path, label, prompt
