import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from zakaz import catalog_import_once
from zakaz.bot import run_bot
from zakaz.catalog_import_once import serve_register_import_once
from zakaz.config import Settings


def test_register_opt_in_is_independent_of_probe(tmp_path, monkeypatch):
    monkeypatch.delenv("ZAKAZ_ONE_C_REGISTER_IMPORT_ONCE_DIR", raising=False)
    defaults = Settings(_env_file=None, one_c_read_enabled=True, one_c_fleet_probe_dir=tmp_path)
    assert defaults.one_c_register_import_once_dir is None
    register = Settings(_env_file=None, one_c_read_enabled=True, one_c_register_import_once_dir=tmp_path)
    assert register.one_c_register_import_once_dir == tmp_path
    assert not register.one_c_pick_catalogs_enabled


@pytest.mark.parametrize("read_enabled,enable_catalogs,message", [
    (False, False, "Для разового импорта журнала включите чтение 1С"),
    (True, True, "Нельзя одновременно включить разовый импорт журнала и справочников 1С"),
])
async def test_register_rejects_invalid_and_unvalidated_settings(tmp_path, read_enabled, enable_catalogs, message):
    overrides = {"one_c_register_import_once_dir": tmp_path / "register"}
    if enable_catalogs:
        overrides["one_c_catalog_import_once_dir"] = tmp_path / "catalogs"
    common = {"one_c_read_enabled": read_enabled, "one_c_pick_catalogs_enabled": enable_catalogs,
              "bot_token": "123456:placeholder"}
    with pytest.raises(ValidationError, match=message):
        Settings(_env_file=None, **common, **overrides)
    settings = Settings(_env_file=None, **common).model_copy(update=overrides)
    with pytest.raises(ValueError, match=message):
        await run_bot(settings)


@pytest.mark.parametrize("outcome", ["complete", "error", "deferred"])
async def test_register_only_claims_the_current_explicit_request(tmp_path, outcome):
    stale = tmp_path / "old-process.import"
    stale.touch()
    result = {"status": outcome, "count": 0}

    async def import_register():
        consumed, = tmp_path.glob("*.consumed")
        assert not consumed.with_suffix(".import").exists()
        assert not list(tmp_path.glob("*.waiting"))
        return result

    cached = SimpleNamespace(import_register_once=AsyncMock(side_effect=import_register))
    probes = 0

    async def authorize(_):
        nonlocal probes
        waiting, = tmp_path.glob("*.waiting")
        cached.import_register_once.assert_not_awaited()
        if probes == 0:
            waiting.with_suffix(".ready").touch()
        else:
            waiting.rename(waiting.with_suffix(".import"))
        probes += 1

    await serve_register_import_once(cached, tmp_path, sleep=authorize)

    assert probes == 2 and stale.exists()
    cached.import_register_once.assert_awaited_once_with()
    receipt, = tmp_path.glob("*.result.json")
    report = json.loads(receipt.read_text(encoding="utf-8"))
    assert report["register"] == result
    assert report["finished_at"] >= report["started_at"]
    assert "catalogs" not in report


async def test_register_does_not_repeat_after_failure_writing_receipt(tmp_path, monkeypatch, caplog):
    cached = SimpleNamespace(import_register_once=AsyncMock(return_value={"status": "complete", "count": 1}))

    async def authorize(_):
        waiting, = tmp_path.glob("*.waiting")
        waiting.rename(waiting.with_suffix(".import"))

    def failed_flush(_):
        raise OSError("private file details")

    monkeypatch.setattr(catalog_import_once.os, "fsync", failed_flush)
    await serve_register_import_once(cached, tmp_path, sleep=authorize)
    consumed, = tmp_path.glob("*.consumed")
    assert not list(tmp_path.glob("*.result.json"))
    assert "check persisted status" in caplog.text
    assert "private file details" not in caplog.text

    # Even a leftover trigger from the old process must be ignored on restart.
    stale = consumed.with_suffix(".import")
    stale.touch()

    async def wait_until_expired(_):
        waiting, = tmp_path.glob("*.waiting")
        assert waiting.stem != stale.stem
        raise TimeoutError

    await serve_register_import_once(cached, tmp_path, sleep=wait_until_expired)
    assert stale.exists() and not list(tmp_path.glob("*.waiting"))
    cached.import_register_once.assert_awaited_once_with()
