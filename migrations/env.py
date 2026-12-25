import asyncio
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from zakaz.config import Settings
from zakaz.drivematics_store import DrivematicsBase
from zakaz.storage import Base

config = context.config
if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)
settings = config.attributes.get("settings")
if settings is None:
    settings = Settings()
elif not isinstance(settings, Settings):
    raise TypeError("Migration settings must be a validated Settings instance")
config.set_main_option("sqlalchemy.url", settings.database_url.replace("%", "%%"))
target_metadata = [Base.metadata, DrivematicsBase.metadata]


def run_migrations_offline():
    context.configure(
        url=settings.database_url, target_metadata=target_metadata, literal_binds=True
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection):
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations():
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section), prefix="sqlalchemy.", poolclass=pool.NullPool
    )
    if settings.database_url.startswith("sqlite"):
        database = engine.url.database
        if database and database != ":memory:":
            Path(database).parent.mkdir(parents=True, exist_ok=True)
    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_async_migrations())
