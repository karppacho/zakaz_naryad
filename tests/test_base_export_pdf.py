"""Document content, per-base receipts, delayed jobs and failure stages."""

import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from test_base_export import BASES, HEADING, PERIOD, VEHICLE, Form, attempt, values
from test_one_c_pdf import printed_form

from zakaz.base_export import ExportError, ExportStore
from zakaz.base_export_forms import fetch_pdf, refresh_register


def prepare(root, base="Gamma"):
    store = ExportStore(root, base)
    refresh_register(store, Form(base), PERIOD)
    job, = store.pending_pdfs()
    return store, job


def test_separate_files_and_no_repeat_after_restart(tmp_path):
    saved = []
    for base in BASES:
        store, job = prepare(tmp_path, base)
        form = Form(base)
        path = fetch_pdf(store, form, job)
        assert form.calls == ["find", "print", "restore"] and form.tab == form.original
        assert path.parent == store.directory / "pdf"
        assert not store.pending_pdfs()
        saved.append(path)
        # Reopening an identical register does not invalidate a checked file.
        restarted = ExportStore(tmp_path, base)
        refresh_register(restarted, Form(base), PERIOD)
        assert not restarted.pending_pdfs()
        assert fetch_pdf(restarted, None, job) == path
    assert len(set(saved)) == len({p.read_bytes() for p in saved}) == 3


@pytest.mark.parametrize("tamper", ["pdf", "receipt", "both", "missing", "corrupt"])
def test_swapped_content_or_receipt_is_not_a_verified_file(tmp_path, tamper):
    store, job = prepare(tmp_path)
    path = fetch_pdf(store, Form(store.base), job)
    foreign, foreign_job = prepare(tmp_path, "Beta")
    other = fetch_pdf(foreign, Form(foreign.base), foreign_job)
    original = path.read_bytes()
    receipt = path.with_suffix(".json")
    if tamper in {"pdf", "both"}:
        path.write_bytes(other.read_bytes())
    if tamper in {"receipt", "both"}:
        receipt.write_bytes(other.with_suffix(".json").read_bytes())
    if tamper == "missing":
        receipt.unlink()
    if tamper == "corrupt":
        receipt.write_text("{", encoding="utf-8")
    restarted = ExportStore(tmp_path, store.base)
    assert restarted.pending_pdfs() == (job,)
    form = Form(store.base)
    assert fetch_pdf(restarted, form, job).read_bytes() == original
    assert form.calls == ["find", "print", "restore"]
    assert not restarted.pending_pdfs() and not foreign.pending_pdfs()


@pytest.mark.parametrize("bad", [
    {"number": "102"}, {"date": "17.11.2026 09:10:11"}, {"plate": "М501ОТ000"}, {"base": "Beta"},
])
@pytest.mark.parametrize("when", ["form", "download", "job"])
def test_document_identity_checked_at_each_stage(tmp_path, monkeypatch, bad, when):
    store, job = prepare(tmp_path)
    form = Form(store.base)
    key = replace(job.key, **bad)
    find, download = form.find_order, form.print_order
    if when == "form":
        monkeypatch.setattr(form, "find_order", lambda owner, _: find(owner, key))
    elif when == "download":
        monkeypatch.setattr(form, "print_order", lambda: replace(download(), key=key))
    with pytest.raises(ExportError, match="document|obsolete_job"):
        fetch_pdf(store, form, replace(job, key=key) if when == "job" else job)
    assert ("print" in form.calls) == (when == "download")
    assert form.tab == form.original
    assert store.pending_pdfs() == (job,)
    assert not (store.directory / "pdf").exists()


@pytest.mark.parametrize("bad_pdf", [
    b"not a pdf",
    printed_form(HEADING.replace("101", "102"), VEHICLE),
    printed_form(HEADING.replace("18.11", "17.11"), VEHICLE),
    printed_form(HEADING, "Гос. №: М501ОТ000"),
])
def test_bad_pdf_content_not_saved_and_retry_rechecks_route(tmp_path, bad_pdf):
    store, job = prepare(tmp_path)
    form = Form(store.base)
    form.pdf = bad_pdf
    with pytest.raises(ExportError, match="verify_pdf"):
        fetch_pdf(store, form, job)
    assert form.tab == form.original and not (store.directory / "pdf").exists()
    with pytest.raises(ExportError, match="route"):
        fetch_pdf(store, Form("Alpha"), job)
    assert store.pending_pdfs() == (job,)
    assert fetch_pdf(store, Form(store.base), job).is_file()


@pytest.mark.parametrize(("name", "stage"), [
    ("find_order", "search"), ("print_order", "print"), ("restore", "restore"),
])
def test_distinct_failure_stages_no_browser_details_or_partial_file(tmp_path, name, stage, monkeypatch):
    store, job = prepare(tmp_path)
    form = Form(store.base)
    monkeypatch.setattr(form, name, Mock(side_effect=RuntimeError("secret browser payload")))
    with pytest.raises(ExportError, match=stage):
        fetch_pdf(store, form, job)
    record = attempt(store, "pdf")
    assert record["status"] == "failed" and record["stage"] == stage
    assert "secret" not in json.dumps(record)
    assert store.pending_pdfs() == (job,)
    assert not (store.directory / "pdf").exists()


def test_corrected_register_rejects_delayed_job_even_if_order_equality_ignores_reason(tmp_path):
    store, old = prepare(tmp_path)
    old_file = fetch_pdf(store, Form(store.base), old)
    refresh_register(store, Form(store.base, values(reason="Исправление")), PERIOD)
    new, = store.pending_pdfs()
    assert new.key == old.key and new.revision != old.revision
    form = Form(store.base)
    with pytest.raises(ExportError, match="obsolete_job"):
        fetch_pdf(store, form, old)
    assert not form.calls
    assert fetch_pdf(store, form, new) != old_file and old_file.is_file()


def test_failed_return_to_original_form_never_commits(tmp_path, monkeypatch):
    store, job = prepare(tmp_path)
    form = Form(store.base)
    monkeypatch.setattr(form, "restore", lambda *_: None)
    with pytest.raises(ExportError, match="restore"):
        fetch_pdf(store, form, job)
    assert store.pending_pdfs() == (job,)
    before = store.snapshot()
    with pytest.raises(ExportError, match="restore"):
        fresh = Form(store.base)
        monkeypatch.setattr(fresh, "restore", lambda *_: None)
        refresh_register(store, fresh, PERIOD)
    assert store.snapshot() == before


@pytest.mark.parametrize("event", ["failed", "interrupted", "changed"])
def test_stale_snapshot_cannot_feed_new_or_previously_queued_pdf_jobs(tmp_path, event):
    store, job = prepare(tmp_path)
    if event == "failed":
        with pytest.raises(ExportError, match="route"):
            refresh_register(store, Form("Alpha"), PERIOD)
    elif event == "interrupted":
        state = attempt(store, "register")
        state["status"] = "running"
        (store.directory / "register.attempt.json").write_text(json.dumps(state), encoding="utf-8")
    else:
        path = store.directory / "register.json"
        register = json.loads(path.read_bytes())
        register["rows"][0]["mileage"] += 1
        path.write_text(json.dumps(register), encoding="utf-8")
    restarted = ExportStore(tmp_path, store.base)
    assert restarted.snapshot().rows
    form = Form(store.base)
    with pytest.raises(ExportError, match="register"):
        restarted.pending_pdfs()
    with pytest.raises(ExportError, match="register"):
        fetch_pdf(restarted, form, job)
    assert not form.calls
    refresh_register(restarted, form, PERIOD)
    assert restarted.pending_pdfs() == (job,)


def test_zero_padded_hour_does_not_schedule_a_second_download(tmp_path):
    store, job = prepare(tmp_path)
    path = fetch_pdf(store, Form(store.base), job)
    form = Form(store.base)
    stamp, *fields = form.rows[0]
    form.rows = ((stamp.replace(" 9:", " 09:"), *fields),)
    refresh_register(store, form, PERIOD)
    assert store.pending_pdfs() == ()
    assert fetch_pdf(store, None, job) == path


def test_stop_during_print_restores_original_and_does_not_lose_job(tmp_path, monkeypatch):
    store, job = prepare(tmp_path)
    form = Form(store.base)
    monkeypatch.setattr(form, "print_order", Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        fetch_pdf(store, form, job)
    assert form.tab == form.original and attempt(store, "pdf")["status"] == "stopped"
    restarted = ExportStore(tmp_path, store.base)
    assert restarted.pending_pdfs() == (job,)
    assert fetch_pdf(restarted, Form(store.base), job).is_file()
    assert restarted.pending_pdfs() == ()
