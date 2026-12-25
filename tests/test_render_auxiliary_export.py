import hashlib
import json
import subprocess
import sys
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from tools.render_auxiliary_export import render
from zakaz.base_export import ExportError, ExportStore, Period, RegisterSnapshot
from zakaz.google_sheets import _HEADERS
from zakaz.one_c_search import OrderCandidate

PERIOD = Period(date(2026, 12, 1), date(2026, 12, 22))
PLATE = "А123ВС777"


def source(tmp_path, base="Beta"):
    store = ExportStore(tmp_path / "source", base)
    cars = tmp_path / f"{base}.json"
    records = [
        {"code": "001", "registration": PLATE, "model": base},
        {"code": "002", "registration": None, "model": None},
    ]
    cars.write_text(json.dumps({
        "base": base, "captured_at": datetime.now(UTC).isoformat(), "vehicles": records,
        "count": len(records), "source_rows": records,
        "source_rows_sha256": hashlib.sha256(json.dumps(records, ensure_ascii=False).encode()).hexdigest(),
    }), encoding="utf-8")
    orders = (
        OrderCandidate("001", "01.12.2026", PLATE, total=Decimal("0"), reason="Нулевой"),
        OrderCandidate("002", "22.12.2026 23:59:59", PLATE, total=Decimal("42.15"), reason="=Текст"),
        OrderCandidate("003", "20.12.2026", "В111АА777", reason="#N/A"),
        OrderCandidate("004", "12.12.2026", ""),
    )
    with store.attempt("register") as (attempt, started):
        store._commit(RegisterSnapshot(base, PERIOD, attempt, started, orders))
    return store, cars


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_journal_only_uses_all_rows_and_no_fake_archive_receipt(tmp_path, base):
    store, cars = source(tmp_path, base)
    before = {p.name: p.read_bytes() for p in store.directory.iterdir() if p.is_file()}
    out = tmp_path / "out"
    result = render(store, cars, out, PERIOD)
    assert result["rows"] == 4 and result["amount"] == "42.15"
    assert result["zero"] == 1 and result["blank"] == 2 and result["unmatched"] == 2
    assert result["archive"] is None and result["unindexed"] == 1
    assert before == {p.name: p.read_bytes() for p in store.directory.iterdir() if p.is_file()}
    assert len(list(out.iterdir())) == 2
    for path in out.iterdir():
        assert base in path.name and path.suffix == ".xlsx"
        book = load_workbook(path)
        assert book.properties.subject == base
        assert json.loads(book.properties.description)["archive"] is None
        sheet = book.active
        assert sheet.max_row == 5
        assert not any(c.data_type in {"f", "e"} for row in sheet for c in row)
        rows = list(sheet.values)
        if sheet.title == "Ремонты 1С":
            assert "без архива" in path.name
            assert rows[0] == _HEADERS
            assert rows[1] == (datetime(2026, 12, 22), PLATE, base, "=Текст", 42.15)
            assert rows[2][2:] == (None, "#N/A", None)
            assert "На сверку" in rows[3][3] and rows[3][-1] is None
            assert rows[4][-1] == 0
        else:
            assert rows[1][:4] == (datetime(2026, 12, 22, 23, 59, 59), "002", PLATE, "001")
            assert rows[3][1] == "004" and rows[3][2] is None
        book.close()
    with pytest.raises(FileExistsError):
        render(store, cars, out, PERIOD)


@pytest.mark.parametrize("problem", [
    "base", "period", "duplicate_code", "stale", "tampered", "alpha", "count", "raw", "projection",
])
def test_wrong_or_incomplete_sources_are_not_published(tmp_path, problem):
    store, cars = source(tmp_path, "Alpha" if problem == "alpha" else "Beta")
    fleet = json.loads(cars.read_bytes())
    period = PERIOD
    if problem == "base":
        fleet["base"] = "Gamma"
    elif problem == "count":
        fleet["count"] += 1
    elif problem == "raw":
        fleet["source_rows"][0]["model"] = "other"
        fleet["vehicles"][0]["model"] = "other"
    elif problem == "projection":
        fleet["vehicles"][0]["model"] = "other"
    elif problem == "duplicate_code":
        fleet["vehicles"][1]["code"] = "0 01"
        fleet["source_rows"][1]["code"] = "0 01"
        fleet["source_rows_sha256"] = hashlib.sha256(
            json.dumps(fleet["source_rows"], ensure_ascii=False).encode()
        ).hexdigest()
    elif problem == "period":
        period = Period(PERIOD.first, date(2026, 12, 21))
    elif problem == "stale":
        with pytest.raises(ExportError), store.attempt("register"):
            raise ExportError("stopped")
    elif problem == "tampered":
        register = store.directory / "register.json"
        register.write_bytes(register.read_bytes() + b" ")
    cars.write_text(json.dumps(fleet), encoding="utf-8")
    with pytest.raises(ExportError):
        render(store, cars, tmp_path / "out", period)
    assert not (tmp_path / "out").exists()


def test_standalone_command_uses_default_period_and_keeps_rows_private(tmp_path):
    store, cars = source(tmp_path, "Gamma")
    tool = Path(__file__).resolve().parents[1] / "tools/render_auxiliary_export.py"
    command = [sys.executable, "-I", "-B", "-X", "utf8", str(tool), str(store.root),
               "--base", store.base, "--fleet", str(cars), "--output", str(tmp_path / "out")]
    result = subprocess.run(command, cwd=tmp_path, capture_output=True, encoding="utf-8", check=True)
    assert PLATE not in result.stdout and not result.stderr
    controls = json.loads(result.stdout)
    assert controls["base"] == "Gamma" and controls["period"] == ["2026-12-01", "2026-12-22"]
    assert controls["rows"] == 4 and controls["archive"] is None
