import asyncio
import csv
import io
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from zakaz import contract_check_browser as browser
from zakaz import contract_check_collection as collection
from zakaz import contract_check_pilot as pilot
from zakaz.contract_check import MOSCOW, check_contract_package
from zakaz.contract_check_collection import (
    CollectedContracts,
    _extension_candidates,
    collect_contract_base,
    save_browser_package,
)
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_source import (
    BASES,
    CONTRACT_COLUMNS,
    STATUS_COLUMNS,
    ContractGridCollector,
)
from zakaz.one_c_worker import OneCUnavailableError, _BrowserSession


def _export(kind, headers, rows, stamp):
    witness = ContractGridCollector(kind)
    witness.add_page(headers, rows, at_start=True, at_end=True)
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, delimiter="\t")
    writer.writerows([headers, *rows])
    return SimpleNamespace(raw=stream.getvalue().encode(), witness=witness.finish(), captured_at=stamp)


def _snapshot(base, now, *, expired=False, legacy=False):
    ends = now.date() - timedelta(days=int(expired))
    statuses = _export("statuses", STATUS_COLUMNS, [
        ["С111АА777", "Колонна 1", "На линии", "Тестов Иван Сергеевич"],
    ], now)
    contracts = _export("contracts", CONTRACT_COLUMNS, [
        ["Д-1", "01.01.2020 10:11:12", "Действующий", "С111АА777",
         "Тестов Иван Сергеевич", "01.01.2020", ends.isoformat()],
    ], now)
    if not legacy:
        from zakaz.contract_check_source import direct_export_witness

        attempt = uuid4().hex
        statuses.raw += b"1\t\t\t\r\n"
        statuses.witness = direct_export_witness("statuses", statuses.raw, base=base, attempt_id=attempt)
        contracts.witness = direct_export_witness(
            "contracts", contracts.raw, base=base, attempt_id=attempt,
        )
    return CollectedContracts(SimpleNamespace(base=base, statuses=statuses, contracts=contracts), [])


class Reader:
    def __init__(self, now):
        self.now = now
        self.called = []
        self.offline = set()

    async def collect_contract_base(self, base):
        self.called.append(base)
        if base in self.offline:
            raise OneCUnavailableError("Fixture")
        return _snapshot(base, self.now)


@pytest.mark.parametrize("problem", [None, "other_base", "tampered", "yesterday"])
async def test_verified_status_survives_journal_failure_but_is_never_reused(tmp_path, monkeypatch, problem):
    now = datetime.now(MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=True)
    stamp = now - timedelta(days=int(problem == "yesterday"))
    source = _snapshot("Gamma" if problem == "other_base" else "Beta", stamp).lists.statuses
    if problem == "tampered":
        source.raw += b"\n"

    class FailedJournal(Reader):
        async def collect_contract_base(self, base):
            raise browser.ContractJournalError("Нет счётчика", source)

    assert not await pilot._run_base(FailedJournal(now), tmp_path, day, "Beta")
    output = run / "Beta"
    failure = json.loads((output / "state.json").read_text(encoding="utf-8"))
    assert failure["status"] == "retry" and "package" not in failure
    assert not (output / "report.json").exists() and not (tmp_path / "history.sqlite3").exists()
    files = list(output.glob("partial-*/statuses.tsv"))
    if problem:
        assert not files and "statuses" not in failure
        return
    assert len(files) == 1 and files[0].read_bytes() == source.raw
    assert failure["statuses"]["row_count"] == 1
    assert failure["statuses"]["export_sha256"] == source.witness.export_sha256
    reader = Reader(now)
    assert await pilot._run_base(reader, tmp_path, day, "Beta")
    assert reader.called == ["Beta"]
    assert files[0].read_bytes() == source.raw
    assert json.loads((output / "state.json").read_text(encoding="utf-8"))["status"] == "complete"


async def test_verified_status_survives_failed_browser_restore_without_unblocking(tmp_path, monkeypatch):
    now = datetime.now(MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    base = "Beta"
    source = _snapshot(base, now).lists.statuses
    page = object()
    session = _BrowserSession(tmp_path, tmp_path, "")
    session.context = SimpleNamespace(pages=[page])
    collection_calls = []

    def failed_journal(current_page, current_base):
        collection_calls.append((current_page, current_base))
        yield
        raise browser.ContractJournalError("Не подтверждено закрытие списка статусов", source)

    def failed_restore():
        raise browser.ContractSourceError("Исходная форма не подтверждена")

    lease = SimpleNamespace(
        before_step=lambda: None,
        after_step=lambda: None,
        restore=failed_restore,
        verify_restored_origin=failed_restore,
    )
    monkeypatch.setattr(collection, "collect_contract_base", failed_journal)
    monkeypatch.setattr(browser, "contract_tab_signed_in", lambda *args, **kwargs: True)
    monkeypatch.setattr(browser, "preserve_contract_form", lambda *args, **kwargs: lease)

    class ReaderWithFailedRestore:
        async def collect_contract_base(self, requested_base):
            for _ in session.collect_contract_base(requested_base):
                pass

    day = now.date()
    run = pilot.request_contract_pilot(tmp_path, day, once=True)
    assert not await pilot._run_base(ReaderWithFailedRestore(), tmp_path, day, base)
    output = run / base
    failure = json.loads((output / "state.json").read_text(encoding="utf-8"))
    assert failure["status"] == "retry"
    assert failure["error"] == "OneCUnavailableError"
    assert failure["detail"] == "Верните исходную форму Beta и повторите запрос."
    assert failure["statuses"]["export_sha256"] == source.witness.export_sha256
    assert "package" not in failure
    assert not (output / "report.json").exists()
    assert not (tmp_path / "history.sqlite3").exists()
    partial = output / f"partial-{source.witness.attempt_id}"
    assert (partial / "statuses.tsv").read_bytes() == source.raw
    assert session._contract_restore_pending[base] == (page, lease)
    with pytest.raises(OneCUnavailableError, match="Верните исходную форму Beta"):
        next(session.collect_contract_base(base))
    assert collection_calls == [(page, base)]


async def test_delivery_waits_for_three_complete_bases_and_never_resends(tmp_path, monkeypatch):
    from zakaz import contract_check_delivery as delivery

    now = datetime.now(MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    monkeypatch.setattr(delivery, "_today", lambda: now)
    directory = pilot.request_contract_pilot(tmp_path, now.date())
    reader = Reader(now)
    reader.offline.add("Gamma")
    assert not await pilot.run_requested_pilot(reader, tmp_path, now.date())
    with pytest.raises(ValueError, match="Gamma"):
        delivery._body(tmp_path, now.date())

    reader.offline.clear()
    assert await pilot.run_requested_pilot(reader, tmp_path, now.date())
    body = delivery._body(tmp_path, now.date())
    assert all(f"{base} · {now.date()}" in body for base in BASES)
    sent = []

    async def send_message(chat_id, text, *, parse_mode):
        sent.append((chat_id, text, parse_mode))
        return SimpleNamespace(message_id=123)

    bot = SimpleNamespace(send_message=send_message)
    assert await delivery._send_once(bot, 100, directory, body) == 123
    assert await delivery._send_once(bot, 100, directory, body) == 123
    assert sent == [(100, body, None)]
    with pytest.raises(ValueError, match="другого"):
        await delivery._send_once(bot, 101, directory, body)


async def test_delivery_does_not_repeat_an_unconfirmed_attempt(tmp_path):
    from zakaz import contract_check_delivery as delivery

    calls = []

    async def send_message(*args, **kwargs):
        calls.append(args)
        raise TimeoutError

    bot = SimpleNamespace(send_message=send_message)
    for _ in range(2):
        with pytest.raises(ValueError, match="не подтверждена"):
            await delivery._send_once(bot, 100, tmp_path, "Тестовая сводка")
    assert calls == [(100, "Тестовая сводка")]


async def test_manual_request_recovers_one_failed_base_and_skips_completed(tmp_path):
    now = datetime.now(MOSCOW)
    reader = Reader(now)
    assert not await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert not reader.called
    directory = pilot.request_contract_pilot(tmp_path, now.date())
    reader.offline.add("Beta")
    assert not await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called == list(BASES)
    failure = json.loads((directory / "Beta/state.json").read_text(encoding="utf-8"))
    assert failure["status"] == "retry" and failure["detail"] == "Fixture"
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    assert history.latest_run("Beta") is None
    assert history.latest_run("Gamma")["result"]["complete"]
    reader.offline.clear()
    reader.called.clear()
    assert await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called == ["Beta"]
    assert await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called == ["Beta"]
    assert history.latest_run("Beta")["result"]["vehicles"][0]["outcome"] == "ok"


async def test_crash_after_history_commit_resumes_accepted_package(tmp_path, monkeypatch):
    now = datetime.now(MOSCOW)
    directory = pilot.request_contract_pilot(tmp_path, now.date())
    reader = Reader(now)
    write = pilot._write

    def interrupt(path, data):
        if path.name == "report.json":
            raise asyncio.CancelledError
        write(path, data)

    monkeypatch.setattr(pilot, "_write", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert json.loads((directory / "Alpha/state.json").read_text())["status"] == "captured"
    before = ContractCheckHistory(tmp_path / "history.sqlite3").latest_run("Alpha")
    monkeypatch.setattr(pilot, "_write", write)
    assert await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called.count("Alpha") == 1
    report = json.loads((directory / "Alpha/report.json").read_text(encoding="utf-8"))
    assert report["run_id"] == before["result"]["source"]
    assert report["changes"] == before["changes"]


def test_exact_expired_card_is_requested_and_wrong_base_is_rejected(tmp_path):
    now = datetime.now(MOSCOW)
    snapshot = _snapshot("Alpha", now, expired=True, legacy=True)
    card, = _extension_candidates(snapshot.lists, now)
    assert card["number"] == "Д-1"
    assert card["document_date"] == "2020-01-01T10:11:12"
    with pytest.raises(ValueError):
        save_browser_package(tmp_path, snapshot, base="Gamma", now=now)
    with pytest.raises(ValueError):
        _extension_candidates(snapshot.lists, now + timedelta(days=1))
    assert not list(tmp_path.iterdir())


def test_daily_collection_refuses_diagnostic_grid_without_planning_cards(tmp_path, monkeypatch):
    legacy = _snapshot("Beta", datetime.now(MOSCOW), expired=True, legacy=True)

    def lists(*args, **kwargs):
        yield
        return legacy.lists

    monkeypatch.setattr(browser, "collect_contract_lists", lists)
    monkeypatch.setattr(browser, "collect_contract_cards", lambda *a, **k: pytest.fail("card read"))
    with pytest.raises(ValueError, match="прям"):
        list(collect_contract_base(object(), "Beta"))
    with pytest.raises(ValueError, match="прям"):
        save_browser_package(tmp_path, legacy, base="Beta", now=datetime.now(MOSCOW))
    assert not list(tmp_path.iterdir())


def test_collect_expired_from_journal_without_card_planning(tmp_path, monkeypatch):
    from zakaz import contract_check_collection as collector

    observed = datetime.now(MOSCOW)
    snapshot = _snapshot("Beta", observed, expired=True)
    tab = object()

    def lists(page, *, base, url, with_drivers):
        assert not with_drivers
        assert page is tab and base == "Beta" and url.endswith("/Beta/ru/")
        yield
        return snapshot.lists

    def unexpected(*args, **kwargs):
        pytest.fail("Direct collection must not plan or read cards")

    monkeypatch.setattr(browser, "collect_contract_lists", lists)
    monkeypatch.setattr(browser, "collect_contract_cards", unexpected)
    monkeypatch.setattr(collector, "_extension_candidates", unexpected)
    steps = collect_contract_base(tab, "Beta")
    next(steps)
    with pytest.raises(StopIteration) as finished:
        next(steps)
    capture = finished.value.value
    assert not capture.cards
    now = datetime.now(MOSCOW)
    manifest = save_browser_package(tmp_path, capture, base="Beta", now=now)
    history = tmp_path / "pilot.sqlite3"
    report = check_contract_package(manifest, base="Beta", history=history, now=now)
    assert report["complete"] and report["outcomes"] == {"expired": 1}
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["version"] == 2 and not payload.get("cards")
    assert [payload["exports"][key]["proof"]["method"] for key in ("statuses", "contracts")] == [
        "status_total", "journal_export",
    ]
    saved = ContractCheckHistory(history).latest_run("Beta")["exports"]
    assert saved["vehicles"]["expected_row_count"] == 1
    assert saved["contracts"]["row_count"] == 1
    assert saved["contracts"]["expected_row_count"] is None
    assert saved["contracts"]["method"] == "journal_export"
    assert check_contract_package(manifest, base="Beta", history=history, now=now) == report


async def test_midnight_is_a_diagnosed_stop_not_a_new_day_snapshot(tmp_path, monkeypatch):
    now = datetime(2026, 12, 14, 23, 59, tzinfo=MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    directory = pilot.request_contract_pilot(tmp_path, now.date(), once=True)
    reader = Reader(now)
    read = reader.collect_contract_base

    async def delayed(base):
        capture = await read(base)
        monkeypatch.setattr(pilot, "_today", lambda: now + timedelta(minutes=1))
        return capture

    reader.collect_contract_base = delayed
    assert not await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called == ["Alpha"]
    state = json.loads((directory / "Alpha/state.json").read_text(encoding="utf-8"))
    assert state["status"] != "complete" and "день" in state["detail"]
    assert not (directory / "Alpha/report.json").exists()
    assert ContractCheckHistory(tmp_path / "history.sqlite3").latest_run("Alpha") is None


@pytest.mark.parametrize("stage", ["before_rename", "after_rename", "after_capture"])
async def test_restart_reuses_only_atomically_published_pair(tmp_path, monkeypatch, stage):
    from pathlib import Path

    now = datetime.now(MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    directory = pilot.request_contract_pilot(tmp_path, now.date())
    output = directory / "Alpha"
    reader = Reader(now)
    rename = Path.rename
    local = pilot.check_contract_package

    def interrupt_rename(path, target):
        if path.name.startswith(".contract-pack-") and stage != "after_capture":
            if stage == "after_rename":
                rename(path, target)
            raise asyncio.CancelledError
        return rename(path, target)

    def interrupt_check(*args, **kwargs):
        if stage == "after_capture":
            raise asyncio.CancelledError
        return local(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", interrupt_rename)
        patch.setattr(pilot, "check_contract_package", interrupt_check)
        with pytest.raises(asyncio.CancelledError):
            await pilot.run_requested_pilot(reader, tmp_path, now.date())

    assert not list(output.glob(".contract-pack-*"))
    assert not (output / "report.json").exists()
    assert ContractCheckHistory(tmp_path / "history.sqlite3").latest_run("Alpha") is None
    assert await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called.count("Alpha") == (2 if stage == "before_rename" else 1)
    assert len(list(output.glob("run-*"))) == 1
    for base in BASES:
        state = json.loads((directory / base / "state.json").read_text(encoding="utf-8"))
        assert state["status"] == "complete"
        assert state["package"] == f"run-{state['run_id']}"
    assert not (directory / "delivery.json").exists()


@pytest.mark.parametrize("stage", ["publication", "history"])
async def test_midnight_during_local_validation_does_not_advance_history(tmp_path, monkeypatch, stage):
    now = datetime(2026, 12, 14, 23, 59, tzinfo=MOSCOW)
    monkeypatch.setattr(pilot, "_today", lambda: now)
    directory = pilot.request_contract_pilot(tmp_path, now.date(), once=True)
    reader = Reader(now)
    from zakaz import contract_check

    def change_day():
        monkeypatch.setattr(pilot, "_today", lambda: now + timedelta(minutes=1))

    if stage == "history":
        original = contract_check.reconcile_contracts

        def late_computation(**kwargs):
            result = original(**kwargs)
            change_day()
            return result

        monkeypatch.setattr(contract_check, "reconcile_contracts", late_computation)
    else:
        original = contract_check.read_contract_snapshot

        def late_validation(*args, **kwargs):
            result = original(*args, **kwargs)
            change_day()
            return result

        monkeypatch.setattr(contract_check, "read_contract_snapshot", late_validation)

    assert not await pilot.run_requested_pilot(reader, tmp_path, now.date())
    assert reader.called == ["Alpha"]
    output = directory / "Alpha"
    assert not (output / "report.json").exists()
    if stage == "publication":
        assert not list(output.glob("run-*"))
    assert ContractCheckHistory(tmp_path / "history.sqlite3").latest_run("Alpha") is None
    state = json.loads((output / "state.json").read_text(encoding="utf-8"))
    assert state["status"] != "complete" and "день" in state["detail"]


async def test_unlinked_contract_does_not_stop_base_and_keeps_history(tmp_path, monkeypatch, caplog):
    from zakaz import contract_check_delivery as delivery
    from zakaz.contract_check_source import direct_export_witness

    async def unexpected_send(*args, **kwargs):
        pytest.fail("A one-off check must not send the report")

    monkeypatch.setattr(delivery, "_send_once", unexpected_send)
    caplog.set_level("INFO", logger=pilot.logger.name)
    now = datetime(2026, 12, 14, 14, tzinfo=MOSCOW)
    day = now.date()
    prior = now - timedelta(days=1)
    monkeypatch.setattr(pilot, "_today", lambda: prior)
    pilot.request_contract_pilot(tmp_path, prior.date(), once=True)
    assert await pilot.run_requested_pilot(Reader(prior), tmp_path, prior.date())
    history = ContractCheckHistory(tmp_path / "history.sqlite3")
    previous_runs = {base: history.latest_run(base) for base in BASES}
    monkeypatch.setattr(pilot, "_today", lambda: now)
    directory = pilot.request_contract_pilot(tmp_path, day, once=True)
    reader = Reader(now)
    read = reader.collect_contract_base

    async def broken_reference(base):
        capture = await read(base)
        if base == "Gamma":
            journal = capture.lists.contracts
            statuses = capture.lists.statuses
            attempt_id = journal.witness.attempt_id
            # Keep one on-line vehicle with a verifiable contract and one whose
            # driver matches the unlinked contract but whose plate does not.
            statuses.raw = statuses.raw.removesuffix(b"1\t\t\t\r\n")
            statuses.raw += "А222ВВ777\tКолонна 1\tНа линии\tУсловный Олег Петрович\r\n".encode()
            statuses.raw += b"2\t\t\t\r\n"
            statuses.witness = direct_export_witness("statuses", statuses.raw, base=base, attempt_id=attempt_id)
            journal.raw = journal.raw.replace("С111АА777".encode(), "Автомобиль без номера".encode())
            journal.raw += (
                "Д-2\t02.01.2020 10:11:12\tДействующий\tА222ВВ777\tУсловный Олег Петрович"
                f"\t02.01.2020\t{day.isoformat()}\r\n"
            ).encode()
            journal.witness = direct_export_witness(
                "contracts", journal.raw, base=base, attempt_id=attempt_id,
            )
        return capture

    reader.collect_contract_base = broken_reference
    assert await pilot.run_requested_pilot(reader, tmp_path, day)
    assert not await pilot.run_requested_pilot(reader, tmp_path, day)
    assert reader.called == list(BASES)
    for base, previous in previous_runs.items():
        raw_state = (directory / base / "state.json").read_text(encoding="utf-8")
        state = json.loads(raw_state)
        latest = history.latest_run(base)
        assert state["status"] == "complete"
        assert latest["result"]["as_of"] == day.isoformat()
        assert latest["result"]["source"] == state["run_id"]
        assert history.get_run(base, previous["result"]["source"]) == previous
        for private in ("Тестов", "Условный", "С111АА777", "А222ВВ777", "C111AA777", "A222BB777"):
            assert private not in raw_state + caplog.text

    report = json.loads((directory / "Gamma/report.json").read_text(encoding="utf-8"))
    result = history.latest_run("Gamma")["result"]
    assert report["complete"] and report["vehicles_checked"] == 2
    assert report["outcomes"] == {"no_contract": 1, "ok": 1}
    vehicles = {row["plate_raw"]: row for row in result["vehicles"]}
    assert set(vehicles) == {"С111АА777", "А222ВВ777"}
    unmatched = vehicles["С111АА777"]
    assert unmatched["outcome"] == "no_contract"
    assert unmatched["selected_contract"] is None and unmatched["contracts"] == []
    assert vehicles["А222ВВ777"]["selected_contract"]["number"] == "Д-2"

    assert report["unlinked_contracts"] == result["unlinked_contracts"]
    contract, = report["unlinked_contracts"]
    assert contract["number"] == "Д-1"
    assert not contract["plate"] and contract["vehicle"] == "Автомобиль без номера"
    assert contract["driver"] == "Тестов Иван Сергеевич" and contract["state"] == "current"

    body = delivery._body(tmp_path, day)
    assert all(f"{base} · {day}" in body for base in BASES)
    _, heading, details = body.partition("Договоры без распознанного госномера")
    assert heading
    for field in (
        "Д-1", "10:11:12", "Тестов Иван Сергеевич", "Действующий", day.isoformat(), contract["vehicle"],
    ):
        assert field in details
    assert "Д-2" not in details
    assert not (directory / "delivery.json").exists()
