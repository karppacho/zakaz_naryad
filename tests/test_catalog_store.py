import asyncio
import csv
import json
import sqlite3

import pytest
from typer.testing import CliRunner

from tests.test_service import service  # noqa: F401
from zakaz.catalog import CatalogItem, CatalogSnapshot
from zakaz.catalog_store import (
    CatalogStore,
    load_catalog_export,
    read_catalog,
    work_hints_from_history,
)
from zakaz.cli import app


def sample(version="a", label="Фильтр"):
    return CatalogSnapshot(source_sha256=version * 64, items=[
        CatalogItem(id="1", name=label, article="F1"),
        CatalogItem(id="2", name=label, article="F1")])


async def test_complete_import_preserves_duplicates_and_rejects_partial_or_invalid_replacement(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    raw = sample()
    assert not (await store.replace("materials", raw)).complete
    assert (await store.replace("materials", raw, expected_count=2)).complete
    with pytest.raises(ValueError, match="число элементов"):
        await store.replace("materials", sample("b"))
    with pytest.raises(ValueError, match="количество элементов"):
        await store.replace("materials", sample("b"), expected_count=3)
    with pytest.raises(ValueError, match="Содержимое"):
        await store.replace("materials", sample(label="Подмена"), expected_count=2)
    assert (await store.materials()).items == raw.items
    assert await store.works() is None


async def test_competing_replacements_never_mix_catalogues(service):  # noqa: F811
    store = CatalogStore(service.sessions)
    await asyncio.gather(*(store.replace("works", sample(v, v), expected_count=2) for v in "abc"))
    async with service.sessions() as session:
        result = await read_catalog(session, "works")
        assert result.complete
        assert {i.name for i in result.snapshot.items} == {result.snapshot.source_sha256[0]}


def test_catalog_command_loads_standard_work_columns_and_preserves_source_codes(tmp_path, monkeypatch):
    target = tmp_path / "target.db"
    monkeypatch.setenv("ZAKAZ_DATABASE_URL", f"sqlite+aiosqlite:///{target}")
    monkeypatch.setenv("ZAKAZ_STORAGE_DIR", str(tmp_path / "files"))
    table = tmp_path / "работы.csv"
    table.write_text('Код;Наименование\n0008;"Замена; фильтра"\n0010;Проверка\n', encoding="utf-8-sig")
    bad = CliRunner().invoke(app, ["catalog", "sync-db", "works", str(table), "--expected-count", "4"])
    assert bad.exit_code != 0
    ok = CliRunner().invoke(app, ["catalog", "sync-db", "works", str(table), "--expected-count", "2"])
    assert ok.exit_code == 0, ok.output
    assert json.loads(ok.stdout)["complete"]
    with sqlite3.connect(target) as db:
        assert db.execute("SELECT name, code FROM one_c_catalog_items ORDER BY ordinal").fetchall() == [
            ("Замена; фильтра", "0008"), ("Проверка", "0010")]
    with pytest.raises(ValueError, match="колонки"):
        load_catalog_export(table, "materials")


def test_native_service_flag_preserves_multiline_quotes_and_does_not_mix_catalogues(tmp_path):
    path = tmp_path / "list.csv"
    name = 'Диск\tколеса "17\nпередний'
    with path.open("w", encoding="utf-8-sig", newline="") as target:
        writer = csv.writer(target, delimiter=";", quoting=csv.QUOTE_ALL)
        writer.writerow(["Наименование", "Код", "Артикул", "Услуга"])
        writer.writerow([name, "", "ОР-17", "Да"])
    work, = load_catalog_export(path, "works").items
    assert (work.name, work.code, work.article) == (name, "", "ОР-17")
    with pytest.raises(ValueError, match="Признак услуги"):
        load_catalog_export(path, "materials")


async def test_history_suggestions_only_use_observed_names_and_never_replace_a_catalogue(tmp_path, service):  # noqa: F811
    source = tmp_path / "history.db"
    plate = "А123АА777"
    summary = dict(plate=plate, number="0001", date="20.11.2026")
    snapshot = dict(document=dict(number="0001", date=summary["date"]), vehicle_display=plate, plate=plate,
                    works=[dict(name="Замена фильтра"), dict(name="Обрезан…")], source_identity_verified=True,
                    issues=["works.1.truncated", "works.row_count_unverified"])
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE fleet_orders (summary TEXT, snapshot TEXT)")
        db.executemany("INSERT INTO fleet_orders VALUES (?, ?)", [
            (json.dumps(summary), json.dumps(snapshot)),
            (json.dumps(dict(summary, number="0002")), json.dumps(dict(snapshot, works=[dict(name="Подмена")]))),
        ])
    hints, orders = work_hints_from_history(source)
    assert orders == 1
    assert [row.name for row in hints.items] == ["Замена фильтра"]
    store = CatalogStore(service.sessions)
    saved = await store.replace("works", hints, origin="history")
    assert saved.origin == "history" and not saved.complete
    with pytest.raises(ValueError, match="неполные подсказки"):
        await store.replace("works", hints, origin="history", expected_count=1)
    await store.replace("works", sample())
    with pytest.raises(ValueError, match="не могут заменить"):
        await store.replace("works", hints, origin="history")
