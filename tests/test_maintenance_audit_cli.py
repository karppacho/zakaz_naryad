import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from zakaz import maintenance_audit
from zakaz.cli import app


def _snapshot(directory):
    hashes = {}
    for name in ("zakaz.db", "zakaz-pilot.db", "schedule.sqlite3"):
        data = name.encode()
        (directory / name).write_bytes(data)
        hashes[name] = hashlib.sha256(data).hexdigest()
    (directory / "backup-integrity.json").write_text(json.dumps({"files": hashes}))


@pytest.mark.parametrize("issue", ["missing", "corrupt", "error", "rejected", "ok"])
def test_audit_cli_uses_only_verified_copies_and_never_leaks_source(tmp_path, monkeypatch, issue):
    _snapshot(tmp_path)
    if issue == "missing":
        (tmp_path / "schedule.sqlite3").unlink()
    if issue == "corrupt":
        (tmp_path / "zakaz.db").write_bytes(b"PRIVATE")
    audit = SimpleNamespace(reasons={"path": 1} if issue == "rejected" else {"register": 2})
    locations = []

    async def verify(orders, reports, *, now):
        assert now.utcoffset() is not None
        assert orders.parent == reports.parent and orders.parent != tmp_path
        assert orders.read_bytes() == b"zakaz.db" and reports.read_bytes() == b"zakaz-pilot.db"
        assert (reports.parent / "drivematics-reports/schedule.sqlite3").read_bytes() == b"schedule.sqlite3"
        locations.append(orders.parent)
        if issue == "error":
            raise ValueError("PRIVATE")
        return audit

    verify_copy = AsyncMock(side_effect=verify)
    monkeypatch.setattr(maintenance_audit, "load_maintenance_audit", verify_copy)
    monkeypatch.setattr(maintenance_audit, "format_maintenance_audit", lambda result: "Проверка оснований")
    result = CliRunner().invoke(app, ["maintenance-audit", str(tmp_path)])
    assert result.exit_code == (0 if issue == "ok" else 1)
    assert "PRIVATE" not in result.output
    assert verify_copy.await_count == int(issue not in ("missing", "corrupt"))
    if issue in {"ok", "rejected"}:
        assert "Проверка оснований" in result.output
    assert all(not target.exists() for target in locations)
    assert not (tmp_path / "drivematics-reports").exists()
