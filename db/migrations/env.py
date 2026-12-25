"""Alembic migration environment for DealPilot."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from config import DEFAULT_DATABASE_URL, get_settings
from db.models import Base
from db.session import normalize_database_url

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _resolve_migration_url() -> str:
    x_args = context.get_x_argument(as_dictionary=True)
    if x_args.get("database_url"):
        return normalize_database_url(str(x_args["database_url"]))

    configured_url = (config.get_main_option("sqlalchemy.url") or "").strip()
    if configured_url and configured_url != DEFAULT_DATABASE_URL:
        return normalize_database_url(configured_url)

    env_url = os.getenv("DATABASE_URL", "").strip()
    if env_url:
        return normalize_database_url(env_url)

    try:
        settings_url = get_settings(use_cache=False).database_url_value
        if settings_url:
            return normalize_database_url(settings_url)
    except Exception:
        return normalize_database_url(configured_url or DEFAULT_DATABASE_URL)

    return normalize_database_url(configured_url or DEFAULT_DATABASE_URL)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = _resolve_migration_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=url.startswith("sqlite"),
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    url = _resolve_migration_url()
    section = config.get_section(config.config_ini_section, {}) or {}
    section["sqlalchemy.url"] = url

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=url.startswith("sqlite"),
        )

        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
