"""Read bounded technical metadata from the two observed 1C grid containers.

This module deliberately exports no arbitrary node text or field values. Captions
are emitted only when direct text exactly matches a fixed public vocabulary.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

MAX_NODES = 1000
MAX_DEPTH = 16
MAX_COUNT = 1_000_000
KINDS = ("works", "materials_observed")
ROOT_NAMES = {
    "works": "НеисправностиИРаботы",
    "materials_observed": "ЗапчастиИМатериалыСобственные",
}
CAPTIONS = frozenset({
    "Номенклатура", "Наименование", "Авторабота", "Работа", "Работы", "Услуга",
    "Количество", "Кол-во", "Ед. изм.", "Ед.изм.", "Единица", "Единица измерения",
    "Цена", "Сумма", "Всего", "Артикул", "Код", "Ставка НДС", "НДС", "Сумма НДС",
    "Склад", "Характеристика", "Серия", "Норма времени", "Нормо-часы", "Норма",
    "Скидка", "Наценка", "% скидки", "% наценки", "Номер строки", "№", "N",
})

_JS_TEMPLATE = r"""() => {
    const captions = new Map(CAPTION_LIST.map(value => [value.toLowerCase(), value]));
    const roots = {НеисправностиИРаботы: 'works', ЗапчастиИМатериалыСобственные: 'materials_observed'};
    const visible = el => {
        if (!el.getClientRects().length) return false;
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.visibility === 'hidden' || style.visibility === 'collapse'
                || style.display === 'none' || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    const fields = 'input,select,textarea,[role="textbox"],[contenteditable]:not([contenteditable="false"])';
    const ignored = 'script,style,noscript,template';
    const tables = [];
    for (const root of document.querySelectorAll('[id^="form"]')) {
        const match = /^form\d+_(НеисправностиИРаботы|ЗапчастиИМатериалыСобственные)$/.exec(root.id);
        if (!match || !visible(root)) continue;
        const counts = {elements: root.querySelectorAll('*').length};
        for (const tag of ['table', 'td', 'th', 'canvas', 'iframe']) {
            counts[tag] = root.getElementsByTagName(tag).length;
        }
        const nodes = [], pending = [{el: root, parent: null, path: []}];
        let visited = 0, truncated = false;
        while (pending.length) {
            if (nodes.length >= 1000 || visited++ >= 10000) { truncated = true; break; }
            const {el, parent, path} = pending.pop();
            if (!visible(el) || el.matches(ignored)) continue;
            const isField = !!el.closest(fields);
            let caption = '';
            if (!isField) {
                // Never join descendant text or inspect a field's value property.
                const direct = [...el.childNodes]
                    .filter(node => node.nodeType === Node.TEXT_NODE)
                    .map(node => node.textContent).join(' ').replace(/\s+/g, ' ').trim();
                caption = captions.get(direct.toLowerCase()) || '';
            }
            const index = nodes.length;
            nodes.push({
                tag: el.tagName.toLowerCase(), role: el.getAttribute('role') || '',
                id: el.id || '', classes: [...el.classList].slice(0, 10),
                parent, path, children: el.children.length, caption
            });
            if (isField) continue;
            if (path.length >= 16) {
                if (el.children.length) truncated = true;
                continue;
            }
            if (el.children.length > 1000) truncated = true;
            for (let i = Math.min(el.children.length, 1000) - 1; i >= 0; i--) {
                pending.push({el: el.children[i], parent: index, path: [...path, i]});
            }
        }
        tables.push({kind: roots[match[1]], technical_root: root.id, nodes, counts, truncated});
    }
    return {tables};
}"""
TABLE_PROBE_SCRIPT = _JS_TEMPLATE.replace(
    "CAPTION_LIST", json.dumps(sorted(CAPTIONS), ensure_ascii=False)
)


class ProbeBlocked(Exception):
    """The current page cannot provide an unambiguous technical table snapshot."""


def _technical(value: object, limit: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    value = re.sub(r"https?://\S+", "[ссылка]", value, flags=re.I)
    value = re.sub(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", "[email]", value)
    value = re.sub(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", "[идентификатор]", value, flags=re.I)
    value = re.sub(r"[A-Za-z0-9_+/=-]{28,}", "[идентификатор]", value)
    value = re.sub(r"[^\w$#:.+\-\[\] ]", "", value)
    return " ".join(value.split())[:limit]


def _count(value: object) -> int:
    return max(0, min(value, MAX_COUNT)) if type(value) is int else 0


def _sanitize_table(raw: object, frame: int) -> dict:
    if not isinstance(raw, dict):
        raise ProbeBlocked("Не удалось определить структуру таблицы. Повторите после загрузки вкладки.")
    kind, root = raw.get("kind"), raw.get("technical_root")
    if kind not in KINDS or not isinstance(root, str) or not re.fullmatch(
        rf"form[0-9]+_{ROOT_NAMES[kind]}", root
    ):
        raise ProbeBlocked("Обнаружена неизвестная таблица. Откройте нужную вкладку и повторите.")
    raw_nodes = raw.get("nodes", [])
    if not isinstance(raw_nodes, list):
        raw_nodes = []
    nodes = []
    for index, node in enumerate(raw_nodes[:MAX_NODES]):
        if not isinstance(node, dict):
            raise ProbeBlocked("Структура таблицы изменилась. Дождитесь загрузки и повторите.")
        parent = node.get("parent")
        raw_path = node.get("path", [])
        path = [
            value for value in raw_path[:MAX_DEPTH] if type(value) is int and 0 <= value <= MAX_COUNT
        ] if isinstance(raw_path, list) else []
        raw_classes = node.get("classes", [])
        classes = [
            _technical(value, 80) for value in raw_classes[:10] if isinstance(value, str)
        ] if isinstance(raw_classes, list) else []
        caption = node.get("caption", "")
        nodes.append({
            "tag": _technical(node.get("tag"), 32),
            "role": _technical(node.get("role"), 48),
            "id": _technical(node.get("id")),
            "classes": classes,
            "parent": parent if type(parent) is int and 0 <= parent < index else None,
            "path": path,
            "children": _count(node.get("children")),
            "caption": caption if isinstance(caption, str) and caption in CAPTIONS else "",
        })
    raw_counts = raw.get("counts", {})
    if not isinstance(raw_counts, dict):
        raw_counts = {}
    return {
        "kind": kind, "technical_root": root, "frame": frame, "nodes": nodes,
        "counts": {name: _count(raw_counts.get(name)) for name in ("elements", "table", "td", "th", "canvas", "iframe")},
        "truncated": bool(raw.get("truncated")) or len(raw_nodes) > MAX_NODES,
    }


class TableProbeSession:
    """Consolidate the latest technical snapshot of each observed grid in one file."""

    def __init__(self):
        self._tables: dict[str, dict] = {}
        self._path: Path | None = None
        self._created_at: str | None = None

    @property
    def captured_kinds(self) -> tuple[str, ...]:
        return tuple(kind for kind in KINDS if kind in self._tables)

    def save(self, page, directory: Path, validate_page, allowed_url) -> Path:
        validate_page(page)
        captured = {}
        for frame_number, frame in enumerate(page.frames):
            if not allowed_url(frame.url):
                continue
            result = frame.evaluate(TABLE_PROBE_SCRIPT)
            raw_tables = result.get("tables", []) if isinstance(result, dict) else []
            if not isinstance(raw_tables, list):
                raise ProbeBlocked("Не удалось определить структуру таблицы. Повторите после загрузки.")
            for raw in raw_tables:
                table = _sanitize_table(raw, frame_number)
                if table["kind"] in captured:
                    raise ProbeBlocked("Открыто несколько одинаковых таблиц. Оставьте один документ и повторите.")
                captured[table["kind"]] = table
        validate_page(page)
        if not captured:
            raise ProbeBlocked("Откройте вкладку «Автоработы» или нужную вкладку материалов и введите t ещё раз.")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        created_at = self._created_at or now
        merged = {**self._tables, **captured}
        report = {
            "schema": "zakaz.local-table-probe.v1", "created_at": created_at,
            "updated_at": now, "tables": [merged[kind] for kind in KINDS if kind in merged],
        }
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = self._path or directory / f"one-c-tables-{stamp}-{uuid4().hex[:8]}.json"
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=path.parent,
                prefix=".one-c-tables-", suffix=".tmp", delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temporary_path, path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        self._tables, self._path, self._created_at = merged, path, created_at
        return path
