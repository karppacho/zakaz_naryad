"""A local launcher must migrate its own explicit database, not inherited settings."""

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from zakaz.config import Settings
from zakaz.storage import Base


def test_programmatic_migration_uses_explicit_settings(tmp_path, monkeypatch):
    wrong = tmp_path / "inherited.db"
    target = tmp_path / "local" / "explicit.db"
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", f"sqlite+aiosqlite:///{wrong}")
    settings = Settings(
        _env_file=None, database_url=f"sqlite+aiosqlite:///{target}",
        test_mode=False, admin_id=None, initial_worker_ids="",
    )
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes["settings"] = settings
    config.attributes["configure_logger"] = False
    command.upgrade(config, "head")
    assert target.is_file()
    assert not wrong.exists()
    with sqlite3.connect(f"file:{target}?mode=ro", uri=True) as database:
        tables = {row[0] for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"users", "drafts", "fill_jobs", "fill_requests", "alembic_version"} <= tables


def test_upgrade_preserves_fleet_data_created_by_direct_bot_start(tmp_path):
    target = tmp_path / "bot.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{target}"),
                             configure_logger=False)
    command.upgrade(config, "0001")
    engine = sa.create_engine(f"sqlite:///{target}")
    try:
        with engine.begin() as connection:
            Base.metadata.create_all(connection)
            connection.exec_driver_sql("INSERT INTO fleet_vehicles VALUES ('1896','test','EXEED',NULL)")
            now = datetime.now(UTC)
            tables = Base.metadata.tables
            connection.execute(tables["users"].insert(), dict(telegram_id=20, role="worker", created_at=now))
            connection.execute(tables["batches"].insert(), dict(id="batch", owner_id=20, created_at=now))
            connection.execute(tables["drafts"].insert(), dict(id="draft", batch_id="batch", content={},
                                                              created_at=now, updated_at=now))
            connection.execute(tables["fill_jobs"].insert(), dict(id=8, owner_id=20, draft_id="draft",
                version=1, attempt=2, state="done", detail="готово", pending_notice=True, queued_at=now, updated_at=now))
            connection.execute(tables["fill_requests"].insert(), dict(owner_id=20, draft_id="draft", version=1,
                                                                      request_id="retry:30", outcome="accepted"))
        command.upgrade(config, "head")
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT code FROM fleet_vehicles").scalar_one() == "1896"
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
                ScriptDirectory.from_config(config).get_current_head()
            )
            assert connection.exec_driver_sql("SELECT attempt, state FROM fill_jobs").one() == (2, "done")
            assert connection.exec_driver_sql("SELECT request_id FROM fill_requests").scalar_one() == "retry:30"
    finally:
        engine.dispose()


def test_upgrade_preserves_0005_jobs_leases_and_telegram_receipts(tmp_path):
    target = tmp_path / "old_queue.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{target}"),
                             configure_logger=False)
    command.upgrade(config, "0005_fill_jobs")
    engine = sa.create_engine(f"sqlite:///{target}")
    try:
        with engine.begin() as connection:
            now = datetime.now(UTC)
            tables = Base.metadata.tables
            connection.execute(tables["users"].insert(), dict(telegram_id=20, role="worker", created_at=now))
            connection.execute(tables["batches"].insert(), dict(id="batch", owner_id=20, created_at=now))
            connection.execute(tables["drafts"].insert(), dict(id="draft", batch_id="batch", content={},
                                                              created_at=now, updated_at=now))
            for version, state in enumerate(["done", "running", "queued"], start=1):
                connection.exec_driver_sql(
                    "INSERT INTO fill_jobs (owner_id,draft_id,version,state,attempt,detail,pending_notice,queued_at,"
                    "updated_at,browser_slot,worker_id,claim_token,lease_until) "
                    "VALUES (20,'draft',?,?,2,'проверено',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,?,?,?,?)",
                    (version, state, 1 if state == "running" else None, "runner", "claim", now.isoformat()),
                )
                connection.exec_driver_sql("INSERT INTO fill_requests VALUES (20,'draft',?,'retry:10','accepted')",
                                           (version,))
            old_jobs = list(connection.exec_driver_sql("SELECT * FROM fill_jobs ORDER BY version").mappings())
            old_receipts = list(connection.exec_driver_sql("SELECT * FROM fill_requests ORDER BY version").mappings())
        command.upgrade(config, "head")
        command.downgrade(config, "0005_fill_jobs")
        with engine.connect() as connection:
            assert list(connection.exec_driver_sql("SELECT * FROM fill_jobs ORDER BY version").mappings()) == old_jobs
            assert list(connection.exec_driver_sql("SELECT * FROM fill_requests ORDER BY version").mappings()) == old_receipts
        command.upgrade(config, "head")
        with engine.begin() as connection:
            jobs = list(connection.exec_driver_sql("SELECT * FROM fill_jobs ORDER BY version").mappings())
            assert [{column: job[column] for column in old_jobs[0]} for job in jobs] == old_jobs
            assert all(job["mode"] == "preview" and job["save_key"] is None and job["saved_number"] is None
                       and job["prepared_plan"] is None and job["save_evidence"] is None for job in jobs)
            job_columns = {column["name"]: column for column in sa.inspect(connection).get_columns("fill_jobs")}
            assert job_columns["save_evidence"]["nullable"]
            receipts = list(connection.exec_driver_sql("SELECT * FROM fill_requests ORDER BY version").mappings())
            assert [{column: receipt[column] for column in old_receipts[0]} for receipt in receipts] == old_receipts
            assert all(receipt["mode"] == "preview" for receipt in receipts)
            assert connection.exec_driver_sql("SELECT test_save_eligible FROM drafts WHERE id='draft'").scalar_one() == 0
            connection.execute(tables["drafts"].insert(), dict(id="new", batch_id="batch", content={},
                                                              created_at=now, updated_at=now))
            assert connection.exec_driver_sql("SELECT test_save_eligible FROM drafts WHERE id='new'").scalar_one() == 1
            connection.execute(tables["fill_jobs"].insert(), dict(owner_id=20, draft_id="draft", version=1,
                mode="test_save", attempt=1, state="uncertain", detail="", save_key="draft:draft", pending_notice=True,
                queued_at=now, updated_at=now))
        with pytest.raises(RuntimeError, match="историю"):
            command.downgrade(config, "0005_fill_jobs")
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT save_key FROM fill_jobs WHERE mode='test_save'").scalar_one()
    finally:
        engine.dispose()


@pytest.mark.parametrize("revision", ["0027_work_suggestions", "0029_engine_oil_choice"])
def test_upgrade_merges_both_branches_and_preserves_existing_data(tmp_path, revision):
    target = tmp_path / "branch.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(
        settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{target}"),
        configure_logger=False,
    )
    command.upgrade(config, revision)

    engine = sa.create_engine(f"sqlite:///{target}")
    tables = Base.metadata.tables
    try:
        with engine.begin() as connection:
            now = datetime.now(UTC)
            if revision == "0027_work_suggestions":
                source = tables["work_suggestions"]
                connection.execute(source.insert(), dict(
                    cache_key="cache", meaning_key="meaning", catalog_sha="catalog", model="model",
                    name="work", code="code", confidence="high", created_at=now,
                ))
            else:
                connection.execute(tables["users"].insert(), dict(telegram_id=20, role="worker", created_at=now))
                connection.execute(tables["batches"].insert(), dict(id="batch", owner_id=20, created_at=now))
                connection.execute(tables["drafts"].insert(), dict(
                    id="draft", batch_id="batch", content={}, created_at=now, updated_at=now,
                ))
                source = tables["oil_question_prompts"]
                connection.execute(source.insert(), dict(
                    owner_id=20, message_id=1, draft_id="draft", version=1, kind="engine",
                    oil_selection="0W-20", volume_message_id=2,
                ))
            saved = connection.execute(source.select()).one()

        command.upgrade(config, "head")
        inspector = sa.inspect(engine)
        assert {"work_suggestions", "batch_deferred_drafts", "batch_review_drafts", "material_questions"} <= (
            set(inspector.get_table_names())
        )
        assert {"oil_selection", "volume_message_id"} <= {
            column["name"] for column in inspector.get_columns("oil_question_prompts")
        }
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT version_num FROM alembic_version").scalar_one() == (
                ScriptDirectory.from_config(config).get_current_head()
            )
            assert connection.execute(source.select()).one() == saved
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        engine.dispose()
