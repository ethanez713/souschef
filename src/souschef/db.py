"""Database engine and session management.

A local install uses SQLite: one kitchen, a few thousand rows, and a backup is a copy of
one file. A hosted one uses Postgres, because a serverless host has no disk to keep that
file on. Tests run against both (SOUSCHEF_TEST_DATABASE_URL).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from souschef.config import get_settings

_engine: Engine | None = None
_SessionFactory: sessionmaker[Session] | None = None


@event.listens_for(Engine, "connect")
def _configure_connection(dbapi_connection, connection_record) -> None:  # noqa: ANN001, ARG001
    cursor = dbapi_connection.cursor()
    if isinstance(dbapi_connection, sqlite3.Connection):
        # Off by default in SQLite, which silently lets orphaned rows accumulate; the
        # ledger's integrity depends on it being on.
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
    else:
        # Postgres returns timestamps in the session's zone, and code that takes the date of
        # one expects UTC. A rollback would undo an uncommitted SET.
        cursor.execute("SET TIME ZONE 'UTC'")
        dbapi_connection.commit()
    cursor.close()


def engine_for(url: URL, *, echo: bool = False) -> Engine:
    if url.get_backend_name() == "sqlite":
        return create_engine(url, echo=echo)
    return create_engine(
        url,
        echo=echo,
        # The provider closes connections while the database or the function sleeps.
        pool_pre_ping=True,
        pool_recycle=300,
        # A transaction-mode pooler hands each transaction a different connection, where a
        # statement prepared on the last one does not exist.
        connect_args={"prepare_threshold": None, "connect_timeout": 15},
    )


def get_engine() -> Engine:
    global _engine
    if _engine is None:
        settings = get_settings()
        if not settings.database_url:
            settings.db_path.parent.mkdir(parents=True, exist_ok=True)
        _engine = engine_for(settings.sqlalchemy_url, echo=settings.debug)
    return _engine


def get_session_factory() -> sessionmaker[Session]:
    global _SessionFactory
    if _SessionFactory is None:
        _SessionFactory = sessionmaker(bind=get_engine(), expire_on_commit=False)
    return _SessionFactory


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope. Commits on success, rolls back on any exception."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Iterator[Session]:
    with session_scope() as session:
        yield session


def reset_engine() -> None:
    """Drop cached engine/session factory. Used by tests switching databases."""
    global _engine, _SessionFactory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionFactory = None
