import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest
from test_base_export import HEADING, PERIOD, PLATE, VEHICLE, Form, values
from test_one_c_pdf import printed_form
from typer.testing import CliRunner

from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_forms import fetch_pdf, refresh_register
from zakaz.cli import app
from zakaz.fleet_store import (
    _REGISTER,
    _REGISTER_ATTEMPT,
    _REGISTER_PARTIAL,
    REGISTER_UNINDEXED_BY_DAY,
    _summary,
)
from zakaz.one_c_search import OrderCandidate
from zakaz.repair_period_audit import audit_alpha, audit_auxiliary

STAMP = datetime(2026, 12, 23, 8, tzinfo=UTC).isoformat()
DECEMBER = Period(date(2026, 12, 1), date(2026, 12, 22))


def backup(directory, *, counters=True, partial=False, wrong_pdf=False):
    path = directory / "zakaz.db"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE service_meta(key TEXT PRIMARY KEY, value TEXT)")
        db.execute("CREATE TABLE fleet_orders(plate TEXT,number TEXT,order_date TEXT,summary TEXT,pdf BLOB)")
        marks = {_REGISTER: STAMP, _REGISTER_ATTEMPT: STAMP}
        if partial:
            marks[_REGISTER_PARTIAL] = STAMP
        if counters:
            marks[REGISTER_UNINDEXED_BY_DAY] = json.dumps({
                "version": 1, "register_at": STAMP, "total": 2,
                "days": {"2026-12-01": 1, "2026-12-23": 1},
            })
        db.executemany("INSERT INTO service_meta VALUES(?,?)", marks.items())
        for n, day, value in [
            ("101", "30.11.2026 23:59:59", Decimal(500)),
            ("102", "01.12.2026 00:00:00", Decimal(0)),
            ("103", "02.12.2026 10:00:00", Decimal("12.34")),
            ("104", "22.12.2026 23:59:59", None),
            ("105", "23.12.2026 00:00:00", Decimal(101)),
        ]:
            order = OrderCandidate(n, day, PLATE, total=value)
            text = f"ЗАКАЗ-НАРЯД № {n} от {day.split()[0]}"
            pdf = printed_form(HEADING if wrong_pdf and n == "102" else text, VEHICLE)
            db.execute("INSERT INTO fleet_orders VALUES(?,?,?,?,?)", (PLATE, n, day, _summary(order), pdf))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    (directory / "backup-integrity.json").write_text(json.dumps({"files": {"zakaz.db": digest}}))


def test_inclusive_period_keeps_blank_and_zero_distinct_and_checks_the_actual_pdf(tmp_path):
    backup(tmp_path, wrong_pdf=True)
    stats = audit_alpha(tmp_path, DECEMBER)
    assert (stats.indexed, stats.vehicles, stats.verified, stats.unindexed) == (3, 1, 2, 1)
    assert (stats.blank, stats.zero, stats.amount) == (1, 1, Decimal("12.34"))
    assert not stats.complete
    day = date(2026, 12, 22)
    result = audit_alpha(tmp_path, Period(day, day))
    assert result.complete and result.indexed == result.verified == result.blank == 1


def test_pre_upgrade_snapshot_does_not_claim_full_coverage(tmp_path):
    backup(tmp_path, counters=False)
    status = audit_alpha(tmp_path, DECEMBER)
    assert status.unindexed is None and not status.complete
    assert status.indexed == status.verified == 3
    result = CliRunner().invoke(app, [
        "one-c", "audit-repairs", str(tmp_path), "--base", "Alpha",
        "--since", "2026-12-01", "--through", "2026-12-22",
    ])
    assert result.exit_code == 1 and "неизвестно" in result.output
    assert "3 из 3" in result.output and PLATE not in result.output


@pytest.mark.parametrize("bad", ["partial", "sha"])
def test_unverified_or_partial_snapshot_rejected(tmp_path, bad):
    backup(tmp_path, partial=bad == "partial")
    if bad == "sha":
        (tmp_path / "zakaz.db").write_bytes(b"edited")
    with pytest.raises(ValueError):
        audit_alpha(tmp_path, DECEMBER)


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_auxiliary_period_needs_every_pdf_and_no_unlinked_record(tmp_path, base):
    store = ExportStore(tmp_path, base)
    form = Form(base)
    refresh_register(store, form, PERIOD)
    before = audit_auxiliary(store, PERIOD)
    assert before.indexed == 1 and before.verified == 0 and not before.complete
    path = fetch_pdf(store, form, store.pending_pdfs()[0])
    assert audit_auxiliary(store, PERIOD).complete
    with pytest.raises(ExportError):
        audit_auxiliary(store, DECEMBER)
    path.write_bytes(b"broken")
    assert not audit_auxiliary(store, PERIOD).complete
    # The native boundary scan for a non-indexable vehicle retains only
    # number and date, not the raw vehicle text or amounts from the export.
    class UnindexedLast(Form):
        def read_register(self):
            document = super().read_register()
            last = document.last["rows"][0]
            document.last["rows"] = [{"plate": "", "number": last["number"], "date": last["date"]}]
            return document

    refresh_register(store, UnindexedLast(base, values(), values("102", plate="нет ГРЗ")), PERIOD)
    result = audit_auxiliary(store, PERIOD)
    assert result.unindexed == 1 and not result.complete
