"""Reset the bot's order inbox and queue in an offline SQLite database."""

import sqlite3

_TEMPORARY_HISTORY = (
    "batch_deferred_drafts",
    "batch_delivery",
    "batch_review_drafts",
    "fill_requests",
    "fill_status_messages",
    "material_questions",
    "oil_question_prompts",
    "page_messages",
    "work_search_prompts",
)
_HISTORY = _TEMPORARY_HISTORY + (
    "audit_events",
    "batches",
    "draft_pages",
    "draft_photo_sources",
    "draft_work_choices",
    "drafts",
    "fill_jobs",
    "fill_queue_archive",
    "pages",
    "photo_save_identities",
)
_PROTECTED_JOB = "save_key IS NOT NULL OR saved_number IS NOT NULL"
_SAVED_WORK = "action = 'work_catalog_selected' AND json_extract(details, '$.suggest') IS 1"


def _check_quiescent(connection: sqlite3.Connection) -> None:
    active_jobs = connection.execute("""
        SELECT COUNT(*) FROM main.fill_jobs
        WHERE state IN ('queued', 'preparing', 'running') OR browser_slot IS NOT NULL
             OR claim_token IS NOT NULL OR worker_id IS NOT NULL OR lease_until IS NOT NULL
    """).fetchone()[0]
    incomplete_batches = connection.execute("""
        SELECT COUNT(*) FROM main.batches WHERE state IN ('collecting', 'processing')
    """).fetchone()[0]
    incomplete_pages = connection.execute("""
        SELECT COUNT(*) FROM main.pages JOIN main.batches ON batches.id = pages.batch_id
        WHERE batches.state != 'archived' AND pages.deleted_at IS NULL
          AND pages.state IN ('received', 'pending', 'processing')
    """).fetchone()[0]
    if active_jobs or incomplete_batches or incomplete_pages:
        raise RuntimeError(
            f"Order history is busy: {active_jobs} active jobs, "
            f"{incomplete_batches} unfinished batches, {incomplete_pages} unfinished pages"
        )


def _check_dependencies(connection: sqlite3.Connection) -> None:
    for table, parent in connection.execute("""
        SELECT schema.name, foreign_key."table"
        FROM main.sqlite_schema AS schema JOIN pragma_foreign_key_list(schema.name) AS foreign_key
        WHERE schema.type = 'table'
    """):
        if parent in _HISTORY and table not in _HISTORY:
            raise RuntimeError(f"Order history has an unexpected dependency from {table} to {parent}")
    for table, in connection.execute("SELECT tbl_name FROM main.sqlite_schema WHERE type = 'trigger'"):
        if table in _HISTORY:
            raise RuntimeError(f"Order history table {table} has an unexpected trigger")
    if connection.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
        raise RuntimeError("The database has a foreign-key violation")


def _retain_evidence(connection: sqlite3.Connection) -> None:
    # Older remembered choices recover their context from the original draft or
    # a before-edit audit snapshot. Keep both sources under their original IDs.
    connection.execute(f"""
        CREATE TEMP TABLE reset_legacy_sources AS
        SELECT DISTINCT object_id AS draft_id FROM main.audit_events
        WHERE {_SAVED_WORK} AND json_extract(details, '$.meaning') IS NULL
    """)
    connection.execute(f"""
        CREATE TEMP TABLE reset_keep_drafts AS
        SELECT draft_id FROM main.fill_jobs WHERE {_PROTECTED_JOB}
        UNION SELECT id FROM main.drafts WHERE id IN (SELECT draft_id FROM temp.reset_legacy_sources)
    """)
    connection.execute("""
        CREATE TEMP TABLE reset_keep_pages AS
        SELECT page_id FROM main.draft_pages WHERE draft_id IN (SELECT draft_id FROM temp.reset_keep_drafts)
        UNION SELECT page_id FROM main.draft_photo_sources
        WHERE draft_id IN (SELECT draft_id FROM temp.reset_keep_drafts)
    """)
    connection.execute("""
        CREATE TEMP TABLE reset_keep_batches AS
        SELECT batch_id FROM main.drafts WHERE id IN (SELECT draft_id FROM temp.reset_keep_drafts)
        UNION SELECT batch_id FROM main.pages WHERE id IN (SELECT page_id FROM temp.reset_keep_pages)
    """)


def _delete_history(connection: sqlite3.Connection) -> tuple[int, int]:
    for table in _TEMPORARY_HISTORY:
        connection.execute(f"DELETE FROM main.{table}")
    connection.execute(f"""
        DELETE FROM main.fill_queue_archive
        WHERE job_id NOT IN (SELECT id FROM main.fill_jobs WHERE {_PROTECTED_JOB})
    """)
    connection.execute(f"""
        DELETE FROM main.photo_save_identities
        WHERE job_id NOT IN (SELECT id FROM main.fill_jobs WHERE {_PROTECTED_JOB})
    """)
    connection.execute(f"DELETE FROM main.fill_jobs WHERE NOT ({_PROTECTED_JOB})")
    notices_cleared = connection.execute("""
        UPDATE main.fill_jobs SET pending_notice = 0 WHERE pending_notice != 0
    """).rowcount
    connection.execute(f"""
        DELETE FROM main.audit_events WHERE object_type IN ('batch', 'page', 'draft')
          AND NOT ({_SAVED_WORK})
          AND NOT (action = 'draft_changed' AND object_id IN (SELECT draft_id FROM temp.reset_legacy_sources))
          AND NOT (action IN ('draft_created', 'draft_changed') AND object_id IN (
              SELECT draft_id FROM main.fill_jobs WHERE {_PROTECTED_JOB}
          ))
    """)
    # These selections only apply to their original draft and version.
    connection.execute("DELETE FROM main.draft_work_choices")
    connection.execute("""
        DELETE FROM main.draft_photo_sources WHERE draft_id NOT IN (SELECT draft_id FROM temp.reset_keep_drafts)
    """)
    connection.execute("""
        DELETE FROM main.draft_pages WHERE draft_id NOT IN (SELECT draft_id FROM temp.reset_keep_drafts)
    """)
    connection.execute("DELETE FROM main.pages WHERE id NOT IN (SELECT page_id FROM temp.reset_keep_pages)")
    connection.execute("DELETE FROM main.drafts WHERE id NOT IN (SELECT draft_id FROM temp.reset_keep_drafts)")
    connection.execute("DELETE FROM main.batches WHERE id NOT IN (SELECT batch_id FROM temp.reset_keep_batches)")
    archived = connection.execute("UPDATE main.batches SET state = 'archived' WHERE state != 'archived'").rowcount
    return archived, notices_cleared


def reset_order_history(connection: sqlite3.Connection) -> dict:
    """Commit a full inbox reset with the caller responsible for keeping the bot offline."""
    if connection.in_transaction:
        raise RuntimeError("Order history reset needs a connection without an open transaction")
    connection.execute("PRAGMA foreign_keys = ON")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise RuntimeError("SQLite foreign keys are disabled")

    connection.execute("BEGIN IMMEDIATE")
    try:
        _check_dependencies(connection)
        _check_quiescent(connection)
        before = {table: connection.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0] for table in _HISTORY}
        _retain_evidence(connection)
        archived, notices_cleared = _delete_history(connection)
        remaining = {
            table: connection.execute(f"SELECT COUNT(*) FROM main.{table}").fetchone()[0] for table in _HISTORY
        }
        for table in ("reset_keep_batches", "reset_keep_pages", "reset_keep_drafts", "reset_legacy_sources"):
            connection.execute(f"DROP TABLE temp.{table}")
        if connection.execute("PRAGMA main.foreign_key_check").fetchone() is not None:
            raise RuntimeError("The reset would leave a foreign-key violation")
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    return {
        "removed": {table: count - remaining[table] for table, count in before.items()},
        "remaining": remaining,
        "archived_batches": archived,
        "notices_cleared": notices_cleared,
    }
