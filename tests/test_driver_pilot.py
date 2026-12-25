import json
from dataclasses import replace
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from openpyxl import load_workbook
from test_contract_check_pilot import _snapshot
from typer.testing import CliRunner

from zakaz import contract_check_pilot as pilot
from zakaz.cli import app
from zakaz.contract_check import check_contract_package
from zakaz.contract_check_collection import save_browser_package
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_source import BASES, MOSCOW
from zakaz.contract_drivers import verify_driver_export

NOW = datetime(2026, 12, 18, 12, tzinfo=MOSCOW)
NAME = "Тестов Иван Сергеевич"


def capture(base, now=NOW, *, comment="=X9"):
    package = _snapshot(base, now, expired=True)
    package.lists.drivers = verify_driver_export(
        "Код\tФИО\tУсловия работы\tКомментарий\tРабота с задолженностью → Комментарий\n"
        f"1\t{NAME}\t{base} тест\tлишнее поле\t{comment}",
        base=base, attempt_id=package.lists.statuses.witness.attempt_id, captured_at=now,
        visible=((NAME,),), columns=("ФИО",),
    )
    return package


class Reader:
    def __init__(self, missing=None):
        self.bases = []
        self.missing = missing

    async def collect_contract_base(self, base, *, with_drivers):
        assert with_drivers
        self.bases.append(base)
        package = capture(base)
        if base == self.missing:
            package.lists.drivers = None
        return package


async def test_temporary_driver_filters_require_explicit_one_shot_request(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "_today", lambda: NOW)
    cli = CliRunner()
    request = ["contract-collect", str(tmp_path), "--once", "--temporary-driver-filters"]
    assert cli.invoke(app, request).exit_code != 0
    assert not list(tmp_path.iterdir())
    assert cli.invoke(app, [*request, "--with-drivers"]).exit_code == 0
    run = tmp_path / NOW.date().isoformat()
    assert (run / "requested-drivers-temporary-filters-once").is_file()
    assert not (run / "requested-drivers-once").exists()
    assert cli.invoke(app, ["contract-collect", str(tmp_path), "--with-drivers"]).exit_code != 0

    class TemporaryReader(Reader):
        async def collect_contract_base(self, base, *, with_drivers, temporary_driver_filters):
            assert temporary_driver_filters is True
            return await super().collect_contract_base(base, with_drivers=with_drivers)

    reader = TemporaryReader()
    assert await pilot.run_requested_pilot(reader, tmp_path, NOW.date())
    assert not await pilot.run_requested_pilot(reader, tmp_path, NOW.date())
    assert reader.bases == list(BASES)
    assert len(list(run.glob("*.xlsx"))) == 1 and not (run / "delivery.json").exists()


@pytest.mark.parametrize("bad", ["other_base", "wrong_attempt", "yesterday", "before_pair", "future"])
def test_driver_source_must_belong_to_current_capture(tmp_path, bad):
    package = capture("Beta")
    changes = {
        "other_base": {"base": "Alpha"}, "wrong_attempt": {"attempt_id": uuid4().hex},
        "yesterday": {"captured_at": NOW - timedelta(days=1)},
        "before_pair": {"captured_at": NOW - timedelta(minutes=1)},
        "future": {"captured_at": NOW + timedelta(hours=1)},
    }
    package.lists.drivers = replace(package.lists.drivers, **changes[bad])
    with pytest.raises(ValueError):
        save_browser_package(tmp_path, package, base="Beta", now=NOW)
    assert not list(tmp_path.iterdir())


def test_legacy_to_driver_snapshot_no_fake_change_replay_and_tamper(tmp_path):
    history = tmp_path / "history.sqlite3"
    base = "Alpha"
    # Keep the contract's end date unchanged: the fixture derives it from stamp.
    for idx, stamp in enumerate([NOW - timedelta(minutes=1), NOW, NOW + timedelta(minutes=1)]):
        package = _snapshot(base, stamp, expired=True) if not idx else capture(base, stamp, comment=str(idx))
        manifest = save_browser_package(tmp_path, package, base=base, now=stamp)
        metadata = json.loads(manifest.read_text(encoding="utf-8"))
        assert metadata["version"] == (3 if idx else 2)
        report = check_contract_package(manifest, base=base, history=history, now=stamp)
        assert report["complete"]
        if idx:
            assert report["drivers_read"] == 1
            assert report["changes"]["unchanged_open_count"] == 1
            assert not report["changes"]["changed"]
            assert check_contract_package(manifest, base=base, history=history, now=stamp) == report
            entry = ContractCheckHistory(history).get_run(base, report["run_id"])
            assert entry["exports"]["drivers"]["row_count"] == 1
            assert "driver_details" not in json.dumps(entry)
            assert "driver_details" not in json.dumps(report)
    projected = manifest.parent / "drivers.tsv"
    assert "лишнее поле" not in projected.read_text(encoding="utf-8")
    projected.write_bytes(projected.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="изменился"):
        check_contract_package(manifest, base=base, history=history, now=stamp)
    assert ContractCheckHistory(history).latest_run(base) == entry


@pytest.mark.parametrize("missing", [None, "Beta"])
async def test_driver_request_and_excel_without_delivery_or_retries(tmp_path, monkeypatch, missing):
    monkeypatch.setattr(pilot, "_today", lambda: NOW)
    day = NOW.date()
    run = tmp_path / day.isoformat()
    result = CliRunner().invoke(app, ["contract-collect", str(tmp_path), "--once", "--with-drivers"])
    assert result.exit_code == 0
    assert (run / "requested-drivers-once").is_file()
    assert not (run / "requested-once").exists()
    for once in [False, True]:
        with pytest.raises(ValueError, match="другом режиме"):
            pilot.request_contract_pilot(tmp_path, day, once=once)
    reader = Reader(missing)
    assert await pilot.run_requested_pilot(reader, tmp_path, day) == (missing is None)
    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert reader.bases == list(BASES)
    assert not (run / "delivery.json").exists()
    if missing:
        assert not list(run.glob("*.xlsx"))
        assert ContractCheckHistory(tmp_path / "history.sqlite3").latest_run(missing) is None
        assert (run / "Gamma" / "report.json").is_file()
        return
    path, = run.glob("*.xlsx")
    book = load_workbook(path)
    assert book.sheetnames == ["Сводка", *BASES]
    assert book["Сводка"]["A5"].value == 3
    for base in BASES:
        assert book[base]["N6"].value == f"{base} тест"
        assert book[base]["O6"].value == "=X9" and book[base]["O6"].data_type == "s"
    book.close()
    with pytest.raises(FileExistsError):
        pilot.export_expiry_report(tmp_path, day)
    path.unlink()
    replay = CliRunner().invoke(app, ["contract-expiry-xlsx", str(tmp_path), day.isoformat()])
    assert replay.exit_code == 0 and path.is_file()
    assert reader.bases == list(BASES)
    state = run / "Gamma" / "state.json"
    projected = state.parent / json.loads(state.read_text(encoding="utf-8"))["package"] / "drivers.tsv"
    projected.write_bytes(projected.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="изменился"):
        pilot.export_expiry_report(tmp_path, day)
    state.write_text('{"status":"retry"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Gamma"):
        pilot.export_expiry_report(tmp_path, day)
