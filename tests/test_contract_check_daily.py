import asyncio
import json
from datetime import timedelta

import pytest
from test_driver_pilot import NOW, Reader

from zakaz import contract_check_pilot as pilot
from zakaz.contract_check_daily import collect_due
from zakaz.contract_check_source import BASES


async def test_daily_moscow_noon_and_resume_only_explicitly_reconfirmed_base(tmp_path, monkeypatch):
    stamp = NOW - timedelta(seconds=1)
    monkeypatch.setattr(pilot, "_today", lambda: stamp)
    reader = Reader(missing="Beta")
    assert await collect_due(reader, tmp_path, enabled=True) is None
    stamp = NOW
    assert await collect_due(reader, tmp_path) is None
    assert not list(tmp_path.iterdir())
    assert await collect_due(reader, tmp_path, enabled=True) is None
    assert reader.bases == list(BASES)
    with pytest.raises(ValueError):
        pilot.request_contract_pilot(tmp_path, stamp.date(), once=True)
    reader = Reader()
    stamp += timedelta(minutes=10)
    assert await collect_due(reader, tmp_path, enabled=True) is None
    assert not reader.bases
    runs = await collect_due(reader, tmp_path, enabled=True, reconfirmed={"Beta"})
    assert set(runs) == set(BASES)
    assert reader.bases == ["Beta"]
    assert await collect_due(reader, tmp_path, enabled=True) == runs
    assert reader.bases == ["Beta"]
    assert not list(tmp_path.rglob("delivery.json"))
    stamp += timedelta(days=1, hours=-1)
    assert await collect_due(reader, tmp_path, enabled=True) is None
    assert reader.bases == ["Beta"]


async def test_recover_unpublished_target_only_after_session_reconfirmed(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "_today", lambda: NOW)
    day = NOW.date()
    run = tmp_path / day.isoformat()
    (run / "Beta").mkdir(parents=True)
    (run / "daily.json").write_text(json.dumps({"day": day.isoformat(), "started": ["Beta"]}))
    state = {"status": "publishing", "package": "run-" + "a" * 64}
    (run / "Beta/state.json").write_text(json.dumps(state))
    reader = Reader()
    assert await collect_due(reader, tmp_path, enabled=True) is None
    assert reader.bases == ["Alpha", "Gamma"]
    assert await collect_due(reader, tmp_path, enabled=True, reconfirmed={"Beta"})
    assert reader.bases == ["Alpha", "Gamma", "Beta"]


async def test_one_shot_never_turns_into_a_daily_request(tmp_path, monkeypatch):
    monkeypatch.setattr(pilot, "_today", lambda: NOW)
    run = pilot.request_contract_pilot(tmp_path, NOW.date(), once=True, with_drivers=True)
    reader = Reader()
    assert await collect_due(reader, tmp_path, enabled=True) is None
    (run / "started-once").touch()
    assert await collect_due(reader, tmp_path, enabled=True, reconfirmed=set(BASES)) is None
    assert not reader.bases and (run / "started-once").exists()


async def test_daily_claim_blocks_parallel_call_and_midnight_stops_pass(tmp_path, monkeypatch):
    stamp = NOW
    monkeypatch.setattr(pilot, "_today", lambda: stamp)
    started, resume = asyncio.Event(), asyncio.Event()

    class SlowReader(Reader):
        async def collect_contract_base(self, base, **kwargs):
            started.set()
            await resume.wait()
            return await super().collect_contract_base(base, **kwargs)

    reader = SlowReader()
    task = asyncio.create_task(collect_due(reader, tmp_path, enabled=True))
    await started.wait()
    assert await collect_due(reader, tmp_path, enabled=True) is None
    stamp += timedelta(hours=12)
    resume.set()
    assert await task is None
    assert reader.bases == [BASES[0]]
    assert not list(tmp_path.rglob("manifest.json"))


async def test_saved_snapshot_survives_stop_and_missing_checkpoint_does_not_trigger_read(
    tmp_path, monkeypatch,
):
    monkeypatch.setattr(pilot, "_today", lambda: NOW)
    original = pilot.check_contract_package

    def stop(*args, **kwargs):
        raise asyncio.CancelledError

    monkeypatch.setattr(pilot, "check_contract_package", stop)
    reader = Reader()
    with pytest.raises(asyncio.CancelledError):
        await collect_due(reader, tmp_path, enabled=True)
    monkeypatch.setattr(pilot, "check_contract_package", original)
    runs = await collect_due(reader, tmp_path, enabled=True)
    assert set(runs) == set(BASES) and reader.bases == list(BASES)
    checkpoint = tmp_path / NOW.date().isoformat() / "Beta/state.json"
    assert json.loads(checkpoint.read_text(encoding="utf-8"))["status"] == "complete"
    checkpoint.unlink()
    assert await collect_due(reader, tmp_path, enabled=True) is None
    assert reader.bases == list(BASES)
