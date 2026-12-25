"""Reconcile local, independently sourced Beta and Gamma packages without network access."""

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook
from test_base_export import PLATE, VEHICLE, Form, values
from test_one_c_pdf import printed_form
from test_repair_merge import ARCHIVE, TOTAL

from zakaz import base_export, base_export_report
from zakaz.base_export import ExportError, ExportStore, Period, _job
from zakaz.base_export_audit import audit_packages, format_package_audit
from zakaz.base_export_forms import refresh_register
from zakaz.base_export_report import ReportSource, write_local_report
from zakaz.one_c_search import FleetVehicle

PERIOD = Period(date(2026, 12, 1), date(2026, 12, 22))


def package(root, base, *, unknown=False):
    store = ExportStore(root, base)
    rows = [
        ("01.12.2026 00:00:00", *values("101", "Ноль")[1:]),
        ("02.12.2026 12:00:00", *values("102", "Без суммы", "")[1:]),
        ("22.12.2026 23:59:59", *values("103", "=Текст", "")[1:]),
    ]
    if unknown:
        rows.insert(1, values("104", plate="нет ГРЗ"))
        rows[1] = ("01.12.2026 11:00:00", *rows[1][1:])
    snapshot = refresh_register(store, Form(base, *rows), PERIOD)
    for row in snapshot.rows:
        if row.plate:
            data = printed_form(f"ЗАКАЗ-НАРЯД № {row.number} от {row.date.split()[0]}", VEHICLE, base)
            store._save_pdf(_job(base, row), row, data)
    source = replace(ARCHIVE, registration=PLATE, model=base, number="103", day=PERIOD.last)
    car = FleetVehicle("001", PLATE, base, "1234567890", "SECRET-VIN")
    inputs = dict(
        period=PERIOD, since=snapshot.checked_at - timedelta(seconds=1),
        fleet=ReportSource(base, snapshot.checked_at, True, (car,)),
        archive=ReportSource(base, snapshot.checked_at, True, (source, source), period=PERIOD),
    )
    write_local_report(store, **inputs)
    return store, inputs


def test_full_checks_both_ends_all_orders_totals_and_anonymous_receipts(tmp_path):
    for base in ("Beta", "Gamma"):
        package(tmp_path, base)
    results = audit_packages(tmp_path, PERIOD)
    assert [r.base for r in results] == ["Beta", "Gamma"]
    for result in results:
        assert result.complete and result.register.verified == result.register.indexed == 3
        assert result.register.zero == 1 and result.register.blank == 2
        controls = result.controls
        assert controls.rows == 3 and controls.zero == controls.blank == 1
        assert controls.amount == TOTAL and controls.duplicates == controls.filled == controls.matched == 1
        text = format_package_audit(result)
        assert "3 из 3" in text and "112.50" in text and result.base in text
        receipt = (tmp_path / result.base / "report.attempt.json").read_text()
        for field in (PLATE, "SECRET-VIN", "1234567890", "=Текст"):
            assert field not in text and field not in str(json.loads(receipt))


@pytest.mark.parametrize("failure", ["missing", "sheet", "receipt", "tampered", "pdf", "register", "stale", "attempt"])
def test_partial_or_stale_book_never_masks_other_base(tmp_path, failure):
    package(tmp_path, "Gamma")
    if failure != "missing":
        store, _ = package(tmp_path, "Beta")
        root = store.directory
        if failure == "sheet":
            (root / "repairs.xlsx").write_bytes((tmp_path / "Gamma" / "repairs.xlsx").read_bytes())
        elif failure == "receipt":
            (root / "report.attempt.json").write_bytes(b"[]")
        elif failure == "tampered":
            path = root / "report.attempt.json"
            receipt = json.loads(path.read_bytes())
            receipt["controls"]["blank"] = 0
            path.write_text(json.dumps(receipt), encoding="utf-8")
        elif failure == "pdf":
            next((root / "pdf").glob("*.pdf")).unlink()
        elif failure == "register":
            (root / "register.json").write_bytes(b"{}")
        elif failure == "stale":
            refresh_register(store, Form(store.base, ("01.12.2026", *values()[1:])), PERIOD)
        elif failure == "attempt":
            with pytest.raises(KeyboardInterrupt), store.attempt("report"):
                raise KeyboardInterrupt
    beta, gamma = audit_packages(tmp_path, PERIOD)
    assert not beta.complete and gamma.complete
    assert "Beta" in format_package_audit(beta)
    if failure == "pdf":
        assert beta.register.verified == 2 and beta.controls.rows == 3
    if failure == "missing":
        assert not (tmp_path / "Beta").exists()


@pytest.mark.parametrize("failure", [
    "unindexed", "ambiguous", "archive_unknown", "archive_early", "archive_car", "review", "period",
])
def test_qualified_sources_and_all_rows_required(tmp_path, failure):
    store, inputs = package(tmp_path, "Beta", unknown=failure == "unindexed")
    if failure == "ambiguous":
        fleet = inputs["fleet"]
        inputs["fleet"] = replace(fleet, rows=(*fleet.rows, replace(fleet.rows[0], code="002")))
    elif failure == "archive_unknown":
        inputs["archive"] = replace(inputs["archive"], rows=(), period=None)
    elif failure == "archive_early":
        stamp = datetime(2026, 12, 22, 20, 59, 59, tzinfo=UTC)
        inputs["since"] = stamp
        inputs["archive"] = replace(inputs["archive"], checked_at=stamp)
    elif failure == "archive_car":
        archive = inputs["archive"]
        inputs["archive"] = replace(archive, rows=(replace(archive.rows[0], vehicle_code="002"),))
    elif failure == "review":
        archive = inputs["archive"]
        inputs["archive"] = replace(archive, rows=(replace(archive.rows[0], day=None),))
    write_local_report(store, **inputs)
    period = Period(PERIOD.first, PERIOD.first) if failure == "period" else PERIOD
    result = audit_packages(tmp_path, period)[0]
    assert not result.complete
    if failure == "unindexed":
        assert result.register.unindexed == 1 and result.controls.rows == 4
    if failure == "ambiguous":
        assert result.controls.unmatched == 3


def test_silent_same_count_substitution_in_merge_not_certified(tmp_path, monkeypatch):
    store, inputs = package(tmp_path, "Beta")
    original = base_export_report._build

    def substitute(*args):
        result = original(*args)
        return replace(result, rows=(result.rows[0], result.rows[0], result.rows[2]))

    monkeypatch.setattr(base_export_report, "_build", substitute)
    with pytest.raises(ExportError, match="coverage"):
        write_local_report(store, **inputs)
    assert not audit_packages(tmp_path, PERIOD)[0].complete


def test_refused_final_receipt_preserves_last_good_book_and_allows_restart(tmp_path, monkeypatch):
    store, inputs = package(tmp_path, "Beta")
    path = store.directory / "repairs.xlsx"
    previous = path.read_bytes()
    original = base_export.atomic_write
    inputs["archive"] = replace(inputs["archive"], rows=())

    def refuse(path, data):
        if path.name == "report.attempt.json" and json.loads(data)["status"] == "complete":
            raise PermissionError
        original(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(base_export, "atomic_write", refuse)
        with pytest.raises(PermissionError):
            write_local_report(store, **inputs)
    assert previous == path.read_bytes()
    assert not audit_packages(tmp_path, PERIOD)[0].complete
    write_local_report(ExportStore(tmp_path, "Beta"), **inputs)
    result = audit_packages(tmp_path, PERIOD)[0]
    assert result.complete and result.controls.blank == 2 and result.controls.amount == 0


@pytest.mark.parametrize("failure", ["archive", "fleet"])
def test_wrong_archive_period_or_duplicate_car_codes_rejected(tmp_path, failure):
    store, inputs = package(tmp_path, "Gamma")
    if failure == "archive":
        inputs["archive"] = replace(inputs["archive"], period=Period(PERIOD.first, PERIOD.first))
    else:
        fleet = inputs["fleet"]
        inputs["fleet"] = replace(fleet, rows=(*fleet.rows, replace(fleet.rows[0], code="0\u00a001")))
    with pytest.raises(ExportError, match="fleet|archive_period"):
        write_local_report(store, **inputs)
    assert not audit_packages(tmp_path, PERIOD)[1].complete


def test_grouping_spaces_in_fleet_and_archive_codes_are_not_different_cars(tmp_path):
    store, inputs = package(tmp_path, "Gamma")
    fleet, archive = inputs["fleet"], inputs["archive"]
    inputs["fleet"] = replace(fleet, rows=(replace(fleet.rows[0], code="1\u00a0234 567"),))
    inputs["archive"] = replace(archive, rows=(replace(archive.rows[0], vehicle_code="1234\u202f567"),))
    write_local_report(store, **inputs)
    result = audit_packages(tmp_path, PERIOD)[1]
    assert result.complete and result.controls.archive_unmatched == 0


@pytest.mark.parametrize("change", ["drop", "duplicate", "formula", "date", "model", "zero", "column", "base"])
def test_generated_workbook_checked_before_replacement(tmp_path, monkeypatch, change):
    store, inputs = package(tmp_path, "Beta")
    path = store.directory / "repairs.xlsx"
    previous = path.read_bytes()
    original = base_export_report._workbook

    def broken(*args):
        book = load_workbook(BytesIO(original(*args)))
        sheet = book.active
        if change == "drop":
            sheet.delete_rows(2)
        elif change == "duplicate":
            sheet.append([c.value for c in sheet[2]])
        elif change == "base":
            book.properties.subject = "Gamma"
        else:
            cell, value = {
                "formula": ("D2", "=Текст"), "date": ("A2", datetime(2026, 12, 23, tzinfo=None)),
                "model": ("C2", "другая"), "zero": ("E3", Decimal(0)), "column": ("F2", "лишняя"),
            }[change]
            sheet[cell] = value
        stream = BytesIO()
        book.save(stream)
        return stream.getvalue()

    with monkeypatch.context() as patch:
        patch.setattr(base_export_report, "_workbook", broken)
        with pytest.raises(ExportError):
            write_local_report(store, **inputs)
    assert path.read_bytes() == previous
    assert not audit_packages(tmp_path, PERIOD)[0].complete
    write_local_report(store, **inputs)
    assert audit_packages(tmp_path, PERIOD)[0].complete
