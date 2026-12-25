"""Read the two pick lists of the Alpha Номенклатура form without opening any card."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from .catalog_export import (
    CatalogCandidates,
    grid_text,
    material_text_for_grid,
    parse_catalog_export,
)
from .catalog_store import CatalogKind
from .contract_check_browser import NativeExportRestoreError, _address_matches, export_native_text
from .contract_check_source import ContractSourceError
from .one_c_fleet import (
    _BACKGROUND_TURN,
    _WATCH_ROWS,
    _background_fleet_field,
    _FleetRestorePending,
)
from .one_c_list import _check_cancelled
from .one_c_worker import OneCReadError

_Row = tuple[str, str, str]
logger = logging.getLogger(__name__)
_FILTER = {"works": "Услуги", "materials": "Материалы"}
_FAILURE = "Не удалось подтвердить полный список «Номенклатура» Alpha."


class _InvalidExport(ContractSourceError):
    """Distinguish a malformed file from navigation or native-dialog failures."""


@dataclass(frozen=True)
class PickCatalog:
    rows: tuple[_Row, ...]
    expected_count: int
    source: str


# The same form also has warehouse balances and a group tree. Never use a generic
# "first grid", a global button caption or the rows of the tree as the source.
_INSPECT = r"""(field, {filter, active, action, expected}) => {
    const visible = el => el?.checkVisibility({checkOpacity:true, checkVisibilityCSS:true})
        && [...el.getClientRects()].some(r => r.width && r.height);
    const one = (root, selector) => {
        const found = [...root.querySelectorAll(selector)].filter(visible);
        return found.length === 1 ? found[0] : null;
    };
    const text = node => node.innerText.replace(/\s+/g,' ').trim();
    const prefix = /^(form\d+)_ФормаКоманднаяПанельСписокСтрокаПоиска_i0$/.exec(field.id)?.[1];
    const byName = name => one(document, '[id="'+prefix+'_'+name+'"]');
    if (!prefix || !visible(field) || field.value.trim() || visible(document.getElementById('modalSurface'))
        || !one(document,'.toplineBoxTitle[title="Номенклатура"]')
        || [...document.querySelectorAll('#'+prefix+'_СписокСостояниеПросмотра .trainItem')].some(visible))
        return null;
    for (const id of ['ФильтрСклад_i0','ПоискПоШтрихкоду_i0']) {
        const input = byName(id);
        if (!input?.matches('input') || input.value.trim()) return null;
    }
    const grid = byName('Список'), tree = byName('Дерево');
    if (!grid?.matches('.grid') || !tree?.matches('.grid')) return null;
    const root = one(tree,':scope > .gridContent > .gridBody > .gridLine > .gridBoxTree.select');
    const group = root && one(root,':scope > .gridBoxTitle.select > .gridBoxText');
    if (!group || text(group) !== 'Номенклатура') return null;
    const names = ['Инструмент','Услуги','Материалы','СОстатками'];
    if (!['Услуги','Материалы'].includes(filter)) return null;
    const flags = names.map(name => byName('Фильтр'+name));
    if (flags.some(node => !node?.matches('.checkbox:not(.checkboxReadOnly)')) ||
        [...document.querySelectorAll('[id^="'+prefix+'_"].checkbox.select:not(.checkboxReadOnly)')]
            .some(node => visible(node) && !flags.includes(node))) return null;
    const target = flags[names.indexOf(filter)];
    if (flags.some(node => node !== target && node.classList.contains('select'))) return null;
    const enabled = target.classList.contains('select');
    if (action === 'status') return {enabled};
    if (enabled !== active) return null;
    if (action === 'filter') {
        const rect = target.getBoundingClientRect();
        if (target.closest('.disabled,[aria-disabled=true],:disabled,[inert]') ||
            !target.contains(document.elementFromPoint(rect.left+rect.width/2,rect.top+rect.height/2)))
            return false;
        target.click();
        return true;
    }
    if (!active || grid.closest('[aria-busy=true]') || grid.querySelector('[aria-busy=true]')) return null;
    const head = one(grid, ':scope > .gridContent > .gridHead:not(.gridFoot) > .gridLine');
    const body = one(grid, ':scope > .gridContent > .gridBody');
    if (!head || !body || [grid,body,body.parentElement].some(node =>
        ['scroll','auto'].includes(getComputedStyle(node).overflowY) && node.scrollHeight > node.clientHeight+2))
        return null;
    const boxes = row => [...row.children].filter(c => c.classList.contains('gridBox'));
    const headers = boxes(head);
    const columns = headers.map(node => visible(node) ? text(node).toLowerCase() : '');
    const required = ['наименование','код','артикул'];
    if (filter === 'Материалы' && columns.includes('бренд')) required.push('бренд');
    const indices = [...required, 'услуга'].map(name =>
        columns.indexOf(name) === columns.lastIndexOf(name) ? columns.indexOf(name) : -1);
    if (indices.includes(-1)) return null;
    const keyed = headers.some(node => node.hasAttribute('colindex'));
    const keys = indices.map(i => headers[i].getAttribute('colindex'));
    if (keyed && keys.some(key => !key || headers.filter(h => h.getAttribute('colindex') === key).length !== 1))
        return null;
    const nav = one(grid.parentElement, '#vertButtonScroll_'+grid.id);
    if (!nav) return null;
    const first = one(nav,'.turn[title="В начало"]'), next = one(nav,'.turn[title="Следующая страница"]');
    const last = one(nav,'.turn[title="В конец"]');
    if (!first || !next || !last) return null;
    const atStart = first.classList.contains('disabled'), atEnd = next.classList.contains('disabled');
    if (atEnd !== last.classList.contains('disabled')) return null;
    const rows = [];
    for (const row of body.children) {
        if (!visible(row)) continue;
        if (!row.matches('.gridLine:not(.gridLineEmpty)')) return null;
        const cells = boxes(row);
        if (!keyed && (cells.length !== headers.length || cells.some(node => node.hasAttribute('colindex'))))
            return null;
        const fields = indices.map((index,k) => {
            if (!keyed) return cells[index];
            const found = cells.filter(c => c.getAttribute('colindex') === keys[k]);
            return found.length === 1 ? found[0] : null;
        });
        if (!fields.every(visible)) return null;
        const flag = one(fields.pop(), ':scope > .gridBoxImg > .checkbox.checkboxReadOnly');
        if (!flag || flag.classList.contains('select') !== (filter === 'Услуги')) return null;
        // Compare both sources using the same whitespace rules in Python.
        // JavaScript \s would replace an embedded U+FEFF with a regular space.
        const values = fields.map(node => node.innerText);
        if (!values[0].trim() || values.some(s => s.length > 2000)) return null;
        rows.push(values);
    }
    if (!rows.length) return null;
    const chunk = {gridId:grid.id, rows, atStart, atEnd};
    const total = Number(grid.getAttribute('aria-rowcount'));
    if (grid.matches('[role="grid"],[role="treegrid"]') && head.getAttribute('aria-rowindex') === '1'
        && Number.isSafeInteger(total) && total > 1) chunk.expectedCount = total-1;
    if (!action) return chunk;
    if (JSON.stringify(chunk) !== JSON.stringify(expected)) return null;
    const background = true;
""" + _BACKGROUND_TURN


def _sample(field, kind, action=None, *, active=True, expected=None):
    return field.evaluate(_INSPECT, dict(filter=_FILTER[kind], active=active, action=action, expected=expected))


def _toggle(page, scope, field, kind, *, enable, cancelled=None):
    watcher = field.evaluate_handle(_WATCH_ROWS)
    try:
        scope.collect_report(page)
        if cancelled is not None:
            _check_cancelled(cancelled)
        if _sample(field, kind, "filter", active=not enable) is not True:
            raise OneCReadError(_FAILURE)
        until = time.monotonic() + 15
        while time.monotonic() < until:
            page.wait_for_timeout(120)
            scope.collect_report(page)
            if (_sample(field, kind, "status") == {"enabled": enable}
                    and watcher.evaluate("w => w?.changed()")):
                return
        raise OneCReadError(_FAILURE)
    finally:
        try:
            watcher.evaluate("w => w?.stop()")
        finally:
            watcher.dispose()


def _stable(page, scope, field, kind, cancelled, *, before=None):
    until = time.monotonic() + 12
    previous = None
    while time.monotonic() < until:
        _check_cancelled(cancelled)
        scope.collect_report(page)
        data = _sample(field, kind)
        if data and data == previous and (before is None or data["rows"] != before["rows"]):
            if before and data["gridId"] != before["gridId"]:
                raise OneCReadError(_FAILURE)
            scope.turn_unconfirmed = False
            return data
        previous = data
        page.wait_for_timeout(180)
    raise OneCReadError(_FAILURE)


def _display_row(row):
    return [grid_text(value) for value in row]


def _matching_items(candidates: CatalogCandidates, index: int, visible: list[str]) -> list[_Row]:
    witness = candidates.wide.get(index)
    options = candidates.options[index]
    matches = [item for item in options if _display_row(item) == visible[:3]
               and (not witness or len(visible) == 4 and visible[3] in witness.brands[item])]
    literal = candidates.literal_names.get(index)
    if literal is not None:
        name, brand = literal
        (_, code, article), = options
        item = (name, code, article)
        if [*_display_row(item), brand] == visible:
            matches.append(item)
    return matches


def _adjacent_match(candidates: CatalogCandidates, index: int, visible: list[str]) -> str:
    # Diagnostic only. Neither a neighbouring row nor two empty IDs prove identity.
    directions = [label for label, pos in (("previous", index - 1), ("next", index + 1))
                  if 0 <= pos < len(candidates.options) and _matching_items(candidates, pos, visible)]
    return "+".join(directions) or "none"


def _extend(previous, current, candidates: CatalogCandidates, verified):
    """Match contiguous windows without assuming a unique name, code or article."""
    options = candidates.options
    count = len(verified)
    current = [_display_row(row) for row in current]
    if previous:
        previous = [_display_row(row) for row in previous]
        matches = [n for n in range(1, min(len(previous), len(current) - 1) + 1)
                   if previous[-n:] == current[:n]]
        if len(matches) != 1:
            logger.info("1C fleet selection: rejected overlap after=%d matches=%d", count, len(matches))
            raise OneCReadError(_FAILURE)
        current = current[matches[0]:]
    if not current or count + len(current) > len(options):
        logger.info("1C fleet selection: grid overflow after=%d window=%d total=%d", count, len(current), len(options))
        raise OneCReadError(_FAILURE)
    for index, visible in enumerate(current, count):
        witness = candidates.wide.get(index)
        matches = _matching_items(candidates, index, visible)
        if len(matches) != 1:
            fields = [sum(grid_text(item[i]) == cell for item in options[index])
                      for i, cell in enumerate(visible[:3])]
            logger.info("1C fleet selection: grid mismatch record=%d options=%d matches=%d field_matches=%s "
                        "wide_width=%s brand_present=%s ids_empty=%s adjacent_match=%s "
                        "name_lengths=%s/%d quoted_source=%s",
                        index + 1, len(options[index]), len(matches), fields,
                        witness.width if witness else None, len(visible) == 4, not any(visible[1:3]),
                        _adjacent_match(candidates, index, visible),
                        len(grid_text(options[index][0][0])) if len(options[index]) == 1 else None,
                        len(visible[0]), index in candidates.literal_names)
            raise OneCReadError(_FAILURE)
        if index in candidates.literal_names and matches[0] != options[index][0]:
            logger.info("1C fleet selection: literal name quotes confirmed record=%d", index + 1)
        verified.append(matches[0])
    return len(verified)


def _move(page, scope, field, kind, cancelled, chunk, action):
    scope.collect_report(page)
    _check_cancelled(cancelled)
    scope.turn_unconfirmed = True
    if _sample(field, kind, action, expected=chunk) is not True:
        raise OneCReadError(_FAILURE)
    return _stable(page, scope, field, kind, cancelled, before=chunk)


def read_pick_catalog(page, scope, cancelled, *, kind: CatalogKind, native_format=None, native_caption=None):
    """Validate a native file against the *same* filtered upper grid before returning it."""
    from playwright.sync_api import Error as BrowserError

    stage = "navigation"
    if kind not in _FILTER or scope.base != "Alpha" or not _address_matches(page.url, scope.base):
        raise OneCReadError(_FAILURE)
    try:
        with _background_fleet_field(page, scope, cancelled, native_export=True, nomenclature=True) as field:
            stage = "filters"
            if _sample(field, kind, "status") != {"enabled": False}:
                raise OneCReadError(_FAILURE)
            stage = "toggle"
            pending = False
            try:
                _toggle(page, scope, field, kind, enable=True, cancelled=cancelled)
                stage = "grid"
                witness = _stable(page, scope, field, kind, cancelled)
                if not witness["atStart"]:
                    # 1C may retain the selected card after changing a fast filter.
                    stage = "turn"
                    witness = _move(page, scope, field, kind, cancelled, witness, "first")
                    if not witness["atStart"]:
                        raise OneCReadError(_FAILURE)

                def check_source():
                    _check_cancelled(cancelled)
                    scope.collect_report(page)
                    if _sample(field, kind) != witness:
                        raise OneCReadError(_FAILURE)

                def validate(data):
                    try:
                        if kind == "materials" and isinstance(data, str):
                            return material_text_for_grid(data), "text"
                        parsed = parse_catalog_export(data, kind=kind)
                    except ContractSourceError:
                        raise _InvalidExport(_FAILURE) from None
                    return CatalogCandidates(tuple((item,) for item in parsed)), "text" if isinstance(data, str) else "xlsx"

                stage = "output"
                try:
                    candidates, source = export_native_text(
                        page, base=scope.base, title="Номенклатура", prefix=witness["gridId"].removesuffix("_Список"),
                        check_source=check_source, cancelled=cancelled, native_format=native_format,
                        native_caption=native_caption, validate=validate, validate_excel=validate,
                    )
                except NativeExportRestoreError:
                    pending = True
                    stage = "restore"
                    raise _FleetRestorePending(_FAILURE) from None
                except _InvalidExport:
                    stage = "parse"
                    raise
                check_source()
                stage = "compare-grid"
                options = candidates.options
                logger.info("1C fleet selection %s: source=%s candidates=%d wide_rows=%d split_names=%d",
                            kind, source, len(options), candidates.wide_rows, candidates.split_names)
                verified: list[_Row] = []
                chunk, previous, count = witness, [], 0
                pages = 0
                while True:
                    _check_cancelled(cancelled)
                    pages += 1
                    if chunk["atStart"] != (count == 0):
                        raise OneCReadError(_FAILURE)
                    count = _extend(previous, chunk["rows"], candidates, verified)
                    if chunk["atEnd"] != (count == len(options)):
                        logger.info("1C fleet selection: inconsistent end verified=%d total=%d end=%s",
                                    count, len(options), chunk["atEnd"])
                        raise OneCReadError(_FAILURE)
                    expected = chunk.get("expectedCount")
                    if expected is not None and expected != len(options):
                        logger.info("1C fleet selection: grid count=%d total=%d", expected, len(options))
                        raise OneCReadError(_FAILURE)
                    if chunk["atEnd"]:
                        break
                    if pages % 50 == 0:
                        logger.info("1C fleet selection %s: verified pages=%d rows=%d", kind, pages, count)
                    previous = chunk["rows"]
                    stage = "turn"
                    chunk = _move(page, scope, field, kind, cancelled, chunk, "next")
                    stage = "compare-grid"
                result = PickCatalog(tuple(verified), count, source)
            finally:
                if not pending and not scope.turn_unconfirmed:
                    failure_stage, stage = stage, "restore"
                    scope.collect_report(page)
                    state = _sample(field, kind, "status")
                    if state == {"enabled": True}:
                        _toggle(page, scope, field, kind, enable=False)
                    elif state != {"enabled": False} or failure_stage != "toggle":
                        raise OneCReadError(_FAILURE)
                    stage = failure_stage
            stage = "restore"
            _check_cancelled(cancelled)
            return result
    except (OneCReadError, ContractSourceError, BrowserError) as error:
        # Keep browser diagnostics and arbitrary 1C cell data out of logs/receipts.
        failure = error if isinstance(error, OneCReadError) else OneCReadError(_FAILURE)
        failure.catalog_stage = stage
        raise failure from None
