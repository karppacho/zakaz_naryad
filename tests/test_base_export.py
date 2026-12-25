"""Synthetic, independent copies: never open the application database or a browser."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Event

import pytest
from test_maintenance_source import NOW, PLATE, row, sessions  # noqa: F401
from test_one_c_pdf import printed_form
from test_one_c_register import REGISTER_COLUMNS

from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_forms import (
    PrintedOrder,
    RegisterDocument,
    Tab,
    fetch_pdf,
    refresh_register,
)
from zakaz.contract_check_browser import _HOST
from zakaz.maintenance_source import load_maintenance_anchors
from zakaz.one_c_register import _REGISTER_FIELDS

BASES = ("Alpha", "Beta", "Gamma")
STAMP = "18.11.2026 9:10:11"
DAY = date(2026, 11, 18)
PERIOD = Period(DAY, DAY)
HEADING = "ЗАКАЗ-НАРЯД № 101 от 18.11.2026"
VEHICLE = f"Гос. №: {PLATE}"


def values(number="101", reason="ТО", total="0", plate=PLATE):
    return (STAMP, number, plate, "", "12345", reason, total)


class Form:
    """Local port double; the samples are captured before altering the exported text."""

    def __init__(self, base, *rows):
        self.original = self.tab = Tab(base, f"https://{_HOST}/{base}/ru/", "tab", "start",
                                       "home", True, True)
        self.rows = rows or (values(reason=base),)
        self.calls = []
        self.pdf = None

    def state(self):
        return self.tab

    def open_register(self, attempt_id, period):
        self.calls.append("open")
        self.period = period
        self.tab = replace(self.tab, kind="register", owner=attempt_id, form_id="list")

    def read_register(self):
        self.calls.append("read")
        headers = [label.lower() for label in REGISTER_COLUMNS]
        columns = dict(zip(_REGISTER_FIELDS, headers, strict=True))

        def scan(index):
            visible = [dict(zip(_REGISTER_FIELDS, self.rows[index], strict=True))] if self.rows else []
            return dict(title="Заказ-наряд", state="rows", prefix="list", complete=True,
                        atStart=index == 0 or len(self.rows) <= 1, atEnd=index == -1 or len(self.rows) <= 1,
                        headers=headers, columns=columns, rows=visible)

        text = "".join("\t".join(r) + "\n" for r in (REGISTER_COLUMNS, *self.rows))
        return RegisterDocument(self.tab.base, self.tab.owner, self.period, datetime.now(UTC),
                                text, scan(0), scan(-1), len(self.rows))

    def find_order(self, attempt_id, key):
        self.calls.append("find")
        self.tab = replace(self.tab, kind="order", owner=attempt_id, form_id="order", document=key)

    def print_order(self):
        self.calls.append("print")
        return PrintedOrder(self.tab.document, self.tab.owner,
                            self.pdf or printed_form(HEADING, VEHICLE, self.tab.base))

    def restore(self, original, attempt_id):
        assert self.tab.owner == attempt_id
        self.calls.append("restore")
        self.tab = original


async def test_same_document_in_three_bases_leaves_alpha_maintenance_untouched(
    tmp_path, sessions,  # noqa: F811
):
    async with sessions.begin() as session:
        session.add(row("101", STAMP, 10000, reason="ТО ДВС"))
    before = await load_maintenance_anchors(sessions, now=NOW, plates=[PLATE])
    assert before[PLATE].services["engine"].mileage == 10000

    jobs = []
    for base in BASES:
        store = ExportStore(tmp_path, base)
        refresh_register(store, Form(base), PERIOD)
        jobs.extend(store.pending_pdfs())
    assert len(set(jobs)) == 3
    assert {job.key.base for job in jobs} == set(BASES)
    for base in BASES:
        snapshot = ExportStore(tmp_path, base).snapshot()
        assert snapshot.base == base and snapshot.rows[0].reason == base
    assert await load_maintenance_anchors(sessions, now=NOW, plates=[PLATE]) == before


def attempt(store, operation):
    return json.loads((store.directory / f"{operation}.attempt.json").read_bytes())


@pytest.mark.parametrize("descending", [True, False])
@pytest.mark.parametrize("fault", [None, "gap", "old_boundary", "inverted", "changed", "truncated", "filtered"])
def test_period_scan_requires_both_edges_and_all_recent_rows(tmp_path, monkeypatch, descending, fault):
    store = ExportStore(tmp_path, "Gamma")
    dates = ["01.06.2026 9:00:00", "15.11.2026 8:00:00", "30.11.2026 23:59:59", "01.12.2026 0:00:00",
             "01.12.2026 00:00:00", "22.12.2026 23:59:59", "23.12.2026 0:00:00"]
    if fault == "inverted":
        dates[1] = "12.12.2026 12:00:00"
    records = [(stamp, *values(str(101 + i))[1:]) for i, stamp in enumerate(dates)]
    form = Form(store.base, *(reversed(records) if descending else records))
    read = form.read_register

    def capture():
        doc = read()
        scans = []
        for i in ([5, 4, 3, 2] if descending else [2, 3, 4, 5]):
            if (i == 4 and fault == "gap") or (i == 2 and fault == "old_boundary"):
                continue
            row = dict(zip(_REGISTER_FIELDS, records[i], strict=True))
            if i == 4 and fault == "changed":
                row["total"] = "500"
            scans.append(dict(doc.first, atStart=False, rows=[row], hiddenFilters=int(fault == "filtered")))
        text = doc.text
        if fault == "truncated":
            text = text.replace("\t".join(records[4]) + "\n", "")
        return replace(doc, full_list=True, recent_only=True, count=len(scans)+2,
                       intermediate=tuple(scans), text=text)

    monkeypatch.setattr(form, "read_register", capture)
    period = Period(date(2026, 12, 1), date(2026, 12, 22))
    if fault is None:
        rows = refresh_register(store, form, period).rows
        assert sorted(row.number for row in rows) == ["104", "105", "106"]
    else:
        with pytest.raises(ExportError, match="register"):
            refresh_register(store, form, period)
        assert not (store.directory / "register.json").exists()
    assert form.tab == form.original


@pytest.mark.parametrize("fault", [None, "one_day", "unverified", "extra", "changed", "partial"])
def test_removed_today_needs_consistent_proof_and_two_dates_before_projection(tmp_path, monkeypatch, fault):
    store = ExportStore(tmp_path, "Beta")
    other = values("102")
    if fault != "one_day":
        other = ("17.11.2026 9:10:11", *other[1:])
    form = Form(store.base, values(), other)
    read = form.read_register

    def capture():
        doc = read()
        for scan in (doc.first, doc.last):
            scan.update(hiddenFilters=2 if fault == "extra" else 1, retainedToday=fault != "unverified")
        if fault == "changed":
            doc.last.update(hiddenFilters=0, retainedToday=False)
        return replace(doc, full_list=fault != "partial")

    monkeypatch.setattr(form, "read_register", capture)
    if fault is None:
        assert [row.number for row in refresh_register(store, form, PERIOD).rows] == ["101"]
    else:
        with pytest.raises(ExportError, match="register"):
            refresh_register(store, form, PERIOD)
        assert not (store.directory / "register.json").exists()
    assert form.tab == form.original


@pytest.mark.parametrize("base", BASES)
def test_restart_after_stop_or_rejected_refresh_preserves_all_snapshots(tmp_path, base, monkeypatch):
    stores = [ExportStore(tmp_path, name) for name in BASES]
    for store in stores:
        refresh_register(store, Form(store.base), PERIOD)
    previous = [(store.directory / "register.json").read_bytes() for store in stores]
    current = ExportStore(tmp_path, base)
    form = Form(base)

    def stop():
        raise KeyboardInterrupt

    monkeypatch.setattr(form, "read_register", stop)
    with pytest.raises(KeyboardInterrupt):
        refresh_register(current, form, PERIOD)
    assert attempt(current, "register")["status"] == "stopped"
    assert form.tab == form.original
    with pytest.raises(ExportError, match="register"):
        refresh_register(current, Form(base, values(), values()), PERIOD)
    assert attempt(current, "register")["status"] == "failed"
    assert [(s.directory / "register.json").read_bytes() for s in stores] == previous
    corrected = Form(base, values(reason="Исправлено"))
    snapshot = refresh_register(ExportStore(tmp_path, base), corrected, PERIOD)
    assert snapshot.rows[0].reason == "Исправлено"
    assert attempt(current, "register")["attempt_id"] == snapshot.attempt_id
    for store, saved in zip(stores, previous, strict=True):
        if store.base != base:
            assert (store.directory / "register.json").read_bytes() == saved


@pytest.mark.parametrize("change", [
    lambda doc: replace(doc, base="Alpha"),
    lambda doc: replace(doc, attempt_id="old"),
    lambda doc: replace(doc, captured_at=NOW),
    lambda doc: replace(doc, period=Period(DAY, DAY + timedelta(days=1))),
    lambda doc: replace(doc, first=dict(doc.first, atStart=False)),
    lambda doc: replace(doc, last=dict(doc.last, atEnd=False)),
    lambda doc: replace(doc, last=dict(doc.last, rows=doc.first["rows"])),
    lambda doc: replace(doc, count=3),
    lambda doc: replace(doc, first=dict(doc.first, search="101")),
    lambda doc: replace(doc, text=doc.text.replace("Гос. номер", "Статус")),
    lambda doc: replace(doc, text=doc.text.replace("102", "103")),
])
def test_reject_stale_wrong_period_malformed_or_truncated_register(tmp_path, change, monkeypatch):
    store = ExportStore(tmp_path, "Beta")
    form = Form(store.base, values(), values("102"))
    read = form.read_register
    monkeypatch.setattr(form, "read_register", lambda: change(read()))
    with pytest.raises(ExportError):
        refresh_register(store, form, PERIOD)
    assert form.tab == form.original
    assert not (store.directory / "register.json").exists()


def test_full_but_wrong_period_is_not_a_valid_snapshot(tmp_path):
    store = ExportStore(tmp_path, "Beta")
    other_day = DAY + timedelta(days=1)
    with pytest.raises(ExportError, match="period"):
        refresh_register(store, Form(store.base), Period(other_day, other_day))
    assert not (store.directory / "register.json").exists()


@pytest.mark.parametrize("bad", [
    {"url": f"https://{_HOST}/Alpha/ru/"},
    {"url": "https://example.invalid/Beta/ru/"},
    {"base": "Gamma"}, {"signed_in": False}, {"read_only": False}, {"kind": "modal"},
])
def test_reject_foreign_tab_or_unsafe_form_before_any_action(tmp_path, bad):
    form = Form("Beta")
    form.tab = replace(form.tab, **bad)
    with pytest.raises(ExportError):
        refresh_register(ExportStore(tmp_path, "Beta"), form, PERIOD)
    assert not form.calls


@pytest.mark.parametrize(("step", "change"), [
    ("open_register", {"tab_id": "foreign"}), ("read_register", {"tab_id": "foreign"}),
    ("find_order", {"tab_id": "foreign"}), ("print_order", {"tab_id": "foreign"}),
    ("read_register", {"form_id": "foreign"}), ("print_order", {"form_id": "foreign"}),
    ("open_register", {"owner": "foreign"}), ("find_order", {"owner": "foreign"}),
])
def test_tab_changed_mid_operation_never_touches_foreign_form(tmp_path, step, change, monkeypatch):
    store = ExportStore(tmp_path, "Gamma")
    form = Form(store.base)
    original = getattr(form, step)

    def moved(*args):
        result = original(*args)
        form.tab = replace(form.tab, **change)
        return result

    monkeypatch.setattr(form, step, moved)
    if "register" in step:
        with pytest.raises(ExportError, match="ownership"):
            refresh_register(store, form, PERIOD)
        assert not (store.directory / "register.json").exists()
    else:
        refresh_register(store, Form(store.base), PERIOD)
        job, = store.pending_pdfs()
        with pytest.raises(ExportError, match="ownership"):
            fetch_pdf(store, form, job)
        assert store.pending_pdfs() == (job,)
    assert "restore" not in form.calls


@pytest.mark.parametrize("pdf", [False, True])
def test_concurrent_claim_is_per_base_and_does_not_replace_attempt(tmp_path, pdf, monkeypatch):
    store = ExportStore(tmp_path, "Beta")
    refresh_register(store, Form(store.base), PERIOD)
    job, = store.pending_pdfs()
    form = Form(store.base)
    entered, finish = Event(), Event()
    operation = "pdf" if pdf else "register"
    read = form.print_order if pdf else form.read_register

    def wait():
        entered.set()
        assert finish.wait(10)
        return read()

    def run(target):
        new = ExportStore(tmp_path, store.base)
        return fetch_pdf(new, target, job) if pdf else refresh_register(new, target, PERIOD)

    monkeypatch.setattr(form, "print_order" if pdf else "read_register", wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(run, form)
        try:
            assert entered.wait(10)
            active = attempt(store, operation)
            assert active["status"] == "running"
            contender = Form(store.base)
            with pytest.raises(ExportError, match="busy"):
                run(contender)
            assert not contender.calls and attempt(store, operation) == active
            refresh_register(ExportStore(tmp_path, "Gamma"), Form("Gamma"), PERIOD)
        finally:
            finish.set()
        task.result()
    assert attempt(store, operation)["status"] == "complete"
