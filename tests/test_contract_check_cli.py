import csv
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from typer.testing import CliRunner

from zakaz.cli import app
from zakaz.contract_check import MOSCOW, publish_contract_package
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_source import direct_export_witness


def _tsv(path, columns, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter="\t")
        writer.writerow(columns)
        writer.writerows(rows)


def _exports(folder, now):
    day = now.date()
    _tsv(folder / "statuses.tsv", ["Гос. номер", "Подразделение", "Статус", "Водитель"], [
        ["С504ОЕ000", "Первая колонна", "На линии", "Тестова Анна Ивановна"],
        ["А123ВС00", "Вторая колонна", "На линии", "Примеров Иван Юрьевич"],
    ])
    _tsv(folder / "contracts.tsv", [
        "Номер", "Дата", "Статус", "ТС", "Водитель", "Начало действия", "Окончание действия",
    ], [
        ["03-12-504", "01.01.2020 10:11:12", "Действующий", "С504ОЕ000 - 0000001234", "Тестова Анна Ивановна",
         "01.01.2020", (day - timedelta(days=1)).isoformat()],
        ["B-22", "01.01.2020 11:22:33", "Действующий", "А123ВС00", "Другой Иван Юрьевич",
         "01.01.2020", day.isoformat()],
    ])


def _pack(folder, stamp, *extra, base="Alpha", checked=True, status_count="2"):
    args = [
        "contract-pack", str(folder), "--base", base, "--statuses-at", stamp.isoformat(),
        "--contracts-at", stamp.isoformat(), "--status-count", status_count, "--contract-count", "2",
    ]
    if checked:
        args.append("--checked-in-1c")
    return CliRunner().invoke(app, [*args, *extra])


def _check(manifest, history, base="Alpha", *, as_json=True):
    return CliRunner().invoke(app, [
        "contract-check", str(manifest), "--base", base, "--history", str(history), *(["--json"] if as_json else []),
    ])


def _cards(folder, stamp, *, base="Alpha", extensions=""):
    path = folder / "cards.tsv"
    _tsv(path, [
        "base", "captured_at", "number", "document_date", "plate", "driver", "status",
        "starts_on", "ends_on", "extension_dates",
    ], [[
        base, stamp.isoformat(), "03-12-504", "01.01.2020 10:11:12", "С504ОЕ000",
        "Тестова Анна Ивановна", "Действующий", "01.01.2020",
        (stamp.date() - timedelta(days=1)).isoformat(), extensions,
    ]])
    return path


def test_full_cli_pilot_checks_identity_card_boundaries_and_repeat(tmp_path):
    stamp = datetime.now(MOSCOW)
    _exports(tmp_path, stamp)
    history = tmp_path / "pilot" / "contract-check.sqlite3"

    unfinished = _pack(tmp_path, stamp)
    assert unfinished.exit_code == 0, unfinished.output
    preview = _check(unfinished.stdout.strip(), history)
    assert preview.exit_code == 1, preview.output
    incomplete = json.loads(preview.stdout)
    assert not incomplete["complete"]
    assert incomplete["issues"][0]["contracts"][0]["number"] == "03-12-504"
    assert not history.exists()

    cards = _cards(tmp_path, stamp)
    checked = _pack(tmp_path, stamp, "--cards", str(cards))
    assert checked.exit_code == 0, checked.output
    manifest = Path(checked.stdout.strip())
    assert manifest != Path(unfinished.stdout.strip())
    repacked = _pack(tmp_path, stamp, "--cards", str(cards))
    assert repacked.exit_code == 0 and Path(repacked.stdout.strip()) == manifest
    assert _check(manifest, history, "Beta").exit_code != 0
    assert not history.exists()

    # The next export may overwrite the inputs; the packaged originals survive.
    (tmp_path / "contracts.tsv").write_text("replaced", encoding="utf-8")
    run = _check(manifest, history)
    assert run.exit_code == 0, run.output
    report = json.loads(run.stdout)
    assert report["complete"] is True and report["contracts_read"] == report["vehicles_checked"] == 2
    assert report["outcomes"] == {"driver_mismatch": 1, "expired": 1}
    assert {row["plate"] for row in report["changes"]["new"]} == {"С504ОЕ000", "А123ВС00"}
    assert json.loads(_check(manifest, history).stdout) == report
    text = _check(manifest, history, as_json=False)
    assert text.exit_code == 0, text.output
    for detail in ("03-12-504", "истёк срок", "Примеров Иван Юрьевич", "Другой Иван Юрьевич"):
        assert detail in text.stdout

    # An interrupted or modified later input cannot overwrite the last good baseline.
    (manifest.parent / "statuses.tsv").write_text("truncated", encoding="utf-8")
    assert _check(manifest, history).exit_code != 0
    assert ContractCheckHistory(history).latest_run("Alpha")["result"]["source"] == report["run_id"]


@pytest.mark.parametrize("base", ["Beta", "Gamma"])
def test_cli_accepts_checked_extension_and_keeps_each_database_separate(tmp_path, base):
    stamp = datetime.now(MOSCOW)
    _exports(tmp_path, stamp)
    path = _cards(tmp_path, stamp, base=base, extensions=stamp.date().isoformat())
    packed = _pack(tmp_path, stamp, "--cards", str(path), base=base)
    assert packed.exit_code == 0, packed.output
    history = tmp_path / "history.sqlite3"
    run = _check(packed.stdout.strip(), history, base=base)
    assert run.exit_code == 0, run.output
    report = json.loads(run.stdout)
    assert report["base"] == base and report["outcomes"] == {"ok": 1, "driver_mismatch": 1}
    assert ContractCheckHistory(history).latest_run("Alpha") is None


def test_invalid_manual_package_does_not_publish_files(tmp_path):
    stamp = datetime.now(MOSCOW)
    _exports(tmp_path, stamp)
    assert _pack(tmp_path, stamp, checked=False).exit_code != 0
    assert _pack(tmp_path, stamp, status_count="1").exit_code != 0
    assert _pack(tmp_path, stamp - timedelta(days=1)).exit_code != 0
    assert {p.name for p in tmp_path.iterdir()} == {"statuses.tsv", "contracts.tsv"}


def test_operator_sees_old_registry_contract_separately_from_current_driver(tmp_path):
    stamp = datetime.now(MOSCOW)
    _exports(tmp_path, stamp)
    with (tmp_path / "contracts.tsv").open("a", encoding="utf-8", newline="") as stream:
        csv.writer(stream, delimiter="\t").writerow([
            "NEW-21", "01.01.2020 10:11:13", "Действующий", "С504ОЕ000", "Тестова Анна Ивановна",
            "01.01.2020", stamp.date().isoformat(),
        ])
    cards = _cards(tmp_path, stamp)
    packed = CliRunner().invoke(app, [
        "contract-pack", str(tmp_path), "--base", "Alpha", "--statuses-at", stamp.isoformat(),
        "--contracts-at", stamp.isoformat(), "--status-count", "2", "--contract-count", "3",
        "--cards", str(cards), "--checked-in-1c",
    ])
    assert packed.exit_code == 0, packed.output
    result = _check(packed.stdout.strip(), tmp_path / "history.sqlite3", as_json=False)
    assert result.exit_code == 0, result.output
    actionable, registry = result.stdout.split("Договоры для проверки реестра")
    assert "А123ВС00" in actionable and "С504ОЕ000" not in actionable
    assert "С504ОЕ000" in registry and "Истёк срок · Договор № 03-12-504" in registry


def test_unlinked_contract_is_reported_even_when_another_check_blocks_history(tmp_path):
    stamp = datetime.now(MOSCOW)
    _exports(tmp_path, stamp)
    path = tmp_path / "contracts.tsv"
    path.write_bytes(path.read_bytes().replace("А123ВС00".encode(), b""))
    history = tmp_path / "history.sqlite3"

    for checked in (False, True):
        extra = ["--cards", str(_cards(tmp_path, stamp))] if checked else []
        packed = _pack(tmp_path, stamp, *extra)
        assert packed.exit_code == 0, packed.output
        manifest = packed.stdout.strip()
        result = _check(manifest, history)
        assert result.exit_code == (0 if checked else 1), result.output
        report = json.loads(result.stdout)
        assert report["complete"] is checked
        assert [row["number"] for row in report["unlinked_contracts"]] == ["B-22"]
        text = _check(manifest, history, as_json=False)
        assert text.exit_code == result.exit_code
        assert "Договоры без распознанного госномера" in text.stdout
        assert text.stdout.count("Договор № B-22") == 1
        assert "Другой Иван Юрьевич" in text.stdout
        if checked:
            assert report["contracts_read"] == 2 and report["vehicles_checked"] == 2
            assert report["outcomes"] == {"expired": 1, "no_contract": 1}
        else:
            assert [i["reason"] for i in report["issues"]] == ["extension_unverified"]
            assert not history.exists()


def _publish_direct_pack(folder, stamp):
    attempt_id = uuid4().hex
    entries = {}
    for kind in ("statuses", "contracts"):
        raw = (folder / f"{kind}.tsv").read_bytes()
        proof = direct_export_witness(kind, raw, base="Alpha", attempt_id=attempt_id)
        entries[kind] = (stamp, raw, proof)
    return publish_contract_package(folder, base="Alpha", entries=entries, observations=[], now=stamp)


def test_direct_pack_reconciles_using_journal_deadline_without_cards_and_can_be_replayed(tmp_path):
    stamp = datetime.now(timezone.utc)
    _exports(tmp_path, stamp.astimezone(MOSCOW))
    with (tmp_path / "statuses.tsv").open("a", encoding="utf-8", newline="") as stream:
        csv.writer(stream, delimiter="\t").writerow(["2", "", "", ""])
    manifest_path = _publish_direct_pack(tmp_path, stamp)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert all(
        source["captured_at"] == stamp.astimezone(MOSCOW).isoformat() for source in manifest["exports"].values()
    )
    history = tmp_path / "v2.sqlite3"
    first = _check(manifest_path, history)
    assert first.exit_code == 0, first.output
    report = json.loads(first.stdout)
    assert report["complete"] is True and report["outcomes"] == {"driver_mismatch": 1, "expired": 1}
    repeat = _check(manifest_path, history)
    assert repeat.exit_code == 0, repeat.output
    assert json.loads(repeat.stdout) == report

    manifest_path.with_name("contracts.tsv").write_text("truncated", encoding="utf-8")
    assert _check(manifest_path, history).exit_code != 0
    assert ContractCheckHistory(history).latest_run("Alpha")["result"]["source"] == report["run_id"]


def test_direct_pack_compares_driver_without_plate_suffix_but_links_only_by_vehicle_plate(tmp_path):
    stamp = datetime.now(MOSCOW)
    expired_plate, active_plate = "А123ВС00", "Е456КМ00"
    expired_status_driver = "Тестова Анна Ивановна А123ВС"
    expired_contract_driver = f"Тестова Анна Ивановна {expired_plate}"
    active_contract_driver = "Примеров Иван Юрьевич Е456КМ"
    _tsv(tmp_path / "statuses.tsv", ["Гос. номер", "Подразделение", "Статус", "Водитель"], [
        [expired_plate, "Первая колонна", "На линии", expired_status_driver],
        [active_plate, "Вторая колонна", "На линии", "Примеров Иван Юрьевич"],
        ["2", "", "", ""],
    ])
    yesterday = (stamp.date() - timedelta(days=1)).isoformat()
    tomorrow = (stamp.date() + timedelta(days=1)).isoformat()
    _tsv(tmp_path / "contracts.tsv", [
        "Номер", "Дата", "Статус", "ТС", "Водитель", "Начало действия", "Окончание действия",
    ], [
        ["TEST-EXPIRED", "01.01.2020 10:11:12", "Действующий", expired_plate, expired_contract_driver,
         "01.01.2020", yesterday],
        ["TEST-ACTIVE", "01.01.2020 11:22:33", "Действующий", active_plate, active_contract_driver,
         "01.01.2020", tomorrow],
        ["TEST-NO-VEHICLE", "01.01.2020 12:33:44", "Действующий", "", expired_contract_driver,
         "01.01.2020", tomorrow],
    ])

    manifest = _publish_direct_pack(tmp_path, stamp)
    assert json.loads(manifest.read_text(encoding="utf-8"))["version"] == 2
    history = tmp_path / "history.sqlite3"
    first = _check(manifest, history)
    assert first.exit_code == 0, first.output
    report = json.loads(first.stdout)
    assert report["complete"] is True
    assert report["outcomes"] == {"expired": 1, "ok": 1}
    assert [(row["number"], row["driver"]) for row in report["unlinked_contracts"]] == [
        ("TEST-NO-VEHICLE", expired_contract_driver),
    ]

    stored = ContractCheckHistory(history).latest_run("Alpha")
    vehicles = {row["plate"]: row for row in stored["result"]["vehicles"]}
    expired = vehicles[expired_plate]
    assert (expired["outcome"], expired["driver"]) == ("expired", expired_status_driver)
    assert (expired["selected_contract"]["number"], expired["selected_contract"]["driver"]) == (
        "TEST-EXPIRED", expired_contract_driver,
    )
    active = vehicles[active_plate]
    assert active["outcome"] == "ok"
    assert (active["selected_contract"]["number"], active["selected_contract"]["driver"]) == (
        "TEST-ACTIVE", active_contract_driver,
    )
    replay = _check(manifest, history)
    assert replay.exit_code == 0, replay.output
    assert json.loads(replay.stdout) == report
    rendered = _check(manifest, history, as_json=False)
    assert rendered.exit_code == 0, rendered.output
    assert f"Водитель на линии: {expired_status_driver}" in rendered.stdout
    assert any(
        line.startswith("Договор № TEST-EXPIRED от ") and f" · {expired_contract_driver} · " in line
        for line in rendered.stdout.splitlines()
    )
    with closing(sqlite3.connect(history)) as db:
        assert db.execute("SELECT COUNT(*) FROM contract_check_runs").fetchone()[0] == 1
