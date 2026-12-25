"""Local five-column workbook, independent archives, and last-good replacement."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from openpyxl import load_workbook
from test_base_export import BASES, DAY, PERIOD, PLATE, Form, attempt, values
from test_repair_merge import ARCHIVE, TOTAL

from zakaz.base_export import ExportError, ExportStore, Period
from zakaz.base_export_forms import refresh_register
from zakaz.base_export_report import ReportSource, write_local_report
from zakaz.google_sheets import _HEADERS
from zakaz.one_c_search import FleetVehicle


def sample(root, base):
    store = ExportStore(root, base)
    since = datetime.now(UTC) - timedelta(minutes=5)
    register = Form(base, values("101", "Нулевой ремонт"), values("102", "Без суммы", ""),
                    values("103", "=Текст", str(TOTAL)), values("104", "Спорный", "200", "без номера"),
                    values("105", "Сумма из архива", ""))
    snapshot = refresh_register(store, register, PERIOD)
    archive = replace(ARCHIVE, registration=PLATE, model=base, number="103", day=DAY)
    alternate = replace(archive, number="105", sha="b" * 64, source_id="second")
    unknown = replace(archive, number=None, sha="c" * 64, source_id="third")
    return store, dict(
        period=PERIOD, since=since,
        fleet=ReportSource(base, snapshot.checked_at, True, (FleetVehicle("001", PLATE, base),)),
        archive=ReportSource(base, snapshot.checked_at, True, (archive, archive, alternate, unknown)),
    )


def test_local_report_matches_alpha_shape_and_counts(tmp_path):
    paths = []
    for base in BASES:
        store, inputs = sample(tmp_path, base)
        result = write_local_report(store, **inputs)
        output = result.export
        assert output.checked_at == store.snapshot().checked_at
        assert len(output.register) == 5 and len(output.rows) == 6
        assert len(store.pending_pdfs()) == 4  # unmatched registration cannot enter a PDF lookup
        assert output.stats.duplicate_attachments == 1
        assert output.stats.matched_register == 2 and output.stats.filled_register_totals == 1
        assert output.stats.review_rows == 2
        assert sum(r[4] for r in output.rows if r[4] is not None) == 2 * TOTAL
        assert len({j.key for j in store.pending_pdfs()}) == 4
        book = load_workbook(result.path)
        assert book.sheetnames == ["Ремонты 1С"]
        assert book.properties.subject == base
        sheet = book.active
        assert tuple(c.value for c in sheet[1]) == _HEADERS
        assert sheet.max_column == 5 and sheet.max_row == 7
        rows = list(sheet.iter_rows(min_row=2, values_only=True))
        assert {r[2] for r in rows if r[2]} == {base}
        amounts = {r[3]: r[4] for r in rows}
        assert amounts["Нулевой ремонт"] == 0 and amounts["Без суммы"] is None
        assert amounts["=Текст"] == amounts["Сумма из архива"] == float(TOTAL)
        assert all(cell.data_type != "f" for values_row in sheet for cell in values_row)
        assert sum("На сверку" in r[3] and r[4] is None for r in rows) == 2
        book.close()
        paths.append(result.path)
    assert len(set(paths)) == 3 and all(path.is_file() for path in paths)


@pytest.mark.parametrize("kind", ["archive", "fleet"])
@pytest.mark.parametrize("bad", [
    {"base": "Alpha"}, {"complete": False},
    {"checked_at": datetime(2000, 1, 1, tzinfo=UTC)},
])
def test_foreign_incomplete_or_stale_source_never_replaces_local_report(tmp_path, kind, bad):
    store, inputs = sample(tmp_path, "Gamma")
    path = write_local_report(store, **inputs).path
    previous = path.read_bytes()
    inputs[kind] = replace(inputs[kind], **bad)
    with pytest.raises(ExportError):
        write_local_report(store, **inputs)
    assert path.read_bytes() == previous


def test_rejected_refresh_blocks_new_report_but_keeps_previous(tmp_path):
    store, inputs = sample(tmp_path, "Beta")
    path = write_local_report(store, **inputs).path
    previous = path.read_bytes()
    with pytest.raises(ExportError):
        refresh_register(store, Form("Alpha"), PERIOD)
    with pytest.raises(ExportError, match="register"):
        write_local_report(store, **inputs)
    assert path.read_bytes() == previous


@pytest.mark.parametrize("change", ["archive_day", "period", "since"])
def test_report_requires_the_requested_period_and_fresh_register(tmp_path, change):
    store, inputs = sample(tmp_path, "Beta")
    next_day = DAY + timedelta(days=1)
    if change == "archive_day":
        source = inputs["archive"]
        inputs["archive"] = replace(source, rows=(replace(source.rows[0], day=next_day),))
    elif change == "period":
        inputs["period"] = Period(DAY, next_day)
    else:
        inputs["since"] = store.snapshot().checked_at + timedelta(seconds=1)
    with pytest.raises(ExportError, match="register|archive_period"):
        write_local_report(store, **inputs)
    assert not (store.directory / "repairs.xlsx").exists()


def test_local_publication_failure_preserves_both_bases_and_retry(tmp_path, monkeypatch):
    first, a = sample(tmp_path, "Beta")
    other, b = sample(tmp_path, "Gamma")
    a_path = write_local_report(first, **a).path
    b_path = write_local_report(other, **b).path
    originals = (a_path.read_bytes(), b_path.read_bytes())
    original_replace = Path.replace

    def refuse(path, target):
        if target == a_path:
            raise PermissionError("locked")
        return original_replace(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", refuse)
        with pytest.raises(PermissionError):
            write_local_report(first, **a)
    assert attempt(first, "report")["status"] == "failed"
    assert (a_path.read_bytes(), b_path.read_bytes()) == originals
    assert write_local_report(first, **a).path == a_path
    assert attempt(first, "report")["status"] == "complete"
