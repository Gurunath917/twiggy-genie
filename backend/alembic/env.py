import asyncio
import os
import sys
from pathlib import Path
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config
from dotenv import load_dotenv

# Project paths
BACKEND_DIR = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_DIR.parent

# Make the application importable
sys.path.insert(0, str(BACKEND_DIR))

# Load environment variables from the project root
load_dotenv(PROJECT_ROOT / ".env")

# Alembic configuration
config = context.config

if (
    config.config_file_name is not None
    and config.attributes.get("configure_logger", True)
):
    fileConfig(config.config_file_name)

# Load SQLAlchemy metadata
from app.db.base import Base
from app.db.connect import prepare_asyncpg_url_and_connect_args
import app.models  # Register application models when added

target_metadata = Base.metadata

# Read the database URL securely and normalize for asyncpg + managed PostgreSQL TLS.
raw_database_url = os.getenv("DATABASE_URL")

if not raw_database_url:
    raise RuntimeError("DATABASE_URL is missing from environment / project .env file.")

database_url, db_connect_args = prepare_asyncpg_url_and_connect_args(
    raw_database_url,
    db_ssl_mode=os.getenv("DB_SSL_MODE") or None,
    db_ssl_root_cert=os.getenv("DB_SSL_ROOT_CERT") or None,
)

# Escape percent signs for ConfigParser compatibility
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))


def run_migrations_offline() -> None:
    """Run migrations without creating a database connection."""
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    """Run migrations using an active database connection."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Create an asynchronous connection for PostgreSQL migrations."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=db_connect_args,
    )

    try:
        async with connectable.connect() as connection:
            await connection.run_sync(do_run_migrations)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations using an asynchronous database connection."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
