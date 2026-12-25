"""Explicit local export of rendered 1C grid rows, without business actions."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

MAX_ROWS = 200
MAX_COLUMNS = 50
MAX_TEXT = 1000
ROOT_NAMES = {"works": "НеисправностиИРаботы", "materials_observed": "ЗапчастиИМатериалыСобственные"}

GRID_READ_SCRIPT = r"""(history = false) => {
    const kinds = {НеисправностиИРаботы: 'works', ЗапчастиИМатериалыСобственные: 'materials_observed'};
    if (history) kinds.ЗапчастиИМатериалы = 'customer_materials';
    const fields = 'input,select,textarea,[role="textbox"],[contenteditable]:not([contenteditable="false"])';
    const ignored = fields + ',script,style,noscript,template';
    const visible = el => {
        if (!el.getClientRects().length) return false;
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden'
                || style.visibility === 'collapse' || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    const direct = (el, cls) => [...el.children].filter(child => child.classList.contains(cls));
    const readCell = cell => {
        if (!visible(cell)) return {text: null, visible: false, truncated: false};
        const titles = direct(cell, 'gridBoxTitle');
        if (titles.length > 1) throw new Error('layout');
        const texts = titles.length ? direct(titles[0], 'gridBoxText') : [];
        if (texts.length > 1) throw new Error('layout');
        if (!texts.length) return {text: '', visible: true, truncated: false};
        const walker = document.createTreeWalker(texts[0], NodeFilter.SHOW_TEXT, {
            acceptNode(node) {
                const parent = node.parentElement;
                return parent && visible(parent) && !parent.closest(ignored)
                    ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
            }
        });
        let result = '', node;
        while ((node = walker.nextNode()) && result.length <= 1000) result += ' ' + node.textContent;
        result = result.replace(/\s+/g, ' ').trim();
        return {text: result.slice(0, 1000), visible: true, truncated: result.length > 1000 || !!node};
    };
    const tables = [];
    try {
        for (const root of document.querySelectorAll('[id^="form"]')) {
            const match = /^form\d+_(НеисправностиИРаботы|ЗапчастиИМатериалыСобственные|ЗапчастиИМатериалы)$/.exec(root.id);
            if (!match || !kinds[match[1]] || !visible(root)) continue;
            if (tables.length >= 2) return {error: 'ambiguous'};
            if ([...root.querySelectorAll(fields)].some(visible)) return {error: 'editing'};
            const contents = direct(root, 'gridContent');
            if (contents.length !== 1) return {error: 'layout'};
            const heads = direct(contents[0], 'gridHead').filter(el => !el.classList.contains('gridFoot'));
            const bodies = direct(contents[0], 'gridBody');
            if (heads.length !== 1 || bodies.length !== 1) return {error: 'layout'};
            const headRows = direct(heads[0], 'gridLine').filter(visible);
            if (headRows.length !== 1) return {error: 'layout'};
            const headerCells = direct(headRows[0], 'gridBox');
            if (!headerCells.length) return {error: 'layout'};
            const columns = headerCells.slice(0, 50).map((cell, index) => ({index, ...readCell(cell)}));
            const empty = history ? direct(bodies[0], 'gridLineEmpty').filter(visible) : [];
            const bodyRows = direct(bodies[0], 'gridLine').filter(el => visible(el) && !empty.includes(el));
            if (empty.length > 1 || (empty.length && bodyRows.length)) return {error: 'layout'};
            const rows = [];
            for (const [index, row] of bodyRows.slice(0, 200).entries()) {
                const boxes = direct(row, 'gridBox');
                if (boxes.length !== headerCells.length) return {error: 'cell_count'};
                const cells = boxes.slice(0, 50).map(readCell);
                rows.push({index, cells: cells.map(cell => cell.text), truncated: cells.some(cell => cell.truncated)});
            }
            tables.push({kind: kinds[match[1]], technical_root: root.id, columns, rows,
                rendered_row_count: bodyRows.length, empty_marker: empty.length === 1,
                truncated: bodyRows.length > 200 || headerCells.length > 50
                    || columns.some(column => column.truncated) || rows.some(row => row.truncated)});
        }
    } catch (_) { return {error: 'layout'}; }
    return {tables};
}"""


class ReadBlocked(Exception):
    """The visible grid cannot be exported reliably."""


def _normal(value: str) -> str:
    return re.sub(r"[\s.\-]+", "", value.casefold().replace("ё", "е"))


def _column_mapping(columns: list[dict], kind: str) -> tuple[dict, dict]:
    aliases = {
        "name": {"Работа", "Авторабота"} if kind == "works" else {"Номенклатура", "Наименование"},
        "article": {"Артикул"}, "unit": {"Единица измерения", "Ед. изм.", "Ед.изм.", "Единица"},
        "quantity": {"Количество", "Кол-во"},
        "quantity_planned": {"Количество план"}, "quantity_actual": {"Количество факт"},
        "price": {"Цена"}, "amount": {"Сумма"},
        "discount_surcharge_amount": {"Сумма скидки/наценки руб."},
        "total": {"Всего"}, "norm_hours": {"Норма времени", "Нормо-часы"},
    }
    aliases = {key: {_normal(value) for value in values} for key, values in aliases.items()}
    matches = {key: [] for key in aliases}
    unknown = []
    for column in columns:
        text = column["text"]
        if not column["visible"] or not text or column["truncated"]:
            continue
        fields = [key for key, values in aliases.items() if _normal(text) in values]
        if fields:
            for key in fields:
                matches[key].append(column["index"])
        else:
            unknown.append(column["index"])
    mapping = {key: positions[0] for key, positions in matches.items() if len(positions) == 1}
    required = {"name", "price", "amount"} if kind == "works" else {"name", "article", "unit"}
    # Plan and fact have distinct meanings. Preserve both without creating a
    # generic quantity or substituting a planned value for the actual amount.
    if "quantity" not in mapping:
        required.add("quantity_actual" if matches["quantity_planned"] or matches["quantity_actual"] else "quantity")
    return mapping, {
        "missing_fields": sorted(required - mapping.keys()),
        "ambiguous_fields": sorted(key for key, positions in matches.items() if len(positions) > 1),
        "unknown_columns": unknown,
    }


def _sanitize_table(raw: object, frame: int, *, history=False) -> dict:
    if not isinstance(raw, dict):
        raise ReadBlocked("Не удалось прочитать структуру таблицы.")
    kind, root = raw.get("kind"), raw.get("technical_root")
    names = {**ROOT_NAMES, "customer_materials": "ЗапчастиИМатериалы"} if history else ROOT_NAMES
    if not isinstance(kind, str) or kind not in names or not isinstance(root, str) or not re.fullmatch(rf"form[0-9]+_{names[kind]}", root):
        raise ReadBlocked("Обнаружена неизвестная таблица. Откройте нужную вкладку.")
    raw_columns, raw_rows = raw.get("columns"), raw.get("rows")
    if not isinstance(raw_columns, list) or not raw_columns or not isinstance(raw_rows, list):
        raise ReadBlocked("Не удалось определить колонки таблицы.")
    columns = []
    truncated = bool(raw.get("truncated")) or len(raw_columns) > MAX_COLUMNS or len(raw_rows) > MAX_ROWS
    for index, column in enumerate(raw_columns[:MAX_COLUMNS]):
        if not isinstance(column, dict) or type(column.get("index")) is not int or column["index"] != index:
            raise ReadBlocked("Порядок колонок изменился. Повторите чтение после загрузки.")
        visible, text = column.get("visible") is True, column.get("text")
        if visible and not isinstance(text, str):
            raise ReadBlocked("Не удалось прочитать заголовок колонки.")
        clipped = visible and len(text) > MAX_TEXT
        columns.append({"index": index, "text": text[:MAX_TEXT] if visible else None,
                        "visible": visible, "truncated": bool(column.get("truncated")) or clipped})
        truncated |= bool(column.get("truncated")) or clipped
    mapping, warnings = _column_mapping(columns, kind)
    rows = []
    for index, row in enumerate(raw_rows[:MAX_ROWS]):
        if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] != index:
            raise ReadBlocked("Порядок строк изменился. Повторите чтение после загрузки.")
        raw_cells = row.get("cells")
        if not isinstance(raw_cells, list) or len(raw_cells) != len(raw_columns):
            raise ReadBlocked("Количество ячеек не совпадает с колонками. Чтение остановлено.")
        cells, row_truncated = [], bool(row.get("truncated"))
        for column, value in zip(columns, raw_cells[:MAX_COLUMNS], strict=True):
            if not column["visible"] or value is None:
                cells.append(None)
            elif isinstance(value, str):
                cells.append(value[:MAX_TEXT])
                row_truncated |= len(value) > MAX_TEXT
            else:
                raise ReadBlocked("Не удалось прочитать значение ячейки.")
        rows.append({"index": index, "cells": cells,
                     "mapped": {field: cells[position] for field, position in mapping.items()},
                     "truncated": row_truncated})
        truncated |= row_truncated
    count = raw.get("rendered_row_count")
    if type(count) is not int or count < len(rows):
        raise ReadBlocked("Количество строк изменилось. Повторите чтение после загрузки.")
    return {
        "kind": kind, "technical_root": root, "frame": frame,
        "scope": "rendered_rows", "complete": False, "document_identity_verified": False,
        "material_ownership_verified": False if kind == "materials_observed" else None,
        "columns": columns, "rows": rows, "column_mapping": mapping, "warnings": warnings,
        "rendered_row_count": min(count, 1000000), "truncated": truncated or count > len(rows),
        **({"empty_marker": True} if history and raw.get("empty_marker") is True and count == 0 and not truncated else {}),
    }


def save_grid_read(page, directory: Path, validate_page, allowed_url) -> Path:
    """Write a fresh local snapshot; never combine documents or operate the UI."""
    validate_page(page)
    tables, seen = [], set()
    for frame_number, frame in enumerate(page.frames):
        if not allowed_url(frame.url):
            continue
        result = frame.evaluate(GRID_READ_SCRIPT)
        if not isinstance(result, dict) or result.get("error"):
            if isinstance(result, dict) and result.get("error") == "editing":
                raise ReadBlocked("В таблице открыто редактирование ячейки. Отмените его и повторите чтение.")
            raise ReadBlocked("Разметка таблицы изменилась или ячейки не совпадают с колонками.")
        raw_tables = result.get("tables")
        if not isinstance(raw_tables, list) or len(raw_tables) > 2:
            raise ReadBlocked("Не удалось однозначно определить таблицу.")
        for raw in raw_tables:
            table = _sanitize_table(raw, frame_number)
            if table["kind"] in seen or len(tables) >= 2:
                raise ReadBlocked("Открыто несколько одинаковых таблиц. Оставьте один документ.")
            seen.add(table["kind"])
            tables.append(table)
    validate_page(page)
    if not tables:
        raise ReadBlocked("Откройте «Автоработы» или нужную вкладку материалов и введите r.")
    report = {"schema": "zakaz.local-grid-read.v1", "scope": "rendered_rows", "complete": False,
              "document_identity_verified": False,
              "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "tables": tables}
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = directory / f"one-c-read-{stamp}-{uuid4().hex[:8]}.json"
    temporary_path, reserved = None, False
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory,
                                         prefix=".one-c-read-", suffix=".tmp", delete=False) as stream:
            temporary_path = Path(stream.name)
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        reserved = True
        os.close(descriptor)
        os.replace(temporary_path, path)
        reserved = False
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        if reserved:
            path.unlink(missing_ok=True)
    return path
