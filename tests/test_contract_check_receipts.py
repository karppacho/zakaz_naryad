import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest

from zakaz.contract_check_receipts import Delivery, DeliveryLog

DAY = date(2026, 12, 18)
ITEM = Delivery(DAY, 42, "a" * 64, {"Beta": "r1"}, ("txt", "xlsx"), "b" * 64)


def test_inspect_never_claims_anything_and_tracks_atomic_reservation(tmp_path):
    from dataclasses import replace

    log = DeliveryLog(tmp_path)
    assert log.inspect(ITEM, now=0) == "ready"
    assert not list(tmp_path.iterdir())
    assert log.reserve(ITEM, now=0) is None
    assert log.inspect(ITEM, now=0) == "pending"
    assert log.inspect(replace(ITEM, chat_id=43), now=1) == "ready"
    assert log.inspect(replace(ITEM, digest="c" * 64), now=1) == "conflict"
    log.retry_after(ITEM, until=10)
    assert log.inspect(ITEM, now=9) == "retry"
    assert log.inspect(ITEM, now=10) == log.inspect(ITEM, now=11) == "ready"
    assert log.reserve(ITEM, now=10) is None
    log.finish(ITEM, [11, 12], "baseline")
    assert log.inspect(ITEM, now=11) == "sent"
    with sqlite3.connect(log.path) as db:
        db.execute("UPDATE deliveries SET message_ids='[]'")
    with pytest.raises(ValueError):
        log.inspect(ITEM, now=12)


def test_inspect_legacy_is_read_only_even_without_sqlite(tmp_path):
    log = DeliveryLog(tmp_path)
    run = tmp_path / DAY.isoformat()
    run.mkdir()
    receipt = run / "delivery.json"
    for state in ("pending", "sent"):
        raw = json.dumps({"chat_id": 42, "status": state, "message_id": 9})
        receipt.write_text(raw, encoding="utf-8")
        assert log.inspect(ITEM, now=1) == state
        assert receipt.read_text(encoding="utf-8") == raw
    assert not log.path.exists()


def test_claim_is_atomic_and_uncertain_outcome_is_not_replayed(tmp_path):
    def claim(_):
        try:
            return DeliveryLog(tmp_path).reserve(ITEM, now=10)
        except ValueError:
            return "blocked"

    with ThreadPoolExecutor(2) as workers:
        assert sorted(workers.map(claim, range(2)), key=str) == [None, "blocked"]
    log = DeliveryLog(tmp_path)
    assert log.previous(42, DAY + timedelta(days=1)) is None
    with pytest.raises(ValueError):
        log.reserve(ITEM, now=1000)
    with pytest.raises(ValueError):
        log.finish(ITEM, [91], "v1")
    with pytest.raises(ValueError):
        log.finish(ITEM, [91, 91], "v1")
    assert log.previous(42, DAY + timedelta(days=1)) is None
    log.finish(ITEM, [91, 92], "v1")
    assert DeliveryLog(tmp_path).reserve(ITEM, now=1000) == (91, 92)
    assert log.previous(42, DAY + timedelta(days=2)) == "v1"
    assert log.previous(42, DAY) is None
    assert log.previous(43, DAY + timedelta(days=2)) is None


def test_retry_only_for_proven_refusal_with_unchanged_bundle(tmp_path):
    from dataclasses import replace

    log = DeliveryLog(tmp_path)
    log.reserve(ITEM, now=1)
    log.retry_after(ITEM, until=61)
    with pytest.raises(ValueError):
        log.reserve(ITEM, now=60)
    for change in ({"fingerprint": "c" * 64}, {"digest": "e" * 64}, {"runs": {"Beta": "r2"}}):
        with pytest.raises(ValueError):
            log.reserve(replace(ITEM, **change), now=61)
    assert log.reserve(ITEM, now=61) is None
    log.finish(ITEM, [91, 92], "v1")
    assert log.reserve(replace(ITEM, chat_id=43), now=61) is None
    with pytest.raises(ValueError):
        log.retry_after(ITEM, until=120)


@pytest.mark.parametrize("old", ["", "[]", "{}", '{"status":"pending"}',
                                 '{"chat_id":42,"status":"sent","message_id":19}'])
def test_old_receipt_blocks_new_bundle_even_after_restart(tmp_path, old):
    run = tmp_path / DAY.isoformat()
    run.mkdir()
    (run / "delivery.json").write_text(old, encoding="utf-8")
    with pytest.raises(ValueError):
        DeliveryLog(tmp_path).reserve(ITEM, now=1)


def test_never_initializes_a_foreign_database(tmp_path):
    log = DeliveryLog(tmp_path)
    with sqlite3.connect(log.path) as db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(ValueError):
        log.reserve(ITEM, now=1)
    with sqlite3.connect(log.path) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("unrelated",)]


def test_legacy_and_current_path_share_the_same_log(tmp_path):
    from dataclasses import replace

    run = tmp_path / DAY.isoformat()
    run.mkdir()
    log = DeliveryLog(tmp_path)
    old = replace(ITEM, parts=("legacy",))
    log.reserve(old, now=1)
    log.finish(old, [91], None)
    with pytest.raises(ValueError):
        log.reserve(ITEM, now=2)
    assert log.previous(42, DAY + timedelta(days=1)) is None
    assert json.loads((run / "delivery.json").read_text())["message_id"] == 91
