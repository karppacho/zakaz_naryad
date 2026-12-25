"""Recover the payable total of an unsubmitted draft from its human edit history."""

from datetime import UTC, datetime
from uuid import uuid4

import sqlalchemy as sa
from alembic import op
from pydantic import ValidationError

revision = "0011_performed_total"
down_revision = "0010_vehicle_attachments"
branch_labels = None
depends_on = None


def _only_work_toggle(before, after):
    if any(before.get(key) != after.get(key)
           for key in (before.keys() | after.keys()) - {"version", "works", "materials", "review_notes"}):
        return False
    old_works, new_works = before.get("works", []), after.get("works", [])
    if len(old_works) != len(new_works):
        return False
    changed = [(old, new) for old, new in zip(old_works, new_works) if old != new]
    if len(changed) != 1:
        return False
    old, new = changed[0]
    if old.get("performed", True) == new.get("performed", True):
        return False
    # replace_draft may clear these source-bound decisions when a work stops
    # being performed. A simultaneous new choice or arbitrary edit is ambiguous.
    cleared = {"one_c_name": None, "work_decision_revision": None,
               "included_in_other_work": False, "local_billing_override": False}
    return all(key == "performed" or (key in cleared and new.get(key) == cleared[key])
               for key in old.keys() | new.keys() if old.get(key) != new.get(key))


def _recovered_content(raw, version, events):
    from zakaz.domain import Draft, reconcile_performed_total, validate_draft

    current = Draft.model_validate(raw)
    if current.version != version or current.adjusted_total is not None:
        return None
    if not any(issue.code == "total_mismatch" for issue in validate_draft(current)):
        return None

    changes = {}
    for action, actor_id, actor_type, details in events:
        if not isinstance(details, dict) or type(details.get("version")) is not int:
            continue
        step = details["version"]
        if action == "draft_reviewed_locally" and step == version:
            return None
        if action == "draft_changed" and actor_type == "human" and actor_id is not None:
            changes[step] = details if step not in changes else None

    snapshot = raw
    # Only cross later edits whose complete snapshots match and whose content
    # cannot change a line or its price. A missing revision ends the evidence.
    metadata = {"version", "plate", "plate_raw", "model", "mileage", "vin", "source_number",
                "uncertainties", "review_notes"}
    for step in range(version, 1, -1):
        event = changes.get(step)
        if not event or event.get("after") != snapshot:
            return None
        before = event.get("before")
        if not isinstance(before, dict) or before.get("version") != step - 1 or snapshot.get("version") != step:
            return None
        previous = Draft.model_validate(before)
        edited = Draft.model_validate(snapshot)
        if previous.adjusted_total is not None or edited.adjusted_total is not None:
            return None
        if _only_work_toggle(before, snapshot):
            reconcile_performed_total(previous, edited)
        if edited.adjusted_total is not None:
            current.adjusted_total = edited.adjusted_total
            issues = validate_draft(current)
            if any(issue.code == "total_mismatch" for issue in issues):
                return None
            return {**raw, "version": version + 1, "adjusted_total": str(current.adjusted_total)}, issues
        if any(before.get(key) != snapshot.get(key) for key in (before.keys() | snapshot.keys()) - metadata):
            return None
        snapshot = before
    return None


def upgrade():
    connection = op.get_bind()
    schema = sa.MetaData()
    schema.reflect(bind=connection, only=("drafts", "audit_events", "fill_jobs", "draft_work_choices"),
                   resolve_fks=False)
    drafts, audit = schema.tables["drafts"], schema.tables["audit_events"]
    jobs, choices = schema.tables["fill_jobs"], schema.tables["draft_work_choices"]
    protected_job = sa.exists().where(
        jobs.c.draft_id == drafts.c.id, jobs.c.version == drafts.c.version,
        sa.or_(jobs.c.mode != "preview", jobs.c.state != "done"),
    )
    eligible = sa.and_(drafts.c.version > 1, drafts.c.state == "needs_clarification",
                       drafts.c.reviewed_version.is_(None), ~protected_job)
    candidates = connection.execute(sa.select(drafts.c.id, drafts.c.version, drafts.c.content).where(eligible)).all()
    for draft_id, version, raw in candidates:
        events = connection.execute(sa.select(audit.c.action, audit.c.actor_id, audit.c.actor_type, audit.c.details)
                                    .where(audit.c.object_type == "draft", audit.c.object_id == draft_id,
                                           audit.c.action.in_(("draft_changed", "draft_reviewed_locally"))))
        try:
            result = _recovered_content(raw, version, events)
        except ValidationError:
            continue
        if result is None:
            continue
        content, issues = result
        now = datetime.now(UTC)
        changed = connection.execute(drafts.update().where(eligible, drafts.c.id == draft_id,
            drafts.c.version == version).values(content=content, version=version + 1, updated_at=now,
            state="needs_clarification" if issues else "ready_for_review"))
        if changed.rowcount != 1:
            continue
        # The correction only changes the total; all work indices and their
        # specific catalogue selections still identify the same business rows.
        for saved in connection.execute(sa.select(choices).where(
                choices.c.draft_id == draft_id, choices.c.version == version)).mappings().all():
            connection.execute(choices.insert().values({**saved, "version": version + 1}))
        connection.execute(audit.insert().values(
            id=str(uuid4()), actor_id=None, actor_type="system", action="performed_total_reconciled",
            object_type="draft", object_id=draft_id, created_at=now,
            details={"version": version + 1, "before": raw, "after": content},
        ))


def downgrade():
    # Draft revisions and their audit trail remain business data across downgrades.
    pass
