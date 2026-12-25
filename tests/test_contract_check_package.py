import json
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import load_workbook
from test_contract_check_pilot import _export
from test_driver_pilot import NAME, NOW, capture

from zakaz.contract_check import check_contract_package
from zakaz.contract_check_access import ColumnGrant, ContractAccess
from zakaz.contract_check_collection import save_browser_package
from zakaz.contract_check_history import ContractCheckHistory
from zakaz.contract_check_package import build_contract_package
from zakaz.contract_check_source import (
    BASES,
    CONTRACT_COLUMNS,
    STATUS_COLUMNS,
    direct_export_witness,
)

ACCESS = ContractAccess(chat_id=321, version="v1", bases=frozenset(BASES), confirmed=True)
PLATE = "С111АА777"
FIRST = "Парк 1"
SECOND = "Парк 2"
DEBT = "Служебное примечание для проверки"


def _row(plate=PLATE, division=FIRST, driver=NAME, end="2026-12-17", number="Д-1"):
    return plate, division, driver, end, number


def _save(directory, now=NOW, *, custom=None, publish=True):
    ids = {}
    for base in BASES:
        rows = (custom or {}).get(base, [_row(number=f"Д-{base}")])
        package = capture(base, now, comment=DEBT)
        statuses = [[plate, division, "На линии", driver] for plate, division, driver, _, _ in rows]
        contracts = [[number, "01.01.2020 10:11:12", "Действующий", plate, driver, "01.01.2020", end]
                     for plate, _, driver, end, number in rows if end]
        # A local data-quality case, never a case for a recipient.
        contracts.append(["СКРЫТЫЙ", "01.01.2020 10:11:12", "Действующий",
                          "Нет ТС", "Неизвестный Водитель", "01.01.2020", "2026-12-01"])
        for key, columns, values in (("statuses", STATUS_COLUMNS, statuses),
                                     ("contracts", CONTRACT_COLUMNS, contracts)):
            data = _export(key, columns, values, now)
            if key == "statuses":
                data.raw += f"{len(statuses)}\t\t\t\r\n".encode()
            data.witness = direct_export_witness(
                key, data.raw, base=base, attempt_id=package.lists.drivers.attempt_id,
            )
            setattr(package.lists, key, data)
        folder = directory / now.date().isoformat() / base
        folder.mkdir(parents=True, exist_ok=True)
        manifest = save_browser_package(folder, package, base=base, now=now)
        report = check_contract_package(
            manifest, base=base, history=directory / "history.sqlite3", now=now,
        )
        assert report["complete"]
        ids[base] = report["run_id"]
        if publish:
            (folder / "state.json").write_text(json.dumps({
                "status": "complete", "package": manifest.parent.name, "run_id": ids[base],
            }), encoding="utf-8")
    return ids


def _build(directory, *, ids=None, now=NOW, access=ACCESS, **kwargs):
    return build_contract_package(
        directory, now.date(), run_ids=ids if ids is not None else _save(directory, now),
        access=access, **kwargs,
    )


def _column(*divisions, base="Alpha"):
    return ColumnGrant(base=base, column="Север", divisions=frozenset(divisions), confirmed=True)


def test_complete_first_delivery_validates_exact_runs_and_does_not_change_history(tmp_path):
    ids = _save(tmp_path, custom={"Gamma": [_row(end=None)]})
    _save(tmp_path, NOW + timedelta(minutes=5), publish=False)
    history = tmp_path / "history.sqlite3"
    original = history.read_bytes()
    package = _build(tmp_path, ids=ids, include_xlsx=True)
    assert history.read_bytes() == original
    assert package.day == NOW.date() and package.run_ids == ids
    assert package.access_fingerprint == ACCESS.fingerprint
    assert package.open_count == package.new_count == 3
    assert package.changed_count == package.closed_count == package.unchanged_count == 0
    assert "Подходящий договор не найден" in package.text
    for text in (*BASES, PLATE, NAME, "Д-Beta", "Действующий", "2026-12-17", "истёк срок"):
        assert text in package.text
    for text in (PLATE, NAME, DEBT, FIRST):
        assert text not in package.baseline
        assert text not in repr(package)
    assert "СКРЫТЫЙ" not in package.text and "Неизвестный" not in package.text
    assert DEBT not in package.text and DEBT not in package.caption
    assert not list(tmp_path.rglob("*.xlsx"))
    assert not list(tmp_path.rglob("delivery*"))
    _, raw = package.documents[-1]
    book = load_workbook(BytesIO(raw))
    assert book["Сводка"]["A5"].value == 2  # Expired-only XLSX is not the full list.
    assert book["Beta"]["N6"].value is None and book["Beta"]["O6"].value is None
    repeat = _build(tmp_path, ids=ids, include_xlsx=True)
    assert package == repeat
    with ZipFile(BytesIO(raw)) as archive:
        assert len({part.date_time for part in archive.infolist()}) == 1


@pytest.mark.parametrize(("work", "debt"), [(False, True), (True, False), (True, True)])
def test_short_text_is_complete_in_single_xlsx_caption_and_rights_are_independent(tmp_path, work, debt):
    ids = _save(tmp_path, custom={base: [_row(end="2026-12-31")] for base in BASES[1:]})
    access = replace(ACCESS, include_work_conditions=work, include_debt_comment=debt)
    package = _build(tmp_path, ids=ids, include_xlsx=True, access=access)
    assert package.caption == package.text and PLATE in package.caption
    assert DEBT not in package.caption and DEBT not in package.baseline
    (name, raw), = package.documents
    assert name.endswith(".xlsx")
    sheet = load_workbook(BytesIO(raw))["Alpha"]
    assert sheet["N6"].value == ("Alpha тест" if work else None)
    assert sheet["O6"].value == (DEBT if debt else None)


def test_columns_overlap_without_foreign_rows_totals_or_files(tmp_path):
    hidden = _row("А234ВВ77", SECOND, "Закрытый Водитель", number="ЧУЖОЙ")
    ids = _save(tmp_path, custom={"Alpha": [_row(), hidden]})
    access = replace(ACCESS, bases=frozenset({"Beta"}), columns=frozenset({
        _column(FIRST), _column(FIRST, base="Beta"),
    }))
    package = _build(tmp_path, ids=ids, access=access)
    assert package.open_count == package.new_count == 2 and not package.documents
    assert package.text.count(PLATE) == 2
    assert "Beta" in package.text and "Alpha" in package.text
    for text in ("Gamma", "А234ВВ77", SECOND, "Закрытый", "ЧУЖОЙ", "СКРЫТЫЙ"):
        assert text not in package.text and text not in package.caption
    with pytest.raises(ValueError):
        _build(tmp_path, ids=ids, access=access, include_xlsx=True)
    empty = replace(ACCESS, bases=frozenset(), columns=frozenset({_column("Нет машин")}))
    package = _build(tmp_path, ids=ids, access=empty)
    assert package.open_count == 0 and PLATE not in package.text and NAME not in package.text


def test_last_confirmed_not_last_collected_and_no_false_closure_for_transfers(tmp_path):
    first = _build(tmp_path)
    _save(tmp_path, NOW + timedelta(days=1), custom={"Beta": [_row(end=None)]})
    now = NOW + timedelta(days=2)
    ids = _save(tmp_path, now, custom={
        "Gamma": [_row(end="2026-12-22")], "Alpha": [_row(division=SECOND, end=None)],
    })
    current = _build(tmp_path, now=now, ids=ids, previous=first.baseline)
    assert current.open_count == 2 and current.unchanged_count == 1
    assert current.changed_count == current.closed_count == 1 and current.new_count == 0
    assert "Изменился" in current.text and "Д-Beta" not in current.text
    restricted = replace(ACCESS, bases=frozenset({"Beta"}), columns=frozenset({_column(FIRST)}))
    own = _build(tmp_path, now=now, ids=ids, previous=first.baseline, access=restricted)
    assert own.open_count == own.unchanged_count == 1
    assert own.closed_count == own.changed_count == own.new_count == 0
    assert "Alpha" not in own.text and "Gamma" not in own.text
    foreign = json.dumps({**json.loads(first.baseline), "chat_id": 999})
    for bad in (current.baseline, "{}", "{", foreign):
        with pytest.raises(ValueError):
            _build(tmp_path, now=now, ids=ids, previous=bad)


def test_gaining_a_column_does_not_disclose_a_previously_inaccessible_case(tmp_path):
    prior = _build(tmp_path, access=replace(ACCESS, bases=frozenset({"Gamma"})))
    now = NOW + timedelta(days=1)
    expanded = _build(tmp_path, now=now, previous=prior.baseline)
    assert expanded.new_count == 2 and expanded.changed_count == 0
    assert "Д-Beta" in expanded.text and "Д-Alpha" in expanded.text
    assert "Д-Gamma" not in expanded.text
    changed = replace(ACCESS, bases=frozenset(), columns=frozenset({_column(SECOND)}))
    later = now + timedelta(days=1)
    ids = _save(tmp_path, later, custom={"Alpha": [_row(division=SECOND)]})
    own = _build(tmp_path, now=later, ids=ids, previous=expanded.baseline, access=changed)
    assert own.new_count == 1 and own.changed_count == own.closed_count == 0
    assert FIRST not in own.text


def test_caption_limit_counts_utf16_but_standalone_text_has_larger_limit(tmp_path):
    ids = _save(tmp_path, custom={
        "Alpha": [_row(division="🚗" * 430)],
        "Beta": [_row(end="2026-12-25")], "Gamma": [_row(end="2026-12-25")],
    })
    message = _build(tmp_path, ids=ids)
    assert len(message.text) < 1024 < len(message.text.encode("utf-16-le")) // 2 < 4096
    assert not message.documents
    with_excel = _build(tmp_path, ids=ids, include_xlsx=True)
    assert len(with_excel.documents) == 2
    assert with_excel.documents[0][1].decode() == message.text


def test_workbook_failure_does_not_expose_source_text_or_require_recollection(tmp_path, monkeypatch):
    ids = _save(tmp_path)

    def fail(*args, **kwargs):
        raise ValueError(f"{DEBT} {NAME}")

    with monkeypatch.context() as patch:
        patch.setattr("zakaz.contract_check_package.build_expiry_workbook", fail)
        with pytest.raises(ValueError) as error:
            _build(tmp_path, ids=ids, include_xlsx=True)
        assert NAME not in str(error.value) and DEBT not in str(error.value)
    retry = _build(tmp_path, ids=ids, include_xlsx=True)
    assert retry.run_ids == ids and retry.documents[-1][0].endswith(".xlsx")


@pytest.mark.parametrize("xlsx", [False, True])
def test_long_text_keeps_last_case_and_does_not_expose_extra_fields(tmp_path, xlsx):
    rows = [_row(f"С{i:03}АА777", number=f"Номер-{i}") for i in range(101, 131)]
    ids = _save(tmp_path, custom={"Gamma": rows})
    result = _build(tmp_path, ids=ids, include_xlsx=xlsx)
    assert len(result.text.encode("utf-16-le")) // 2 > 4096
    assert len(result.caption.encode("utf-16-le")) // 2 <= 1024
    assert len(result.documents) == 1 + xlsx and result.documents[0][0].endswith(".txt")
    text = result.documents[0][1].decode("utf-8")
    assert text == result.text and "Номер-130" in text
    assert "СКРЫТЫЙ" not in text and DEBT not in text


@pytest.mark.parametrize("problem", [
    "two", "other_base", "wrong_day", "incomplete", "source", "checksum", "method", "result",
])
def test_even_limited_recipient_requires_three_verified_current_packages(tmp_path, monkeypatch, problem):
    ids = _save(tmp_path)
    folder = tmp_path / NOW.date().isoformat() / "Beta"
    if problem == "two":
        ids.pop("Beta")
    elif problem == "other_base":
        ids["Beta"] = ids["Gamma"]
    elif problem == "incomplete":
        (folder / "state.json").write_text('{"status":"retry"}', encoding="utf-8")
    elif problem == "source":
        path = folder / f"run-{ids['Beta']}" / "drivers.tsv"
        path.write_bytes(path.read_bytes() + b"\n")
    else:
        original = ContractCheckHistory.get_run

        def altered(self, base, run_id):
            entry = original(self, base, run_id)
            if base == "Beta":
                if problem == "wrong_day":
                    entry["result"]["as_of"] = "2026-12-17"
                elif problem == "checksum":
                    entry["exports"]["vehicles"]["sha256"] = "0" * 64
                elif problem == "method":
                    entry["exports"]["contracts"]["method"] = "old"
                else:
                    entry["result"]["vehicles"][0]["driver"] = "Подмена Имени"
            return entry

        monkeypatch.setattr(ContractCheckHistory, "get_run", altered)
    with pytest.raises(ValueError) as error:
        _build(tmp_path, ids=ids, access=replace(ACCESS, bases=frozenset({"Gamma"})))
    assert "Подмена" not in str(error.value) and NAME not in str(error.value)
