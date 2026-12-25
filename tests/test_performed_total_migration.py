from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from alembic import command
from alembic.config import Config

from zakaz.config import Settings
from zakaz.domain import Draft, WorkLine


def test_only_proven_unsubmitted_human_edits_get_a_new_revision(tmp_path):
    path = tmp_path / "drafts.db"
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    config.attributes.update(settings=Settings(_env_file=None, database_url=f"sqlite+aiosqlite:///{path}"),
                             configure_logger=False)
    command.upgrade(config, "0010_vehicle_attachments")
    engine = sa.create_engine(f"sqlite:///{path}")
    schema = sa.MetaData()
    schema.reflect(bind=engine, only=("users", "batches", "drafts", "audit_events", "fill_jobs",
                                      "draft_work_choices"))
    tables = schema.tables
    drafts, audit = tables["drafts"], tables["audit_events"]
    jobs, choices = tables["fill_jobs"], tables["draft_work_choices"]
    first = Draft(source_number="101", plate="О512ОВ797", mileage=100, total=62000,
                  works=[WorkLine(name="Термостат", amount=6000, quantity=1, price=6000,
                                  one_c_name="Замена термостата", work_decision_revision="original"),
                         WorkLine(name="Ремонт", amount=56000, quantity=1, price=56000)]).model_dump(mode="json")
    first.pop("adjusted_total")
    second = deepcopy(first)
    second["version"] = 2
    second["works"][0]["performed"] = False
    second["works"][0].update(one_c_name=None, work_decision_revision=None)
    third = {**second, "version": 3, "mileage": 101}
    now = datetime.now(UTC)

    def event(connection, key, action, details, actor_type="human"):
        connection.execute(audit.insert().values(
            id=str(uuid4()), actor_id=20 if actor_type == "human" else None, actor_type=actor_type,
            action=action, object_type="draft", object_id=key, details=details, created_at=now))

    cases = ("done-preview", "later-edit", "uncertain", "queued", "reviewed", "audited-review",
             "robot", "missing", "diverged", "compound", "uncertain-source", "old-job")
    try:
        with engine.begin() as connection:
            connection.execute(tables["users"].insert().values(telegram_id=20, role="worker", active=True, created_at=now))
            connection.execute(tables["batches"].insert().values(id="batch", owner_id=20, state="collecting", created_at=now))
            for key in cases:
                before = {**first, "total": "64000"} if key == "uncertain-source" else first
                after = {**second, "total": before["total"]}
                if key == "compound":
                    after = {**after, "source_reason": "Дополнительное изменение"}
                current = third if key == "later-edit" else after
                if key == "diverged":
                    current = {**current, "mileage": 999}
                connection.execute(drafts.insert().values(
                    id=key, batch_id="batch", version=current["version"], content=current,
                    state="needs_clarification", reviewed_version=2 if key == "reviewed" else None,
                    created_at=now, updated_at=now))
                if key != "missing":
                    event(connection, key, "draft_changed", {"version": 2, "before": before, "after": after},
                          "robot" if key == "robot" else "human")
                if key == "later-edit":
                    event(connection, key, "draft_changed", {"version": 3, "before": after, "after": third})
                if key == "audited-review":
                    event(connection, key, "draft_reviewed_locally", {"version": 2})
                if key in {"done-preview", "uncertain", "queued", "old-job"}:
                    connection.execute(jobs.insert().values(
                        owner_id=20, draft_id=key, version=1 if key == "old-job" else 2,
                        mode="test_save" if key == "uncertain" else "preview",
                        state=key if key in {"uncertain", "queued"} else "done", attempt=1, detail="",
                        pending_notice=False, queued_at=now, updated_at=now))
            connection.execute(choices.insert().values(draft_id="done-preview", version=2, line_index=1,
                catalog_sha="a" * 64, catalog_id="1", name="Ремонт", code="2"))
            old_jobs = connection.execute(sa.select(jobs).order_by(jobs.c.id)).all()
        command.upgrade(config, "0011_performed_total")
        command.downgrade(config, "0010_vehicle_attachments")
        command.upgrade(config, "0011_performed_total")
        with engine.connect() as connection:
            recovered = {"done-preview": 3, "later-edit": 4, "old-job": 3}
            for row in connection.execute(sa.select(drafts)).mappings():
                key, content = row["id"], row["content"]
                if key in recovered:
                    assert row["version"] == content["version"] == recovered[key]
                    assert row["state"] == "ready_for_review"
                    assert content["total"] == "62000" and content["adjusted_total"] == "56000"
                    assert row["reviewed_version"] is None
                else:
                    assert row["version"] == 2 and row["state"] == "needs_clarification"
                    assert "adjusted_total" not in content
            repaired = connection.execute(sa.select(audit.c.object_id, audit.c.actor_type)
                                          .where(audit.c.action == "performed_total_reconciled")).all()
            assert sorted(repaired) == sorted((key, "system") for key in recovered)
            assert connection.execute(sa.select(jobs).order_by(jobs.c.id)).all() == old_jobs
            assert connection.execute(sa.select(choices.c.version).order_by(choices.c.version)).scalars().all() == [2, 3]
    finally:
        engine.dispose()
