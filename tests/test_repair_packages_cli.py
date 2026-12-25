"""Both auxiliary bases must pass independently; auditing never starts a collection."""

from datetime import UTC, datetime, timedelta

import pytest
from test_base_export import PERIOD, PLATE, Form
from typer.testing import CliRunner

from zakaz.base_export import ExportStore
from zakaz.base_export_forms import fetch_pdf, refresh_register
from zakaz.base_export_report import ReportSource, write_local_report
from zakaz.cli import app
from zakaz.one_c_search import FleetVehicle


def _check(root, since=PERIOD.first.isoformat()):
    return CliRunner().invoke(app, [
        "one-c", "audit-repair-packages", str(root),
        "--since", since, "--through", PERIOD.last.isoformat(),
    ])


def _package(root, base):
    since = datetime.now(UTC) - timedelta(minutes=5)
    store = ExportStore(root, base)
    form = Form(base)
    snapshot = refresh_register(store, form, PERIOD)
    fetch_pdf(store, form, store.pending_pdfs()[0])
    write_local_report(
        store, period=PERIOD, since=since,
        fleet=ReportSource(base, snapshot.checked_at, True, (FleetVehicle("001", PLATE, base),)),
        archive=ReportSource(base, snapshot.checked_at, True, (), period=PERIOD),
    )


@pytest.mark.parametrize("bases", [(), ("Beta",), ("Gamma",), ("Beta", "Gamma")])
def test_cli_checks_both_local_packages_without_creating_or_modifying_files(tmp_path, bases):
    for base in bases:
        _package(tmp_path, base)

    def files():
        return {p: p.read_bytes() if p.is_file() else None for p in tmp_path.rglob("*")}

    before = files()
    result = _check(tmp_path)
    assert result.exit_code == (0 if len(bases) == 2 else 1), result.output
    assert "Beta" in result.output and "Gamma" in result.output
    assert PLATE not in result.output and str(tmp_path) not in result.output
    assert files() == before


def test_cli_rejects_reversed_period_before_reading_any_package(tmp_path):
    assert _check(tmp_path, "2026-12-23").exit_code == 2
    assert not list(tmp_path.iterdir())
