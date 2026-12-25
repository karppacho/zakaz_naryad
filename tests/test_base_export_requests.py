import asyncio
import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
from typer.testing import CliRunner

from zakaz import base_export_requests as server
from zakaz.base_export import ExportError, Period
from zakaz.cli import app
from zakaz.config import Settings
from zakaz.repair_period_audit import PeriodAudit

WINDOW = Period(date(2026, 12, 1), date(2026, 12, 22))


def test_auxiliary_exports_are_inert_by_default_and_need_reader(tmp_path):
    assert Settings(_env_file=None, one_c_read_enabled=True).one_c_aux_export_dir is None
    with pytest.raises(ValueError):
        Settings(_env_file=None, one_c_aux_export_dir=tmp_path)
    with pytest.raises(ValueError):
        server.request_collection(tmp_path, "Gamma", WINDOW)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("kind", ["ok", "resume", "partial", "busy", "unexpected", "expired", "invalid"])
async def test_one_request_targets_exact_worker_period_and_never_replays(tmp_path, monkeypatch, kind):
    reader = object()
    success = kind in {"ok", "resume"}
    record = PeriodAudit("Beta", WINDOW, datetime.now(UTC), 3, 2, 3 if success else 2, 0, 0, 1, Decimal("10"))
    collect = AsyncMock(return_value=record)
    if kind == "busy":
        collect.side_effect = ExportError("busy")
    elif kind == "unexpected":
        collect.side_effect = RuntimeError("PRIVATE")
    monkeypatch.setattr(server, "collect_period", collect)
    tickets = []
    now = datetime(2026, 12, 23, 12, tzinfo=UTC)
    monkeypatch.setattr(server, "_now", lambda: now)

    async def tick(_):
        nonlocal now
        if tickets:
            raise asyncio.CancelledError
        with pytest.raises(ValueError):
            server.request_collection(tmp_path, "Alpha", WINDOW)
        target = server.request_collection(tmp_path, "Beta", WINDOW, resume=kind == "resume")
        tickets.append(target)
        assert not target.exists()
        with pytest.raises(ValueError):
            server.request_collection(tmp_path, "Gamma", WINDOW)
        if kind == "expired":
            now += timedelta(days=1)
        if kind == "invalid":
            request = next(tmp_path.rglob("*.request"))
            payload = json.loads(request.read_bytes())
            payload["base"] = "../Alpha"
            request.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(asyncio.CancelledError):
        await server.serve_exports(reader, tmp_path, sleep=tick)
    report = json.loads(tickets[0].read_bytes())
    assert report["state"] == ("complete" if success else "partial" if kind == "partial" else "failed")
    assert "PRIVATE" not in repr(report)
    if kind in {"expired", "invalid"}:
        collect.assert_not_called()
    else:
        collect.assert_awaited_once_with(reader, tmp_path, "Beta", WINDOW, resume=kind == "resume")
    assert not (tmp_path / "waiting").exists()
    assert not list(tmp_path.rglob("*.ready"))
    with pytest.raises(ValueError):
        server.request_collection(tmp_path, "Beta", WINDOW)
    with pytest.raises(asyncio.CancelledError):
        await server.serve_exports(reader, tmp_path, sleep=tick)
    assert collect.await_count <= 1


async def test_cancelled_before_claim_does_not_run_on_restart(tmp_path, monkeypatch):
    collect = AsyncMock()
    monkeypatch.setattr(server, "collect_period", collect)
    pending = []

    async def interrupt(_):
        if not pending:
            pending.append(server.request_collection(tmp_path, "Gamma", WINDOW))
        raise asyncio.CancelledError

    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await server.serve_exports(object(), tmp_path, sleep=interrupt)
    collect.assert_not_called()
    assert not pending[0].exists()


def test_no_implicit_worker_start_from_request_cli(tmp_path):
    outcome = CliRunner().invoke(app, ["one-c", "request-repairs", str(tmp_path),
                                     "--base", "Gamma", "--since", "2026-12-01",
                                     "--through", "2026-12-22"])
    assert outcome.exit_code == 1
    assert not list(tmp_path.iterdir())
