"""Import model oil standards and service intervals, optionally with a Alpha automobile list."""
import argparse
import asyncio
import csv
import re
from collections import Counter
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.config import Settings
from zakaz.oil_store import (
    OilSpec,
    bind_imported_card,
    card_code,
    gearbox_key,
    model_key,
    oil_standard_confirmation,
    oil_standard_confirmation_key,
    oil_standard_date_key,
)
from zakaz.one_c_search import validated_plate
from zakaz.storage import OilStandardRow, OilVehicleRow, ServiceMeta, VehicleOilAnswerRow

if __package__:
    from .confirm_gearbox_intervals import INTERVALS as CONFIRMED_INTERVALS
else:  # Direct invocation: python tools/import_service_oils.py ...
    from confirm_gearbox_intervals import INTERVALS as CONFIRMED_INTERVALS

HEADERS = ("Марка", "Модель", "Коробка передач", "тип масла", "Масло кпп л",
           "масло двс", "л масла для двс")
GEARBOX_CORRECTION = "Тип коробки (уточнить)"
GEARBOX_INTERVAL = "Пробег до следующего ТО КПП, км"


def clean(value) -> str:
    return " ".join(str(value if value is not None else "").split())


def read_pair(name, volume) -> tuple[str | None, str | None]:
    name, volume = clean(name), clean(volume)
    if not name and not volume:
        return None, None
    prefix = "Масло трансмисионное синтетическое Rolf Professional"
    name = re.sub(rf"^{prefix} {prefix}(?= )", prefix, name)
    spec = OilSpec(name, Decimal(volume.replace(",", ".")))
    return spec.name, format(spec.litres.normalize(), "f")


def standards_from_rows(rows) -> list[dict]:
    values = iter(rows)
    header = [clean(x).casefold() for x in next(values, ())]
    if any(header.count(key.casefold()) != 1 for key in HEADERS):
        raise ValueError("В Excel требуются семь колонок: " + ", ".join(HEADERS))
    indices = [header.index(key.casefold()) for key in HEADERS]
    optional = [GEARBOX_CORRECTION.casefold(), GEARBOX_INTERVAL.casefold()]
    if any(header.count(key) > 1 for key in optional):
        raise ValueError("В Excel повторяются дополнительные колонки КПП")
    correction_index, interval_index = [header.index(key) if key in header else None for key in optional]
    result = {}
    for number, cells in enumerate(values, 2):
        if not any(clean(x) for x in cells):
            continue
        try:
            make, model, box, box_oil, box_l, motor_oil, motor_l = [clean(cells[i]) for i in indices]
            if not make or not model:
                raise ValueError("нет марки или модели")
            if correction_index is not None:
                box = clean(cells[correction_index]) or box
            key, gear = model_key(f"{make} {model}"), gearbox_key(box)
            engine, engine_litres = read_pair(motor_oil, motor_l)
            transmission, transmission_litres = read_pair(box_oil, box_l)
            interval = None
            interval_text = clean(cells[interval_index]) if interval_index is not None else ""
            if interval_text:
                value = Decimal(interval_text.replace(" ", "").replace(",", "."))
                if not value.is_finite() or not 1 <= value <= 2_147_483_647 or value != value.to_integral_value():
                    raise ValueError("интервал ТО КПП должен быть положительным целым числом километров")
                interval = int(value)
            if (transmission or interval) and not gear:
                raise ValueError("не указан тип КПП для трансмиссионного масла или интервала ТО")
            oils = dict(engine_oil=engine, engine_litres=engine_litres,
                        gearbox_oil=transmission, gearbox_litres=transmission_litres, gearbox_interval_km=interval)
            existing = result.setdefault((key, gear), dict(model_key=key, gearbox=gear, make=make, model=model, **oils))
            if any(existing[field] != value for field, value in oils.items()):
                raise ValueError("два разных норматива для одной комплектации")
        except (InvalidOperation, ValueError, IndexError) as exc:
            raise ValueError(f"Ошибка в строке Excel {number}: {exc}") from exc
    if not result:
        raise ValueError("В таблице нет строк с нормативами")
    return list(result.values())


def read_cards(path: Path) -> list[dict]:
    rows = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, delimiter="\t")
        if not {"Код", "Гос номер", "СТС", "Модель", "Тип КПП"} <= set(reader.fieldnames or ()):
            raise ValueError("Не найдены поля списка автомобилей Alpha")
        for number, raw in enumerate(reader, 2):
            code = card_code(clean(raw["Код"]))
            if not code or code in rows:
                raise ValueError(f"Пустой или повторный код карточки в строке {number}")
            rows[code] = dict(code=code, plate=validated_plate(clean(raw["Гос номер"])),
                              registration_certificate=clean(raw["СТС"]), model=clean(raw["Модель"]),
                              gearbox=gearbox_key(clean(raw["Тип КПП"])))
    if not rows:
        raise ValueError("В списке автомобилей нет карточек")
    return list(rows.values())


async def import_data(url, standards, cards) -> None:
    engine = create_async_engine(url)
    try:
        async with async_sessionmaker(engine).begin() as session:
            # Acquire the SQLite writer lock before reading any employee confirmations.
            await session.execute(text("BEGIN IMMEDIATE"))
            old_rows = list(await session.scalars(select(OilStandardRow)))
            old_standards = {(model_key(row.model_key), row.gearbox): row for row in old_rows}
            old_standards.update({(row.model_key, row.gearbox): row for row in old_rows})
            applied_on = datetime.now(ZoneInfo("Europe/Moscow")).date().isoformat()
            applied_standards = [dict(standard) for standard in standards]
            for standard in applied_standards:
                key = standard["model_key"], standard["gearbox"]
                previous = old_standards.get(key)
                old_interval = getattr(previous, "gearbox_interval_km", None)
                incoming = standard.get("gearbox_interval_km")
                if incoming is None:
                    standard["gearbox_interval_km"] = old_interval
                elif old_interval is not None and old_interval == CONFIRMED_INTERVALS.get(key) and incoming != old_interval:
                    raise ValueError(
                        f"{key[0]} {key[1]}: подтверждён интервал ТО КПП {old_interval} км, "
                        f"в Excel — {incoming} км. Импорт отменён, проверьте значение."
                    )
                for kind in ("engine", "gearbox"):
                    name_field, litres_field = f"{kind}_oil", f"{kind}_litres"
                    old_name, old_litres = (getattr(previous, name_field, None), getattr(previous, litres_field, None))
                    name, litres = standard[name_field], standard[litres_field]
                    confirmation_key = oil_standard_confirmation_key(standard["model_key"], standard["gearbox"], kind)
                    marker = await session.get(ServiceMeta, confirmation_key)
                    if marker is not None:
                        if previous is not None and await oil_standard_confirmation(session, previous, kind):
                            # Leave an employee's dated confirmation in place for a blank or equivalent Excel pair.
                            if (name, litres) == (None, None) or (
                                name == old_name and Decimal(litres) == Decimal(old_litres)
                            ):
                                standard[name_field], standard[litres_field] = old_name, old_litres
                                continue
                        await session.delete(marker)
                    if previous is None or (name, litres) != (old_name, old_litres):
                        await session.merge(ServiceMeta(
                            key=oil_standard_date_key(standard["model_key"], standard["gearbox"], kind),
                            value=applied_on,
                        ))
            for table, rows in [(OilStandardRow.__table__, applied_standards), (OilVehicleRow.__table__, cards)]:
                if not rows:
                    continue
                keys = [col.name for col in table.primary_key]
                statement = insert(table)
                updates = {col.name: statement.excluded[col.name] for col in table.columns if col.name not in keys}
                await session.execute(statement.on_conflict_do_update(index_elements=keys, set_=updates), rows)
            # Retire an older spelling only when this import supplies its replacement for the same gearbox.
            imported = {(row["model_key"], row["gearbox"]) for row in standards}
            for previous in await session.scalars(select(OilStandardRow)):
                canonical = model_key(previous.model_key)
                if canonical != previous.model_key and (canonical, previous.gearbox) in imported:
                    await session.delete(previous)
            # Bind earlier plate-only replies at the first import of the corresponding
            # unambiguous card, even if no order arrives before the next catalogue refresh.
            if cards:
                pending = (await session.execute(select(
                    VehicleOilAnswerRow.plate, VehicleOilAnswerRow.kind
                ).where(VehicleOilAnswerRow.card.is_(None), VehicleOilAnswerRow.plate.is_not(None)).distinct())).all()
                for plate, kind in pending:
                    await bind_imported_card(session, plate, kind)
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    parser.add_argument("cards", type=Path, nargs="?", help="TSV автомобилей Alpha для отдельного обновления карточек")
    parser.add_argument("--database", type=Path, required=True, help="Путь к локальной базе SQLite")
    parser.add_argument("--migrate", action="store_true", help="Применить миграции до текущей схемы")
    args = parser.parse_args()
    from openpyxl import load_workbook  # Only needed for this one-time import.
    with args.workbook.open("rb") as stream:
        book = load_workbook(stream, read_only=True, data_only=True)
        try:
            model_sheet = book["Нормы по моделям"] if "Нормы по моделям" in book.sheetnames else book.active
            standards = standards_from_rows(model_sheet.values)
        finally:
            book.close()
    cards = read_cards(args.cards) if args.cards else []
    url = URL.create("sqlite+aiosqlite", database=str(args.database.resolve()))
    if args.migrate:
        config = Config("alembic.ini")
        config.attributes["settings"] = Settings(_env_file=None, database_url=url.render_as_string())
        command.upgrade(config, "head")
    try:
        asyncio.run(import_data(url, standards, cards))
    except ValueError as exc:
        parser.error(str(exc))
    engines = {(r["model_key"], r["engine_oil"], r["engine_litres"]) for r in standards if r["engine_oil"]}
    print("Карточек:", len(cards), "с типом КПП:", sum(bool(c["gearbox"]) for c in cards))
    print("Моделей:", len({r["model_key"] for r in standards}), "вариантов:", len(standards),
          "норм ДВС по моделям:", len(engines), "норм КПП:", sum(bool(r["gearbox_oil"]) for r in standards))
    print("Интервалов ТО КПП:", sum(r["gearbox_interval_km"] is not None for r in standards))
    print("Варианты парка по типу КПП в Excel:", dict(Counter(r["gearbox"] for r in standards)))


if __name__ == "__main__":
    main()
