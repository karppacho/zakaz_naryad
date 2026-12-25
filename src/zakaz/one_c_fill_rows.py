"""Fill tabular sections of a newly opened, unsaved 1C order."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from zakaz.article_match import literal_article_in_name, normalize_article
from zakaz.one_c_fill import FillMaterial, FillWork
from zakaz.one_c_save_rows import capture_grid
from zakaz.one_c_worker import _GRID_ROOTS, _TAB_LABELS, _TAB_PAGES, _TAB_TARGET, OneCReadError
from zakaz.onec_snapshot import _decimal, _item_key, _unit_key
from zakaz.work_match import AmbiguousWorkReference, work_lookup_queries, work_names_match

logger = logging.getLogger(__name__)

# Alpha accounts for this exact bulk-oil card as one piece per litre.
# This is not a general conversion between pieces and litres.
_ALPHA_PIECE_LITRE = _item_key("Масло моторное Sintec Platinum 7000 SAE 5W-30")


class _RowPending(Exception):
    """A public reason a field in the rehearsal was not filled."""


class AmbiguousMaterialReference(Exception):
    """Several native suggestions identify a candidate material."""


_BODY_ROWS = ":scope > .gridContent > .gridBody > .gridLine:not(.gridLineEmpty)"
_INDEX_CELL = ':scope > .gridBox[colindex="0"]'
_HEAD_CELLS = ":scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine > .gridBox[colindex]"
_LOOKUP_BACKDROP = '#mainSurface > div.surface:not([id]):not(.surfaceBlack)[tabindex="0"]'
_COLUMNS = {
    "работа": "name", "авторабота": "name", "наименование": "name", "номенклатура": "name",
    "артикул": "article", "ед. изм.": "unit", "ед.изм.": "unit", "единица измерения": "unit", "единица": "unit",
    "количество план": "planned", "количество факт": "actual", "количество": "quantity",
    "цена": "price", "сумма": "amount",
}


def _open_grid(form, material: bool):
    candidates = ("materials", "customer_materials") if material else ("works",)
    return _open_named_grid(form, candidates)


def _open_named_grid(form, candidates):
    targets = []
    try:
        for kind in candidates:
            form.check()
            handle = form.frame.evaluate_handle(_TAB_TARGET, {
                "prefix": form.prefix, "label": _TAB_LABELS[kind], "pageName": _TAB_PAGES[kind],
                "nativeOnly": True,
            })
            if handle.as_element() is not None:
                targets.append((handle, kind))
            else:
                handle.dispose()
        if len(targets) != 1:
            raise _RowPending("не определена вкладка")
        handle, kind = targets[0]
        form.check()
        handle.as_element().click(timeout=3500)
    finally:
        for handle, _ in targets:
            handle.dispose()
    name = _GRID_ROOTS[kind]
    root = form.frame.locator(f'[id="{form.prefix}_{name}"]:visible')
    if root.count() > 1:
        raise _RowPending("таблица не определена однозначно")
    root.wait_for(state="visible", timeout=4500)
    form.check()
    if root.count() != 1:
        raise _RowPending("таблица не определена однозначно")
    columns = {}
    headings = root.locator(_HEAD_CELLS).evaluate_all(r"""els => els.map(e =>
        [e.getAttribute('colindex'), e.innerText.replace(/\s+/g, ' ').trim()])""")
    for index, caption in headings:
        key = _COLUMNS.get(_item_key(caption))
        if key:
            if not index.isdecimal() or key in columns:
                raise _RowPending("столбцы таблицы не определены однозначно")
            columns[key] = index
    if "name" not in columns:
        raise _RowPending("нет столбца для позиции")
    return _Grid(form, kind, root, columns, headings)


class _Grid:
    def __init__(self, form, kind, root, columns, headings):
        self.form = form
        self.name = _GRID_ROOTS[kind]
        self.label = _TAB_LABELS[kind]
        self.root = root
        self.columns = columns
        self.headings = dict(headings)
        self.rows = root.locator(_BODY_ROWS)

    def snapshot(self):
        self.form.check()
        if self.root.count() != 1:
            raise OneCReadError("Во время заполнения изменилась вкладка заказ-наряда.")
        return self.rows.evaluate_all("""rows => rows.map(r => Object.fromEntries(
            Array.from(r.children).filter(c => c.matches('.gridBox[colindex]')).map(c =>
                [c.getAttribute('colindex'), (c.querySelector('.gridBoxText')?.innerText || '').trim()])))""")

    def require_row(self, before):
        rows = self.snapshot()
        if len(rows) != len(before) + 1 or rows[:-1] != before:
            raise OneCReadError("Строки новой формы изменились. Проверьте форму перед продолжением.")
        return rows[-1]

    def add(self):
        before = self.snapshot()
        add = self.form.frame.locator(f'[id="{self.form.prefix}_{self.name}Добавить"]:visible')
        if add.count() != 1 or _item_key(add.inner_text()) != "добавить":
            raise _RowPending("не найдена команда добавления строки")
        self.form.check()
        add.click(timeout=3500)
        self.rows.nth(len(before)).wait_for(state="visible", timeout=4000)
        self.require_row(before)
        return before

    def cell(self, before, key):
        self.require_row(before)
        if key not in self.columns:
            raise _RowPending("столбец недоступен")
        box = self.rows.nth(len(before)).locator(f':scope > .gridBox[colindex="{self.columns[key]}"]:visible')
        if box.count() != 1:
            raise _RowPending("ячейка недоступна")
        return box

    def editor(self, before, key):
        from playwright.sync_api import TimeoutError as BrowserTimeout

        box = self.cell(before, key)
        self.form.check()
        box.dblclick(timeout=3500)
        editor = self.root.locator(f'input[id^="{self.form.prefix}_{self.name}"][id$="_i0"]:visible')
        try:
            editor.wait_for(state="visible", timeout=2500)
        except BrowserTimeout:
            self.require_row(before)
            raise _RowPending("редактор ячейки недоступен") from None
        suffix = editor.get_attribute("id").removeprefix(self.form.prefix + "_").removesuffix("_i0")
        self.require_row(before)
        name_suffix = self.name + ("Работа" if self.name == _GRID_ROOTS["works"] else "Номенклатура")
        if key == "name" and suffix != name_suffix:
            raise _RowPending("не удалось подтвердить редактор позиции")
        if not box.evaluate("""(c, [id, nameColumn]) => {
            if (!c.parentElement.matches('.gridLine.select')) return false;
            if (c.classList.contains('select')) return true;
            // In edit mode 1C removes the cell highlight and puts the focused
            // editor in an overlay above the row. Its outer label aligns to the cell.
            const input = c.ownerDocument.getElementById(id);
            if (!input || input !== c.ownerDocument.activeElement ||
                input.closest('.gridContent') !== c.closest('.gridContent') ||
                c.parentElement.querySelector('.gridBox.select')) return false;
            if (nameColumn) return true; // independently verified catalogue editor ID
            const label = input.closest('label.field');
            if (!label) return false;
            const a = label.getBoundingClientRect(), b = c.getBoundingClientRect();
            return Math.abs(a.left-b.left) <= 5 && Math.abs(a.width-b.width) <= 8 &&
                a.top < b.bottom && a.bottom > b.top;
        }""", [self.form.prefix + "_" + suffix + "_i0", key == "name"]):
            raise OneCReadError("Не удалось подтвердить активную ячейку добавленной строки.")
        return suffix

    def retry_reference(self, before, expected, suffix, *, attempt):
        """Resume a missed lookup without selecting the row for deletion."""
        from playwright.sync_api import Error as BrowserError

        editor_id = f"{self.form.prefix}_{suffix}_i0"
        editor_selector = f'input[id="{editor_id}"]:visible'
        field = self.form.frame.locator(editor_selector)
        menu = self.form.frame.locator("#editDropDown:visible")
        backdrop = self.form.frame.locator(_LOOKUP_BACKDROP + ":visible")
        lookup_closed = reopened = cell_checked = False
        has_menu = backdrop_count = None
        flags = {}
        stage = "check"
        try:
            while True:
                if self.require_row(before) != expected:
                    raise OneCReadError("Добавленная строка изменилась перед повторным поиском.")
                has_menu, backdrop_count = menu.count() > 0, backdrop.count()
                box = self.cell(before, "name")
                cell_checked = True
                flags = box.evaluate("""(cell, [id, mayRestore, backdropSelector]) => {
                    const row = cell.parentElement, body = row.parentElement, content = body.parentElement;
                    const doc = cell.ownerDocument, active = doc.activeElement;
                    const selected = [...body.querySelectorAll(':scope > .gridLine.select')];
                    const rowSelected = selected.length === 1 && selected[0] === row;
                    const foreignRow = selected.some(other => other !== row);
                    const visible = node => node?.getClientRects().length &&
                        getComputedStyle(node).visibility === 'visible';
                    const editors = [...content.querySelectorAll('input[id$="_i0"]')].filter(visible);
                    const references = [...doc.querySelectorAll('input#' + CSS.escape(id))].filter(visible);
                    const foreignReference = references.some(input => !editors.includes(input));
                    const input = editors.length === 1 ? editors[0] : null;
                    const editorRow = input?.closest('.gridLine'), editorCell = input?.closest('.gridBox');
                    const editorBound = input?.id === id && rowSelected && !foreignReference &&
                        (!editorRow || editorRow === row) && (!editorCell || editorCell === cell) &&
                        [...row.querySelectorAll(':scope > .gridBox.select')].every(selected => selected === cell);
                    const editorFocused = input === active;
                    const safeFocus = [doc.body, body, content, row, cell].includes(active);
                    const canReopen = safeFocus && !foreignRow && !foreignReference && (!editors.length || editorBound);
                    const rect = cell.getBoundingClientRect();
                    const hit = doc.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                    let cellHit = 'none';
                    if (hit) {
                        const ownEditorHit = editorBound && (input === hit || input.closest('label.field')?.contains(hit));
                        cellHit = ownEditorHit ? 'own_editor' : cell.contains(hit) ? 'cell' : 'other';
                    }
                    // The mounted editor can block a click on its own cell. Restore
                    // focus in the same DOM turn that checks row and control ownership.
                    const restoreAttempted = mayRestore && canReopen && !editorFocused && cellHit === 'own_editor' &&
                        !visible(doc.getElementById('editDropDown')) &&
                        ![...doc.querySelectorAll(backdropSelector)].some(visible);
                    if (restoreAttempted) input.focus({preventScroll: true});
                    return {rowSelected, foreignRow, editorPresent: !!editors.length, editorBound, editorFocused,
                            safeFocus, canReopen, cellHit, restoreAttempted};
                }""", [editor_id, not (has_menu or backdrop_count or reopened), _LOOKUP_BACKDROP], timeout=500)
                if flags["restoreAttempted"]:
                    stage = "focus_editor"
                    reopened = True
                    continue
                own_editor = flags["editorBound"] and flags["editorFocused"] and field.count() == 1
                if has_menu or backdrop_count:
                    active_editor = self.root.locator(editor_selector + ":focus")
                    if not own_editor or active_editor.count() != 1 or backdrop_count > 1 or lookup_closed or reopened:
                        raise OneCReadError("Окно выбора открыто вне проверенного редактора добавленной строки.")
                    stage = "close_lookup"
                    self.form._leave_reference_editor(active_editor)
                    lookup_closed = True
                    continue
                if own_editor:
                    return
                if not flags["canReopen"] or reopened:
                    raise OneCReadError("Активное поле или строка изменились перед повторным поиском.")
                # Reopen the catalogue cell itself, not the row-number column.
                stage = "open_cell"
                if self.editor(before, "name") != suffix:
                    raise OneCReadError("Редактор добавленной строки изменился перед повторным поиском.")
                reopened = True
        except (BrowserError, OneCReadError, _RowPending) as exc:
            logger.info("1C lookup retry stopped (attempt=%d, cell=%s, menu=%s, backdrops=%s, "
                        "row_selected=%s, foreign_row=%s, editor=%s, editor_bound=%s, editor_focused=%s, safe_focus=%s, "
                        "stage=%s, cell_hit=%s)",
                        attempt, cell_checked, has_menu, backdrop_count, flags.get("rowSelected"),
                        flags.get("foreignRow"), flags.get("editorPresent"), flags.get("editorBound"),
                        flags.get("editorFocused"), flags.get("safeFocus"), stage, flags.get("cellHit"))
            if isinstance(exc, _RowPending):
                raise OneCReadError("Не удалось подтвердить ячейку добавленной строки для повторного поиска.") from exc
            raise

    def focus_row(self, before, *, commit=False):
        """Close the editor, requiring grid keyboard focus only for cancellation."""
        from playwright.sync_api import TimeoutError as BrowserTimeout

        self.require_row(before)
        row = self.rows.nth(len(before))
        index_cell = row.locator(_INDEX_CELL + ":visible")
        menu = self.form.frame.locator("#editDropDown:visible")
        backdrop = self.form.frame.locator(_LOOKUP_BACKDROP + ":visible")
        editor_selector = f'input[id^="{self.form.prefix}_{self.name}"][id$="_i0"]'
        editors = self.root.locator(editor_selector + ":visible")
        reference = "Работа" if self.name == _GRID_ROOTS["works"] else "Номенклатура"
        reference_selector = f'label.field input[id="{self.form.prefix}_{self.name}{reference}_i0"]'
        active_editor = f'[id="{self.form.prefix}_{self.name}"] > .gridContent > {reference_selector}:focus:visible'
        # A delayed catalogue response can reopen the lookup after the field
        # adapter has returned. Only the focused editor on our added row owns it.
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            self.require_row(before)
            if not commit and index_cell.count() != 1:
                self.form.page.wait_for_timeout(75)
                continue
            has_menu = menu.count() > 0
            backdrop_count = backdrop.count()
            if has_menu or backdrop_count:
                if commit and has_menu:
                    try:
                        menu.wait_for(state="hidden", timeout=350)
                    except BrowserTimeout:
                        pass
                    else:
                        continue
                owns_lookup = row.evaluate("""(row, referenceSelector) => {
                    const editor=row.ownerDocument.activeElement, body=row.parentElement;
                    return row.matches('.gridLine.select') && editor.matches(referenceSelector) &&
                        body.querySelectorAll(':scope > .gridLine.select').length === 1 &&
                        editor.closest('.gridContent') === body.parentElement;
                }""", reference_selector)
                if not owns_lookup or backdrop_count > 1:
                    raise OneCReadError("Окно выбора открыто вне редактора добавленной строки.")
                if commit or not has_menu:
                    # The list can hide before its click-away surface is removed.
                    # Escape would roll back the selection or reach the order form.
                    field = self.form.frame.locator(active_editor)
                    if field.count() != 1:
                        raise OneCReadError("Окно выбора открыто вне редактора добавленной строки.")
                    self.form._leave_reference_editor(field)
                    continue
                # If the menu goes away by itself the locator becomes empty;
                # Escape must never hit the underlying unsaved form.
                owner = self.form.frame.locator("html:has(#editDropDown:visible)").locator(active_editor)
                try:
                    owner.press("Escape", timeout=350)
                    menu.wait_for(state="hidden", timeout=650)
                except BrowserTimeout:
                    continue
            self.form.check()
            if commit:
                # When the editor is gone, the cell contents are checked by the
                # caller. 1C may keep focus on a cell instead of the grid body.
                if not editors.count():
                    return index_cell
                if not row.evaluate("""row => row.matches('.gridLine.select')
                    && row.parentElement.querySelectorAll(':scope > .gridLine.select').length === 1"""):
                    raise OneCReadError("Во время редактирования изменилась выбранная строка.")
                if not row.evaluate("""(row, editorSelector) => {
                    const doc = row.ownerDocument, active = doc.activeElement, body = row.parentElement;
                    return active === doc.body || active === body || active === body.parentElement ||
                        row.contains(active) ||
                        (active.matches(editorSelector) && active.closest('.gridContent') === body.parentElement);
                }""", editor_selector):
                    raise OneCReadError("Фокус находится вне добавленной строки.")
            if index_cell.count() != 1:
                self.form.page.wait_for_timeout(75)
                continue
            if not commit and self.row_focused(index_cell):
                return index_cell
            try:
                index_cell.click(timeout=max(1, min(3500, int((deadline - time.monotonic()) * 1000))))
            except BrowserTimeout:
                continue
            self.require_row(before)
            if not commit and self.row_focused(index_cell, restore_if_blurred=True):
                return index_cell
        self._log_focus_failure(row, editor_selector, commit)
        raise OneCReadError(f"Не удалось вернуть фокус на строку {len(before) + 1} вкладки «{self.label}».")

    @staticmethod
    def _log_focus_failure(row, editor_selector, commit):
        from playwright.sync_api import Error as BrowserError

        try:
            flags = row.evaluate("""(row, [indexSelector, backdropSelector, editorSelector]) => {
                const doc = row.ownerDocument, body = row.parentElement;
                const visible = node => node && node.getClientRects().length > 0
                    && getComputedStyle(node).visibility === 'visible';
                const cells = [...row.querySelectorAll(indexSelector)].filter(visible);
                const cell = cells.length === 1 ? cells[0] : null;
                const rect = cell?.getBoundingClientRect();
                const hit = rect && doc.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                return [
                    !!visible(doc.getElementById('editDropDown')),
                    [...doc.querySelectorAll(backdropSelector)].some(visible),
                    [...body.parentElement.querySelectorAll(editorSelector)].some(visible),
                    doc.activeElement.matches(editorSelector) && body.parentElement.contains(doc.activeElement),
                    row.matches('.gridLine.select') && body.querySelectorAll(':scope > .gridLine.select').length === 1,
                    !!cell,
                    hit ? !cell.contains(hit) : null,
                ];
            }""", [_INDEX_CELL, _LOOKUP_BACKDROP, editor_selector], timeout=400)
        except BrowserError:
            logger.info("1C row focus timeout (commit=%s, diagnostics unavailable)", commit)
            return
        logger.info("1C row focus timeout (commit=%s, menu=%s, backdrop=%s, editor=%s, editor_focused=%s, "
                    "row_selected=%s, index_cell=%s, center_intercepted=%s)", commit, *flags)

    @staticmethod
    def row_focused(index_cell, *, restore_if_blurred=False):
        return index_cell.evaluate("""(c, restore)=>{
            const doc=c.ownerDocument, body=c.closest('.gridBody');
            if (!c.parentElement.matches('.gridLine.select') ||
                body.querySelectorAll(':scope > .gridLine.select').length !== 1) return false;
            // Removing the cell editor can leave focus on the document although
            // 1C has selected the row. Do not take focus from another control.
            if (restore && doc.activeElement === doc.body) {
                const menu = doc.getElementById('editDropDown');
                const bounds = menu?.getBoundingClientRect();
                const menuVisible = bounds?.width > 0 && bounds.height > 0 && getComputedStyle(menu).visibility === 'visible';
                const editorMounted = [...body.parentElement.querySelectorAll(':scope > label.field input, :scope > input')]
                    .some(input => input.getClientRects().length);
                if (!menuVisible && !editorMounted) body.focus();
            }
            return body === doc.activeElement;
        }""", restore_if_blurred)

    def discard(self, before, *, expected=None):
        index_cell = self.focus_row(before)
        body = self.root.locator(":scope > .gridContent > .gridBody:visible")
        self.form.check()
        if expected is not None and self.require_row(before) != expected:
            raise OneCReadError("Добавленная строка изменилась перед удалением.")
        if not self.row_focused(index_cell):
            raise OneCReadError("Не удалось подтвердить выбор добавленной строки для отмены.")
        body.press("Delete", timeout=2500)
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if self.snapshot() == before:
                return
            self.form.page.wait_for_timeout(100)
        raise OneCReadError("1С не подтвердила отмену добавленной строки.")

    def select(self, before, line):
        """Return the snapshot of the newly committed catalogue row, if confirmed."""
        is_material = isinstance(line, FillMaterial)
        article = (line.catalog_article or line.article) if is_material else None
        queries = work_lookup_queries(line.name, line.part_codes) if isinstance(line, FillWork) else [article or line.name]
        if article and normalize_article(article) != article:
            queries.append(normalize_article(article))
        if is_material and line.catalog_article and line.name not in queries:
            queries.append(line.name)
        if not queries:
            return None
        expected = self.require_row(before)
        suffix = self.editor(before, "name")
        for attempt, query in enumerate(queries):
            if attempt:
                self.retry_reference(before, expected, suffix, attempt=attempt + 1)
            started = time.perf_counter() if is_material else None
            selected = None
            try:
                selected = self.form.select_reference(suffix, query, lambda s: _matching_presentation(line, s))
            except AmbiguousWorkReference:
                raise _RowPending("найдено несколько позиций автоработы, требуется уточнение") from None
            except AmbiguousMaterialReference:
                raise _RowPending("найдено несколько позиций материала, требуется уточнение") from None
            finally:
                if started is not None:
                    logger.info("1C material lookup timing (row=%d, query_ordinal=%d, elapsed_ms=%.0f, matched=%s)",
                                line.index + 1, attempt + 1, (time.perf_counter() - started) * 1000, bool(selected))
            if selected:
                self.focus_row(before, commit=True)
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline:
                    row = self.require_row(before)
                    name = row.get(self.columns["name"], "")
                    if name:
                        if _item_key(name) != _item_key(selected):
                            return None
                        live_article = row.get(self.columns.get("article"))
                        return row if _matching_selected_row(line, name, live_article) else None
                    self.form.page.wait_for_timeout(100)
                return None
        return None

    def number(self, before, key, value):
        def matches():
            shown = self.require_row(before).get(self.columns.get(key))
            return _decimal(shown, key, []) == value

        if matches():
            return True
        if key not in self.columns:
            return False
        suffix = self.editor(before, key)
        if not self.form.number(suffix, value):
            return False
        self.focus_row(before, commit=True)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            if matches():
                return True
            self.form.page.wait_for_timeout(100)
        return False


def _open_general(form):
    form.check()
    general = form.frame.locator(f'[id="thpage_{form.prefix}_ОбщиеДанные"]:visible')
    if general.count() != 1:
        raise OneCReadError("Не удалось вернуться к общим данным заказ-наряда.")
    general.click(timeout=3500)
    form.check()


def _maintenance_snapshot(grid):
    last, since = None, 0
    until = time.monotonic() + 2
    while time.monotonic() < until:
        body = grid.root.locator(":scope > .gridContent > .gridBody")
        if (body.count() != 1
                or not body.evaluate("e => e.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})")
                or grid.root.locator(".scrollV:visible .scrollArrow:not(.disabled):visible").count()):
            raise _RowPending("не удалось прочитать таблицу полностью")
        rows = grid.snapshot()
        if rows != last:
            last, since = rows, time.monotonic()
        elif time.monotonic() - since >= 0.25:
            if any(row.get("0") != str(index) for index, row in enumerate(rows, 1)):
                raise _RowPending("не удалось подтвердить строки таблицы")
            return rows
        grid.form.page.wait_for_timeout(75)
    raise _RowPending("строки таблицы меняются")


def remove_automatic_maintenance_rows(form, select_marks: Callable[[], bool], pending: list[str]) -> bool:
    """Choose the marks, then remove only recognized rows added to previously empty grids."""
    from playwright.sync_api import TimeoutError as BrowserTimeout

    sections = (
        ("Автоработы", ("works",), lambda name: name == "работы по то"),
        ("Материалы СТО", ("sto_materials", "sto_on_customer_grid"), lambda name: name.startswith("масло моторное ")),
    )
    empty_grids = {}
    for label, kinds, _ in sections:
        try:
            grid = _open_named_grid(form, kinds)
            if _maintenance_snapshot(grid):
                pending.append(f"{label} — до выбора ТО в таблице уже были строки, проверьте их")
            else:
                empty_grids[label] = grid.name
        except (_RowPending, BrowserTimeout):
            pending.append(f"{label} — не удалось подтвердить исходную пустую таблицу перед выбором ТО")
    _open_general(form)
    if not select_marks():
        _open_general(form)
        return False

    try:
        for label, kinds, matches_name in sections:
            if label not in empty_grids:
                continue
            try:
                grid = _open_named_grid(form, kinds)
                rows = _maintenance_snapshot(grid)
                if grid.name != empty_grids[label]:
                    raise _RowPending("после выбора ТО изменилась таблица")
                if not rows:
                    continue
                if len(rows) != 1 or not matches_name(_item_key(rows[0].get(grid.columns["name"], ""))):
                    raise _RowPending("после выбора ТО появились неподтверждённые строки")
            except (_RowPending, BrowserTimeout) as error:
                reason = str(error) if isinstance(error, _RowPending) else "таблица не открылась"
                pending.append(f"{label} — {reason}, проверьте строки ТО")
                continue
            grid.discard([], expected=rows[0])
    finally:
        _open_general(form)
    return True


def _matching_presentation(line: FillWork | FillMaterial, presentation: str) -> bool:
    if isinstance(line, FillWork):
        if line.exact_name:
            return _item_key(presentation) == _item_key(line.name)
        return work_names_match(line.name, presentation, line.part_codes)
    if line.catalog_article or not line.article:
        return bool(line.name) and _item_key(presentation) == _item_key(line.name)
    return literal_article_in_name(presentation, line.article) is not None


def _matching_selected_row(line, name, live_article):
    if isinstance(line, FillMaterial) and live_article:
        if line.catalog_article and not _matching_presentation(line, name):
            return False
        expected = line.catalog_article or line.article
        if expected:
            actual = normalize_article(live_article)
            if (line.allow_source_article and line.catalog_article and line.article
                    and actual == normalize_article(line.article)):
                return True
            return actual == normalize_article(expected)
    return _matching_presentation(line, name)


def _numeric_fields(line, columns):
    quantities = [("planned", "количество план"), ("actual", "количество факт")]
    if "planned" not in columns and "actual" not in columns and "quantity" in columns:
        quantities = [("quantity", "количество")]
    fields = [(key, name, line.quantity) for key, name in quantities]
    if isinstance(line, FillWork):
        fields.append(("price", "цена", line.price))
    return fields


@dataclass(frozen=True)
class _AddedRow:
    line: FillWork | FillMaterial
    offset: int
    number: str
    name: str
    article: str
    piece_litre: bool = False
    confirmed_unit: str | None = None

    @classmethod
    def from_grid(cls, plan, line, offset, row, columns):
        name = _item_key(row[columns["name"]])
        article = row.get(columns.get("article")) or ""
        piece_litre = (
            isinstance(line, FillMaterial) and getattr(plan, "target_base", None) == "Alpha"
            and not getattr(plan, "supplier_pdf", False) and _unit_key(line.unit) == "л"
            and not (line.article or line.catalog_article or line.one_c_ref or article.strip())
            and name == _item_key(line.name) == _ALPHA_PIECE_LITRE
        )
        return cls(line, offset, row.get("0", ""), name, normalize_article(article), piece_litre)

    def accepts_unit(self, unit):
        if self.confirmed_unit is not None:
            return unit == self.confirmed_unit
        return unit == _unit_key(self.line.unit) or (self.piece_litre and unit == "шт")

    @property
    def label(self):
        noun = "Работа" if isinstance(self.line, FillWork) else "Материал"
        return f"{noun} {self.line.index + 1}"

    def matches_identity(self, row, columns, *, exact_article=False):
        if (not self.number or row.get("0") != self.number
                or _item_key(row.get(columns["name"], "")) != self.name):
            return False
        if isinstance(self.line, FillMaterial):
            raw_article = row.get(columns.get("article")) or ""
            if self.piece_litre and raw_article.strip():
                return False
            article = normalize_article(raw_article)
            if (self.article or exact_article) and self.article != article:
                return False
            if not _matching_selected_row(self.line, row.get(columns["name"], ""), article):
                return False
        return True

    def matches(self, row, columns):
        if not self.matches_identity(row, columns):
            return False
        if isinstance(self.line, FillMaterial):
            return self.accepts_unit(_unit_key(row.get(columns.get("unit"))))
        return True


def _read_material_unit(grid, before, added, selected, planned_unit):
    column = grid.columns.get("unit")
    can_wait = column is not None and planned_unit == "л"
    needs_settle = can_wait and (added.piece_litre or _unit_key(selected.get(column)) != planned_unit)
    deadline = time.monotonic() + 1
    since = None
    stable_unit = None
    while True:
        row = grid.require_row(before)
        if not added.matches_identity(row, grid.columns, exact_article=needs_settle):
            raise OneCReadError("Выбранная строка изменилась во время проверки единицы измерения.")
        observed_unit = _unit_key(row.get(column))
        now = time.monotonic()
        if added.accepts_unit(observed_unit):
            if not needs_settle:
                return row, observed_unit, True
            if since is None or stable_unit != observed_unit:
                since, stable_unit = now, observed_unit
            if now - since >= 0.25 and now <= deadline:
                return row, observed_unit, True
        else:
            since = None
        if not can_wait or now >= deadline:
            return row, observed_unit, False
        # A committed name can precede the unit in the grid. Only reread; do
        # not change the unit or open another catalogue picker to find litres.
        needs_settle = True
        grid.form.page.wait_for_timeout(75)


def _fill_line(grid, line, label, pending, *, plan=None):
    from playwright.sync_api import Error as BrowserError

    def row_error(stage, exc):
        detail = str(exc) if isinstance(exc, OneCReadError) else "1С прервала операцию."
        return OneCReadError(f"{label} «{line.name}» — {stage}. {detail}")

    def discard(reason, *, expected=None):
        try:
            row = grid.require_row(before) if expected is None else expected
            grid.discard(before, expected=row)
        except (OneCReadError, BrowserError) as exc:
            raise row_error(f"{reason}, отмена добавленной строки не подтверждена", exc) from exc

    included = isinstance(line, FillWork) and line.price == line.amount == 0
    if included and not {"price", "amount"}.issubset(grid.columns):
        pending.append(f"{label} — не видны цена и сумма для проверки работы без доплаты")
        return None
    before = grid.add()
    try:
        selected = grid.select(before, line)
    except _RowPending as exc:
        discard(str(exc))
        raise
    except (OneCReadError, BrowserError) as exc:
        raise row_error("выбор позиции", exc) from exc
    if selected is None:
        discard("позиция справочника не подтверждена")
        pending.append(f"{label} — позиция справочника не подтверждена")
        return
    row = selected if isinstance(line, FillMaterial) else grid.require_row(before)
    added = _AddedRow.from_grid(plan, line, len(before), row, grid.columns)
    if isinstance(line, FillMaterial):
        planned_unit = _unit_key(line.unit)
        try:
            row, observed_unit, confirmed = _read_material_unit(grid, before, added, selected, planned_unit)
        except (OneCReadError, BrowserError) as exc:
            raise row_error("проверка единицы измерения", exc) from exc
        if not confirmed:
            logger.info("1C material unit rejected (line=%d, expected=%s, observed=%s)", line.index + 1,
                        planned_unit if planned_unit in {"л", "шт"} else "other",
                        observed_unit if observed_unit in {"л", "шт", None} else "other")
            discard("единица измерения не подтверждена", expected=row)
            detail = f"ожидалось «{planned_unit or 'не задана'}», в 1С «{observed_unit or 'не указана'}»"
            if observed_unit == planned_unit:
                detail += " — не подтверждено повторным чтением"
            pending.append(f"{label} — единица измерения не подтверждена: «{line.name}» ({detail})")
            return
        if added.piece_litre:
            # The frozen plan stays in litres. From now on require the exact unit we just read.
            added = replace(added, confirmed_unit=observed_unit)
    for key, title, value in _numeric_fields(line, grid.columns):
        if key not in grid.columns:
            continue
        try:
            verified = grid.number(before, key, value)
        except _RowPending:
            verified = False
        except (OneCReadError, BrowserError) as exc:
            raise row_error(f"ввод поля «{title}»", exc) from exc
        if not verified:
            row = grid.require_row(before)
            if not added.matches(row, grid.columns):
                raise OneCReadError(f"{label} «{line.name}» — при вводе поля «{title}» изменилась строка.")
            discard(f"поле «{title}» не подтверждено", expected=row)
            pending.append(f"{label} — поле «{title}» не подтверждено, добавленная строка убрана")
            return None
    if included:
        # Selecting a catalogue card can populate a tariff and recalculate it
        # again on blur. Accept the free row only after both amounts are zero.
        deadline = time.monotonic() + 1
        while True:
            row = grid.require_row(before)
            if not added.matches(row, grid.columns):
                raise OneCReadError("Добавленная авторабота изменилась во время проверки стоимости.")
            if all(_decimal(row.get(grid.columns[key]), key, []) == 0 for key in ("price", "amount")):
                break
            if time.monotonic() >= deadline:
                discard("нулевая стоимость не подтверждена", expected=row)
                pending.append(f"{label} — нулевая стоимость не подтверждена, добавленная строка убрана")
                return None
            grid.form.page.wait_for_timeout(75)
    return added


def _verify_section(grid, lines, added, filled, pending, *, materials):
    # The 1C client can briefly show an empty or stale grid while switching tabs.
    expected_rows = max((item.offset + 1 for item in added), default=0)
    last, since = None, 0
    until = time.monotonic() + 2
    while True:
        rows = grid.snapshot()
        now = time.monotonic()
        if rows != last:
            last, since = rows, now
        if now - since >= 0.25 and (len(rows) >= expected_rows or now >= until):
            break
        if now >= until:
            section = "Материалы заказчика" if materials else "Автоработы"
            pending.append(f"{section} — строки продолжают меняться, повторное чтение не подтверждено")
            return
        grid.form.page.wait_for_timeout(75)
    matched = set()
    amounts = []
    for item in added:
        if item.offset >= len(rows) or not item.matches(rows[item.offset], grid.columns):
            pending.append(f"{item.label} — позиция не подтверждена при повторном чтении")
            continue
        row = rows[item.offset]
        matched.add(item.offset)
        filled.append(f"{item.label} — позиция")
        fields = _numeric_fields(item.line, grid.columns)
        if not materials:
            fields.append(("amount", "сумма", item.line.amount))
        values_match = True
        for key, title, expected in fields:
            shown = _decimal(row.get(grid.columns.get(key)), key, [])
            if shown == expected:
                filled.append(f"{item.label} — {title}")
            else:
                values_match = False
                pending.append(f"{item.label} — требуется проверить поле «{title}»")
        if not materials and values_match:
            amounts.append(_decimal(row[grid.columns["amount"]], "amount", []))
    extra = [row for i, row in enumerate(rows) if i not in matched]
    if extra:
        section = "Материалы заказчика" if materials else "Автоработы"
        message = f"{section} — дополнительных строк в форме: {len(extra)}"
        if not materials and any(_item_key(row.get(grid.columns["name"], "")) == "работы по то" for row in extra):
            message += ", в том числе «Работы по ТО»"
        pending.append(message)
    if not materials and (rows or lines):
        complete = all(row.get("0") == str(i) for i, row in enumerate(rows, 1))
        more_rows = grid.root.locator(".scrollV:visible .scrollArrow:not(.disabled):visible").count()
        if (not extra and complete and not more_rows and len(amounts) == len(lines)
                and sum(amounts) == sum(line.amount for line in lines)):
            filled.append("Сумма подтверждённых авторабот")
        else:
            pending.append("Итог авторабот — не удалось сверить все строки, цены и суммы")
    return rows


def _record_grid(grid, candidates, rows, proofs, pending):
    if rows is None:
        return
    indices = ["0", *grid.columns.values()]
    if (any(index not in grid.headings for index in indices)
            or not all(row.get("0") == str(i) and all(index in row for index in indices)
                       for i, row in enumerate(rows, 1))
            or grid.root.locator(".scrollV:visible .scrollArrow:not(.disabled):visible").count()):
        pending.append("Не удалось подтвердить полную таблицу перед записью")
        return
    proof = {"name": grid.name, "candidates": candidates,
             "headers": [[index, grid.headings[index]] for index in indices],
             "rows": [[row[index] for index in indices] for row in rows]}
    if capture_grid(grid.form, proof):
        proofs.append(proof)
    else:
        pending.append("Строки таблицы изменились во время проверки")


def fill_rows(form, plan, filled: list[str], pending: list[str], *, row_proofs=None) -> None:
    """Only the new, verified row is edited. A failed catalogue pick is discarded."""
    from playwright.sync_api import Error as BrowserError

    sections = []
    check_all_tables = row_proofs is not None or getattr(plan, "supplier_pdf", False)
    for group, lines, noun in (
        (False, plan.works, "Работа"), (True, plan.materials, "Материал"),
    ):
        if not check_all_tables and not lines and (group or not getattr(getattr(plan, "header", None), "maintenance", False)):
            continue
        try:
            grid = _open_grid(form, group)
        except _RowPending as exc:
            pending.append(f"{_TAB_LABELS['materials' if group else 'works']} — {exc}")
            continue
        original_names = {_item_key(row.get(grid.columns["name"], "")) for row in grid.snapshot()}
        added = []
        sections.append((group, lines, added))
        for line in lines:
            label = f"{noun} {line.index + 1}"
            if not group and any(_matching_presentation(line, name) for name in original_names):
                pending.append(f"{label} — работа уже есть в новой форме, требуется сверка")
                continue
            try:
                item = _fill_line(grid, line, label, pending, plan=plan)
                if item is not None:
                    added.append(item)
            except _RowPending as exc:
                pending.append(f"{label} — {exc}")
            except BrowserError as exc:
                raise OneCReadError(f"{label} — прервано заполнение строки на вкладке «{grid.label}».") from exc
    if len(sections) == 1:
        form.check()
        general = form.frame.locator(f'[id="thpage_{form.prefix}_ОбщиеДанные"]:visible')
        if general.count() != 1:
            raise OneCReadError("Не удалось переключить вкладку для повторной проверки строк.")
        general.click(timeout=3500)
        grid.root.wait_for(state="hidden", timeout=4000)
    for group, lines, added in sections:
        try:
            grid = _open_grid(form, group)
        except _RowPending as exc:
            pending.append(f"{_TAB_LABELS['materials' if group else 'works']} — повторное чтение: {exc}")
            continue
        rows = _verify_section(grid, lines, added, filled, pending, materials=group)
        if row_proofs is not None:
            _record_grid(grid, ("materials", "customer_materials") if group else ("works",), rows, row_proofs, pending)
    if check_all_tables:
        # The workshop stock table must be empty, including any automatic 1C rows.
        kinds = ("sto_materials", "sto_on_customer_grid")
        grid = _open_named_grid(form, kinds)
        rows = _verify_section(grid, (), [], [], pending, materials=True)
        if rows:
            pending.append("В таблице материалов СТО есть дополнительные строки")
        if row_proofs is not None:
            _record_grid(grid, kinds, rows, row_proofs, pending)
