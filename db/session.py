"""
SQLAlchemy 2.0 Engine & Session Lifecycle Management for DealPilot.
Supports PostgreSQL (psycopg v3) and SQLite (file or :memory:), SDR seeding,
and PII-redacted run log persistence.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, create_engine, event, func, select
from sqlalchemy.engine.url import make_url
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from config import PROJECT_ROOT, get_settings
from db.models import Base, RunLog, SDRUser
from models.schemas import SDRProfile
from utils.logging import log_info, log_warning, mask_pii

_ENGINE_LOCK = threading.Lock()
_ENGINE_CACHE: dict[str, Engine] = {}
_SESSION_FACTORY_CACHE: dict[str, sessionmaker[Session]] = {}


def normalize_database_url(database_url: str | None = None) -> str:
    """
    Resolve and normalize the database URL:
    - Upgrades `postgres://` and `postgresql://` to `postgresql+psycopg://`.
    - Resolves relative SQLite paths cleanly against PROJECT_ROOT and ensures parent dirs exist.
    """
    raw = (
        database_url.strip()
        if isinstance(database_url, str) and database_url.strip()
        else get_settings().database_url_value
    )

    if raw.startswith("postgres://"):
        raw = "postgresql+psycopg://" + raw[len("postgres://") :]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+psycopg://" + raw[len("postgresql://") :]

    parsed = make_url(raw)
    if parsed.drivername.startswith("sqlite"):
        db_file = parsed.database
        if db_file and db_file != ":memory:":
            path = Path(db_file)
            if not path.is_absolute():
                path = (PROJECT_ROOT / path).resolve(strict=False)
            path.parent.mkdir(parents=True, exist_ok=True)
            parsed = parsed.set(database=str(path))
            return parsed.render_as_string(hide_password=False)

    return raw


def _attach_sqlite_pragmas(engine: Engine, *, is_memory: bool) -> None:
    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection: Any, _connection_record: Any) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
        finally:
            cursor.close()


def get_engine(database_url: str | None = None) -> Engine:
    """Return a cached SQLAlchemy 2.0 Engine for the given (or configured) database URL."""
    resolved_url = normalize_database_url(database_url)
    with _ENGINE_LOCK:
        existing = _ENGINE_CACHE.get(resolved_url)
        if existing is not None:
            return existing

        parsed = make_url(resolved_url)
        is_sqlite = parsed.drivername.startswith("sqlite")
        is_memory = is_sqlite and (not parsed.database or parsed.database == ":memory:")

        engine_kwargs: dict[str, Any] = {"future": True}
        if is_sqlite:
            engine_kwargs["connect_args"] = {"check_same_thread": False}
            if is_memory:
                engine_kwargs["poolclass"] = StaticPool
        else:
            engine_kwargs["pool_pre_ping"] = True
            engine_kwargs["pool_size"] = 5
            engine_kwargs["max_overflow"] = 10

        engine = create_engine(resolved_url, **engine_kwargs)
        if is_sqlite:
            _attach_sqlite_pragmas(engine, is_memory=is_memory)

        _ENGINE_CACHE[resolved_url] = engine
        return engine


def get_session_factory(database_url: str | None = None) -> sessionmaker[Session]:
    """Return a cached SQLAlchemy sessionmaker bound to the resolved Engine."""
    resolved_url = normalize_database_url(database_url)
    with _ENGINE_LOCK:
        existing = _SESSION_FACTORY_CACHE.get(resolved_url)
        if existing is not None:
            return existing

    engine = get_engine(resolved_url)
    factory = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    with _ENGINE_LOCK:
        _SESSION_FACTORY_CACHE[resolved_url] = factory
    return factory


@contextmanager
def session_scope(database_url: str | None = None) -> Iterator[Session]:
    """Transactional session context manager with automatic commit/rollback/close."""
    factory = get_session_factory(database_url)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _seed_sdr_users_if_empty(session: Session) -> int:
    """Seed SDR users from `data/sdr_styles/*.json` when the `sdr_users` table is empty."""
    existing_count = session.scalar(select(func.count(SDRUser.id))) or 0
    if existing_count > 0:
        return 0

    styles_dir = PROJECT_ROOT / "data" / "sdr_styles"
    if not styles_dir.is_dir():
        return 0

    seeded = 0
    for json_file in sorted(styles_dir.glob("*.json")):
        try:
            raw_data = json.loads(json_file.read_text(encoding="utf-8"))
            profile = SDRProfile.model_validate(raw_data)
        except Exception as exc:
            log_warning("Skipping invalid SDR style seed file '%s': %s", json_file.name, exc)
            continue

        user = SDRUser(
            sdr_id=profile.sdr_id,
            email=profile.email.strip().lower(),
            name=profile.sdr_name,
            role="sdr",
            timezone=profile.timezone or "Asia/Bangkok",
            style_json=json.dumps(profile.model_dump(mode="json"), ensure_ascii=False),
            is_active=True,
        )
        session.add(user)
        seeded += 1

    if seeded > 0:
        session.flush()
        log_info("Seeded %d SDR user profile(s) from data/sdr_styles.", seeded)
    return seeded


def init_db(database_url: str | None = None) -> None:
    """
    Create all database tables if they do not exist and seed initial SDR users
    from `data/sdr_styles/*.json` when `sdr_users` is empty.
    """
    engine = get_engine(database_url)
    Base.metadata.create_all(bind=engine)
    with session_scope(database_url) as session:
        _seed_sdr_users_if_empty(session)


def reset_engine_cache() -> None:
    """Dispose all cached SQLAlchemy engines and clear session factory caches."""
    with _ENGINE_LOCK:
        engines = list(_ENGINE_CACHE.values())
        _ENGINE_CACHE.clear()
        _SESSION_FACTORY_CACHE.clear()
    for engine in engines:
        engine.dispose()


def append_run_log(session: Session, run_id: str, level: str, message: str) -> RunLog:
    """
    Persist a redacted run log line associated with `run_id`.
    Always masks PII and secrets via `mask_pii` before writing to the database.
    """
    normalized_level = (str(level or "INFO").strip().upper() or "INFO")[:16]
    masked_message = mask_pii(str(message))
    entry = RunLog(
        run_id=run_id,
        level=normalized_level,
        message=masked_message,
    )
    session.add(entry)
    session.flush()
    return entry


__all__ = [
    "append_run_log",
    "get_engine",
    "get_session_factory",
    "init_db",
    "normalize_database_url",
    "reset_engine_cache",
    "session_scope",
]
