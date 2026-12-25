import json

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from tools.import_service_oils import HEADERS, import_data, standards_from_rows
from zakaz.oil_store import oil_standard_confirmation_key, oil_standard_date_key
from zakaz.storage import Base, OilStandardRow, OilVehicleRow, ServiceMeta

MODEL = "BELGEE X50"
GEARBOX = "АКПП"
OIL = "Масло моторное Sintec Platinum 7000 SAE 5W-40"
KEY = (MODEL, GEARBOX)
DATE_KEY = oil_standard_date_key(*KEY, "engine")
CONFIRMATION_KEY = oil_standard_confirmation_key(*KEY, "engine")
CONFIRMATION_DATE = "2026-11-25"


async def test_import_preserves_confirmed_oil_until_workbook_changes_the_pair(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'learned-oil.db'}"
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine)
    cards = [dict(code="9042", plate="Т503АВ997", model=MODEL, gearbox=GEARBOX, registration_certificate="")]
    marker = json.dumps({
        "source": "telegram", "name": OIL, "litres": "6.00", "catalog_id": "catalogue:1", "article": None,
        "repair_date": CONFIRMATION_DATE, "confirmed_at": "2026-12-03T13:00:00+00:00",
        "owner": 123, "draft_id": "confirmation-draft",
    })

    async def refresh(engine_oil, engine_litres):
        standards = standards_from_rows([HEADERS, ("BELGEE", "X50", GEARBOX, "ATF", 4, engine_oil, engine_litres)])
        await import_data(url, standards, cards)

    try:
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        async with sessions.begin() as session:
            session.add(OilStandardRow(model_key=MODEL, gearbox=GEARBOX, make="BELGEE", model="X50",
                                       engine_oil=OIL, engine_litres="6.00", gearbox_oil=None, gearbox_litres=None))
            session.add_all([ServiceMeta(key=DATE_KEY, value=CONFIRMATION_DATE),
                             ServiceMeta(key=CONFIRMATION_KEY, value=marker)])

        for oil, litres in [(None, None), (OIL, 6), (None, None)]:
            await refresh(oil, litres)
            async with sessions() as session:
                standard = await session.get(OilStandardRow, KEY)
                assert (standard.engine_oil, standard.engine_litres) == (OIL, "6.00")
                assert (standard.gearbox_oil, standard.gearbox_litres) == ("ATF", "4")
                assert (await session.get(OilVehicleRow, "9042")).model == MODEL
                assert (await session.get(ServiceMeta, DATE_KEY)).value == CONFIRMATION_DATE
                assert (await session.get(ServiceMeta, CONFIRMATION_KEY)).value == marker

        await refresh(OIL, 5)
        async with sessions() as session:
            standard = await session.get(OilStandardRow, KEY)
            assert (standard.engine_oil, standard.engine_litres) == (OIL, "5")
            assert (await session.get(ServiceMeta, DATE_KEY)).value > CONFIRMATION_DATE
            assert await session.get(ServiceMeta, CONFIRMATION_KEY) is None

        await refresh(None, None)
        async with sessions() as session:
            standard = await session.get(OilStandardRow, KEY)
            assert (standard.engine_oil, standard.engine_litres) == (None, None)
    finally:
        await engine.dispose()
