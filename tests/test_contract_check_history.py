import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from threading import Barrier

import pytest

from zakaz.contract_check_history import ContractCheckHistory, ContractCheckHistoryError
from zakaz.contract_check_report import format_contract_report
from zakaz.contract_check_rules import reconcile_contracts


def _vehicle(plate, fingerprint="issue", *, division="Север", outcome="mismatch"):
    return {
        "plate": plate,
        "division": division,
        "driver": "Тестовый Водитель",
        "outcome": outcome,
        "reasons": [outcome] if outcome != "ok" else [],
        "contracts": [],
        "fingerprint": fingerprint,
    }


def _run(run_id, collected_at, vehicles, *, base="Alpha", as_of=None):
    stamp = datetime.fromisoformat(collected_at)
    as_of = as_of or collected_at[:10]
    result = {
        "base": base,
        "as_of": as_of,
        "source": run_id,
        "limitations": [],
        "complete": True,
        "issues": [],
        "vehicles": vehicles,
    }
    exports = {
        name: {
            "base": base,
            "run_id": run_id,
            "as_of": as_of,
            "complete": True,
            "row_count": count,
            "expected_row_count": count,
            "captured_at": collected_at,
            "sha256": ("a" if name == "vehicles" else "b") * 64,
        }
        for name, count in (("vehicles", len(vehicles)), ("contracts", 7))
    }
    return dict(result=result, run_id=run_id, collected_at=stamp, exports=exports)


@pytest.mark.parametrize(("name", "source", "method", "rows", "expected"), [
    ("vehicles", "journal", "journal_export", 1, None),
    ("contracts", "cards", "journal_export", 7, None),
    ("contracts", "journal", "form_count", 7, None),
    ("contracts", "journal", "journal_export", 0, None),
    ("contracts", "journal", "journal_export", True, None),
    ("contracts", "journal", "journal_export", 7, 7),
])
def test_only_positive_direct_journals_can_be_recorded_without_external_count(
    tmp_path, name, source, method, rows, expected,
):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    data = _run("test", "2026-12-05T12:00:00+03:00", [_vehicle("А100АА00")])
    data["result"]["deadline_source"] = source
    data["exports"][name].update(method=method, row_count=rows, expected_row_count=expected)
    with pytest.raises(ContractCheckHistoryError):
        history.record_run(**data)
    assert history.latest_run("Alpha") is None


def test_changes_use_only_the_previous_complete_run_of_that_base(tmp_path):
    path = tmp_path / "new" / "nested" / "history.sqlite3"
    history = ContractCheckHistory(path)
    unchanged = _vehicle("А100АА00")
    before = _vehicle("А101АА00")
    after = _vehicle("А101АА00", "new-driver", division="Юг")
    before_resolution = _vehicle("А102АА00")
    resolved = _vehicle("А102АА00", "clean", outcome="ok")
    disappeared = _vehicle("А103АА00")
    new = _vehicle("А104АА00")
    first = _run(
        "first", "2026-12-05T12:00:00+03:00", [unchanged, before, before_resolution, disappeared]
    )
    assert history.latest_run("Alpha") is None
    assert not path.parent.exists()
    initial = history.record_run(**first)
    assert initial["new"] == first["result"]["vehicles"]
    assert initial["previous_run_id"] is None

    other = _run("first", "2026-12-05T12:00:00+03:00", [unchanged], base="Beta")
    assert history.record_run(**other)["new"] == [unchanged]

    second = _run("second", "2026-12-06T12:00:00+03:00", [new, unchanged, after, resolved])
    changes = ContractCheckHistory(path).record_run(**second)
    assert changes == {
        "base": "Alpha",
        "as_of": "2026-12-06",
        "run_id": "second",
        "previous_run_id": "first",
        "new": [new],
        "changed": [{"previous": before, "current": after}],
        "closed": [
            {"previous": before_resolution, "current": resolved},
            {"previous": disappeared, "current": None},
        ],
        "unchanged_open_count": 1,
        "unchanged_open_count_by_division": {"Север": 1},
        "open_count": 3,
        "registry": {
            "new": [],
            "changed": [],
            "closed": [],
            "unchanged_open_count": 0,
            "unchanged_open_count_by_division": {},
            "open_count": 0,
        },
    }
    archived = history.get_run("Alpha", "first")
    assert archived["result"] == first["result"]
    assert archived["changes"] == initial
    assert archived["exports"] == first["exports"]
    assert archived["collected_at"] == "2026-12-05T09:00:00.000000+00:00"
    assert history.latest_run("Beta")["changes"]["run_id"] == "first"
    assert history.latest_run("Alpha")["changes"] == changes


def test_complete_clean_run_closes_previous_issue(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    issue = _vehicle("А100АА00")
    clean = _vehicle("А100АА00", "clean", outcome="ok")
    history.record_run(**_run("first", "2026-12-05T12:00:00+03:00", [issue]))
    changes = history.record_run(**_run("next", "2026-12-06T12:00:00+03:00", [clean]))
    assert changes["closed"] == [{"previous": issue, "current": clean}]
    assert changes["open_count"] == 0


def test_registry_changes_are_independent_of_a_current_main_contract(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    clean = _vehicle("А100АА00", "current-contract", outcome="ok")
    registry_first = {
        **clean,
        "registry_contracts": [{"number": "OLD", "ends_on": "2026-12-01"}],
        "registry_fingerprint": "old-end",
    }
    registry_changed = {
        **clean,
        "registry_contracts": [{"number": "OLD", "ends_on": "2026-12-02"}],
        "registry_fingerprint": "corrected-end",
    }
    vehicles = [clean, registry_first, registry_changed, registry_changed, clean]
    reports = [
        history.record_run(**_run(f"run-{day}", f"2026-12-{day}T12:00:00+03:00", [vehicle]))
        for day, vehicle in enumerate(vehicles, 10)
    ]
    assert all(report["open_count"] == 0 and not report["new"] for report in reports)
    assert reports[1]["registry"]["new"] == [registry_first]
    assert reports[2]["registry"]["changed"] == [
        {"previous": registry_first, "current": registry_changed}
    ]
    assert reports[3]["registry"]["unchanged_open_count"] == 1
    assert reports[3]["registry"]["unchanged_open_count_by_division"] == {"Север": 1}
    assert reports[4]["registry"]["closed"] == [{"previous": registry_changed, "current": clean}]


def test_journal_driver_tag_change_does_not_reopen_or_hide_a_changed_person(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")

    def record(day, driver, written):
        run_id = f"tag-{day}"
        statuses = [{"plate": "А100АА00", "driver": driver, "status": "На линии"}]
        package = _run(run_id, f"2026-12-{day:02d}T12:00:00+03:00", statuses)
        package["result"] = reconcile_contracts(
            base="Alpha", as_of=package["collected_at"].date(), source=run_id,
            status_rows=statuses, deadline_source="journal",
            contract_rows=[{
                "plate": "А100АА00", "driver": written, "number": "C-1",
                "status": "Действующий", "starts_on": "2026-12-01", "ends_on": "2026-12-21",
            }],
        )
        return history.record_run(**package)

    driver = "Примеров Иван Юрьевич"
    other = "Тестова Анна Ивановна"
    first = record(5, driver, other)
    assert first["new"][0]["outcome"] == "driver_mismatch"
    archived = history.latest_run("Alpha")
    same = record(6, driver + " А100АА", other + " А100АА00")
    assert same["unchanged_open_count"] == 1 and not same["changed"]
    changed = record(7, driver, "Тестова Анна Петровна А100АА")
    assert len(changed["changed"]) == 1
    resolved = record(8, driver + " А100АА00", driver + " А100АА")
    assert len(resolved["closed"]) == 1 and resolved["open_count"] == 0
    assert history.get_run("Alpha", "tag-5") == archived


def test_journal_migration_compares_business_evidence_without_rewriting_history(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    plate = "А100АА00"
    driver = "Тестовый Водитель"
    other = "Другой Водитель"
    on_line = [{"plate": plate, "driver": driver, "status": "На линии", "division": "Север"}]
    legacy = {
        "plate": plate, "driver": other, "number": "C-1", "status": "Действующий",
        "document_date": "01.12.2026 10:00:00", "starts_on": "2026-12-01",
        "ends_on": "2026-12-04", "extended_to": "2026-12-20", "card_checked": True,
        "contract_id": "legacy-form-link", "kind": "primary",
    }
    direct = {
        **legacy, "ends_on": "2026-12-20", "extended_to": None, "card_checked": False,
        "document_date": "2026-12-01T10:00:00", "contract_id": None,
    }

    def run(day, contract, **options):
        run_id = f"run-{day}"
        package = _run(run_id, f"2026-12-{day:02d}T12:00:00+03:00", on_line)
        package["result"] = reconcile_contracts(
            base="Alpha", as_of=package["collected_at"].date(), source=run_id,
            status_rows=on_line, contract_rows=[contract], **options,
        )
        return package

    before = run(5, legacy)
    original_changes = history.record_run(**before)
    original_record = history.get_run("Alpha", before["run_id"])
    migrated = run(6, direct, deadline_source="journal")
    migrated_changes = ContractCheckHistory(history.path).record_run(**migrated)
    assert migrated_changes["changed"] == []
    assert migrated_changes["new"] == []
    assert migrated_changes["unchanged_open_count"] == 1
    assert history.record_run(**migrated) == migrated_changes
    assert ContractCheckHistory(history.path).record_run(**before) == original_changes
    assert history.get_run("Alpha", before["run_id"]) == original_record
    assert original_record["result"] == before["result"]
    assert "deadline_source" not in original_record["result"]

    changed = run(7, {**direct, "ends_on": "2026-12-21"}, deadline_source="journal")
    changes = history.record_run(**changed)
    assert [entry["current"]["plate"] for entry in changes["changed"]] == [plate]
    changed_report = format_contract_report({
        **changed["result"], "changes": changes, "vehicles_checked": 1, "contracts_read": 1,
    })
    assert f"Изменился · {plate}" in changed_report
    assert "по 2026-12-21" in changed_report
    closed = run(8, {**direct, "driver": driver}, deadline_source="journal")
    changes = history.record_run(**closed)
    assert [entry["previous"]["plate"] for entry in changes["closed"]] == [plate]
    assert changes["open_count"] == 0
    closed_report = format_contract_report({
        **closed["result"], "changes": changes, "vehicles_checked": 1, "contracts_read": 1,
    })
    assert "Закрыто: 1." in closed_report
    assert history.latest_run("Alpha")["result"] == closed["result"]
    with closing(sqlite3.connect(history.path)) as db:
        assert db.execute("SELECT COUNT(*) FROM contract_check_runs").fetchone()[0] == 4


def test_journal_can_follow_legacy_history_with_only_the_required_case_fields(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    plate = "А100АА00"
    legacy = _vehicle(plate, outcome="no_contract")
    history.record_run(**_run("legacy", "2026-12-05T12:00:00+03:00", [legacy]))

    next_run = _run("direct", "2026-12-06T12:00:00+03:00", [legacy])
    next_run["result"] = reconcile_contracts(
        base="Alpha", as_of=next_run["collected_at"].date(), source="direct",
        status_rows=[{**legacy, "status": "На линии"}], contract_rows=[],
        deadline_source="journal",
    )
    changes = history.record_run(**next_run)
    assert changes["new"] == []
    assert changes["closed"] == []
    assert changes["changed"][0]["previous"] == legacy
    assert history.get_run("Alpha", "legacy")["result"]["vehicles"] == [legacy]


@pytest.mark.parametrize(
    ("export", "field", "value"),
    [
        ("vehicles", "complete", False),
        ("contracts", "complete", 1),
        ("contracts", "base", "Gamma"),
        ("contracts", "run_id", "another-run"),
        ("contracts", "as_of", "2026-12-05"),
        ("contracts", "row_count", 6),
        ("contracts", "row_count", True),
        ("contracts", "captured_at", "2026-12-05T12:00:00+03:00"),
        ("contracts", "captured_at", "2026-12-06T12:01:00+03:00"),
        ("contracts", "captured_at", "2026-12-06T12:00:00"),
        ("contracts", "sha256", "missing hash"),
        ("vehicles", "expected_row_count", 2),
    ],
)
def test_rejects_unconfirmed_exports_without_changing_baseline(tmp_path, export, field, value):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    vehicle = _vehicle("А100АА00")
    first = _run("first", "2026-12-05T12:00:00+03:00", [vehicle])
    history.record_run(**first)
    baseline = history.latest_run("Alpha")
    suspect = _run("suspect", "2026-12-06T12:00:00+03:00", [vehicle])
    suspect["exports"][export][field] = value

    with pytest.raises(ContractCheckHistoryError):
        history.record_run(**suspect)
    assert history.latest_run("Alpha") == baseline
    assert history.get_run("Alpha", "suspect") is None


def test_rejects_empty_sources_duplicate_vehicles_and_foreign_result(tmp_path):
    path = tmp_path / "history.sqlite3"
    history = ContractCheckHistory(path)
    stamp = "2026-12-05T12:00:00+03:00"
    vehicle = _vehicle("А100АА00")
    no_vehicles = _run("first", stamp, [])
    no_contracts = _run("first", stamp, [vehicle])
    no_contracts["exports"]["contracts"].update(row_count=0, expected_row_count=0)
    duplicate = _run("first", stamp, [vehicle, _vehicle("A100AA00")])
    wrong_source = _run("first", stamp, [vehicle])
    wrong_source["result"]["source"] = "other"
    short_result = _run("first", stamp, [vehicle])
    short_result["exports"]["vehicles"].update(row_count=2, expected_row_count=2)

    for rejected in (no_vehicles, no_contracts, duplicate, wrong_source, short_result):
        with pytest.raises(ContractCheckHistoryError):
            history.record_run(**rejected)
    assert not path.exists()


def test_collection_date_matches_moscow_and_requires_timezone(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    vehicle = _vehicle("А100АА00")
    next_day_in_moscow = "2026-12-05T22:00:00+00:00"
    with pytest.raises(ContractCheckHistoryError):
        history.record_run(**_run("run", next_day_in_moscow, [vehicle]))
    with pytest.raises(ContractCheckHistoryError):
        history.record_run(**_run("run", "2026-12-06T01:00:00", [vehicle]))

    accepted = _run("run", next_day_in_moscow, [vehicle], as_of="2026-12-06")
    history.record_run(**accepted)
    assert history.latest_run("Alpha")["result"]["as_of"] == "2026-12-06"


def test_same_run_replay_survives_restart_and_leaves_newer_baseline(tmp_path):
    path = tmp_path / "history.sqlite3"
    history = ContractCheckHistory(path)
    vehicle = _vehicle("А100АА00")
    first = _run("first", "2026-12-05T12:00:00+03:00", [vehicle])
    original_changes = history.record_run(**first)
    latest = _run("latest", "2026-12-06T12:00:00+03:00", [vehicle])
    history.record_run(**latest)
    restarted = ContractCheckHistory(path)

    assert restarted.record_run(**first) == original_changes
    for altered_replay in (
        _run("first", "2026-12-05T12:00:00+03:00", [_vehicle("А100АА00", "edited")]),
        _run("first", "2026-12-05T12:01:00+03:00", [vehicle]),
        _run("late-old", "2026-12-06T08:59:59+00:00", [vehicle]),
        _run("same-time", "2026-12-06T09:00:00+00:00", [vehicle]),
    ):
        with pytest.raises(ContractCheckHistoryError):
            restarted.record_run(**altered_replay)
    assert restarted.latest_run("Alpha")["changes"]["run_id"] == "latest"


def test_each_list_progresses_by_its_capture_time_even_when_cards_are_checked_later(tmp_path):
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    vehicle = _vehicle("А100АА00")
    first = _run("first", "2026-12-05T12:00:00+03:00", [vehicle])
    history.record_run(**first)

    old_list = _run("old-list", "2026-12-05T14:00:00+03:00", [vehicle])
    old_list["exports"]["vehicles"]["captured_at"] = "2026-12-05T10:00:00+03:00"
    with pytest.raises(ContractCheckHistoryError, match="vehicles.*older"):
        history.record_run(**old_list)

    conflicting_list = _run("conflicting-list", "2026-12-05T14:00:00+03:00", [vehicle])
    conflicting_list["exports"]["contracts"].update(
        captured_at="2026-12-05T09:00:00+00:00", sha256="c" * 64
    )
    with pytest.raises(ContractCheckHistoryError, match="contracts.*different content"):
        history.record_run(**conflicting_list)

    assert history.latest_run("Alpha")["changes"]["run_id"] == "first"
    rechecked_cards = _run(
        "checked-cards", "2026-12-05T14:00:00+03:00", [_vehicle("А100АА00", "verified-extension")]
    )
    for metadata in rechecked_cards["exports"].values():
        metadata["captured_at"] = "2026-12-05T12:00:00+03:00"
    assert history.record_run(**rechecked_cards)["previous_run_id"] == "first"


def test_sqlite_failure_rolls_back_and_backup_restores_baseline(tmp_path):
    path = tmp_path / "history.sqlite3"
    history = ContractCheckHistory(path)
    issue = _vehicle("А100АА00")
    history.record_run(**_run("first", "2026-12-05T12:00:00+03:00", [issue]))
    backup_path = tmp_path / "backup.sqlite3"
    with closing(sqlite3.connect(path)) as db, closing(sqlite3.connect(backup_path)) as backup:
        db.backup(backup)
        db.execute("""
            CREATE TRIGGER simulate_failure AFTER INSERT ON contract_check_runs
            BEGIN SELECT RAISE(FAIL, 'test write failure'); END
        """)
    second = _run("second", "2026-12-06T12:00:00+03:00", [_vehicle("А100АА00", "edited")])
    with pytest.raises(sqlite3.IntegrityError, match="test write failure"):
        history.record_run(**second)
    restarted = ContractCheckHistory(path)
    assert restarted.latest_run("Alpha")["changes"]["run_id"] == "first"
    assert restarted.get_run("Alpha", "second") is None
    with closing(sqlite3.connect(path)) as db:
        db.execute("DROP TRIGGER simulate_failure")

    restored = ContractCheckHistory(backup_path)
    assert restored.latest_run("Alpha") == restarted.latest_run("Alpha")
    assert restored.record_run(**second) == restarted.record_run(**second)


def test_concurrent_replays_are_serialized(tmp_path):
    path = tmp_path / "history.sqlite3"
    report = _run("day", "2026-12-05T12:00:00+03:00", [_vehicle("А100АА00")])
    start = Barrier(2)

    def save():
        start.wait(timeout=5)
        return ContractCheckHistory(path).record_run(**report)

    with ThreadPoolExecutor(max_workers=2) as pool:
        workers = [pool.submit(save) for _ in range(2)]
        first, replay = (worker.result(timeout=10) for worker in workers)
    assert first == replay
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM contract_check_runs").fetchone()[0] == 1


@pytest.mark.parametrize("existing_kind", ["order_database", "empty_database", "text_file"])
def test_refuses_to_change_an_existing_non_history_file(tmp_path, existing_kind):
    path = tmp_path / "other.sqlite3"
    if existing_kind == "text_file":
        path.write_text("unrelated data", encoding="utf-8")
    else:
        with closing(sqlite3.connect(path)) as db:
            if existing_kind == "empty_database":
                db.execute("VACUUM")
            else:
                db.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY, number TEXT)")
                db.execute("INSERT INTO orders VALUES (1, 'TEST')")
                db.commit()
    original = path.read_bytes()
    history = ContractCheckHistory(path)
    report = _run("day", "2026-12-05T12:00:00+03:00", [_vehicle("А100АА00")])
    with pytest.raises(ContractCheckHistoryError):
        history.record_run(**report)
    assert path.read_bytes() == original
