from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from zakaz import repair_baseline as cache
from zakaz.repair_export import RegisterRepair


async def test_only_verified_register_becomes_reusable_for_the_same_sheet(tmp_path, monkeypatch):
    path = tmp_path / "published.gz"
    now = datetime.now(UTC)
    record = RegisterRepair(now, "000123", "М123ВС77", "Exeed", "ТО", Decimal("12.50"))
    monkeypatch.setattr(cache, "baseline_path", lambda _: path)
    monkeypatch.setattr(cache, "read_register_for_comparison", AsyncMock(return_value=(record,)))
    store = SimpleNamespace(register_time=AsyncMock(return_value=now))
    publisher = SimpleNamespace(spreadsheet_id="doc-a", verify_rows=AsyncMock())
    assert await cache.verify_published_register(store, publisher) == 1
    publisher.verify_rows.assert_awaited_once_with((record.row,))
    assert cache.load_baseline(path, spreadsheet_id="doc-a") == (now, (record,))
    assert cache.load_baseline(path, spreadsheet_id="doc-b") is None
    unchanged = path.read_bytes()
    changed_register = AsyncMock(side_effect=[(record,), ()])
    monkeypatch.setattr(cache, "read_register_for_comparison", changed_register)
    with pytest.raises(ValueError, match="изменился"):
        await cache.verify_published_register(store, publisher)
    assert path.read_bytes() == unchanged
