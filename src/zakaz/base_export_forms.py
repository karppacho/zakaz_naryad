"""Validate read-only register and PDF captures before committing isolated files."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from zakaz.base_export import ExportError, ExportStore, OrderKey, PdfJob, Period, RegisterSnapshot
from zakaz.contract_check_browser import _address_matches
from zakaz.one_c_register import _parse_register, _selected_register_columns, _verify_visible_rows


@dataclass(frozen=True)
class Tab:
    base: str
    url: str
    tab_id: str
    form_id: str
    kind: str
    signed_in: bool
    read_only: bool
    owner: str | None = None
    document: OrderKey | None = None


@dataclass(frozen=True)
class RegisterDocument:
    base: str
    attempt_id: str
    period: Period
    captured_at: datetime
    text: str
    # Native list scans from the two boundaries, independent of the exported text.
    first: dict
    last: dict
    count: int
    # The native file always covers the unfiltered list. The independent
    # screen count can cover just the recent interval plus both list edges.
    full_list: bool = False
    intermediate: tuple[dict, ...] = ()
    recent_only: bool = False


@dataclass(frozen=True)
class PrintedOrder:
    key: OrderKey
    attempt_id: str
    data: bytes


class ExportForm(Protocol):
    def state(self) -> Tab: ...
    def open_register(self, attempt_id: str, period: Period) -> None: ...
    def read_register(self) -> RegisterDocument: ...
    def find_order(self, attempt_id: str, key: OrderKey) -> None: ...
    def print_order(self) -> PrintedOrder: ...
    def restore(self, original: Tab, attempt_id: str) -> None: ...


def _call(stage, operation, *args):
    try:
        return operation(*args)
    except Exception:
        raise ExportError(stage) from None


@contextmanager
def _session(form: ExportForm, base: str, attempt: str, kind: str):
    def state():
        tab = _call("route", form.state)
        if not (tab.base == base and tab.signed_in and tab.read_only and tab.tab_id and tab.form_id
                and _address_matches(tab.url, base)):
            raise ExportError("route")
        return tab

    original = state()
    if (original.owner or original.kind not in {"home", "register", "order"}
            or original.kind == "order" and (not original.document or original.document.base != base)):
        raise ExportError("origin")

    form_id = None

    def owned():
        nonlocal form_id
        tab = state()
        if (tab.tab_id != original.tab_id or tab.owner != attempt or tab.kind != kind
                or form_id is not None and tab.form_id != form_id):
            raise ExportError("ownership")
        form_id = tab.form_id
        return tab

    try:
        yield owned
    finally:
        # Never try to close or restore a foreign tab/form, even on cancellation.
        try:
            if state() != original:
                owned()
                _call("restore", form.restore, original, attempt)
                if state() != original:
                    raise ExportError("restore")
        finally:
            # A browser can change even if the opening command never returns.
            # Check the real origin before the store may commit any result.
            verify_release = getattr(form, "verify_release", None)
            if verify_release is not None:
                verify_release()


def _recent_span(rows, period: Period) -> range | None:
    """Newest edge through the first strictly older day, in the file's actual order."""
    days = [row.sort_key()[0].date() for row in rows]
    if not days or days[0] == days[-1]:
        return None
    indices = range(len(days)) if days[0] > days[-1] else range(len(days) - 1, -1, -1)
    if any(days[i] < days[j] for i, j in zip(indices, indices[1:])):
        return None
    for offset, index in enumerate(indices):
        if days[index] < period.first:
            return indices[:offset + 1]
    return None


def _parse(document: RegisterDocument, cancelled=None):
    first, last = document.first, document.last
    # A removed Today chip may remain hidden in the same grid. The browser
    # proves ownership on every page; _parse_register also requires two dates.
    retained = first.get("retainedToday", False)
    if not isinstance(retained, bool) or (retained and not document.full_list):
        raise ValueError("filtered")
    for scan in (first, *document.intermediate, last):
        if (scan["title"] not in {"Заказ-наряд", "Заказ-наряды"} or scan["title"] != first["title"]
                or scan["state"] != "rows" or not scan["complete"]
                or scan["headers"] != first["headers"] or scan["columns"] != first["columns"]
                or scan["prefix"] != first["prefix"]
                or scan.get("search") or scan.get("retainedToday", False) is not retained
                or scan.get("hiddenFilters", 0) != (1 if retained is True else 0)):
            raise ValueError("filtered")
    if not first["atStart"] or not last["atEnd"]:
        raise ValueError("boundaries")
    rows = _parse_register(document.text, first, cancelled, selected_columns=_selected_register_columns(first),
                           include_unindexed=True)
    positions = {(row.plate, row.number, row.date): i for i, row in enumerate(rows)}
    for scan in (*document.intermediate, last):
        _verify_visible_rows(scan, rows, positions, native=True)
    if document.recent_only:
        span = _recent_span(rows, document.period)
        observed = {positions[row["plate"], row["number"], row["date"]]
                    for scan in (first, *document.intermediate, last) for row in scan["rows"]}
        if (not document.full_list or span is None or document.count != len(observed)
                or not observed.issuperset(span)):
            raise ValueError("count")
    elif document.count != len(rows):
        raise ValueError("count")
    if document.full_list:
        return tuple(row for row in rows
                     if document.period.first <= row.sort_key()[0].date() <= document.period.last)
    return rows


def refresh_register(store: ExportStore, form: ExportForm, period: Period, *, cancelled=None) -> RegisterSnapshot:
    with store.attempt("register") as (attempt, started):
        with _session(form, store.base, attempt, "register") as owned:
            _call("navigation", form.open_register, attempt, period)
            opened = owned()
            document = _call("read", form.read_register)
            if owned() != opened:
                raise ExportError("ownership")
            if (document.base != store.base or document.attempt_id != attempt or document.period != period
                    or document.captured_at.utcoffset() is None
                    or not started <= document.captured_at <= datetime.now(UTC)):
                raise ExportError("source")
            if document.first.get("prefix") != opened.form_id:
                raise ExportError("ownership")
            rows = _call("register", _parse, document, cancelled)
            snapshot = RegisterSnapshot(store.base, period, attempt, document.captured_at, rows)
        if cancelled is not None and cancelled.is_set():
            raise ExportError("cancelled")
        store._commit(snapshot)
        return snapshot


def fetch_pdf(store: ExportStore, form: ExportForm, job: PdfJob, *, cancelled=None) -> Path:
    if job.key.base != store.base:
        raise ExportError("obsolete_job")
    with store.attempt("pdf", job=job) as (attempt, _):
        order = store._current_order(job)
        cached = store._verified_pdf(job, order)
        if cached is not None:
            return cached
        with _session(form, store.base, attempt, "order") as owned:
            _call("search", form.find_order, attempt, job.key)
            opened = owned()
            if opened.document != job.key:
                raise ExportError("document")
            printed = _call("print", form.print_order)
            if owned() != opened or printed.key != job.key or printed.attempt_id != attempt:
                raise ExportError("document")
        if cancelled is not None and cancelled.is_set():
            raise ExportError("cancelled")
        return store._save_pdf(job, order, printed.data)
