"""Run the combined repairs report independently of the Telegram/1C browser."""

import argparse
import asyncio
import logging
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from zakaz.fleet_store import HistoryStore
from zakaz.google_sheets import SheetsPublisher
from zakaz.maintenance import repair_export_loop
from zakaz.repair_baseline import verify_published_register

if TYPE_CHECKING:
    from zakaz.config import Settings


class RepairWorkerSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ZAKAZ_", env_file=".env", extra="ignore", hide_input_in_errors=True)

    database_url: str = "sqlite+aiosqlite:///data/zakaz.db"
    google_sheets_id: str | None = None
    google_sheets_credentials: Path | None = None


async def run(settings: "RepairWorkerSettings | Settings", *, verify_register: bool = False) -> None:
    if not settings.google_sheets_id or not settings.google_sheets_credentials:
        raise ValueError("Укажите ID Google-таблицы и путь к файлу служебной учётной записи")
    engine = create_async_engine(settings.database_url)
    try:
        store = HistoryStore(async_sessionmaker(engine, expire_on_commit=False))
        publisher = SheetsPublisher(settings.google_sheets_id, settings.google_sheets_credentials)
        if verify_register:
            count = await verify_published_register(store, publisher)
            print(f"Сверено записей уже опубликованного журнала 1С: {count}")
        else:
            await repair_export_loop(store, publisher)
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Общий отчёт по ремонтам в Google Таблицах")
    parser.add_argument("--database-url", help="Подключение к БД бота")
    parser.add_argument("--spreadsheet-id", dest="google_sheets_id", help="ID рабочей Google-таблицы")
    parser.add_argument("--credentials", dest="google_sheets_credentials", type=Path,
                        help="Путь к JSON служебной учётной записи Google")
    parser.add_argument("--verify-published-register", action="store_true",
                        help="Сверить существующий журнал в таблице с БД и сохранить основу для отчёта")
    options = vars(parser.parse_args())
    verify_register = options.pop("verify_published_register")
    settings = RepairWorkerSettings(**{key: value for key, value in options.items() if value is not None})
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s: %(message)s")
    asyncio.run(run(settings, verify_register=verify_register))


if __name__ == "__main__":
    main()
