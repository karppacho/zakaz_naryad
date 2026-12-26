import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import create_engine

from tools.confirm_gearbox_intervals import confirm_intervals
from zakaz.engine_due import EngineReading, evaluate
from zakaz.engine_due_daily import readonly_sessions
from zakaz.gearbox_due import load_gearbox_intervals
from zakaz.storage import (
    CURRENT_FLEET_CATALOGUE,
    Base,
    CurrentFleetVehicleRow,
    OilStandardRow,
    OilVehicleRow,
    ServiceMeta,
)

STANDARDS = [("Granta", "МКПП", 50_000), ("Largus", "МКПП", 70_000), ("Largus", "АКПП", 50_000)]


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "копия.db"
    engine = create_engine(f"sqlite:///{path}")
    try:
        Base.metadata.create_all(engine)
        with engine.begin() as conn:
            conn.execute(ServiceMeta.__table__.insert(), dict(key=CURRENT_FLEET_CATALOGUE, value="2026-12-22T19:00:00+00:00"))
            for i, (model, gearbox, _) in enumerate(STANDARDS, 1):
                plate = f"А10{i}ВС000"
                conn.execute(OilStandardRow.__table__.insert(), dict(
                    model_key=f"LADA {model.upper()}", make="Lada", model=model, gearbox=gearbox,
                    engine_oil="ДВС", engine_litres="4", gearbox_oil="КПП", gearbox_litres="5",
                ))
                conn.execute(CurrentFleetVehicleRow.__table__.insert(), dict(
                    code=str(i), plate=plate, registration=plate, model=f"ВАЗ {model}",
                ))
                conn.execute(OilVehicleRow.__table__.insert(), dict(
                    code=str(i), plate=plate, model=f"Lada {model}", gearbox=gearbox, registration_certificate="",
                ))
            conn.execute(OilStandardRow.__table__.insert(), dict(
                model_key="LADA GRANTA", make="Lada", model="Granta", gearbox="АКПП", gearbox_interval_km=42_000,
            ))
    finally:
        engine.dispose()
    return path


def snapshot(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute("SELECT * FROM oil_model_standards ORDER BY model_key, gearbox").fetchall()


async def test_only_confirmed_intervals_change_and_overrun_starts_after_the_limit(database):
    before = snapshot(database)
    assert confirm_intervals(database) == 3
    assert snapshot(database) == before
    assert confirm_intervals(database, apply=True) == 3
    assert confirm_intervals(database, apply=True) == 0
    after = snapshot(database)
    assert [row[:-1] for row in after] == [row[:-1] for row in before]
    assert [row[-1] for row in after] == [42_000, 50_000, 50_000, 70_000]
    async with readonly_sessions(database) as sessions:
        intervals = await load_gearbox_intervals(sessions)
    assert len(intervals) == 3
    for i, (_, _, expected) in enumerate(STANDARDS, 1):
        plate = f"А10{i}ВС000"
        actual = intervals[plate, str(i)]
        assert actual == expected
        for extra in (0, 1):
            reading = EngineReading("stels", f"1c:{i}", plate, "service", 5000,
                                    5000 + expected + extra, interval_km=actual)
            alerts = evaluate([reading], {}, unit="gearbox").alerts
            assert [(a.action, a.overrun_km) for a in alerts] == ([("invite", 1)] if extra else [])


@pytest.mark.parametrize("problem", ["missing", "conflict", "interrupted"])
def test_incomplete_or_conflicting_update_keeps_entire_original_catalogue(database, problem):
    with closing(sqlite3.connect(database)) as db, db:
        target = "WHERE model_key='LADA LARGUS' AND gearbox='АКПП'"
        if problem == "missing":
            db.execute("DELETE FROM oil_model_standards " + target)
        elif problem == "conflict":
            db.execute("UPDATE oil_model_standards SET gearbox_interval_km=45000 " + target)
        else:
            db.execute("""CREATE TRIGGER stop_update BEFORE UPDATE ON oil_model_standards
                          WHEN NEW.gearbox='АКПП' BEGIN SELECT RAISE(ABORT, 'stop'); END""")
    before = snapshot(database)
    with pytest.raises(sqlite3.IntegrityError if problem == "interrupted" else ValueError):
        confirm_intervals(database, apply=True)
    assert snapshot(database) == before


def test_wrong_database_path_does_not_create_new_file(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(FileNotFoundError):
        confirm_intervals(path, apply=True)
    assert not path.exists()
