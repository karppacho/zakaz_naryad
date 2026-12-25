import asyncio
import sys
from contextlib import closing
from sqlite3 import connect

import pytest
from openpyxl import Workbook
from sqlalchemy.ext.asyncio import create_async_engine

from tools.confirm_gearbox_intervals import INTERVALS
from tools.import_service_oils import (
    GEARBOX_INTERVAL,
    HEADERS,
    import_data,
    main,
    standards_from_rows,
)
from zakaz.storage import Base


@pytest.fixture
async def database(tmp_path):
    path = tmp_path / "synthetic.db"
    url = f"sqlite+aiosqlite:///{path}"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await engine.dispose()
    return path, url


def standards(*rows):
    cells = [(*HEADERS, GEARBOX_INTERVAL)]
    for (name, box), km in rows:
        brand, model = name.split(" ", 1)
        cells.append((brand, model, box, None, None, "Моторное", 4, km))
    return standards_from_rows(cells)


def snapshot(path):
    with closing(connect(path)) as db:
        return tuple(db.iterdump())


@pytest.mark.parametrize(("key", "km"), INTERVALS.items())
async def test_conflicting_excel_rejected_without_partial_changes(database, key, km):
    path, url = database
    await import_data(url, standards((key, km)), [])
    before = snapshot(path)
    other = (("EXEED LX", "АКПП"), 40_000)
    cards = [dict(code="1", plate=None, registration_certificate="", model="EXEED LX", gearbox="АКПП")]
    for _ in range(2):
        with pytest.raises(ValueError, match=rf"{key[0]} {key[1]}.*{km}.*{km + 1}"):
            await import_data(url, standards(other, (key, km + 1)), cards)
        assert snapshot(path) == before


async def test_empty_matching_and_initial_intervals_are_repeatable(database):
    path, url = database
    key = ("LADA GRANTA", "МКПП")
    await import_data(url, standards((key, None)), [])
    with closing(connect(path)) as db:
        assert db.execute("SELECT gearbox_interval_km FROM oil_model_standards").fetchall() == [(None,)]
    await import_data(url, standards((key, 50_000)), [])
    before = snapshot(path)
    for value in (None, 50_000, 50_000):
        await import_data(url, standards((key, value)), [])
        assert snapshot(path) == before


async def test_other_excel_managed_configuration_can_still_be_updated(database):
    path, url = database
    key = ("EXEED LX", "АКПП")
    for km in (40_000, 45_000):
        await import_data(url, standards((key, km)), [])
    with closing(connect(path)) as db:
        assert db.execute("SELECT gearbox_interval_km FROM oil_model_standards").fetchall() == [(45_000,)]


def test_workbook_conflict_is_reported_to_operator(database, monkeypatch, capsys):
    path, url = database
    asyncio.run(import_data(url, standards((("LADA GRANTA", "МКПП"), 50_000)), []))
    before = snapshot(path)
    workbook = path.with_suffix(".xlsx")
    book = Workbook()
    book.active.append((*HEADERS, GEARBOX_INTERVAL))
    book.active.append(("Lada (ВАЗ)", "Granta", "МКПП", None, None, None, None, "40 000"))
    book.save(workbook)
    book.close()
    monkeypatch.setattr(sys, "argv", ["import_service_oils.py", str(workbook), "--database", str(path)])
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    result = capsys.readouterr()
    assert not result.out
    assert "LADA GRANTA МКПП" in result.err and "50000" in result.err and "40000" in result.err
    assert "Импорт отменён" in result.err
    assert snapshot(path) == before
