import pytest
from pydantic import ValidationError

from zakaz.config import Settings


def test_roles_do_not_overlap():
    with pytest.raises(ValidationError, match="не совмещаются"):
        Settings(admin_id=10, initial_worker_ids="10,20", _env_file=None)


def test_fleet_resume_setting_requires_timezone(monkeypatch):
    monkeypatch.setenv("ZAKAZ_ONE_C_FLEET_SYNC_RESUME_AT", "2026-11-23T22:00:00")
    with pytest.raises(ValidationError, match="timezone"):
        Settings(_env_file=None)
    monkeypatch.setenv("ZAKAZ_ONE_C_FLEET_SYNC_RESUME_AT", "2026-11-23T22:00:00+03:00")
    assert Settings(_env_file=None).one_c_fleet_sync_resume_at.isoformat() == "2026-11-23T22:00:00+03:00"


@pytest.mark.parametrize("read,fill", [(False, False), (False, True), (True, False)])
def test_test_save_requires_both_read_and_fill(read, fill):
    with pytest.raises(ValidationError, match="включите чтение и заполнение форм"):
        Settings(one_c_write_enabled=True, one_c_read_enabled=read, one_c_fill_preview_enabled=fill, _env_file=None)


def test_test_save_is_opt_in():
    flags = dict(one_c_read_enabled=True, one_c_fill_preview_enabled=True, _env_file=None)
    assert not Settings(**flags).one_c_write_enabled
    assert Settings(**flags, one_c_write_enabled=True).one_c_write_enabled


def test_validation_error_does_not_print_token_or_database_password():
    with pytest.raises(ValidationError) as error:
        Settings(bot_token="secret-token-do-not-log", database_url="postgresql+asyncpg://user:secret-password@db/test",
                 admin_id=10, initial_worker_ids="10", _env_file=None)
    assert "secret-token" not in str(error.value)
    assert "secret-password" not in str(error.value)
