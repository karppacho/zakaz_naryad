"""Telegram interface for local, versioned repair-order drafts.

Nothing in this module submits documents to 1C. Telegram network calls occur only
when ``run_bot`` is explicitly started with a configured bot token.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import re
import secrets
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import partial
from pathlib import Path
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramServerError,
)
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    ForceReply,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    Message,
)
from pydantic import ValidationError

from zakaz.article_match import normalize_article
from zakaz.batch_delivery import BatchDelivery
from zakaz.bot_editing import (
    FIELD_CHOICES,
    DraftEdit,
    editor_keyboard,
    field_choices_keyboard,
    field_spec,
    row_keyboard,
    rows_keyboard,
)
from zakaz.bot_menu import (
    CONFIRM_LABEL,
    EDIT_LABEL,
    OPEN_ORDER_LABEL,
    TelegramMenu,
    main_keyboard,
    original_button,
)
from zakaz.catalog import (
    CONFIRMED_ARTICLE_SUFFIX,
    CatalogSnapshot,
    confirmed_material_defaults,
    enrich_draft,
    find_materials,
    has_catalog_placeholder,
    load_optional_catalog,
)
from zakaz.config import Settings
from zakaz.domain import Draft, oil_cost_correction, split_mileage_input, validate_draft
from zakaz.draft_card import card_entities, card_lines, quantity_review_lines, review_notes
from zakaz.fill_dispatch import FillQueueRunner
from zakaz.fill_jobs import FillJob, FillJobStore
from zakaz.fill_status_messages import FillStatusMessages
from zakaz.material_aliases import draft_articles
from zakaz.material_clarification import MaterialClarification
from zakaz.material_quantities import (
    confirm_quantity_without_work_count,
    has_automatic_piece_quantities,
)
from zakaz.oil_clarification import OilClarification
from zakaz.oil_store import PhotoVehicleRequired
from zakaz.one_c_fill import (
    FillPlan,
    FillWork,
    prepare_fill,
    require_fill_profile,
)
from zakaz.one_c_search import (
    OrderCandidate,
    plate_matches_query,
    validated_plate,
    validated_plate_query,
)
from zakaz.one_c_worker import OneCReadError
from zakaz.onec_snapshot import OneCSnapshot, SnapshotLine, compare_one_c_snapshot
from zakaz.order_chat import (
    OrderChat,
    base_line,
    recheck_status,
    recheck_text,
    reply_to,
    save_check_lines,
    save_window_lines,
    saved_text,
    with_pdf_mileage_notice,
)
from zakaz.parser import extract_part_codes
from zakaz.prepared_cards import PreparedCards
from zakaz.repair_reason import without_part_articles
from zakaz.service import (
    PHOTO_ALREADY_SAVED,
    TERMINAL_BATCH_STATES,
    ConflictError,
    PermissionDenied,
    UnsupportedAttachment,
)
from zakaz.service_oils import OilNameInPartCodes
from zakaz.work_choices import content_words
from zakaz.work_clarification import WorkClarification

logger = logging.getLogger(__name__)

DENIED = "Доступ закрыт. Обратитесь к администратору белого списка."
PRIVATE_ONLY = "Работа с документами доступна только в личной переписке с ботом."
START_BY_BUTTON = "После загрузки нажмите «Начать обработку»."
START_BY_ITSELF = "Распознавание начнётся само через несколько секунд после последнего файла."
WORKER_HELP = (
    "Отправьте фото или исходные PDF заказ-нарядов УК ДЕМОСЕРВИС. Они попадут в текущую пачку. "
    f"{START_BY_BUTTON}\n\n"
    "Каждое фото и каждый отдельный заказ в PDF создают свой черновик. PDF читаются на рабочем ПК.\n\n"
    "Откройте «Черновики», чтобы вернуться к заказу, исправить поля и подтвердить данные."
)
ADMIN_HELP = (
    "Вы администратор белого списка.\n"
    "Выберите «Выдать доступ» или «Отозвать доступ» и укажите Telegram ID сотрудника.\n\n"
    "Роль администратора не даёт доступ к документам и рабочим уведомлениям."
)
STATE_LABELS = {
    "collecting": "сбор файлов",
    "processing": "распознаётся",
    "interrupted": "обработка прервана, можно продолжить",
    "drafts_available": "черновики готовы к проверке",
    "complete": "завершена",
    "cancelled": "отменена",
    "error": "ошибка обработки",
    "paused_access_revoked": "приостановлена после изменения доступа",
    "needs_clarification": "нужно уточнение",
    "ready_for_review": "готов к проверке",
    "reviewed_locally": "данные проверены сотрудником",
}


class ImageTooLarge(ValueError):
    pass


class MaterialEditRequiresWork(ValueError):
    pass


class LimitedBuffer(io.BytesIO):
    """Enforce the byte limit even when Telegram omits file_size metadata."""

    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data: bytes) -> int:
        if self.tell() + len(data) > self.limit:
            raise ImageTooLarge("Превышен размер изображения")
        return super().write(data)


def _short(value: Any, limit: int = 180) -> str:
    text = str(value).replace("\x00", "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_draft(record: Any, *, content: Draft | None = None, test_save: bool = False,
                 preflight_problems: Sequence[str] = (), selected_works: tuple[FillWork, ...] = ()) -> str:
    draft = content if content is not None else record.content
    issues = validate_draft(draft)
    quantity_issues = [issue for issue in issues if issue.code == "material_quantity_review"]
    if quantity_issues:
        from zakaz.material_quantities import review_material_quantities

        draft = draft.model_copy(deep=True)
        review_material_quantities(draft)
    lines = card_lines(draft, abbreviated=True, selected_works=selected_works)
    remarks = list(dict.fromkeys(issue.message for issue in issues
                                 if issue.code not in {"material_quantity", "material_quantity_review"}))
    if any(issue.code == "material_quantity" for issue in issues):
        remarks.append("Уточните расход и единицы в строках со знаком ?.")
    remarks.extend(note for note in review_notes(draft) if note not in remarks)
    footer = []
    if remarks:
        footer.append("\nУточнить:")
        footer.extend(f"• {_short(note, 130)}" for note in remarks[:3])
        if len(remarks) > 3:
            footer.append(f"Ещё замечаний: {len(remarks) - 3}.")
    if quantity_issues:
        footer.extend(quantity_review_lines(record, quantity_issues[0]))
    if any(issue.code == "oil_cost_changed" for issue in issues):
        for pos, material in enumerate(draft.materials, 1):
            if oil_cost_correction(draft, material) and (material.price is None or material.amount is None):
                field, label = ("price", "цену за литр") if material.price is None else ("amount", "сумму строки")
                footer.append(f"Укажите {label}: /edit {record.id} {record.version} material.{pos}.{field} <рубли>")
                break
    reviewed = getattr(record, "reviewed_version", None) == record.version
    source = "PDF" if draft.is_supplier_pdf else "фото"
    footer.append("\n✓ Данные проверены" if reviewed else f"\nПроверьте данные по {source}.")
    footer.append("Черновик · в 1С не отправлен.")
    if test_save:
        footer.append("При отправке — тестовая запись без проведения.")
    additional = [issue for issue in preflight_problems
                  if issue not in remarks[:3] and all(issue != item.message for item in quantity_issues[:1])]
    if additional:
        footer.append("\nПеред передачей в 1С:")
        footer.extend(f"• {_short(issue, 170)}" for issue in additional[:5])
    tail = "\n".join(footer)
    available = 3899 - len(tail.encode("utf-16-le")) // 2
    body = "\n".join(lines).encode("utf-16-le")[:available * 2].decode("utf-16-le", errors="ignore")
    return body + "\n" + tail


def _pdf_failure_lines(pages: list[Any]) -> list[str]:
    failed = [(i, page) for i, page in enumerate(pages, 1)
              if page.state == "error" and getattr(page, "media_type", None) == "application/pdf"]
    lines = [f"Файл {i} (PDF): {_short(page.error_detail or 'Не удалось прочитать документ.', 180)}"
             for i, page in failed[:12]]
    if len(failed) > 12:
        lines.append(f"Ещё PDF с ошибками: {len(failed) - 12}.")
    return lines


def format_process_summary(batch: Any, pages: list[Any], records: list[Any]) -> str:
    failures = sum(page.state == "error" and getattr(page, "media_type", None) != "application/pdf"
                   for page in pages)
    unavailable = sum(page.path is None and not getattr(page, "repeated", False) for page in pages)
    lines = []
    if failures:
        lines.append(f"Не удалось распознать фото: {failures}. Можно повторить обработку.")
    lines.extend(_pdf_failure_lines(pages))
    if unavailable:
        noun = "файлов" if any(getattr(p, "media_type", None) == "application/pdf" for p in pages) else "фото"
        lines.append(f"Недоступных {noun}: {unavailable}. Загрузите их заново.")
    if not records:
        lines.append("Черновики не получены. Откройте «Черновики» для повторной обработки.")
    return "\n".join(lines)


def comparison_catalog_names(draft: Draft, report: dict, catalog_path: Path | CatalogSnapshot | None) -> dict[int, str]:
    materials = report["materials"]
    paired = {item["draft_index"] for item in materials["suggestions"] + materials["different_codes"]}
    lookups = {item["index"]: draft.materials[item["index"]].article for item in materials["unmatched_draft"]
               if item["index"] not in paired and draft.materials[item["index"]].article}
    if not lookups:
        return {}
    catalog = catalog_path if isinstance(catalog_path, CatalogSnapshot) else load_optional_catalog(catalog_path)
    if catalog is None:
        return {}
    names = {}
    for index, code in lookups.items():
        items = find_materials(catalog, code)
        if len(items) == 1:
            names[index] = items[0].name
    return names


def format_one_c_comparison(snapshot: OneCSnapshot, draft: Draft, report: dict, *,
                            catalog_names: dict[int, str] | None = None) -> str:
    """Plain-text, advisory report; no source payload or internal identifiers."""
    def number(value: Any) -> str:
        if value is None:
            return "уточнить"
        result = format(Decimal(str(value)), "f")
        return result.rstrip("0").rstrip(".") if "." in result else result

    def measure(row: Any) -> str:
        actual = getattr(row, "quantity_actual", None)
        quantity = actual if actual is not None else row.quantity
        return (f"{number(quantity).replace('.', ',')} {row.unit or '(ед. уточнить)'}"
                if quantity is not None else "расход уточнить")

    checks = {item["field"]: item for item in report["checks"]}
    labels = {"match": "совпадает", "mismatch": "отличается", "unknown": "уточнить"}
    lines = [
        "Сверка с открытым документом 1С · требует проверки",
        f"1С №{_short(snapshot.document.number, 40)} · {_short(snapshot.document.date, 30)}",
        f"Госномер: {snapshot.plate or 'уточнить'} — {labels[checks['plate']['status']]}",
        f"Пробег: {snapshot.mileage if snapshot.mileage is not None else 'уточнить'} км"
        f" — {labels[checks['mileage']['status']]}",
        f"Работы: в черновике {len(report['works']['matched']) + len(report['works']['unmatched_draft'])},"
        f" в 1С {len(snapshot.works)}; совпадений по названию: {len(report['works']['matched'])}.",
        f"Материалы: в черновике {len(draft.materials)}, в 1С {len(snapshot.materials)}.",
    ]
    cost_label = "Цены и суммы работ в 1С" if draft.is_supplier_pdf else "Цены и суммы 1С"
    if any(row.price is None or row.amount is None for row in snapshot.works) or not snapshot.works:
        lines.append(f"{cost_label}: уточнить — часть данных недоступна.")
    else:
        lines.append(f"{cost_label} видны; сверьте их по исходному документу.")

    materials = report["materials"]
    unique = [item for item in materials["suggestions"] if item["unique"]]
    ambiguous = [item for item in materials["suggestions"] if not item["unique"]]
    entries = materials["matched"] + unique
    if draft.is_supplier_pdf and draft.materials:
        equal_costs = sum(
            {check["field"] for check in item["checks"] if check["status"] == "match"} >= {"price", "amount"}
            for item in materials["matched"]
        )
        lines.append(f"Материалы с совпадающими ценой и суммой — {equal_costs} из {len(draft.materials)}.")
    if entries:
        lines.append("\nСовпадения в материалах заказа")
        for item in entries[:8]:
            row = snapshot.materials[item["snapshot_index"]]
            original = draft.materials[item["draft_index"]]
            code = original.article or row.article
            name = _short(row.name or "Название уточнить", 80)
            if item["method"] == "display_article" and "observed_code" in item:
                name = f"{_short(item['observed_code'], 40)} · {name}"
            label = _short(code, 50) if code else "По названию"
            if all(check["status"] == "match" for check in item["checks"] if check["field"] in {"quantity", "unit"}):
                lines.append(f"• {label} → {name} — {measure(row)} в черновике и 1С.")
            else:
                lines.append(f"• {label} → {name}. В черновике {measure(original)}, в 1С {measure(row)}. Сверьте расход.")
            if draft.is_supplier_pdf:
                for check in item["checks"]:
                    if check["field"] in {"price", "amount"} and check["status"] != "match":
                        field = "Цена" if check["field"] == "price" else "Сумма"
                        in_pdf = number(check["draft"]).replace(".", ",") + " ₽" if check["draft"] is not None else "уточнить"
                        in_1c = number(check["snapshot"]).replace(".", ",") + " ₽" if check["snapshot"] is not None else "нет данных"
                        lines.append(f"  {field} по PDF — {in_pdf}, в 1С — {in_1c}.")
        if len(entries) > 8:
            lines.append(f"Ещё совпадений: {len(entries) - 8}.")
    if ambiguous:
        lines.append("\nНесколько строк могут соответствовать одной позиции. Сверьте вручную.")
        for item in ambiguous[:4]:
            row = snapshot.materials[item["snapshot_index"]]
            lines.append(f"• {_short(item['article'], 40)} → {_short(row.name, 70)}, {measure(row)}.")
        if len(ambiguous) > 4:
            lines.append(f"Ещё возможных пар: {len(ambiguous) - 4}.")
    different = materials["different_codes"]
    if different:
        lines.append("\nАртикулы различаются. Проверьте по исходному документу.")
        for item in different[:4]:
            original = draft.materials[item["draft_index"]]
            row = snapshot.materials[item["snapshot_index"]]
            lines.append(f"• У подрядчика {_short(original.article, 40)} ({measure(original)} в черновике), "
                         f"в 1С {_short(item['observed_code'], 40)} ({measure(row)}) · {_short(row.name, 70)}.")
        if len(different) > 4:
            lines.append(f"Ещё пар с разными артикулами: {len(different) - 4}.")
    paired = materials["suggestions"] + different
    paired_drafts = {item["draft_index"] for item in paired}
    paired_rows = {item["snapshot_index"] for item in paired}
    remaining_drafts = [item for item in materials["unmatched_draft"] if item["index"] not in paired_drafts]
    remaining_rows = [item for item in materials["unmatched_snapshot"] if item["index"] not in paired_rows]
    if remaining_drafts:
        lines.append("\nУ подрядчика без пары в строках 1С")
        for item in remaining_drafts[:4]:
            index = item["index"]
            original = draft.materials[index]
            code = original.article
            name = (catalog_names or {}).get(index)
            if name:
                label = f"{_short(code, 40)} · по справочнику {_short(name, 75)}"
            elif code and original.name != f"Материал ({code})":
                label = f"{_short(code, 40)} · {_short(original.name, 70)}"
            else:
                label = _short(code or original.name, 70)
            lines.append(f"• {label} — {measure(original)} в черновике.")
        if len(remaining_drafts) > 4:
            lines.append(f"Ещё строк подрядчика: {len(remaining_drafts) - 4}.")
    summaries = (
        ("В 1С без пары у подрядчика", remaining_rows, True),
        ("Работы черновика без точного совпадения", report["works"]["unmatched_draft"], False),
        ("Работы 1С без точного совпадения", report["works"]["unmatched_snapshot"], False),
    )
    for title, rows, include_measure in summaries:
        if rows:
            names = "; ".join(
                _short(item["name"] or "Название уточнить", 70)
                + (f" — {measure(snapshot.materials[item['index']])}" if include_measure else "")
                for item in rows[:4]
            )
            extra = f"; ещё {len(rows) - 4}" if len(rows) > 4 else ""
            lines.append(f"\n{title}: {names}{extra}.")
    footer = (
        "\n\nСнимок частичный. Совпадение госномера не подтверждает тот же исходный заказ-наряд."
        "\nСверьте по исходному документу. Черновик не изменён; в 1С ничего не записано."
    )
    body = "\n".join(lines)
    room = 3500 - len(footer)
    if len(body) > room:
        body = body[:room - 1].rstrip() + "…"
    return body + footer


def _names_photo_article_material(draft: Draft, index: int, name: str) -> bool:
    """Keep a literal photo article when the editor names the part on a code-only row."""
    work = draft.works[index]
    reading = work.photo_reading
    if (draft.is_supplier_pdf or not work.performed or len(work.part_codes) != 1
            or reading is None or reading.article_issue or not re.fullmatch(r"[a-zа-яё -]+\.?", name, re.I)):
        return False
    article = normalize_article(work.part_codes[0])
    original = reading.first_bracket_articles
    observed_codes = (*reading.first_articles, *reading.first_column_articles)
    if (not article or [normalize_article(code) for code in original] != [article]
            or any(normalize_article(code) != article for code in observed_codes)
            or without_part_articles(reading.first_name, original).strip()):
        return False

    linked_materials = [row for row in draft.materials if row.source_work == index]
    if len(linked_materials) != 1:
        return False
    material, = linked_materials
    if not material.catalog_id or normalize_article(material.article or "") != article:
        return False
    material_words = content_words(material.name)
    name_words = content_words(name)
    current_name = without_part_articles(work.name, work.part_codes).strip()
    current_words = content_words(current_name)
    return bool(name_words and name_words <= material_words
                and (not current_name or current_words and current_words <= material_words))


def edit_draft(draft: Draft, field: str, value: str) -> Draft:
    """Only user-editable business fields; no external references or audit data."""
    data = draft.model_dump(mode="json")
    scalar_fields = {"plate", "mileage", "model", "total", "source_number", "vin"}
    if field == "uncertainties":
        parsed = json.loads(value)
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise ValueError("Укажите JSON-массив строк")
        data[field] = parsed
    elif field in scalar_fields:
        if field == "mileage":
            number, explanation = split_mileage_input(value)
            data[field] = int(number)
            data["photo_mileage_issue"] = None
            data["photo_mileage_confirmation"] = None
            if draft.photo_header_first is not None and draft.source_date and draft.plate:
                data["photo_mileage_confirmation"] = {
                    "source_date": draft.source_date, "plate": draft.plate, "vin": draft.vin,
                    "mileage": data[field], "reason": explanation,
                    "basis": draft.photo_mileage_basis.model_dump(mode="json") if draft.photo_mileage_basis else None,
                }
            elif explanation:
                raise ValueError("Для пояснения пробега нужны дата и госномер из заказа")
        elif field == "total":
            data[field] = str(Decimal(value.replace(" ", "").replace(",", ".")))
        else:
            data[field] = value.strip()
        if field == "plate":
            data["plate_raw"] = value.strip()
    else:
        parts = field.split(".")
        if len(parts) != 3 or parts[0] not in {"work", "material"}:
            raise ValueError("Неизвестное поле")
        collection = "works" if parts[0] == "work" else "materials"
        index = int(parts[1]) - 1
        key = parts[2]
        allowed = (
            {"name", "quantity", "price", "amount", "performed", "part_codes"}
            if collection == "works"
            else {"quantity", "unit"}
        )
        if collection == "materials" and draft.is_supplier_pdf:
            allowed.update({"name", "article", "price", "amount"})
        elif (collection == "materials" and key in {"price", "amount"} and 0 <= index < len(draft.materials)
              and oil_cost_correction(draft, draft.materials[index])):
            allowed.update({"price", "amount"})
        if collection == "materials" and key in {"article", "name"} and not draft.is_supplier_pdf:
            if index < 0 or index >= len(draft.materials):
                raise ValueError("Неизвестная строка")
            if key == "name" or draft.materials[index].source_work is not None:
                raise MaterialEditRequiresWork("Исправьте артикул в исходной работе")
            allowed.add("article")
        if key not in allowed or index < 0 or index >= len(data[collection]):
            raise ValueError("Неизвестное поле или строка")
        row = data[collection][index]
        if collection == "materials" and key in {"name", "article"}:
            row.update(catalog_id=None, one_c_ref=None, candidates=[])
            row["source"] = row["source"].removesuffix(CONFIRMED_ARTICLE_SUFFIX)
            if key == "article" and (not value.strip() or len(value.strip()) > 80):
                raise ValueError("Введите артикул длиной до 80 символов")
        if collection == "works" and key == "price":
            charge = value.strip().casefold().replace("ё", "е")
            if charge in {"включено", "отдельно"}:
                if charge == "включено" and not row["performed"]:
                    raise ValueError("Укажите выполненную работу для исключения отдельной оплаты")
                row["included_in_other_work"] = charge == "включено"
                return Draft.model_validate(data)
            row["included_in_other_work"] = False
        if key in {"quantity", "price", "amount"}:
            result: Any = str(Decimal(value.replace(" ", "").replace(",", ".")))
        elif key == "performed":
            normalized = value.strip().lower()
            if normalized not in {"да", "нет", "true", "false", "1", "0"}:
                raise ValueError("Укажите да или нет")
            result = normalized in {"да", "true", "1"}
        elif key == "part_codes":
            parsed = json.loads(value)
            if not isinstance(parsed, list) or not all(
                isinstance(item, str) and item.strip() for item in parsed
            ):
                raise ValueError("Укажите JSON-массив непустых артикулов")
            result = list(dict.fromkeys(item.strip() for item in parsed))
        else:
            result = value.strip()
        row[key] = result
        if (collection == "works" and key in {"quantity", "price"} and not draft.is_supplier_pdf
                and row["quantity"] is not None and row["price"] is not None):
            amount = Decimal(row["quantity"]) * Decimal(row["price"])
            row["amount"] = str(amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
        if collection == "materials" and key == "quantity" and not draft.is_supplier_pdf:
            work_index = draft.materials[index].source_work
            if work_index is not None and 0 <= work_index < len(draft.works):
                row["quantity_confirmed_for_work"] = data["works"][work_index]["quantity"]
                if row["quantity_confirmed_for_work"] is None:
                    row["source"] = confirm_quantity_without_work_count(draft.materials[index])
        if collection == "works" and key == "name" and result != draft.works[index].name.strip():
            codes = extract_part_codes(result)
            if codes or not _names_photo_article_material(draft, index, result):
                row["part_codes"] = codes
                row["part_codes_reviewed"] = False
            row["reason_name"] = None
        if collection == "works" and key == "part_codes":
            row["part_codes_reviewed"] = True
            row["reason_name"] = None
    return Draft.model_validate(data)


def batch_keyboard(batch_id: str, *, label: str = "Начать обработку") -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=f"process:{batch_id}")]
        ]
    )


def draft_keyboard(record: Any, *, test_save: bool = False) -> InlineKeyboardMarkup:
    review_action = "review_save" if test_save else "review"
    rows = [
        [InlineKeyboardButton(text=CONFIRM_LABEL, callback_data=f"{review_action}:{record.id}:{record.version}")],
        [InlineKeyboardButton(text=EDIT_LABEL, callback_data=f"edit:{record.id}:{record.version}")],
    ]
    content = getattr(record, "content", None)
    if (content is not None and content.ocr_engine.startswith(("openai:", "gemini:")) and len(content.pages) == 1
            and getattr(record, "state", None) in {"needs_clarification", "ready_for_review"}):
        rows.append([InlineKeyboardButton(text="🤖 Обработать фото ещё раз",
                                          callback_data=f"reread:{record.id}:{record.version}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _fill_target(message: Message, args: list[str] | None = None) -> tuple[str, int] | None:
    if args is None:
        args = (message.text or "").split()[1:]
    if not args:
        card = message.reply_to_message
        if (not card or card.chat.id != message.chat.id or not card.from_user or not card.from_user.is_bot
                or card.from_user.id != message.bot.id or card.forward_origin or not card.reply_markup):
            return None
        reviews = [button.callback_data for row in card.reply_markup.inline_keyboard for button in row
                   if button.callback_data and button.callback_data.startswith(("review:", "review_save:"))]
        if len(reviews) != 1:
            return None
        args = reviews[0].split(":")[1:]
    if (len(args) != 2 or not 1 <= len(args[0]) <= 36 or ":" in args[0]
            or not 1 <= len(args[1]) <= 10 or not args[1].isascii() or not args[1].isdigit()):
        return None
    version = int(args[1])
    return (args[0], version) if version > 0 else None


def _fill_status_text(job: FillJob, record, *, compact: bool = False) -> str:
    number = record.content.source_number if record.version == job.version else None
    title = f"Заказ №{_short(number, 45)}" if number else f"Задание №{job.row_id}"
    if job.state == "duplicate":
        return f"{title} · версия {job.version}\n{job.detail}"
    if recheck_status(job):
        if compact:
            stage = "повторная сверка" if job.rechecking else "требуется повторная сверка"
            return f"{title} · версия {job.version} — {stage}."
        return recheck_text(job, record)
    labels = {
        "queued": "в очереди на заполнение 1С", "preparing": "готовлю данные",
        "running": "заполняется форма в 1С", "done": "заполнение завершено",
        "failed": "заполнение не началось", "uncertain": "нужно сверить форму в 1С",
        "cancelled": "снят с очереди",
    }
    if job.mode == "test_save":
        labels = {
            "queued": "в очереди на тестовую запись в 1С", "preparing": "готовлю данные для тестовой записи",
            "running": "заполняю заказ для тестовой записи", "done": f"записан в 1С без проведения, №{job.saved_number}",
            "failed": "заказ по этому заданию не записан", "uncertain": "результат тестовой записи нужно сверить в 1С",
            "discrepancy": "записан с расхождением — требуется сверка", "cancelled": "снят с очереди",
        }
    elif compact:
        title += " · предпросмотр"
    text = f"{title} · версия {job.version} — {labels[job.state]}."
    if compact:
        return text
    text += base_line(job)
    if job.mode == "test_save" and job.state in {"uncertain", "discrepancy"}:
        return text + "\n" + save_check_lines(job, record)
    if job.mode == "test_save" and (window := save_window_lines(job)):
        return text + "\n" + window
    if job.detail:
        text += "\n" + _short(job.detail, 1600)
    if job.state == "queued":
        text += "\nМожно отправить следующее фото."
    elif job.state == "uncertain":
        text += "\nЕсли форма уже заполнена, нажмите «Форма проверена и заполнена»."
        if record.version == job.version:
            text += " Если нужна новая попытка, закройте прежнюю форму и нажмите «Повторить предпросмотр»."
        else:
            text += f" Для нового заполнения откройте текущую версию {record.version}."
    elif job.state == "failed" and job.mode == "preview":
        text += "\nПосле исправления причины нажмите «Повторить предпросмотр»."
    return text


@dataclass
class _AlbumReceipt:
    message: Message
    batch_id: str | None = None
    pending: int = 0
    received: set[int] = field(default_factory=set)
    duplicates: int = 0
    total: int = 0
    generation: int = 0
    last_update: float = 0
    task: asyncio.Task | None = None
    ack: Message | None = None
    flushing: bool = False


@dataclass(frozen=True, kw_only=True)
class _HistoryMessage:
    token: str = field(default_factory=lambda: secrets.token_urlsafe(9))
    created: float = field(default_factory=lambda: monotonic())
    message_id: int = 0
    offset: int = 0


@dataclass(frozen=True)
class _PlateChoices(_HistoryMessage):
    query: str
    plates: tuple[str, ...]

    def page(self) -> tuple[str, InlineKeyboardMarkup]:
        page = self.plates[self.offset:self.offset + 5]
        heading = f"По запросу {self.query} найдено несколько машин.\nВыберите госномер."
        buttons = [[InlineKeyboardButton(text=plate, callback_data=f"hist:{self.token}:{i}")]
                   for i, plate in enumerate(page, self.offset)]
        if len(self.plates) > 5:
            heading += f"\n\nМашины {self.offset + 1}–{self.offset + len(page)} из {len(self.plates)}"
            navigation = []
            if self.offset:
                navigation.append(InlineKeyboardButton(text="Назад", callback_data=f"hist:{self.token}:back"))
            if self.offset + len(page) < len(self.plates):
                navigation.append(InlineKeyboardButton(text="Ещё", callback_data=f"hist:{self.token}:more"))
            buttons.append(navigation)
        return heading, InlineKeyboardMarkup(inline_keyboard=buttons)


def _sync_stamp(checked: datetime | None) -> str:
    if checked is None:
        return ""
    local = checked.astimezone(ZoneInfo("Europe/Moscow"))
    return f"Сверено с 1С {local:%d.%m.%Y} в {local:%H:%M} МСК"


def _history_order_label(order: OrderCandidate, qualifier: str = "") -> str:
    date = order.sort_key()[0].strftime("%d.%m.%y")
    mileage = "—" if order.mileage is None else f"{order.mileage:,}".replace(",", " ")
    if order.reason is None:
        reason = "Причина недоступна"
    else:
        reason = " ".join(order.reason.replace("\x00", "").split()) or "Не указана"
        if len(reason) > 38:
            prefix = reason[:37]
            boundary = prefix.rfind(" ")
            reason = (prefix[:boundary] if boundary >= 24 else prefix).rstrip() + "…"
    return f"{date}{qualifier} · {mileage} км · {reason}"


@dataclass(frozen=True)
class _HistoryView(_HistoryMessage):
    plate: str
    orders: tuple[OrderCandidate, ...]
    checked: datetime | None = None
    detail: bool = False
    captions: tuple[str, ...] = ()
    caption_index: int = 0

    def detail_keyboard(self) -> InlineKeyboardMarkup:
        def button(text: str, action: str) -> InlineKeyboardButton:
            return InlineKeyboardButton(text=text, callback_data=f"hist:{self.token}:{action}")

        navigation = []
        if self.caption_index > 0:
            navigation.append(button("Назад", "prev"))
        if self.caption_index + 1 < len(self.captions):
            navigation.append(button("Далее", "next"))
        rows = [navigation] if navigation else []
        rows.append([button("Назад к истории", "back")])
        return InlineKeyboardMarkup(inline_keyboard=rows)

    def page(self) -> tuple[str, InlineKeyboardMarkup]:
        page = self.orders[self.offset:self.offset + 5]
        heading = (f"История заказов · {self.plate}\n\n"
                   f"Заказы {self.offset + 1}–{self.offset + len(page)} из {len(self.orders)}")
        if self.checked is not None:
            heading += "\n" + _sync_stamp(self.checked)
        buttons = []
        labels = [_history_order_label(order) for order in page]
        for index, (order, label) in enumerate(zip(page, labels), self.offset):
            if labels.count(label) > 1:
                conflicts = [other for other, caption in zip(page, labels) if caption == label]
                # Put the distinguishing text before the reason so it survives mobile truncation.
                qualifier = f" №{order.number}"
                if sum(other.number == order.number for other in conflicts) > 1:
                    qualifier = f" {order.date.partition(' ')[2]}{qualifier}"
                label = _history_order_label(order, qualifier)
            buttons.append([InlineKeyboardButton(text=label, callback_data=f"hist:{self.token}:{index}")])
        buttons.append([InlineKeyboardButton(text="Ещё", callback_data=f"hist:{self.token}:more")])
        return heading, InlineKeyboardMarkup(inline_keyboard=buttons)


def _history_detail(order: OrderCandidate, snapshot: OneCSnapshot, *, limit: int | None = 4000,
                    checked: datetime | None = None) -> str:
    def number(value: Decimal | int) -> str:
        whole, _, fraction = format(value, ",f").partition(".")
        fraction = fraction.rstrip("0")
        return whole.replace(",", " ") + ("," + fraction if fraction else "")

    def row_text(row: SnapshotLine) -> str:
        name = _short(" ".join((row.name or "Название не указано").split()), 150)
        if row.article and row.article.casefold() not in name.casefold():
            name += f" ({_short(row.article, 60)})"
        quantity = row.quantity_actual if row.quantity_actual is not None else row.quantity
        if quantity is not None:
            name += f" — {number(quantity)}" + (f" {_short(row.unit, 12)}" if row.unit else "")
        if row.amount is not None:
            name += f" · {number(row.amount)} ₽"
        elif row.price is not None:
            name += f" · цена {number(row.price)} ₽"
        return f"• {name}"

    header = [f"Заказ 1С №{snapshot.document.number} · {snapshot.document.date}",
              f"{snapshot.plate} · " + (f"{number(snapshot.mileage)} км" if snapshot.mileage is not None
                                        else "пробег не указан")]
    if order.total is not None:
        header.append(f"Сумма по заказу {number(order.total)} ₽")
    if checked is not None:
        header.append(_sync_stamp(checked))
    sections = [[row_text(row) for row in rows] for rows in (snapshot.works, snapshot.materials)]
    totals = [len(lines) for lines in sections]
    partial = [
        any(issue in (f"{kind}.row_count_unverified", f"{kind}.row_count_mismatch") or
            (issue.startswith(f"{kind}.") and issue.endswith(".truncated"))
            for issue in snapshot.issues)
        for kind in ("works", "materials")
    ]

    def render() -> str:
        parts = list(header)
        for title, lines, total, incomplete in zip(("Работы", "Материалы"), sections, totals, partial, strict=True):
            parts.extend(("", title))
            parts.extend(lines)
            if total == 0:
                parts.append("Количество строк в 1С не подтверждено." if incomplete else "Строк нет.")
            elif incomplete:
                parts.append("Показаны доступные данные. Полнота не подтверждена.")
            if len(lines) < total:
                parts.append(f"Показано {len(lines)} из {total}.")
        return "\n".join(parts)

    text = render()
    while limit is not None and len(text.encode("utf-16-le")) // 2 > limit:
        # Keep room for both sections and for the explicit omitted-row counts.
        max(sections, key=lambda lines: sum(map(len, lines))).pop()
        text = render()
    return text


def _history_captions(text: str) -> tuple[str, ...]:
    """Keep the order identity and section name visible when a PDF caption needs multiple pages."""
    if len(text.encode("utf-16-le")) <= 2048:
        return (text,)
    heading, _, body = text.partition("\n\n")
    pages = []
    start = 0
    materials_at = body.index("\n\nМатериалы\n") + 2
    while start < len(body):
        prefix = heading + "\n\n"
        if start and start != materials_at:
            prefix += "Работы\n" if start < materials_at else "Материалы\n"
        room = 2048 - len(prefix.encode("utf-16-le"))
        chunk = body[start:start + 1024].encode("utf-16-le")[:room].decode("utf-16-le", errors="ignore")
        if start + len(chunk) < len(body):
            boundary = chunk.rfind("\n")
            if boundary > 0:
                chunk = chunk[:boundary]
        pages.append(prefix + chunk.rstrip("\n"))
        start += len(chunk)
        while start < len(body) and body[start] == "\n":
            start += 1
    return tuple(pages)


class BotController:
    ALBUM_RECEIPT_DELAY = 1.0

    def __init__(self, service: Any, settings: Settings, processor: Any = None,
                 *, one_c_reader: Any = None, fill_jobs: FillJobStore | None = None):
        self.service = service
        self.settings = settings
        self.processor = processor
        self.one_c_reader = one_c_reader
        self.router = Router(name="zakaz")
        self.tasks: dict[str, asyncio.Task] = {}
        self._active_photo_rereads: set[str] = set()
        self.upload_locks: dict[int, asyncio.Lock] = {}
        self.upload_receipts: dict[int, tuple[str, Message]] = {}
        self.album_receipts: dict[tuple[int, str], _AlbumReceipt] = {}
        self.auto_starts: dict[int, asyncio.Task] = {}
        self._closing = False
        self.history_views: dict[int, _HistoryView | _PlateChoices] = {}
        self.fill_jobs = fill_jobs
        self.fill_runner: FillQueueRunner | None = None
        self.recent_review_callbacks: deque[str] = deque(maxlen=256)
        self.order_chat = OrderChat(self)
        self.material_clarification = MaterialClarification(self)
        self.oil_clarification = OilClarification(self)
        self.oil_clarification.register(self.router)
        self.work_clarification = WorkClarification(self)
        self.work_clarification.register(self.router)
        self.prepared_cards = PreparedCards(self)
        self.batch_delivery = BatchDelivery(self)
        self.fill_status_messages = FillStatusMessages(self)
        self.fill_status_messages.register(self.router)
        self.prepared_cards.register(self.router)
        self.router.callback_query.register(self._reread_photo, F.data.regexp(r"^reread:[a-f0-9-]{36}:[1-9][0-9]{0,9}$"))
        self._register()

    @property
    def one_c_available(self) -> bool:
        return self.settings.one_c_read_enabled and self.one_c_reader is not None

    @property
    def fill_preview_available(self) -> bool:
        return self.one_c_available and self.settings.one_c_fill_preview_enabled

    @property
    def test_save_available(self) -> bool:
        return self.fill_preview_available and self.settings.one_c_write_enabled

    def _can_save_draft(self, record: Any) -> bool:
        if not self.test_save_available or not getattr(record, "test_save_eligible", False):
            return False
        try:
            require_fill_profile(record.content)
        except OneCReadError:
            return False
        return True

    def _draft_keyboard(self, record: Any, *, preview_only: bool = False) -> InlineKeyboardMarkup:
        return draft_keyboard(record, test_save=not preview_only and self._can_save_draft(record))

    def _begin_album(self, message: Message, user_id: int) -> _AlbumReceipt:
        now = asyncio.get_running_loop().time()
        for key, item in list(self.album_receipts.items()):
            if item.pending == 0 and (item.task is None or item.task.done()) and now - item.last_update > 300:
                self.album_receipts.pop(key, None)
        key = (user_id, message.media_group_id)
        album = self.album_receipts.setdefault(key, _AlbumReceipt(message))
        album.message = message
        album.pending += 1
        album.generation += 1
        album.last_update = now
        # Restart the delay only. Cancelling an active flush can interrupt a
        # database read or leave an untracked Telegram message.
        if album.task and not album.task.done() and not album.flushing:
            album.task.cancel()
        return album

    def _schedule_album(self, album: _AlbumReceipt, user_id: int) -> None:
        if self._closing or album.pending or not album.received or album.flushing:
            return
        album.task = asyncio.create_task(self._flush_album(album, user_id))
        album.task.add_done_callback(self._album_finished)

    @staticmethod
    def _album_finished(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            logger.error("Album receipt failed (%s)", type(task.exception()).__name__)

    async def _flush_album(self, album: _AlbumReceipt, user_id: int) -> None:
        await asyncio.sleep(self.ALBUM_RECEIPT_DELAY)
        async with self.upload_locks.setdefault(user_id, asyncio.Lock()):
            if self._closing or album.pending:
                return
            generation = album.generation
            album.flushing = True
            try:
                if await self._role(user_id) != "worker":
                    return
                batch = await self.service.get_batch(user_id, album.batch_id)
                # The delayed receipt must never replace a draft card.
                if batch.state != "collecting":
                    return
                pages = await self.service.list_pages(user_id, album.batch_id)
                if not self._closing and album.generation == generation:
                    noun = "файлов" if any(p.media_type == "application/pdf" for p in pages) else "фото"
                    text = f"Принято {noun}: {len(album.received)}."
                    if album.duplicates:
                        text += f" Повторных: {album.duplicates}."
                    if len(pages) != len(album.received):
                        text += f" В пачке: {len(pages)}."
                    if self.settings.auto_start_seconds:
                        text += " Распознаю через несколько секунд, если больше ничего не придёт."
                    ack = await self._send(
                        album.ack or album.message, user_id, text,
                        replace=album.ack is not None, reply_markup=self._receipt_markup(album.batch_id),
                        scope=album.batch_id,
                    )
                    if isinstance(ack, Message):
                        album.ack = ack
            finally:
                album.flushing = False
        if album.generation != generation:
            self._schedule_album(album, user_id)

    def _receipt_markup(self, batch_id: str) -> InlineKeyboardMarkup | None:
        # Without a quiet period the worker starts recognition with the button.
        return None if self.settings.auto_start_seconds else batch_keyboard(batch_id)

    def _schedule_start(self, user_id: int, batch_id: str, upload: Message) -> None:
        """Start recognition once the worker has sent nothing for a few seconds."""
        delay = self.settings.auto_start_seconds
        if self._closing or not delay:
            return
        previous = self.auto_starts.get(user_id)
        if previous is not None and not previous.done():
            previous.cancel()
        task = asyncio.create_task(self._auto_start(user_id, batch_id, upload, delay))
        self.auto_starts[user_id] = task
        task.add_done_callback(self._auto_start_finished)

    @staticmethod
    def _auto_start_finished(task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception():
            logger.error("Automatic batch start failed (%s)", type(task.exception()).__name__)

    async def _auto_start(self, user_id: int, batch_id: str, upload: Message, delay: float) -> None:
        await asyncio.sleep(delay)
        async with self.upload_locks.setdefault(user_id, asyncio.Lock()):
            # Keep the timer replaceable while a more recent upload holds the lock.
            if self._closing or self.auto_starts.get(user_id) is not asyncio.current_task():
                return
            del self.auto_starts[user_id]
            if await self._role(user_id) != "worker":
                return
            if any(item.batch_id == batch_id and item.pending for item in self.album_receipts.values()):
                self._schedule_start(user_id, batch_id, upload)
                return
            batch = await self.service.get_batch(user_id, batch_id)
            if batch.state != "collecting" or batch.id in self.tasks:
                return
            pages = await self.service.list_pages(user_id, batch.id)
            if not pages:
                return
            progress = self._latest_receipt(user_id, batch.id)
            if progress is None:
                progress = await self._send(upload, user_id, "Распознаю…", scope=batch.id)
                if not isinstance(progress, Message):
                    return
            self.order_chat.note(user_id, batch.id, progress)
            await self._launch(progress, user_id, batch, pages)

    def _latest_receipt(self, user_id: int, batch_id: str) -> Message | None:
        receipts = [album.ack for (owner, _), album in self.album_receipts.items()
                    if owner == user_id and album.batch_id == batch_id and isinstance(album.ack, Message)]
        single = self.upload_receipts.get(user_id)
        if single and single[0] == batch_id:
            receipts.append(single[1])
        return max(receipts, key=lambda receipt: receipt.message_id, default=None)

    async def _launch(self, message: Message, user_id: int, batch: Any, pages: list[Any]) -> None:
        await self.service.set_batch_state(user_id, batch.id, "processing", sequential=len(pages) > 1,
                                           streaming=self.settings.auto_submit)
        task = asyncio.create_task(self._process(message, user_id, batch.id))
        self.tasks[batch.id] = task
        task.add_done_callback(lambda done, key=batch.id: self._finish_task(key, done))

    async def _role(self, user_id: int) -> str | None:
        return await self.service.get_role(user_id)

    async def _guard(self, message: Message, *, admin: bool = False) -> int | None:
        if message.chat.type != "private":
            await message.answer(PRIVATE_ONLY)
            return None
        if not message.from_user:
            return None
        user_id = message.from_user.id
        if await self._role(user_id) != ("admin" if admin else "worker"):
            await message.answer(DENIED)
            return None
        return user_id

    async def _send(self, message: Message, user_id: int, text: str, *, replace: bool = False,
                    reply: int | None = None, scope: str | None = None, **kwargs: Any):
        """Send or edit a worker's message.

        reply quotes the worker's photo in a new message. scope marks a new message as a
        prompt or notice of that order or batch, deleted once it moves on.
        """
        if await self._role(user_id) == "worker":
            if replace:
                try:
                    return await message.edit_text(text, **kwargs)
                except TelegramBadRequest as exc:
                    if "message is not modified" in str(exc).lower():
                        return None
            if reply:
                kwargs["reply_parameters"] = reply_to(reply)
            sent = await message.answer(text, **kwargs)
            self.order_chat.note(user_id, scope, sent)
            return sent

    async def _error(self, message: Message, error: Exception, *, replace: bool = False) -> None:
        name = type(error).__name__
        if name == "PermissionDenied":
            text = DENIED
        elif name == "ConflictError":
            text = "Черновик уже изменён. Откройте актуальную версию и повторите проверку."
        elif name == "ReviewError":
            text = "Проверка не сохранена: сначала исправьте замечания в черновике."
        elif isinstance(error, ImageTooLarge):
            text = "Файл превышает допустимый размер. Отправьте файл меньшего размера."
        elif isinstance(error, UnsupportedAttachment):
            text = str(error)
        elif isinstance(error, PhotoVehicleRequired):
            text = str(error)
        elif isinstance(error, MaterialEditRequiresWork):
            text = (
                "Откройте «Редактировать» → «Работы», выберите исходную работу и её артикулы. "
                "После изменения подбор материалов будет выполнен заново."
            )
        elif isinstance(error, (ValueError, ValidationError, InvalidOperation)):
            text = "Проверьте введённое значение. Инструкции доступны по кнопке «Помощь»."
        else:
            logger.error("Telegram operation failed (%s)", name)
            text = "Операция не завершена. Повторите позже; сохранённые данные остаются доступны."
        if replace:
            await self._send(message, message.chat.id, text, replace=True)
        else:
            sent = await message.answer(text)
            # A notice about an open card goes away with that card's other prompts.
            self.order_chat.note(message.chat.id, self.order_chat.scope(message.chat.id), sent)

    async def _active_batch(self, user_id: int) -> Any:
        batches = await self.service.list_batches(user_id)
        for batch in batches:
            if batch.state == "collecting":
                return batch
        return await self.service.create_batch(user_id)

    async def _draft_text(self, record, *, preview_only: bool = False, preflight_problems: Sequence[str] = (),
                          selected_works: tuple[FillWork, ...] = ()) -> str:
        draft = record.content
        test_save = not preview_only and self._can_save_draft(record)
        if not draft.stock_materials:
            return format_draft(record, test_save=test_save, preflight_problems=preflight_problems, selected_works=selected_works)
        aliases = await self.service.material_aliases(draft_articles(draft))
        uses_aliases = bool(aliases) or any(row.source.endswith(CONFIRMED_ARTICLE_SUFFIX) for row in draft.materials)
        check_piece_quantities = has_automatic_piece_quantities(draft)
        if not (uses_aliases or check_piece_quantities or any(has_catalog_placeholder(row) for row in draft.materials)):
            return format_draft(record, test_save=test_save, preflight_problems=preflight_problems, selected_works=selected_works)
        try:
            catalog = await self.material_clarification._catalog()
        except (OSError, ValueError):
            if not (uses_aliases or check_piece_quantities):
                return format_draft(record, test_save=test_save, preflight_problems=preflight_problems, selected_works=selected_works)
            catalog = None
        current = await asyncio.to_thread(enrich_draft, draft, catalog, aliases=aliases)
        return format_draft(record, content=current, test_save=test_save, preflight_problems=preflight_problems, selected_works=selected_works)

    async def _card_target(self, message: Message, user_id: int, draft_id: str, *,
                           replace: bool) -> tuple[Message, bool, int | None]:
        """Pick the message that shows an order and clear prompts its card no longer needs.

        An order keeps one message. A button on one of its prompts, or a request for a fresh
        card, redraws that message instead of leaving copies in the chat. The first card of an
        order quotes the worker's photo.
        """
        chat = self.order_chat
        known = chat.card(user_id, draft_id)
        prompt = message.message_id in chat.clutter.get((user_id, draft_id), ())
        if (known and message.chat.id == user_id and message.message_id != known
                and (prompt or not replace)):
            message, replace = message.model_copy(update={"message_id": known}).as_(message.bot), True
        photo = None if replace else await chat.photo(user_id, draft_id)
        # Another order's open questions stay: the worker may still be answering them.
        chat.open[user_id] = draft_id
        if replace:
            chat.remember(user_id, draft_id, message)
        await chat.sweep(message.bot, user_id, draft_id)
        return message, replace, photo

    async def _show_draft(self, message: Message, user_id: int, draft_id: str, *, replace: bool = False,
                          preview_only: bool = False, on_card=None, offer_ready: bool = False) -> None:
        record = await self.service.get_draft(user_id, draft_id)
        if record.state == PHOTO_ALREADY_SAVED:
            await self.prepared_cards.saved_photo_receipt(message, user_id, record, replace=replace)
            return
        target, replace, photo = await self._card_target(message, user_id, draft_id, replace=replace)
        record, oil_question_open, oil_menu = await self.oil_clarification.show(target, user_id, record)
        shown = await self.prepared_cards.show(target, user_id, record, replace=replace,
                                               preview_only=preview_only, reply=photo, on_card=on_card,
                                               oil_question_sent=oil_question_open, offer_ready=offer_ready)
        if not shown:
            text = await self._draft_text(record, preview_only=True)
            shown = await self._send(
                target, user_id, text, entities=card_entities(text), parse_mode=None,
                reply_markup=self._draft_keyboard(record, preview_only=True), replace=replace, reply=photo,
            )
            if on_card is not None and isinstance(shown, Message):
                await on_card(shown)
        self.order_chat.remember(user_id, draft_id, shown if isinstance(shown, Message) else target if replace else None)
        if oil_menu is not None:
            await self.oil_clarification.show_choices(target, user_id, record, oil_menu)
        if not self.fill_preview_available and not oil_question_open:
            await self.material_clarification.show(target, user_id, record)

    async def _defer_order(
        self, message: Message, user_id: int, record: Any, confirmation: str, *, callback_data: str,
    ) -> bool:
        batches = await self.batch_delivery.defer(user_id, record, message.message_id, callback_data)
        if batches is None:
            return False
        delivery_error = None
        for batch_id in batches:
            try:
                await self.batch_delivery.show(message, user_id, batch_id, advance_from=record.id)
            except Exception as error:
                delivery_error = error
        if delivery_error is not None:
            # Keep the existing button usable if any delivery needs to be retried.
            raise delivery_error
        if await self._role(user_id) == "worker":
            try:
                await message.edit_text(confirmation, reply_markup=None)
            except TelegramAPIError as error:
                logger.info("Deferred order confirmation edit skipped (%s)", type(error).__name__)
        return True

    async def _restore_card(self, message: Message, user_id: int, data: dict) -> None:
        if self.fill_preview_available:
            card = message.model_copy(update={"message_id": data["card_message_id"]}).as_(message.bot)
            await self._show_draft(card, user_id, data["draft_id"], replace=True)
            return
        record = await self.service.get_draft(user_id, data["draft_id"])
        if await self._role(user_id) != "worker":
            return
        await self.order_chat.sweep(message.bot, user_id, record.id)
        try:
            text = await self._draft_text(record)
            await message.bot.edit_message_text(
                chat_id=message.chat.id, message_id=data["card_message_id"],
                text=text, entities=card_entities(text), parse_mode=None, reply_markup=self._draft_keyboard(record),
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                await self._show_draft(message, user_id, record.id)

    @staticmethod
    async def _notify_callback(query: CallbackQuery, text: str) -> None:
        # The short-lived button notification can expire while a Telegram update is in transit.
        try:
            async with asyncio.timeout(3):
                await query.answer(text)
        except (TelegramAPIError, TimeoutError) as exc:
            logger.warning("Telegram callback notification unavailable (%s)", type(exc).__name__)

    async def _owned_draft(self, user_id: int, draft_id: str) -> Any:
        if await self._role(user_id) != "worker":
            raise PermissionDenied("Нет доступа")
        record = await self.service.get_draft(user_id, draft_id)
        batch = await self.service.get_batch(user_id, record.batch_id)
        if batch.owner_id != user_id:
            raise PermissionDenied("Пачка недоступна")
        return record

    async def _reread_photo(self, query: CallbackQuery) -> None:
        from zakaz.intake import IntakeProcessor
        from zakaz.service import ReviewError

        if not original_button(query) or await self._role(query.from_user.id) != "worker":
            await self._notify_callback(query, "Откройте черновик в личном чате с ботом.")
            return
        _, draft_id, version = query.data.split(":")
        owner, message = query.from_user.id, query.message
        try:
            await self.service.photo_reread_source(owner, draft_id, int(version))
        except (PermissionDenied, ConflictError, ReviewError) as exc:
            await self._notify_callback(query, str(exc))
            return
        if draft_id in self._active_photo_rereads:
            await self._notify_callback(query, "Фото уже обрабатывается.")
            return
        self._active_photo_rereads.add(draft_id)
        try:
            await self._notify_callback(query, "Перечитываю исходное фото…")
            rows = [[button.model_copy(update={"text": "🤖 Обрабатываю фото…"})
                     if button.callback_data == query.data else button for button in row]
                    for row in message.reply_markup.inline_keyboard]
            try:
                await message.edit_reply_markup(reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
            except TelegramAPIError:
                pass  # The callback still works without the transient label.
            if self.processor is None:
                self.processor = IntakeProcessor(self.service, self.settings)
            changed = await self.processor.reread_draft_photo(owner, draft_id, int(version))
            note = ("Фото перечитано. Проверьте обновлённые материалы в карточке."
                    if changed else "Фото перечитано. Новых подтверждённых данных нет; используйте «Исправить».")
        except PermissionDenied:
            return
        except (ConflictError, ReviewError) as exc:
            note = str(exc)
        except Exception as exc:
            logger.warning("Repeat photo processing failed (%s)", type(exc).__name__)
            note = "Не удалось перечитать фото. Черновик сохранён, можно уточнить данные через «Исправить»."
        finally:
            self._active_photo_rereads.discard(draft_id)
        await self._show_draft(message, owner, draft_id, replace=True)
        await self._send(message, owner, note, scope=draft_id)

    async def _one_c_record(self, user_id: int, draft_id: str, version: int) -> Any:
        record = await self._owned_draft(user_id, draft_id)
        if record.version != version:
            raise ConflictError("Черновик изменён")
        return record

    def _fill_store(self) -> FillJobStore:
        if self.fill_jobs is None:
            self.fill_jobs = FillJobStore(self.service.sessions, catalog_path=self.settings.catalog_path)
        return self.fill_jobs

    async def start_fill_queue(self, bot: Bot) -> None:
        if not self.fill_preview_available:
            return
        if self.fill_runner is None:
            self.fill_runner = FillQueueRunner(
                self._fill_store(), self._prepare_fill_job, self.one_c_reader.preview_fill,
                lambda job: self.fill_status_messages.deliver(bot, job),
                save_test=getattr(self.one_c_reader, "save_test_order", None) if self.test_save_available else None,
                recheck=getattr(self.one_c_reader, "recheck_order", None) if self.test_save_available else None,
                abandon_mileage_form=getattr(self.one_c_reader, "abandon_mileage_form", None),
            )
        self.fill_runner.start()

    async def _preview_work_resolution(self, user_id, record, *, job: FillJob | None = None):
        draft = record.content
        if draft.is_supplier_pdf or not any(row.article and row.source_work is not None
                                            for row in draft.stock_materials):
            return None
        if job is None:
            job = await self._fill_store().get(user_id, record.id, record.version, mode="preview")
            if job is not None and job.state == "done":
                return None  # The entry point will only report the completed preview.
        if job is not None and job.prepared_plan is not None:
            return None
        resolution = await self.work_clarification._resolve(record)
        return resolution if resolution.material_match_used else None

    async def _show_preview_work_question(self, message, user_id, record, *, job: FillJob | None = None):
        resolution = await self._preview_work_resolution(user_id, record, job=job)
        if resolution is None or resolution.pending is None:
            return False
        index = resolution.pending.index
        material = await self.material_clarification.pending_question(user_id, record, preferred_work=index)
        if material and record.content.stock_materials[material.index].source_work == index:
            await self.material_clarification._send_card(message, material)
            return True
        return await self.work_clarification.show(message, user_id, record, resolution=resolution)

    async def _prepare_fill_job(self, job: FillJob) -> FillPlan:
        plan = await self._approved_fill_plan(job)
        # A previous save, a held form and an old mileage reply are bound to their original database.
        if job.has_form_history:
            return plan
        route = getattr(self.one_c_reader, "route_order", None)
        if route is None:
            return plan
        record = await self._one_c_record(job.owner_id, job.draft_id, job.version)
        return await route(plan, record.content)

    async def _approved_fill_plan(self, job: FillJob) -> FillPlan:
        record = await self._one_c_record(job.owner_id, job.draft_id, job.version)
        test_save = job.mode == "test_save"
        if test_save and (not self._can_save_draft(record) or record.reviewed_version != job.version):
            raise OneCReadError("Тестовая запись для этой версии недоступна.")
        require_fill_profile(record.content)
        from zakaz.fill_preflight import require_current_job_oils, require_current_oils, saved_plan
        from zakaz.order_preflight import require_confirmed_substitutions

        plan = saved_plan(record, job)
        if plan is not None:
            async with self.service.sessions() as session:
                await require_confirmed_substitutions(session, record.content, job.draft_id, job.version, plan)
                await require_current_job_oils(session, record.content, job, self.settings.catalog_path)
            return plan
        work_resolution = await self._preview_work_resolution(job.owner_id, record, job=job)
        if work_resolution is not None and work_resolution.pending is not None:
            raise OneCReadError("Уточните работу в черновике перед заполнением в 1С.")
        draft = work_resolution.draft if work_resolution is not None else record.content
        aliases = {} if draft.is_supplier_pdf else await self.service.material_aliases(draft_articles(draft))
        catalog = await self.material_clarification._catalog() if draft.stock_materials else None
        measured = await asyncio.to_thread(confirmed_material_defaults, draft, catalog, aliases)
        plan = await asyncio.to_thread(prepare_fill, measured, catalog=catalog,
                                       aliases=aliases, exact_work_names=work_resolution is not None,
                                       test_save=test_save)
        async with self.service.sessions() as session:
            await require_confirmed_substitutions(session, record.content, job.draft_id, job.version, plan)
            await require_current_oils(session, draft, catalog, plan=plan)
        await self._one_c_record(job.owner_id, job.draft_id, job.version)
        return plan

    async def _fill_command(self, message: Message, command: CommandObject) -> None:
        user_id = await self._guard(message)
        if user_id is None or message.chat.id != user_id:
            return
        action = command.command
        if action in {"fill", "fill_retry"} and not self.fill_preview_available:
            await self._send(message, user_id, "Пробное заполнение 1С в этом запуске выключено.")
            return
        args = (command.args or "").split()
        saved_number = None
        if action == "fill_done" and (len(args) == 3 or (message.reply_to_message and len(args) == 1)):
            saved_number = args.pop()
        target = _fill_target(message, args)
        try:
            if action == "fill_status" and not command.args and not message.reply_to_message:
                await self.menu.show_queue(message, user_id)
                return
            if target is None:
                await self._send(message, user_id, "Откройте нужную карточку через «Черновики» или «Очередь 1С».")
                return
            if action == "fill_status":
                record = await self._owned_draft(user_id, target[0])
                job = await self._fill_store().get(user_id, *target)
                text = _fill_status_text(job, record) if job else "У этой версии ещё нет задания на заполнение 1С."
            elif action == "fill_done":
                record = await self._owned_draft(user_id, target[0])
                try:
                    job = await self._fill_store().confirm(
                        user_id, *target, f"{user_id}:{message.message_id}", saved_number=saved_number,
                        mode="test_save" if saved_number is not None else None,
                    )
                except ValueError as exc:
                    await self._send(message, user_id, str(exc))
                    return
                if job.saved_order:
                    await self.fill_status_messages.reconciled(message, job, record)
                    return
                text = _fill_status_text(job, record)
            else:
                record = await self._one_c_record(user_id, *target)
                if record.state == PHOTO_ALREADY_SAVED:
                    await self.prepared_cards.saved_photo_receipt(message, user_id, record)
                    return
                require_fill_profile(record.content)
                store = self._fill_store()
                if action == "fill":
                    if await self._show_preview_work_question(message, user_id, record):
                        return
                    job = await store.enqueue(user_id, *target)
                else:
                    job = await store.get(user_id, *target)
                    if (job is not None and job.state in {"done", "failed", "uncertain"}
                            and await self._show_preview_work_question(message, user_id, record, job=job)):
                        return
                    job = await store.retry(user_id, *target, f"{user_id}:{message.message_id}")
                await self.start_fill_queue(message.bot)
                await self.fill_status_messages.receipt(message, job, record, actions=True)
                return
            await self._send(message, user_id, text, parse_mode=None,
                             reply_markup=self.menu.status_keyboard(job, record) if job else None)
        except OneCReadError as exc:
            await self._send(message, user_id, str(exc))
        except Exception as exc:
            if await self._role(user_id) == "worker":
                await self._error(message, exc)

    async def _review_and_fill(self, query: CallbackQuery, state: FSMContext, draft_id: str, version: int,
                               *, test_save: bool = False) -> None:
        message, user_id = query.message, query.from_user.id
        if message.chat.id != user_id:
            await query.answer(PRIVATE_ONLY, show_alert=True)
            return
        if query.id in self.recent_review_callbacks:
            await self._notify_callback(query, "Это нажатие уже принято.")
            return
        can_fill = self.fill_preview_available
        if test_save and not self.test_save_available:
            await self._notify_callback(query, "Тестовая запись в этом запуске выключена.")
            return
        if test_save:
            legacy_record = await self._one_c_record(user_id, draft_id, version)
            if (self._can_save_draft(legacy_record)
                    and await self._fill_store().get(user_id, draft_id, version, mode="test_save") is None):
                await self._notify_callback(query, "Проверьте состав перед передачей в 1С.")
                await self._show_draft(message, user_id, draft_id, replace=True)
                return
        elif can_fill:
            try:
                legacy_record = await self._one_c_record(user_id, draft_id, version)
            except PermissionDenied:
                pass  # The legacy button still permits a local review for the assigned worker.
            else:
                if await self._show_preview_work_question(message, user_id, legacy_record):
                    await self._notify_callback(query, "")
                    return
        record = await self.service.review_draft(user_id, draft_id, version, enqueue_preview=can_fill, test_save=test_save)
        test_save = test_save and self._can_save_draft(record)
        native_pdf_local = record.content.is_native_order_pdf and not record.content.source_contractor
        can_fill = can_fill and not native_pdf_local
        self.recent_review_callbacks.append(query.id)
        if can_fill:
            await self.start_fill_queue(message.bot)
        notice = "Проверка черновика сохранена"
        if native_pdf_local:
            notice += ". Для записи в 1С нужно подтвердить СТО."
        elif not can_fill:
            notice += ". Пробное заполнение 1С в этом запуске недоступно."
        await self._notify_callback(query, notice)
        await state.clear()
        if not can_fill:
            # The card becomes the order's result; its prompts leave the chat.
            text, entities = with_pdf_mileage_notice(saved_text(record), record.content.pdf_mileage_adjustment is not None)
            await self._send(message, user_id, text, replace=True, parse_mode=None, entities=entities)
            await self.order_chat.finish(message.bot, user_id, record.id)
            batch = await self.service.get_batch(user_id, record.batch_id)
            if batch.owner_id == user_id:
                await self.batch_delivery.after_submission(message, user_id, record)
            return
        try:
            batch = await self.service.get_batch(user_id, record.batch_id)
        except PermissionDenied:
            batch = None
        if batch is None or batch.owner_id != user_id:
            await self._send(message, user_id, "Проверка сохранена. Отправить заказ в 1С может владелец пачки.")
            return
        try:
            require_fill_profile(record.content)
        except OneCReadError as exc:
            await self._send(message, user_id, str(exc))
            return
        job = await self._fill_store().get(user_id, record.id, version, mode="test_save" if test_save else "preview")
        if job is not None:
            try:
                await self.fill_status_messages.receipt(message, job, record, replace=True)
                await self.order_chat.finish(message.bot, user_id, record.id)
            finally:
                await self.batch_delivery.after_submission(message, user_id, record)

    async def _compare_one_c(self, query: CallbackQuery, draft_id: str, version: int) -> None:
        message, user_id = query.message, query.from_user.id
        if message.chat.id != user_id:
            await query.answer(PRIVATE_ONLY, show_alert=True)
            return
        if not self.one_c_available:
            await query.answer("Сверка с 1С в этом запуске недоступна.", show_alert=True)
            return
        record = await self._one_c_record(user_id, draft_id, version)
        if not record.content.plate:
            await query.answer("Сначала укажите госномер в черновике.", show_alert=True)
            return
        await self._notify_callback(query, "Читаю открытый документ 1С…")
        try:
            snapshot = await self.one_c_reader.read_current(record.content.plate)
            catalog = await self.material_clarification._catalog() if record.content.materials else None
            report = await asyncio.to_thread(compare_one_c_snapshot, snapshot, record.content, catalog=catalog)
            names = await asyncio.to_thread(comparison_catalog_names, record.content, report, catalog)
            # Recheck after both the live read and optional local catalog lookup.
            current = await self._one_c_record(user_id, draft_id, version)
            text = format_one_c_comparison(snapshot, current.content, report, catalog_names=names)
        except OneCReadError as exc:
            # Worker errors carry deliberately sanitized, user-facing messages.
            await self._send(message, user_id, str(exc), parse_mode=None, scope=draft_id)
            return
        except Exception as exc:
            if await self._role(user_id) == "worker":
                await self._error(message, exc)
            return
        await self._send(message, user_id, text, parse_mode=None, scope=draft_id)

    async def _read_history_view(self, plate: str) -> _HistoryView:
        from zakaz.fleet_sync import CachedHistoryReader

        if isinstance(self.one_c_reader, CachedHistoryReader):
            orders, checked = await self.one_c_reader.history_with_time(plate)
        else:
            orders, checked = await self.one_c_reader.history(plate), None
        if not orders:
            stamp = "\n" + _sync_stamp(checked) if checked is not None else ""
            raise OneCReadError(f"Заказов для {plate} в 1С не найдено.{stamp}")
        if any(validated_plate(item.plate) != plate for item in orders):
            raise OneCReadError("Не удалось подтвердить машину для строк списка. Повторите поиск.")
        return _HistoryView(plate, orders, checked=checked)

    async def _start_history(self, message: Message) -> None:
        user_id = await self._guard(message)
        if user_id is None or message.chat.id != user_id:
            return
        self.history_views.pop(user_id, None)
        if not self.one_c_available:
            await self._send(message, user_id, "История 1С в этом запуске недоступна.")
            return
        fragment = validated_plate_query(message.text)
        if fragment is None:
            return
        try:
            if validated_plate(fragment):
                view = await self._read_history_view(fragment)
            else:
                matches = await self.one_c_reader.search_plates(fragment)
                if await self._role(user_id) != "worker":
                    return
                if not matches:
                    raise OneCReadError(f"Машин по запросу {fragment} в 1С не найдено.")
                if any(validated_plate(plate) != plate or not plate_matches_query(plate, fragment)
                       for plate in matches):
                    raise OneCReadError("Не удалось подтвердить найденные госномера. Повторите поиск.")
                plates = tuple(sorted(set(matches)))
                view = (_PlateChoices(fragment, plates) if len(plates) > 1
                        else await self._read_history_view(plates[0]))
        except OneCReadError as exc:
            await self._send(message, user_id, str(exc))
            return
        except Exception as exc:
            logger.error("1C history read failed (%s)", type(exc).__name__)
            await self._send(message, user_id, "Не удалось прочитать историю в 1С. Повторите запрос по госномеру.")
            return
        text, keyboard = view.page()
        sent = await self._send(message, user_id, text, reply_markup=keyboard, parse_mode=None)
        if isinstance(sent, Message):
            self.history_views = {uid: menu for uid, menu in self.history_views.items()
                                  if view.created - menu.created < 1800}
            if len(self.history_views) >= 128:
                self.history_views.pop(next(iter(self.history_views)))
            self.history_views[user_id] = replace(view, message_id=sent.message_id)

    async def _history_callback(self, query: CallbackQuery) -> None:
        message, user_id = query.message, query.from_user.id
        if not isinstance(message, Message) or message.chat.type != "private" or message.chat.id != user_id:
            await query.answer(PRIVATE_ONLY, show_alert=True)
            return
        if await self._role(user_id) != "worker":
            await query.answer(DENIED, show_alert=True)
            return
        view = self.history_views.get(user_id)
        if view is not None and monotonic() - view.created >= 1800:
            self.history_views.pop(user_id, None)
            view = None
        parts = (query.data or "").split(":")
        if (view is None or not self.one_c_available or view.message_id != message.message_id or
                len(parts) != 3 or parts[1] != view.token):
            await self._notify_callback(query, "Список устарел. Отправьте госномер ещё раз.")
            return
        action = parts[2]
        if isinstance(view, _PlateChoices):
            await self._choose_history_plate(query, view, action)
            return
        if action == "more" and not view.detail and view.offset + 5 >= len(view.orders):
            await self._notify_callback(query, "Больше заказов нет.")
            return
        new_view = replace(view, token=secrets.token_urlsafe(9))
        if action == "back" and view.detail:
            new_view = replace(new_view, detail=False, captions=(), caption_index=0)
        elif view.captions and action in ("prev", "next"):
            index = view.caption_index + (1 if action == "next" else -1)
            if 0 <= index < len(view.captions):
                await self._notify_callback(query, "Открываю страницу состава…")
                new_view = replace(new_view, caption_index=index)
                await self._edit_history(message, user_id, view, new_view, view.captions[index],
                                         new_view.detail_keyboard())
            else:
                await self._notify_callback(query, "Этой страницы состава нет.")
            return
        elif action == "more" and not view.detail:
            new_view = replace(new_view, offset=view.offset + 5)
        elif (not view.detail and action.isascii() and action.isdecimal() and len(action) <= 8 and
              view.offset <= int(action) < min(len(view.orders), view.offset + 5)):
            await self._notify_callback(query, "Читаю выбранный заказ в 1С…")
            await self._open_history_order(message, user_id, view, replace(new_view, detail=True),
                                           view.orders[int(action)])
            return
        else:
            await self._notify_callback(query, "Кнопка устарела. Откройте текущую страницу.")
            return
        await self._notify_callback(query, "Открываю страницу истории…")
        await self._edit_history(message, user_id, view, new_view, *new_view.page())

    async def _open_history_order(
        self, message: Message, user_id: int, view: _HistoryView, detail: _HistoryView, order: OrderCandidate,
    ) -> None:
        try:
            document = await self.one_c_reader.history_order_with_pdf(order)
            checked = getattr(document, "checked_at", None)
            if not order.matches_snapshot(document.snapshot):
                raise OneCReadError("Выбранный заказ изменился. Запросите историю ещё раз.")
        except OneCReadError as exc:
            text = str(exc)
        except Exception as exc:
            logger.error("1C history detail failed (%s)", type(exc).__name__)
            text = "Не удалось прочитать выбранный заказ. Вернитесь к истории и повторите проверку."
        else:
            if document.pdf:
                captions = _history_captions(_history_detail(order, document.snapshot, limit=None, checked=checked))
                card = replace(detail, captions=captions)
                number = order.number.replace("/", "-")
                file = BufferedInputFile(document.pdf, filename=f"Заказ-наряд_{number}_{order.plate}.pdf")
                if await self._edit_history(message, user_id, view, card, captions[0], card.detail_keyboard(), file):
                    return
                problem = "Не удалось прикрепить PDF."
            else:
                problem = "Не удалось получить PDF из 1С."
            text = _history_detail(order, document.snapshot, checked=checked) + "\n\n" + problem
        await self._edit_history(message, user_id, view, detail, text, detail.detail_keyboard())

    async def _choose_history_plate(self, query: CallbackQuery, view: _PlateChoices, action: str) -> None:
        if action == "back" and view.offset >= 5:
            new_view = replace(view, offset=view.offset - 5, token=secrets.token_urlsafe(9))
        elif action == "more" and view.offset + 5 < len(view.plates):
            new_view = replace(view, offset=view.offset + 5, token=secrets.token_urlsafe(9))
        elif (action.isascii() and action.isdecimal() and len(action) <= 8
              and view.offset <= int(action) < min(len(view.plates), view.offset + 5)):
            await self._notify_callback(query, "Читаю историю выбранной машины…")
            try:
                history = await self._read_history_view(view.plates[int(action)])
            except OneCReadError as exc:
                problem = str(exc)
            except Exception as exc:
                logger.error("1C selected vehicle history failed (%s)", type(exc).__name__)
                problem = "Не удалось прочитать историю в 1С. Повторите выбор машины."
            else:
                new_view = replace(history, message_id=view.message_id)
                await self._edit_history(query.message, query.from_user.id, view, new_view, *new_view.page())
                return
            text, keyboard = view.page()
            await self._edit_history(query.message, query.from_user.id, view, view, problem + "\n\n" + text, keyboard)
            return
        else:
            await self._notify_callback(query, "Кнопка устарела. Откройте текущую страницу.")
            return
        await self._notify_callback(query, "Открываю страницу машин…")
        await self._edit_history(query.message, query.from_user.id, view, new_view, *new_view.page())

    async def _edit_history(
        self, message: Message, user_id: int, view: _HistoryMessage, new_view: _HistoryView | _PlateChoices,
        text: str, keyboard: InlineKeyboardMarkup, file: BufferedInputFile | None = None, *, confirm: bool = True,
    ) -> bool:
        if (await self._role(user_id) != "worker" or self.history_views.get(user_id) is not view
                or monotonic() - view.created >= 1800):
            return False
        returning_from_pdf = (isinstance(view, _HistoryView) and bool(view.captions)
                              and isinstance(new_view, _HistoryView) and not new_view.detail)
        try:
            if file is not None:
                media = InputMediaDocument(media=file, caption=text, parse_mode=None)
                await message.edit_media(media, reply_markup=keyboard)
            elif isinstance(new_view, _HistoryView) and new_view.captions:
                await message.edit_caption(caption=text, reply_markup=keyboard, parse_mode=None)
            elif returning_from_pdf:
                sent = await message.answer(text, reply_markup=keyboard, parse_mode=None)
                new_view = replace(new_view, message_id=sent.message_id)
            else:
                await message.edit_text(text, reply_markup=keyboard, parse_mode=None)
        except (TelegramAPIError, TimeoutError) as exc:
            if confirm and not returning_from_pdf and isinstance(exc, (TelegramNetworkError, TelegramServerError, TimeoutError)):
                # Telegram may already have applied the edit. Confirm its text/caption and buttons without reupload.
                return await self._edit_history(message, user_id, view, new_view, text, keyboard, confirm=False)
            if not (isinstance(exc, TelegramBadRequest) and "message is not modified" in exc.message.lower()):
                logger.info("History message update unavailable (%s)", type(exc).__name__)
                return False
        self.history_views[user_id] = new_view
        if returning_from_pdf:
            try:
                await message.delete()
            except (TelegramAPIError, TimeoutError) as exc:
                logger.info("Previous history PDF card could not be removed (%s)", type(exc).__name__)
        return True

    async def _show_batch(
        self, message: Message, user_id: int, batch_id: str, offset: int = 0, *, replace: bool = False,
        navigation: list[list[InlineKeyboardButton]] | None = None,
    ) -> None:
        if offset < 0:
            raise ValueError("Invalid page")
        batch = await self.service.get_batch(user_id, batch_id)
        drafts = await self.service.list_drafts(user_id, batch.id, pending_only=navigation is not None)
        page_size = 15
        menu_suffix = ":menu" if navigation is not None else ""
        if navigation is not None and offset >= len(drafts):
            offset = max(0, len(drafts) - 1) // page_size * page_size
        lines = [f"Документы · {STATE_LABELS.get(batch.state, batch.state)}"]
        if batch.state == "error":
            pages = await self.service.list_pages(user_id, batch.id)
            lines.extend(_pdf_failure_lines(pages))
        buttons = [[InlineKeyboardButton(
            text=(f"Фото {position} · квитанция 1С" if item.state == PHOTO_ALREADY_SAVED
                  else _short(f"№{item.content.source_number or '?'} · {item.content.plate or 'Госномер ?'}", 60)),
            callback_data=f"done:{item.id}",
        )] for position, item in enumerate(drafts[offset:offset + page_size], start=offset + 1)]
        if batch.state in {"collecting", "interrupted", "error", "drafts_available"}:
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="Начать обработку"
                        if batch.state == "collecting"
                        else "Продолжить обработку",
                        callback_data=f"process:{batch.id}",
                    )
                ]
            )
        if offset + page_size < len(drafts):
            buttons.append(
                [
                    InlineKeyboardButton(
                        text="Ещё черновики",
                        callback_data=f"batch:{batch.id}:{offset + page_size}{menu_suffix}",
                    )
                ]
            )
        if offset:
            buttons.append(
                [InlineKeyboardButton(text="В начало пачки", callback_data=f"batch:{batch.id}:0{menu_suffix}")]
            )
        if navigation:
            buttons.extend(navigation)
        if not drafts:
            lines.append("Черновиков пока нет.")
        await self._send(
            message,
            user_id,
            "\n".join(lines),
            replace=replace,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None,
        )

    async def _show_batches(
        self, message: Message, user_id: int, offset: int = 0, *, replace: bool = False,
        batch_id: str | None = None, draft_offset: int = 0,
    ) -> None:
        if offset < 0:
            raise ValueError("Invalid page")
        batches = await self.service.list_batches(user_id, pending_only=True)
        if not batches:
            await self._send(
                message, user_id, "Открытых черновиков пока нет. Отправьте фото, PDF или нажмите «Новая пачка».",
                replace=replace,
            )
            return
        if batch_id is not None:
            position = next((index for index, batch in enumerate(batches) if batch.id == batch_id), None)
            if position is None:
                offset, draft_offset = 0, 0
            else:
                offset = position
        offset = min(offset, len(batches) - 1)
        row = []
        if offset:
            row.append(InlineKeyboardButton(text="Назад", callback_data=f"batches:{offset - 1}"))
        if offset + 1 < len(batches):
            row.append(InlineKeyboardButton(text="Ещё пачки", callback_data=f"batches:{offset + 1}"))
        navigation = [row] if row else []
        if offset > 1:
            navigation.append([InlineKeyboardButton(text="В начало списка", callback_data="batches:0")])
        await self._show_batch(
            message, user_id, batches[offset].id, draft_offset, replace=replace, navigation=navigation,
        )

    async def _export(self, message: Message, user_id: int, draft_id: str) -> None:
        record = await self.service.get_draft(user_id, draft_id)
        payload = record.content.model_dump_json(indent=2).encode("utf-8")
        if await self._role(user_id) == "worker":
            await message.answer_document(
                BufferedInputFile(payload, filename=f"draft-{record.id}-v{record.version}.json"),
                caption=f"Черновик, версия {record.version}. Документ в 1С не создан.",
            )

    def _register(self) -> None:
        r = self.router
        self.menu = TelegramMenu(self, _fill_status_text)
        self.menu.register(r)
        r.message.register(self._fill_command, Command("fill", "fill_retry", "fill_done", "fill_status"))

        @r.message(Command("start", "help"))
        @r.message(F.text == "Помощь")
        async def help_handler(message: Message, state: FSMContext) -> None:
            if message.chat.type != "private":
                await message.answer(PRIVATE_ONLY)
                return
            role = await self._role(message.from_user.id) if message.from_user else None
            await state.clear()
            text = ADMIN_HELP if role == "admin" else WORKER_HELP if role == "worker" else DENIED
            if role == "worker" and self.settings.auto_start_seconds:
                text = text.replace(START_BY_BUTTON, START_BY_ITSELF)
            if role == "worker" and self.settings.auto_submit:
                text += ("\n\nНа каждое фото бот ответит результатом. Заказы без вопросов он отправит сам. "
                         "Если что-то нужно уточнить, появится карточка с кнопкой «✏️ Исправить».")
            if role == "worker" and self.fill_preview_available:
                text += " Для своей пачки вы также ставите заказ в очередь 1С. Можно сразу прислать следующее фото."
                if self.test_save_available:
                    text += (" Для новых заказов включена запись без проведения. "
                             "«Предпросмотр в 1С» доступен в действиях с черновиком.")
                else:
                    text += " Формы заполняются по очереди без сохранения и проведения."
                text += " Свои задания можно посмотреть в «Очереди 1С»."
            if role == "worker" and self.one_c_available:
                text += "\n\nДля истории заказов отправьте госномер или его часть, например М501ОТ, М501 или 501."
            if role == "worker" and self.settings.ocr_provider == "gemini":
                text += "\n\nРаспознавание: Gemini. Фотографии передаются в Google."
            if role == "worker" and self.settings.ocr_provider == "openai":
                text += "\n\nФотографии передаются в OpenAI для распознавания."
            await message.answer(text, reply_markup=main_keyboard(role))

        @r.message(Command("new"))
        @r.message(F.text == "Новая пачка")
        async def new_handler(message: Message, state: FSMContext) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            await state.clear()
            try:
                async with self.upload_locks.setdefault(user_id, asyncio.Lock()):
                    await self.service.create_batch(user_id)
                await self._send(
                    message, user_id, "Новый документ. Отправьте фотографии или PDF."
                )
            except Exception as exc:
                await self._error(message, exc)

        @r.message(Command("batches"))
        @r.message(F.text == "Черновики")
        async def batches_handler(message: Message, state: FSMContext) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            try:
                await state.clear()
                await self._show_batches(message, user_id)
            except Exception as exc:
                await self._error(message, exc)

        @r.message(Command("draft", "export", "audit"))
        async def read_handler(message: Message) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            parts = (message.text or "").split()
            if len(parts) != 2:
                await self._send(
                    message, user_id, "Откройте «Черновики» и выберите нужный заказ."
                )
                return
            try:
                command = parts[0].split("@")[0]
                if command == "/export":
                    await self._export(message, user_id, parts[1])
                elif command == "/audit":
                    await self.menu.audit(message, user_id, parts[1])
                else:
                    await self._show_draft(message, user_id, parts[1])
            except Exception as exc:
                await self._error(message, exc)

        @r.message(Command("edit"))
        async def edit_handler(message: Message) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            parts = (message.text or "").split(maxsplit=4)
            if len(parts) != 5:
                await self._send(
                    message,
                    user_id,
                    "Откройте «Черновики», выберите заказ и нажмите «Редактировать».",
                )
                return
            try:
                record = await self.service.get_draft(user_id, parts[1])
                updated = edit_draft(record.content, parts[3], parts[4])
                await self.service.replace_draft(user_id, record.id, int(parts[2]), updated,
                                                 confirm_plate=parts[3] == "plate")
                await self._show_draft(message, user_id, record.id)
            except Exception as exc:
                await self._error(message, exc)

        @r.message(Command("review"))
        async def review_handler(message: Message) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            parts = (message.text or "").split()
            if len(parts) != 3:
                await self._send(
                    message,
                    user_id,
                    "В действиях с черновиком выберите «Только отметить проверку».",
                )
                return
            try:
                await self.service.review_draft(user_id, parts[1], int(parts[2]))
                await self._show_draft(message, user_id, parts[1])
            except Exception as exc:
                await self._error(message, exc)

        @r.message(Command("cancel"))
        async def cancel_handler(message: Message, state: FSMContext) -> None:
            data = await state.get_data()
            await state.clear()
            user_id = await self._guard(message)
            if user_id is None:
                return
            await self.oil_clarification.cancel(user_id)
            if data.get("draft_id"):
                self.order_chat.note(user_id, data["draft_id"], message)
                try:
                    await self._restore_card(message, user_id, data)
                except Exception as exc:
                    await self._error(message, exc)
            await self._send(message, user_id, "Редактирование отменено.", scope=data.get("draft_id"))

        self.material_clarification.register(r)

        async def ask_editor_value(message, user_id, state):
            data = await state.get_data()
            prompt = await self._send(message, user_id, data["prompt"],
                reply_markup=ForceReply(selective=True, input_field_placeholder=data["label"]), scope=data["draft_id"])
            if isinstance(prompt, Message):
                await state.update_data(prompt_message_id=prompt.message_id)

        @r.message(DraftEdit.value, F.text & ~F.text.startswith("/"))
        async def edit_value_handler(message: Message, state: FSMContext) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                await state.clear()
                return
            data = await state.get_data()
            # The typed value and the questions about it leave the chat once the card is redrawn.
            self.order_chat.note(user_id, data.get("draft_id"), message)
            reply = message.reply_to_message
            if not reply or reply.message_id != data.get("prompt_message_id"):
                await self._send(message, user_id, "Ответьте на вопрос о поле или нажмите «Отмена» на карточке.",
                                 scope=data.get("draft_id"))
                return
            try:
                record = await self.service.get_draft(user_id, data["draft_id"])
                if record.version != data["version"]:
                    raise ConflictError("Черновик изменён")
                value = (message.text or "").strip()
                if data["field"].endswith(".part_codes") and not value.startswith("["):
                    codes = [] if value.lower() in {"нет", "-", "—"} else [
                        item.strip() for item in value.replace(";", ",").replace("\n", ",").split(",") if item.strip()
                    ]
                    value = json.dumps(codes, ensure_ascii=False)
                updated = edit_draft(record.content, data["field"], value)
                await self.service.replace_draft(user_id, record.id, data["version"], updated,
                                                 confirm_plate=data["field"] == "plate")
                await state.clear()
                await self._restore_card(message, user_id, data)
            except ConflictError:
                await state.clear()
                await self._restore_card(message, user_id, data)
                await self._send(reply, user_id, "Черновик уже изменён. Откройте редактор ещё раз.", replace=True,
                                 scope=data["draft_id"])
            except (ValueError, ValidationError, InvalidOperation) as exc:
                # Only this refusal is written for the employee; other ValueError texts are internal.
                reason = f"{exc}\n" if isinstance(exc, OilNameInPartCodes) else "Значение не подошло. "
                prompt = await self._send(
                    message, user_id, reason + data["prompt"] + "\nКнопка «Отмена» находится на карточке.",
                    reply_markup=ForceReply(selective=True), scope=data["draft_id"],
                )
                if isinstance(prompt, Message):
                    await state.update_data(prompt_message_id=prompt.message_id)
            except Exception as exc:
                await state.clear()
                await self._error(message, exc)

        @r.message(Command("allow", "revoke"))
        async def access_handler(message: Message) -> None:
            user_id = await self._guard(message, admin=True)
            if user_id is None:
                return
            parts = (message.text or "").split()
            if len(parts) != 2:
                await message.answer("Нажмите «Выдать доступ» или «Отозвать доступ».", reply_markup=main_keyboard("admin"))
                return
            try:
                target = int(parts[1])
                if target <= 0:
                    raise ValueError("Invalid ID")
                if parts[0].split("@")[0] == "/allow":
                    await self.service.add_worker(user_id, target)
                    await message.answer("Рабочий пользователь добавлен.")
                else:
                    await self.service.remove_worker(user_id, target)
                    await message.answer("Доступ удалён. Ещё не начатые задания остановлены.")
            except Exception as exc:
                await self._error(message, exc)

        @r.message(F.photo | F.document)
        async def upload_handler(message: Message) -> None:
            user_id = await self._guard(message)
            if user_id is None:
                return
            expect_pdf = False
            if message.photo:
                photo = message.photo[-1]
                file_id, file_size, filename = photo.file_id, photo.file_size, "photo.jpg"
            elif message.document:
                doc = message.document
                mime = (doc.mime_type or "").casefold()
                filename = doc.file_name or "file"
                expect_pdf = mime == "application/pdf" or filename.casefold().endswith(".pdf")
                if not (expect_pdf or mime.startswith("image/") or mime in {"", "application/octet-stream"}):
                    await self._send(message, user_id, "Поддерживаются фотографии и PDF заказ-нарядов.")
                    return
                file_id, file_size = doc.file_id, doc.file_size
            if file_size and file_size > self.settings.max_image_bytes:
                await self._error(message, ImageTooLarge())
                return
            album = self._begin_album(message, user_id) if message.media_group_id else None
            lock = self.upload_locks.setdefault(user_id, asyncio.Lock())
            try:
                async with lock:
                    if await self._role(user_id) != "worker":
                        return
                    with LimitedBuffer(self.settings.max_image_bytes) as buffer:
                        await message.bot.download(file_id, destination=buffer)
                        batch = (await self.service.get_batch(user_id, album.batch_id)
                                 if album and album.batch_id else None)
                        if batch is None or batch.state != "collecting":
                            if album and album.batch_id:
                                # Recognition started before this album ended: its rest opens a
                                # new batch with its own receipt.
                                album.ack, album.received, album.duplicates = None, set(), 0
                            batch = await self._active_batch(user_id)
                        added = await self.service.add_attachment(
                            user_id, batch.id, buffer.getvalue(), filename, expect_pdf=expect_pdf,
                            telegram_message=(message.chat.id, message.message_id),
                        )
                    pages = await self.service.list_pages(user_id, batch.id)
                    if album:
                        album.batch_id = batch.id
                        if message.message_id not in album.received:
                            album.received.add(message.message_id)
                            album.duplicates += int(all(page.duplicate for page in added))
                        album.total = len(pages)
                        self._schedule_start(user_id, batch.id, message)
                        return
                    noun = "файлов" if any(p.media_type == "application/pdf" for p in pages) else "фото"
                    duplicate = ""
                    if all(page.duplicate for page in added):
                        duplicate = (" Повторный PDF уже учтён." if added[0].media_type == "application/pdf"
                                     else " Повторное изображение уже учтено.")
                    elif any(page.duplicate for page in added):
                        duplicate = " Часть заказов из PDF уже учтена."
                    prior = self.upload_receipts.get(user_id)
                    receipt = prior[1] if prior and prior[0] == batch.id else None
                    ack = await self._send(
                        receipt or message,
                        user_id,
                        f"Принято {noun}: {len(pages)}.{duplicate} "
                        + ("Распознаю через несколько секунд, если больше ничего не придёт."
                           if self.settings.auto_start_seconds
                           else "Добавьте остальные страницы и начните обработку."),
                        replace=receipt is not None,
                        reply_markup=self._receipt_markup(batch.id),
                        scope=batch.id,
                    )
                    if isinstance(ack, Message):
                        self.upload_receipts[user_id] = batch.id, ack
                    self._schedule_start(user_id, batch.id, message)
            except Exception as exc:
                await self._error(message, exc)
            finally:
                if album:
                    album.pending -= 1
                    self._schedule_album(album, user_id)

        @r.callback_query(
            F.data.startswith("process:")
            | F.data.startswith("review:")
            | F.data.startswith("review_save:")
            | F.data.startswith("export:")
            | F.data.startswith("batch:")
            | F.data.startswith("batches:")
            | F.data.startswith("edit:")
            | F.data.startswith("es:")
            | F.data.startswith("er:")
            | F.data.startswith("ef:")
            | F.data.startswith("ev:")
            | F.data.startswith("et:")
            | F.data.startswith("ex:")
            | F.data.startswith("ec:")
            | F.data.startswith("done:")
            | F.data.startswith("cancel_edit:")
            | F.data.startswith("onec:")
        )
        async def callback_handler(query: CallbackQuery, state: FSMContext) -> None:
            message = query.message
            if not isinstance(message, Message) or message.chat.type != "private":
                await query.answer(PRIVATE_ONLY, show_alert=True)
                return
            user_id = query.from_user.id
            if await self._role(user_id) != "worker":
                await query.answer(DENIED, show_alert=True)
                return
            parts = (query.data or "").split(":")
            try:
                if parts[0] == "process":
                    async with self.upload_locks.setdefault(user_id, asyncio.Lock()):
                        batch = await self.service.get_batch(user_id, parts[1])
                        if batch.state in (*TERMINAL_BATCH_STATES, "paused_access_revoked"):
                            text = ("Пачка обработана. Сейчас действий по ней нет." if batch.state == "complete"
                                    else f"Пачка {STATE_LABELS.get(batch.state, 'закрыта')}.")
                            await self._notify_callback(query, text)
                            return
                        if batch.id in self.tasks:
                            await query.answer()
                            await self._send(message, user_id, "Эта пачка уже обрабатывается.", scope=batch.id)
                            return
                        if any(item.batch_id == batch.id and item.pending for item in self.album_receipts.values()):
                            await query.answer()
                            await self._send(message, user_id, "Файлы ещё загружаются. Дождитесь общего подтверждения.",
                                             scope=batch.id)
                            return
                        pages = await self.service.list_pages(user_id, batch.id)
                        if not pages:
                            await query.answer()
                            await self._send(
                                message,
                                user_id,
                                "В пачке нет файлов. Сначала отправьте фото или PDF.",
                            )
                            return
                        if batch.state != "drafts_available" or not all(
                            page.state == "drafted" and page.draft_id for page in pages
                        ):
                            await query.answer("Распознаю…")
                            # The receipt turns into the progress line and is removed with it.
                            self.order_chat.note(user_id, batch.id, message)
                            await self._launch(message, user_id, batch, pages)
                            return
                    await self.batch_delivery.resume(query, user_id, batch.id, pages)
                elif parts[0] == "onec":
                    if len(parts) != 3:
                        raise ValueError("Invalid callback")
                    await self._compare_one_c(query, parts[1], int(parts[2]))
                elif parts[0] in {"review", "review_save"}:
                    _, draft_id, version = parts
                    await self._review_and_fill(query, state, draft_id, int(version), test_save=parts[0] == "review_save")
                elif parts[0] in {"done", "cancel_edit"}:
                    if parts[0] == "cancel_edit":
                        pending = await state.get_data()
                        if (pending.get("draft_id"), pending.get("card_message_id")) != (parts[1], message.message_id):
                            await query.answer("Этот вопрос уже закрыт.", show_alert=True)
                            return
                    await query.answer()
                    await state.clear()
                    if (parts[0] == "done" and message.reply_markup and any(
                        b.text == OPEN_ORDER_LABEL for row in message.reply_markup.inline_keyboard for b in row
                    )):
                        if await self.menu.reopen_recheck(message, user_id, parts[1]):
                            return
                        await self.fill_status_messages.release(user_id, message.message_id)
                    await self._show_draft(message, user_id, parts[1], replace=True)
                elif parts[0] in {"ev", "et", "ex"}:
                    data = await state.get_data()
                    if (message.chat.id != user_id or await state.get_state() != DraftEdit.value.state
                            or (parts[1], int(parts[2]), parts[3], message.message_id) != (
                                data.get("draft_id"), data.get("version"), data.get("code"), data.get("card_message_id"))):
                        await query.answer("Этот вопрос уже закрыт.", show_alert=True)
                        return
                    await query.answer()
                    if parts[0] == "ex":
                        await state.clear()
                        await self._show_draft(message, user_id, parts[1], replace=True)
                        return
                    record = await self.service.get_draft(user_id, parts[1])
                    if record.version != data["version"]:
                        await state.clear()
                        raise ConflictError("Черновик изменён")
                    key = data["field"].rsplit(".", 1)[-1]
                    if parts[0] == "et" and key in {"part_codes", "price"}:
                        await ask_editor_value(message, user_id, state)
                    elif parts[0] == "ev":
                        choices = {code: value for _, code, value in FIELD_CHOICES.get(key, ())}
                        updated = edit_draft(record.content, data["field"], choices[parts[4]])
                        await self.service.replace_draft(user_id, record.id, record.version, updated)
                        await state.clear()
                        await self._show_draft(message, user_id, record.id, replace=True)
                elif parts[0] in {"edit", "es", "er", "ef", "ec"}:
                    record = await self.service.get_draft(user_id, parts[1])
                    if record.version != int(parts[2]):
                        await state.clear()
                        await query.answer("Черновик уже изменён. Открыта актуальная версия.")
                        await self._show_draft(message, user_id, record.id, replace=True)
                        return
                    await query.answer()
                    await state.clear()
                    if parts[0] == "edit":
                        await state.clear()
                        await self._send(message, user_id, "Что изменить?", replace=True,
                                         reply_markup=editor_keyboard(record))
                    elif parts[0] == "es":
                        await self._send(message, user_id,
                                         "Выберите работу:" if parts[3] == "w" else "Выберите материал:",
                                         replace=True, reply_markup=rows_keyboard(record, parts[3], int(parts[4])))
                    elif parts[0] == "er":
                        kind, index = parts[3], int(parts[4])
                        keyboard = row_keyboard(record, kind, index)
                        item = (record.content.works if kind == "w" else record.content.materials)[index]
                        await self._send(message, user_id, f"{index + 1}. {_short(item.name, 250)}\nЧто изменить?",
                                         replace=True, reply_markup=keyboard)
                    elif parts[0] == "ec":
                        updated = edit_draft(record.content, "uncertainties", "[]")
                        await self.service.replace_draft(user_id, record.id, record.version, updated,
                                                         dismiss_plate_warning=True)
                        await state.clear()
                        await self._show_draft(message, user_id, record.id, replace=True)
                    elif parts[3] == "notes":
                        notes = "\n".join(f"• {_short(note, 180)}" for note in record.content.uncertainties)
                        await self._send(message, user_id,
                            ("Сверьте с исходным документом и исправьте данные:\n" + notes)[:3300]
                            + "\nСнимайте замечания только после проверки.", replace=True,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=[
                                [InlineKeyboardButton(text="Сомнения устранены", callback_data=f"ec:{record.id}:{record.version}")],
                                [InlineKeyboardButton(text="Назад", callback_data=f"edit:{record.id}:{record.version}")],
                            ]))
                    else:
                        field, label, prompt_text = field_spec(parts[3], record.content)
                        data = record.content.model_dump(mode="json")
                        if "." in field:
                            group, index, key = field.split(".")
                            current = data["works" if group == "work" else "materials"][int(index) - 1][key]
                        else:
                            current = data[field]
                        if isinstance(current, list):
                            current = ", ".join(current) or "не указаны"
                        elif isinstance(current, bool):
                            current = "да" if current else "нет"
                        prompt_text = f"{label}. Сейчас: {_short(current if current is not None else 'не указано', 120)}\n" + prompt_text
                        await self._send(message, user_id, prompt_text, replace=True,
                                         reply_markup=field_choices_keyboard(record, parts[3], field))
                        await state.set_state(DraftEdit.value)
                        await state.set_data({"draft_id": record.id, "version": record.version,
                            "field": field, "code": parts[3], "card_message_id": message.message_id,
                            "prompt_message_id": None, "prompt": prompt_text, "label": label})
                        if field.rsplit(".", 1)[-1] not in FIELD_CHOICES:
                            await ask_editor_value(message, user_id, state)
                elif parts[0] == "batches":
                    await query.answer()
                    await self._show_batches(message, user_id, int(parts[1]), replace=True)
                elif parts[0] == "batch":
                    await query.answer()
                    if parts[3:] == ["menu"]:
                        await self._show_batches(
                            message, user_id, batch_id=parts[1], draft_offset=int(parts[2]), replace=True,
                        )
                    else:
                        await self._show_batch(message, user_id, parts[1], int(parts[2]))
                else:
                    await query.answer()
                    await self._export(message, user_id, parts[1])
            except Exception as exc:
                await self._notify_callback(query, "Не удалось выполнить действие")
                await self._error(message, exc)

        # A standalone plate in an active draft editor belongs to its earlier handler.
        r.message.register(self._start_history, F.text.func(validated_plate_query))
        r.callback_query.register(self._history_callback, F.data.startswith("hist:"))

        @r.message()
        async def fallback_handler(message: Message) -> None:
            if message.chat.type != "private":
                return
            role = await self._role(message.from_user.id) if message.from_user else None
            await message.answer(
                "Выберите действие кнопкой под полем сообщения." if role in {"worker", "admin"} else DENIED,
                reply_markup=main_keyboard(role),
            )

    def _finish_task(self, batch_id: str, task: asyncio.Task) -> None:
        if self.tasks.get(batch_id) is task:
            self.tasks.pop(batch_id, None)
        if not task.cancelled():
            error = task.exception()
            if error:
                logger.error("Background intake failed (%s)", type(error).__name__)

    async def _report_failures(self, message: Message, user_id: int, batch: Any, pages: list[Any],
                               records: list[Any]) -> None:
        """Answer each file that gave no order; a batch summary covers files without a known message."""
        photos = await self.service.page_messages(user_id, batch.id)
        unaddressed, answered = [], 0
        for page in pages:
            pdf = page.media_type == "application/pdf"
            if page.path is None and page.state != "drafted" and not getattr(page, "repeated", False):
                text = "⚠️ Файл больше недоступен. Отправьте его заново."
            elif page.path is None:
                continue
            elif page.state != "error":
                continue
            elif pdf:
                text = "⚠️ " + _short(page.error_detail or "Не удалось прочитать документ.", 300)
            else:
                text = "⚠️ Не удалось распознать фото. Повторите распознавание или отправьте фото заново."
            if page.id not in photos:
                unaddressed.append(page)
                continue
            retry = None if page.path is None or pdf else batch_keyboard(batch.id, label="Повторить распознавание")
            await self._send(message, user_id, text, reply=photos[page.id], reply_markup=retry, scope=batch.id)
            answered += 1
        summary = format_process_summary(batch, unaddressed, records) if unaddressed or not (records or answered) else ""
        if summary:
            await self._send(message, user_id, summary, reply_markup=batch_keyboard(batch.id), scope=batch.id)

    async def _process(self, message: Message, user_id: int, batch_id: str, *, resume=False) -> None:
        progress_message = message
        try:
            from zakaz.intake import IntakeProcessor

            if self.processor is None:
                self.processor = IntakeProcessor(self.service, self.settings)
            total = len(await self.service.list_pages(user_id, batch_id))
            sequential = total > 1
            auto = self.settings.auto_submit
            delivered = False
            seen: set[str] = set()
            progress = {"done": 0, "review": 0}

            async def report_progress(text):
                nonlocal progress_message
                try:
                    sent = await self._send(
                        progress_message, user_id, text,
                        replace=not self.order_chat.is_card(user_id, progress_message.message_id),
                        reply_markup=None, scope=batch_id,
                    )
                    if isinstance(sent, Message):
                        progress_message = sent
                except (TelegramAPIError, TimeoutError) as exc:
                    logger.info("Intake progress delivery skipped (%s)", type(exc).__name__)

            if not resume:
                if auto:
                    await report_progress("Распознаю…")
                else:
                    await self._send(message, user_id, "Распознаю…", replace=True, reply_markup=None)

            async def waiting_for_review(record):
                if not self.fill_preview_available:
                    return record.reviewed_version != record.version
                store = self._fill_store()
                mode = "test_save" if self._can_save_draft(record) else "preview"
                existing = await store.get(user_id, record.id, record.version, mode=mode)
                return (existing is None or existing.state == "cancelled") and not await store.reserved_for_draft(
                    user_id, record.id,
                )

            async def show_ready(record):
                nonlocal delivered
                if record.state == PHOTO_ALREADY_SAVED:
                    await self.prepared_cards.saved_photo_receipt(message, user_id, record, only_once=True)
                    return
                if sequential:
                    first = not delivered and not resume
                    shown = await self.batch_delivery.show(message, user_id, batch_id, refresh=first, replace=first)
                    delivered = delivered or shown
                elif not delivered:
                    async with self.batch_delivery.lock_for(user_id):
                        if await self.batch_delivery.should_skip_review(batch_id, user_id, record):
                            if not resume:
                                await self._send(message, user_id, "Обработка завершена. Черновик доступен в разделе «Черновики».",
                                                 replace=True)
                            delivered = True
                            return
                        if not getattr(record, "reused", False) or await waiting_for_review(record):
                            await self._show_draft(message, user_id, record.id, replace=not resume)
                    delivered = True

            async def settle(record):
                ready_in_stream = False
                if await self.batch_delivery.should_skip_review(batch_id, user_id, record):
                    waiting = False
                elif await self.batch_delivery.is_review_ready(batch_id, record.id):
                    waiting = True
                elif getattr(record, "reused", False):
                    waiting = await waiting_for_review(record)
                else:
                    try:
                        waiting = not await self.prepared_cards.auto_submit(message, user_id, record)
                    except (TelegramAPIError, TimeoutError):
                        # The queue or review transaction may already have committed before its receipt failed.
                        if await waiting_for_review(await self._owned_draft(user_id, record.id)):
                            raise
                        waiting = False
                if waiting:
                    ready_in_stream = await self.batch_delivery.review_ready(user_id, batch_id, record.id)
                    progress["review"] += 1
                seen.add(record.id)
                progress["done"] += 1
                if ready_in_stream:
                    await self.batch_delivery.show(message, user_id, batch_id)
                if not resume and progress["done"] < total:
                    line = f"Распознаю… {progress['done']} из {total}"
                    if progress["review"]:
                        line += f"\nНужно уточнить: {progress['review']}"
                    await report_progress(line)

            on_draft = settle if auto else show_ready
            if isinstance(self.processor, IntakeProcessor):
                # Preparing a card can wait on a work hint. Recognize the next photo in parallel,
                # with one consumer settling the saved drafts in upload order.
                parallel_notifications = sequential and self.fill_preview_available and self.service.work_suggester.enabled
                records = await self.processor.process(
                    user_id, batch_id, on_draft=on_draft, parallel_notifications=parallel_notifications,
                )
            else:
                records = await self.processor.process(user_id, batch_id)
            batch = await self.service.get_batch(user_id, batch_id)
            pages = await self.service.list_pages(user_id, batch_id)
            repeats = "Повторные фото прикреплены к прежним заказам." if any(
                getattr(page, "repeated", False) for page in pages
            ) else ""
            if auto:
                for record in records:
                    if record.id not in seen:
                        await settle(record)
                # The receipts, the progress line and failure notes of an earlier run have served
                # their purpose; this run's failures are reported afresh.
                await self.order_chat.sweep(message.bot, user_id, batch_id)
                await self.batch_delivery.show(message, user_id, batch_id, finished=True)
                try:
                    await self._report_failures(message, user_id, batch, pages, records)
                    if repeats:
                        await self._send(message, user_id, repeats, reply_markup=batch_keyboard(batch.id), scope=batch.id)
                except (TelegramAPIError, TimeoutError) as exc:
                    logger.info("Intake result notice delivery skipped (%s)", type(exc).__name__)
                return
            summary = format_process_summary(batch, pages, records)
            summary = "\n".join(filter(None, (repeats, summary)))
            for record in records:
                if record.state == PHOTO_ALREADY_SAVED:
                    await self.prepared_cards.saved_photo_receipt(message, user_id, record, only_once=True)
            if records:
                first = next((record for record in records if record.state != PHOTO_ALREADY_SAVED), None)
                if first is not None:
                    await show_ready(first)
                if sequential and not delivered and not resume and not summary:
                    await self._show_batch(message, user_id, batch_id, replace=True)
            elif sequential:
                await self.batch_delivery.show(message, user_id, batch_id)
            if summary:
                await self._send(message, user_id, summary, replace=not records,
                                 reply_markup=batch_keyboard(batch.id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never send delayed business data to a revoked user.
            if await self._role(user_id) == "worker":
                await self.service.set_batch_state(user_id, batch_id, "error")
                # The progress line now explains the failure; keep it in the chat.
                self.order_chat.clutter.get((user_id, batch_id), set()).discard(progress_message.message_id)
                try:
                    await self._error(progress_message, exc,
                                      replace=not self.order_chat.is_card(user_id, progress_message.message_id))
                finally:
                    if self.settings.auto_submit:
                        await self.batch_delivery.show(message, user_id, batch_id, finished=True)

    async def close(self) -> None:
        self._closing = True
        if self.fill_runner is not None:
            await self.fill_runner.close()
        self.history_views.clear()
        album_tasks = {
            album.task: album.flushing for album in self.album_receipts.values()
            if album.task is not None and not album.task.done()
        }
        tasks = (
            set(self.tasks.values()) | album_tasks.keys()
            | {task for task in self.auto_starts.values() if not task.done()}
            | set(self.batch_delivery.retries.values())
        )
        for task in tasks:
            # Active receipts release their database cursors before service shutdown.
            if not album_tasks.get(task):
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def check_bot_identity(actual_username: str | None, expected_username: str | None) -> None:
    if expected_username and (actual_username or "").lower() != expected_username.lstrip("@").lower():
        raise ValueError(f"Токен принадлежит другому боту. Ожидается @{expected_username.lstrip('@')}")


async def run_bot(settings: Settings) -> None:
    from zakaz.telematics_schedule import DIGEST_TIME, DRIVEMATICS_TIME

    if not settings.bot_token:
        raise ValueError("Задайте ZAKAZ_BOT_TOKEN в конфигурации")
    if settings.drivematics_database and not settings.one_c_read_enabled:
        raise ValueError("Для выгрузки Драйвматики в общем Chrome включите чтение 1С")
    if settings.one_c_fleet_probe_dir and not settings.one_c_read_enabled:
        raise ValueError("Для проверки справочников включите чтение 1С в общем Chrome.")
    if settings.one_c_catalog_import_once_dir and not (
        settings.one_c_read_enabled and settings.one_c_pick_catalogs_enabled
    ):
        raise ValueError("Для разового импорта включите чтение и справочники подбора 1С.")
    if settings.one_c_register_import_once_dir and not settings.one_c_read_enabled:
        raise ValueError("Для разового импорта журнала включите чтение 1С")
    if settings.one_c_register_import_once_dir and settings.one_c_catalog_import_once_dir:
        raise ValueError("Нельзя одновременно включить разовый импорт журнала и справочников 1С")
    if settings.contract_check_pilot_dir and not settings.one_c_read_enabled:
        raise ValueError("Для пилота сверки договоров включите чтение 1С в общем Chrome.")
    if settings.one_c_aux_export_dir and not settings.one_c_read_enabled:
        raise ValueError("Для выгрузки Beta и Gamma включите чтение 1С в общем Chrome.")
    deadline = settings.engine_due_time_msk if settings.engine_due_chat_id is not None else DIGEST_TIME
    if settings.drivematics_database and deadline <= DRIVEMATICS_TIME:
        raise ValueError("Время сводки ТО должно быть позже начала сбора Драйвматики в 10:00 МСК.")
    from zakaz.maintenance import cleanup_loop, recent_pdf_loop, repair_export_loop
    from zakaz.service import DraftService

    bot = Bot(token=settings.bot_token.get_secret_value())
    service = DraftService(settings)
    controller = None
    cleanup_task = None
    fleet_tasks = []
    one_c_reader = None
    history_reader = None
    try:
        if settings.bot_username:
            identity = await bot.get_me()
            check_bot_identity(identity.username, settings.bot_username)
        try:
            await bot.set_my_commands([BotCommand(command="start", description="Открыть меню")])
        except TelegramAPIError as exc:
            logger.warning("Could not update Telegram command menu (%s)", type(exc).__name__)
        await service.initialize(recover_interrupted=True)
        if settings.one_c_read_enabled or settings.order_vin_register_path:
            from zakaz.fleet_store import HistoryStore
            from zakaz.order_vin_sync import order_vin_sync_loop

            fleet_tasks.append(asyncio.create_task(order_vin_sync_loop(
                HistoryStore(service.sessions), settings.order_vin_register_path or settings.history_path)))
        if settings.one_c_read_enabled:
            from zakaz.fleet_reconciliation import NightRegistry, reconcile_night
            from zakaz.fleet_store import HistoryStore
            from zakaz.fleet_sync import CachedHistoryReader, run_scheduled_sync
            from zakaz.one_c_worker import OneCReadWorker

            one_c_reader = OneCReadWorker(
                profile_dir=settings.one_c_profile_dir,
                helpers_dir=settings.one_c_helpers_dir,
                url=settings.one_c_url,
                fleet_excel_enabled=settings.one_c_fleet_excel_enabled,
            )
            try:
                await one_c_reader.start()
            except OneCReadError:
                logger.warning("1C browser unavailable at startup; serving saved history")
            history_store = HistoryStore(service.sessions)
            fill_queue_busy = None
            if settings.one_c_fill_preview_enabled:
                fill_queue_busy = partial(FillJobStore(service.sessions).blocks_fleet_sync,
                                          include_mileage_wait=settings.one_c_write_enabled)
            history_reader = CachedHistoryReader(
                history_store, one_c_reader, reports_db=settings.drivematics_database, fill_queue_busy=fill_queue_busy,
                pick_catalogs_enabled=settings.one_c_pick_catalogs_enabled,
            )
            if settings.one_c_fill_preview_enabled:
                service.order_history_reader = history_reader
            if settings.contract_check_pilot_dir:
                from zakaz.contract_check_pilot import contract_pilot_loop

                fleet_tasks.append(asyncio.create_task(
                    contract_pilot_loop(one_c_reader, settings.contract_check_pilot_dir)
                ))
            if settings.drivematics_database:
                from zakaz.drivematics_sync import drivematics_sync_loop

                fleet_tasks.append(asyncio.create_task(
                    drivematics_sync_loop(one_c_reader, settings.drivematics_database,
                                          start_date=settings.telematics_start_date,
                                          deadline=deadline)
                ))
            if settings.order_vehicle_check_path:
                from zakaz.order_vehicle_check import run_order_vehicle_check

                fleet_tasks.append(asyncio.create_task(run_order_vehicle_check(
                    history_reader, settings.order_vehicle_check_path,
                )))
            fleet_tasks.append(asyncio.create_task(run_scheduled_sync(
                history_reader, resume_at=settings.one_c_fleet_sync_resume_at,
                reconcile=partial(reconcile_night, settings=settings, registry=NightRegistry()))))
            fleet_tasks.append(asyncio.create_task(recent_pdf_loop(history_reader)))
            if settings.google_sheets_id and settings.google_sheets_credentials:
                from zakaz.google_sheets import SheetsPublisher

                publisher = SheetsPublisher(settings.google_sheets_id, settings.google_sheets_credentials)
                fleet_tasks.append(asyncio.create_task(repair_export_loop(history_store, publisher)))
        controller = BotController(service, settings, one_c_reader=history_reader)
        dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
        dispatcher.include_router(controller.router)
        await controller.start_fill_queue(bot)
        if settings.one_c_aux_export_dir:
            from zakaz.base_export_requests import serve_exports

            fleet_tasks.append(asyncio.create_task(serve_exports(history_reader, settings.one_c_aux_export_dir)))
        if settings.one_c_catalog_import_once_dir:
            from zakaz.catalog_import_once import serve_import_once

            fleet_tasks.append(asyncio.create_task(
                serve_import_once(history_reader, settings.one_c_catalog_import_once_dir)
            ))
        if settings.one_c_register_import_once_dir:
            from zakaz.catalog_import_once import serve_register_import_once

            fleet_tasks.append(asyncio.create_task(
                serve_register_import_once(history_reader, settings.one_c_register_import_once_dir)
            ))
        if settings.one_c_fleet_probe_dir:
            from zakaz.fleet_probe import fleet_probe_loop

            fleet_tasks.append(asyncio.create_task(fleet_probe_loop(history_reader, settings.one_c_fleet_probe_dir)))
            if settings.one_c_pick_catalogs_enabled:
                fleet_tasks.append(asyncio.create_task(fleet_probe_loop(
                    history_reader, settings.one_c_fleet_probe_dir / "pick-catalogs", pick_catalogs=True,
                )))
        cleanup_task = asyncio.create_task(cleanup_loop(service))
        if settings.engine_due_chat_id is not None:
            from zakaz.engine_due_daily import engine_due_loop

            fleet_tasks.append(asyncio.create_task(engine_due_loop(service, bot, settings)))
        if settings.drivematics_database or settings.stels_username:
            from zakaz.gearbox_due import gearbox_monitor_loop

            fleet_tasks.append(asyncio.create_task(gearbox_monitor_loop(service.sessions, settings)))
        fleet_tasks.append(asyncio.create_task(controller.batch_delivery.restore(bot)))
        fleet_tasks.append(asyncio.create_task(controller.fill_status_messages.saved_photo_delivery_loop(bot)))
        await dispatcher.start_polling(bot, allowed_updates=dispatcher.resolve_used_update_types())
    finally:
        if controller is not None:
            await controller.close()
        for task in fleet_tasks:
            task.cancel()
        await asyncio.gather(*fleet_tasks, return_exceptions=True)
        if cleanup_task is not None:
            cleanup_task.cancel()
            await asyncio.gather(cleanup_task, return_exceptions=True)
        if one_c_reader is not None:
            try:
                await one_c_reader.close()
            except Exception as exc:
                logger.error("1C reader shutdown failed (%s)", type(exc).__name__)
        await bot.session.close()
        await service.close()
