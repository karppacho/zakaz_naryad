"""Consolidate explicitly read sections of one observed 1C document locally."""

from __future__ import annotations

import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from grid_reader import GRID_READ_SCRIPT, ReadBlocked, _sanitize_table

SECTIONS = ("general", "works", "materials")
COUNT_SOURCES = {"works": "works", "materials": "customer_materials", "customer_materials": "customer_materials",
                 "sto_materials": "sto_materials", "sto_on_customer_grid": "sto_materials"}
FIELD_NAMES = ("vehicle", "model", "mileage", "status", "counterparty", "reason", "warehouse", "date")
REQUIRED_FIELDS = frozenset({"vehicle", "mileage", "counterparty", "reason", "warehouse"})
MAX_FIELD = 2000

DOCUMENT_READ_SCRIPT = r"""() => {
    const fieldSelector = 'input,select,textarea,[role="textbox"],[contenteditable]:not([contenteditable="false"])';
    const visible = el => {
        if (!el || !el.getClientRects().length) return false;
        for (let node = el; node; node = node.parentElement) {
            const style = getComputedStyle(node);
            if (style.display === 'none' || style.visibility === 'hidden'
                || style.visibility === 'collapse' || Number(style.opacity) === 0) return false;
        }
        return true;
    };
    const names = {vehicle:'ТС1',model:'Модель',mileage:'Пробег',status:'СтатусЗаявки',counterparty:'Контрагент',
        reason:'ПричинаОбращения',warehouse:'Склад',date:'Дата'};
    const prefixes = new Set();
    for (const el of document.querySelectorAll('[id^="form"]')) {
        if (!visible(el)) continue;
        const match = /^(form\d+)_(.+)$/.exec(el.id);
        if (!match) continue;
        if (Object.values(names).some(name => match[2] === name + '_i0')
            || ['НеисправностиИРаботы','ЗапчастиИМатериалыСобственные','ЗапчастиИМатериалы'].includes(match[2])) {
            prefixes.add(match[1]);
        }
    }
    if (prefixes.size !== 1) return {error:'form'};
    const prefix = [...prefixes][0], general = {};
    for (const [name, suffix] of Object.entries(names)) {
        const el = document.getElementById(prefix + '_' + suffix + '_i0');
        if (name === 'status' && document.querySelectorAll('[id="' + prefix + '_' + suffix + '_i0"]').length !== 1)
            continue;
        if (!visible(el) || !['INPUT','TEXTAREA','SELECT'].includes(el.tagName)) continue;
        if (el.type === 'password' || /^(username|current-password|new-password|one-time-code)$/i.test(el.autocomplete || '')) continue;
        // Only these exact, observed business fields may have their values read.
        general[name] = String(el.value || '').slice(0, 2001);
    }
    const headingPattern = /^Заказ[-‐‑–—]наряд\s+№?\s*([0-9A-Za-zА-Яа-яЁё\/-]{1,40})\s+от\s+(\d{2}\.\d{2}\.\d{4}(?:\s+\d{1,2}:\d{2}:\d{2})?)$/i;
    const activeHeading = () => {
        const titles = [...document.querySelectorAll('.toplineBoxTitle')].filter(visible);
        const bars = [...document.querySelectorAll('[id="openedCell_cont"]')].filter(visible);
        const selected = bars.flatMap(bar => [...bar.querySelectorAll('.openedItem.dots.select')].filter(visible));
        if (!titles.length && !selected.length) return null;
        if (titles.length !== 1 || bars.length !== 1 || selected.length !== 1 ||
            !/^VW_page\d+headerTopLine_title$/.test(titles[0].id) ||
            !/^openedCell_cmd_[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/i.test(selected[0].id)) return 'conflict';
        const clean = value => (value || '').replace(/\s+/g,' ').trim();
        const caption = value => clean(value).replace(/ (\d):(?=\d{2}:\d{2}$)/, ' 0$1:');
        const text = caption(titles[0].title);
        const topText = caption(titles[0].innerText);
        const match = text.length <= 150 && headingPattern.exec(text);
        const tab = selected[0];
        if (!match || text !== caption(tab.title) || (topText && topText !== text)) return 'conflict';
        const chosen = clean(tab.innerText);
        const numberFields = [...tab.querySelectorAll(':scope > .openedItemNumber.dots')].filter(visible);
        if (numberFields.length) {
            const captionFields = [...tab.querySelectorAll(':scope > .openedItemTitle.dots')].filter(visible);
            if (captionFields.length !== 1 || numberFields.length !== 1 ||
                caption(captionFields[0].innerText) !== text || clean(numberFields[0].innerText) !== match[1] ||
                chosen !== clean(captionFields[0].innerText) + ' ' + match[1]) return 'conflict';
        } else if (text !== caption(chosen)) return 'conflict';
        return {number:match[1], date:match[2], semantic:true, tab_id:tab.id, tab_title:tab.title};
    };
    const ignored = fieldSelector + ',.grid,.gridBody,.gridFoot,script,style,noscript';
    const headings = [];
    let scanned = 0;
    for (const el of document.querySelectorAll('h1,h2,h3,[role="heading"],div,span,a')) {
        if (++scanned > 12000 || headings.length >= 80) break;
        if (!visible(el) || el.closest(ignored) || el.querySelector(ignored)) continue;
        const text = (el.textContent || '').replace(/\s+/g,' ').trim();
        if (text.length > 150) continue;
        const match = headingPattern.exec(text);
        if (!match) continue;
        headings.push({number:match[1],date:match[2],
            semantic:!!el.closest('h1,h2,h3,[role="heading"]'),
            font_size:Math.min(200,parseFloat(getComputedStyle(el).fontSize) || 0)});
    }
    const tab_counts = {works:[],customer_materials:[],sto_materials:[]};
    const candidateScopes = ['_container', '_Страницы_div', '_Страницы']
        .map(suffix => document.getElementById(prefix + suffix)).filter(visible);
    const scopes = candidateScopes.filter(scope => !candidateScopes.some(
        other => other !== scope && other.contains(scope)
    ));
    if (scopes.length) {
        const labels = {works:'Автоработы',customer_materials:'Материалы заказчика',sto_materials:'Материалы СТО'};
        const found = {works:new Set(),customer_materials:new Set(),sto_materials:new Set()};
        const captionText = el => {
            // A tab wrapper may contain a hidden radio/input alongside its label.
            // Omit the field subtree, rather than discarding the entire wrapper.
            const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
                acceptNode(node) {
                    const parent = node.parentElement;
                    return parent && visible(parent) && !parent.closest(ignored)
                        ? NodeFilter.FILTER_ACCEPT : NodeFilter.FILTER_REJECT;
                }
            });
            let text = '', node;
            while ((node = walker.nextNode()) && text.length <= 100) text += ' ' + node.textContent;
            return text.length > 100 || node ? null : text.replace(/\s+/g, ' ').trim();
        };
        const acceptCaption = text => {
            if (typeof text !== 'string' || text.length > 100) return;
            text = text.replace(/\s+/g, ' ').trim();
            for (const [kind,label] of Object.entries(labels)) {
                const match = new RegExp('^' + label + '\\s*\\(\\s*(\\d{1,6})\\s*\\)$','i').exec(text);
                if (match) found[kind].add(Number(match[1]));
            }
        };
        scanned = 0;
        let capped = false;
        for (const scope of scopes) {
            for (const el of scope.querySelectorAll('*')) {
                if (!visible(el)) continue;
                const nativeButton = el.tagName === 'INPUT' && ['button', 'submit'].includes(el.type)
                    && !el.matches('[role="textbox"],[contenteditable]:not([contenteditable="false"])')
                    && !/^(username|current-password|new-password|one-time-code)$/i.test(el.autocomplete || '')
                    && !Object.values(names).some(suffix => el.id === prefix + '_' + suffix + '_i0');
                const blockedParent = el.parentElement && el.parentElement.closest(ignored);
                if (el.closest(ignored) && !(nativeButton && !blockedParent)) continue;
                if (++scanned > 6000) { capped = true; break; }
                // Native button values are captions, never text/password/radio
                // field values. All exported matches still use the exact labels.
                if (nativeButton) acceptCaption(el.value);
                else acceptCaption(captionText(el));
                acceptCaption(el.getAttribute('aria-label'));
                acceptCaption(el.getAttribute('title'));
            }
            if (capped) break;
        }
        if (!capped) for (const kind of Object.keys(found)) tab_counts[kind] = [...found[kind]];
    }
    return {form_prefix:prefix,general,headings,tab_counts,native_heading:activeHeading()};
}"""


class DocumentReadBlocked(Exception):
    """A section cannot safely be associated with the current observed document."""

    bot_message = "Проверьте, что открыта одна форма заказ-наряда и ввод в таблице завершён."


class DocumentHeadingUnavailable(DocumentReadBlocked):
    bot_message = "Не удалось однозначно прочитать номер и дату заказа в заголовке."


class DocumentChanged(DocumentReadBlocked):
    bot_message = "Заказ-наряд изменился во время чтения. Откройте исходный документ и повторите сверку."


class SectionLoading(DocumentReadBlocked):
    """The requested section of the same document is still rendering."""

    bot_message = "Вкладка не успела загрузиться. Дождитесь появления данных и повторите сверку."


def _identity(raw: object, *, history=False) -> dict:
    if not isinstance(raw, dict) or raw.get("error"):
        raise DocumentReadBlocked("Откройте один заказ-наряд и нужную вкладку, затем введите s.")
    prefix = raw.get("form_prefix")
    if not isinstance(prefix, str) or not re.fullmatch(r"form[0-9]+", prefix):
        raise DocumentReadBlocked("Не удалось определить активную форму заказ-наряда.")
    candidates = []
    headings = raw.get("headings", [])
    if not isinstance(headings, list):
        headings = []
    native = raw.get("native_heading") if history else None
    if native is not None and not isinstance(native, dict):
        raise DocumentHeadingUnavailable("Активная карточка и выбранная вкладка заказ-наряда не согласованы.")
    headings = headings[:80]
    if native is not None:
        headings = [*headings, native]
    native_key = None
    for item in headings:
        if not isinstance(item, dict):
            continue
        number, date = item.get("number"), item.get("date")
        if not isinstance(number, str) or not re.fullmatch(r"[0-9A-Za-zА-Яа-яЁё/-]{1,40}", number):
            continue
        if not isinstance(date, str):
            continue
        try:
            datetime.strptime(date, "%d.%m.%Y %H:%M:%S" if " " in date else "%d.%m.%Y")
        except ValueError:
            continue
        date = re.sub(r" ([0-9]):(?=[0-9]{2}:[0-9]{2}\Z)", r" 0\1:", date)
        size = item.get("font_size", 0)
        size = float(size) if type(size) in (float, int) and 0 <= size <= 200 else 0
        candidates.append((number, date, item.get("semantic") is True, size))
        if item is native:
            native_key = (number, date)
    semantic = [item for item in candidates if item[2]]
    if native is not None:
        if native_key is None or any(item[:2] != native_key for item in semantic):
            raise DocumentHeadingUnavailable("Номер или дата в заголовках активной карточки различаются.")
        return {"number": native_key[0], "date": native_key[1], "form_prefix": prefix,
                "identity_method": "native_active_heading", "identity_verified": True}
    pool = semantic or [item for item in candidates if item[3] == max((c[3] for c in candidates), default=0)]
    choices = {(item[0], item[1]) for item in pool}
    if len(choices) != 1:
        raise DocumentHeadingUnavailable("Не удалось однозначно прочитать номер и дату заголовка. Оставьте один документ открытым и повторите s.")
    number, date = choices.pop()
    return {"number": number, "date": date, "form_prefix": prefix,
            "identity_method": "semantic_heading" if semantic else "largest_visible_caption",
            "identity_verified": bool(semantic)}


def _key(identity: dict) -> tuple:
    return identity["number"], identity["date"], identity["form_prefix"]


def _counts(raw: object) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    result = {}
    for key in ("works", "customer_materials", "sto_materials"):
        values = raw.get(key, [])
        values = {value for value in values if type(value) is int and 0 <= value <= 999999} if isinstance(values, list) else set()
        result[key] = next(iter(values)) if len(values) == 1 else None
    return result


class DocumentReadSession:
    def __init__(self, initial_metadata=None, *, history=False, material_sections=("materials",)):
        self.history = history
        self.section_names = ("general", "works", *material_sections) if history else SECTIONS
        self.required_fields = frozenset({"vehicle"}) if history else REQUIRED_FIELDS
        self.reset()
        if initial_metadata is not None:
            self._document = _identity(initial_metadata, history=history)

    def reset(self) -> None:
        self._document = None
        self._sections = {}
        self._path = None
        self._created_at = None

    @property
    def captured_sections(self) -> tuple[str, ...]:
        return tuple(name for name in self.section_names if name in self._sections)

    @property
    def status(self) -> dict:
        return self._status(self._sections)

    def _status(self, sections: dict) -> dict:
        return {"captured_sections": [name for name in self.section_names if name in sections],
                "missing_sections": [name for name in self.section_names if name not in sections],
                "sections_complete": all(name in sections for name in self.section_names),
                "row_counts_verified": all(name in sections and sections[name]["counter"]["matched"] is True
                                           for name in self.section_names[1:]), "complete": False}

    def save_current(self, page, directory: Path, validate_page, allowed_url, *, expected_section=None) -> Path:
        validate_page(page)
        captured, identity = {}, None
        for frame_number, frame in enumerate(page.frames):
            if not allowed_url(frame.url):
                continue
            before = frame.evaluate(DOCUMENT_READ_SCRIPT)
            # Same-origin blank/support frames are not document forms.
            if isinstance(before, dict) and before.get("error") == "form":
                continue
            current = _identity(before, history=self.history)
            if identity is not None:
                raise DocumentReadBlocked("Открыто несколько форм документа. Оставьте одну и повторите s.")
            identity = current
            if self._document is not None and _key(current) != _key(self._document):
                raise DocumentChanged("Открыт другой заказ-наряд. Начните новый сбор командой n; прежний файл сохранён.")
            raw_grid = frame.evaluate(GRID_READ_SCRIPT, True) if self.history else frame.evaluate(GRID_READ_SCRIPT)
            if expected_section and isinstance(raw_grid, dict) and raw_grid.get("error") in ("layout", "cell_count"):
                raise SectionLoading("Разметка вкладки ещё не готова.")
            if not isinstance(raw_grid, dict) or raw_grid.get("error"):
                raise DocumentReadBlocked("Таблица изменяется или открыто редактирование. Отмените ввод и повторите s.")
            tables = raw_grid.get("tables")
            if not isinstance(tables, list) or len(tables) > 1:
                raise DocumentReadBlocked("Не удалось однозначно определить текущую вкладку.")
            after = frame.evaluate(DOCUMENT_READ_SCRIPT)
            after_identity = _identity(after, history=self.history)
            if _key(after_identity) != _key(current):
                raise DocumentChanged("Заказ-наряд изменился во время чтения. Повторите s.")
            current["identity_verified"] = current["identity_verified"] and after_identity["identity_verified"]
            if not after_identity["identity_verified"]:
                current["identity_method"] = after_identity["identity_method"]
            counts = _counts(before.get("tab_counts"))
            if counts != _counts(after.get("tab_counts")):
                raise DocumentReadBlocked("Количество строк изменилось во время чтения. Повторите s.")
            no_badge = {key for key in counts if isinstance(before.get("tab_counts"), dict)
                        and isinstance(after.get("tab_counts"), dict) and before["tab_counts"].get(key) == []
                        and after["tab_counts"].get(key) == []}
            if tables:
                try:
                    table = _sanitize_table(tables[0], frame_number, history=self.history)
                except ReadBlocked as error:
                    raise DocumentReadBlocked(str(error)) from None
                if not table["technical_root"].startswith(current["form_prefix"] + "_"):
                    raise DocumentReadBlocked("Таблица относится к другой форме. Повторите чтение.")
                section = table["kind"]
                if section == "materials_observed":
                    section = "sto_materials" if expected_section == "sto_materials" and self.history else "materials"
                elif section == "customer_materials" and expected_section == "sto_on_customer_grid" and self.history:
                    section = "sto_on_customer_grid"
                if expected_section and section != expected_section:
                    raise SectionLoading("Ожидаемая вкладка ещё не появилась.")
                source = COUNT_SOURCES[section]
                expected, read = counts[source], len(table["rows"])
                if table.get("empty_marker") and source in no_badge:
                    expected = 0
                if expected_section and expected is not None and read < expected and not table["truncated"]:
                    raise SectionLoading("В таблице ещё не появились все строки.")
                table["counter"] = {"source": source, "expected": expected, "read": read,
                                    "matched": None if expected is None else expected == read and not table["truncated"]}
                captured[section] = table
            else:
                fields = before.get("general", {})
                if expected_section and (expected_section != "general" or not isinstance(fields, dict)
                                         or not self.required_fields.issubset(fields)):
                    raise SectionLoading("Данные ожидаемой вкладки ещё не появились.")
                if not isinstance(fields, dict) or not self.required_fields.issubset(fields):
                    raise DocumentReadBlocked("Откройте вкладку «Общие данные» и повторите s.")
                if any(not isinstance(value, str) or len(value) > MAX_FIELD for key, value in fields.items() if key in FIELD_NAMES):
                    raise DocumentReadBlocked("Поле слишком длинное или недоступно. Проверьте общие данные.")
                clean = {key: fields[key] for key in FIELD_NAMES if key in fields}
                after_fields = after.get("general", {})
                if not isinstance(after_fields, dict) or not self.required_fields.issubset(after_fields) or any(after_fields.get(key) != value for key, value in clean.items()):
                    raise DocumentReadBlocked("Общие данные изменились во время чтения. Повторите s.")
                captured["general"] = {"fields": clean}
        validate_page(page)
        if identity is None or not captured:
            raise DocumentReadBlocked("Откройте заказ-наряд и вкладку «Общие данные», «Автоработы» или «Материалы заказчика».")
        merged = {**self._sections, **captured}
        for name in self.section_names[1:]:
            if name not in merged or name in captured:
                continue
            table = merged[name]
            source = COUNT_SOURCES[name]
            expected, previous = counts[source], table["counter"]["expected"]
            if table.get("empty_marker") and source in no_badge:
                expected = 0
            if expected is not None and previous is not None and expected != previous:
                label = {"works": "Автоработы", "customer_materials": "Материалы заказчика",
                         "sto_materials": "Материалы СТО"}[source]
                raise DocumentReadBlocked(f"Число строк изменилось. Откройте «{label}» и повторите s.")
            read = len(table["rows"])
            merged[name] = {**table, "counter": {"source": source, "expected": expected,
                "read": read, "matched": None if expected is None else expected == read and not table["truncated"]}}
        document = {**identity, "identity_verified": identity["identity_verified"] and
                    (self._document is None or self._document["identity_verified"])}
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        created_at = self._created_at or now
        report = {"schema": "zakaz.local-document.v1", "created_at": created_at, "updated_at": now,
                  "document": document, "sections": merged, "status": self._status(merged),
                  "complete": False, "read_only": True}
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        path = self._path or directory / f"one-c-document-{stamp}-{uuid4().hex[:8]}.json"
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                             prefix=".one-c-document-", suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(report, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        self._document, self._sections, self._path, self._created_at = document, merged, path, created_at
        return path
