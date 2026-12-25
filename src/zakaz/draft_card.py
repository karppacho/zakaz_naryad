"""Employee-facing order card. Source rows and confirmed catalogue selections share their source index."""

import re

from aiogram.types import MessageEntity

from zakaz.domain import Draft
from zakaz.one_c_fill import FillPlan, FillWork
from zakaz.repair_reason import without_lar_engine_service_note

_ABBREVIATIONS = set("ТО ДВС ГБЦ ГРМ КПП АКПП МКПП РКПП ДСГ ЭБУ АБС ШРУС ГУР ЭУР ТНВД СТО ЛКП".split())
_GENERIC_NOTES = ("Распознано Gemini", "Распознано OpenAI", "Результат локального OCR", "Таблица работ распознана",
                  "Не все количества, цены или суммы")


def review_notes(draft):
    return [note for note in dict.fromkeys(draft.review_notes) if note and not note.startswith(_GENERIC_NOTES)]


def _one_line(value):
    return " ".join(value.replace("\x00", "").split())


QUANTITY_HEADING = "❓ Нужно уточнить: количество деталей"


def quantity_review_lines(record, issue):
    """Keep the original validation question and its exact editable row together."""
    pos = int(issue.field.rsplit(".", 1)[1]) + 1
    return (
        QUANTITY_HEADING,
        _one_line(issue.message)[:180],
        "Укажите количество по заказу:",
        f"/edit {record.id} {record.version} material.{pos}.quantity <число>",
    )


def _work_name(name):
    def readable(match):
        word = match[0]
        if word.upper() in _ABBREVIATIONS:
            return word.upper()
        return word.lower() if word.isupper() and len(word) > 3 else word

    return re.sub(r"(?<![\w.-])[А-Яа-яЁё]+(?![\w.-])", readable, _one_line(name))


def _money(value):
    if value is None:
        return "?"
    return f"{value:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00") + "\u00a0₽"


def _quantity(value):
    if value is None:
        return "?"
    text = format(value, "f")
    return (text.rstrip("0").rstrip(".") if "." in text else text).replace(".", ",")


def _work_line(row, selected, abbreviated, *, supplier_pdf):
    source_name = row.name if supplier_pdf else without_lar_engine_service_note(row.name)
    name = _work_name(source_name or "Название ?")
    if abbreviated and len(name) > 95:
        name = name[:94] + "…"
    quantity, price, amount = row.quantity, row.price, row.amount
    charge = _money(amount)
    if quantity != 1:
        charge = f"{_quantity(quantity)} × {_money(price)} = {charge}"
    elif price != amount or price is None:
        charge = f"цена {_money(price)}, сумма {charge}"
    line = f"{name} — {charge}"
    if selected and name.casefold() != _one_line(selected.name).casefold():
        line += f" (в 1С: {_work_name(selected.name)})"
    if not row.performed:
        line += " · не выполнена"
    elif row.included_in_other_work:
        line += " · включена в другую работу"
    if selected and selected.amount != amount:
        line += f" · к внесению {_money(selected.amount)}"
    return line


def _material_line(row, selected, *, supplier_pdf, abbreviated):
    name = _one_line(selected.name if selected else row.name)
    if row.source.startswith("history_required:") and not selected:
        name = "Комплект ТО " + _one_line(row.source.partition(":")[2])
    elif row.article and name == f"Материал ({row.article})":
        name = row.article
    if abbreviated and len(name) > 80:
        name = name[:79] + "…"
    for code in (selected.catalog_article if selected else None, row.article):
        if code and not re.search(rf"(?<!\w){re.escape(code)}(?!\w)", name, re.I):
            name += f" ({_one_line(code)})"
    quantity, unit = (selected.quantity, selected.unit) if selected else (row.quantity, row.unit)
    if unit:
        measure = f"{_quantity(quantity)}\u00a0{unit}"
    else:
        measure = "расход ?" if quantity is None else f"{_quantity(quantity)} · ед. ?"
    if supplier_pdf:
        measure += f" × {_money(row.price)} = {_money(row.amount)}"
    return f"{name.replace(' - ', ' — ')} · {measure}"


def card_lines(draft: Draft, plan: FillPlan | None = None, *, abbreviated=False,
               selected_works: tuple[FillWork, ...] = ()) -> list[str]:
    date = draft.source_date.strftime("%d.%m.%Y") if draft.source_date else "дата ?"
    number = _one_line(draft.source_number or "?")[:80]
    mileage = f"{draft.mileage:,}".replace(",", " ") if draft.mileage is not None else "?"
    payable = plan.payable_total if plan else draft.payable_total
    total = f"Итого: {_money(draft.total)}"
    if plan and plan.supplier_pdf:
        total = (f"Итого по PDF: {_money(draft.total)} · В 1С: {_money(payable)}\n"
                 f"В 1С — только общие данные, СТО «{plan.header.station}». Работы и материалы остаются в базе бота.")
    elif payable != draft.total:
        total += f" · К внесению {_money(payable)}"
    lines = [f"Заказ-наряд №{number} · {date}", f"{draft.plate or 'Госномер ?'} · {_one_line(draft.model or 'Модель ?')}",
             f"Пробег: {mileage} км", total, "", "Работы"]
    works = {row.index: row for row in (plan.works if plan else selected_works)}
    materials = {row.index: row for row in plan.materials} if plan else {}
    for index, row in enumerate(draft.works[:12] if abbreviated else draft.works):
        lines.append(f"{index + 1}. {_work_line(row, works.get(index), abbreviated, supplier_pdf=draft.is_supplier_pdf)}")
    if abbreviated and len(draft.works) > 12:
        lines.append(f"Ещё {len(draft.works) - 12} работ — в редакторе.")
    materials_title = "Материалы подрядчика" if draft.is_supplier_pdf else "Материалы"
    lines.extend(["", materials_title])
    for index, row in enumerate(draft.materials[:10] if abbreviated else draft.materials):
        line = _material_line(row, materials.get(index), supplier_pdf=draft.is_supplier_pdf, abbreviated=abbreviated)
        if plan and not draft.is_supplier_pdf and index not in materials:
            line += " · в 1С не передаётся"
        lines.append(f"{index + 1}. {line}")
    if not draft.materials:
        lines.append("Не указаны")
    if abbreviated and len(draft.materials) > 10:
        lines.append(f"Ещё {len(draft.materials) - 10} материалов — в редакторе.")
    return lines


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def card_entities(text):
    offset = 0
    entities = []
    for line in text.split("\n"):
        length = _units(line)
        if line in {"Работы", "Материалы", "Материалы подрядчика", "Готово к проверке",
                    QUANTITY_HEADING} or line.startswith(("Заказ-наряд №", "Итого:", "Итого по PDF:")):
            entities.append(MessageEntity(type="bold", offset=offset, length=length))
        offset += length + 1
    return entities


def summary_pages(plan: FillPlan | None, draft: Draft, *, test_save: bool, submitted=False) -> list[str]:
    header, *lines = card_lines(draft, plan)
    if submitted:
        lines.extend(["", "Состав подтверждён." if plan else "Состав по исходному документу."])
    else:
        lines.extend(f"Уточнить: {_one_line(note)}" for note in review_notes(draft))
        source = "PDF" if draft.is_supplier_pdf else "фото"
        lines.extend(["", f"Проверьте данные по {source}.", "Черновик · в 1С не отправлен."])
    if test_save:
        lines.append("Тестовая запись без проведения." if submitted else "При отправке — тестовая запись без проведения.")
    else:
        lines.append("Предпросмотр без сохранения.")
    pages = [header]
    # Keep complete rows together wherever possible. Telegram measures a message in UTF-16 units.
    for line in lines:
        if _units(pages[-1]) + 1 + _units(line) > 4000:
            pages.append(header)
        while _units(line) + 1 + _units(pages[-1]) > 4000:
            room = 4000 - 1 - _units(pages[-1])
            part = line.encode("utf-16-le")[:room * 2].decode("utf-16-le", errors="ignore")
            pages[-1] += "\n" + part
            line = line[len(part):]
            pages.append(header)
        pages[-1] += "\n" + line
    return pages
