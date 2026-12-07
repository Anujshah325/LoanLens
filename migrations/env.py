"""Alembic migration environment for LoanLens (M01)."""

import sys
from logging.config import fileConfig

if sys.platform == "win32":
    import collections
    import platform

    _uname_result = collections.namedtuple(
        "uname_result", ["system", "node", "release", "version", "machine", "processor"]
    )
    platform.uname = lambda: _uname_result(
        "Windows", "DESKTOP", "10", "10.0.19041", "AMD64", "AMD64"
    )
    platform.system = lambda: "Windows"
    platform.machine = lambda: "AMD64"

from alembic import context  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from sqlalchemy import create_engine, pool  # noqa: E402

load_dotenv()

from app.core.config import settings  # noqa: E402
from app.core.database import Base  # noqa: E402
from app.repositories import (  # noqa: E402, F401
    analysis_repo,
    applications_repo,
    audit_repo,
    decisions_repo,
    documents_repo,
    policies_repo,
    reviewers_repo,
    submissions_repo,
    transactions_repo,
)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    configured = config.attributes.get("sqlalchemy.url") or config.get_main_option("sqlalchemy.url")
    return configured.strip() if configured and configured.strip() else settings.sync_database_url


def _version_table_schema() -> str | None:
    """
    Schema for `alembic_version`. The eval harness migrates a dedicated schema whose
    search_path also includes `public` (pgcrypto lives there); without pinning the version
    table, Alembic would find `public.alembic_version` at head and create no eval tables.
    """
    return config.attributes.get("version_table_schema")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode using configured or settings URL."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table_schema=_version_table_schema(),
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode using configured or settings URL."""
    connectable = create_engine(
        _database_url(),
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            version_table_schema=_version_table_schema(),
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
