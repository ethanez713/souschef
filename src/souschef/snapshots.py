"""Database snapshots, always written as one SQLite file.

One format for both engines means a snapshot of the hosted Postgres opens on a laptop, and
restoring a local snapshot into an empty hosted database is how a kitchen moves there.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import URL, Connection, Engine, MetaData, func, inspect, make_url, select, text

from souschef.db import engine_for
from souschef.schema import upgrade_schema

VERSION_TABLE = "alembic_version"


class SnapshotError(RuntimeError):
    pass


def snapshot_sqlite(source: Path, target: Path) -> None:
    # SQLite's own backup API, not a file copy: copying a database that is
    # mid-write produces a torn file that reads fine and restores broken.
    live = sqlite3.connect(source)
    try:
        copy = sqlite3.connect(target)
        try:
            live.backup(copy)
        finally:
            copy.close()
    finally:
        live.close()


def snapshot_postgres(source: URL, target: Path) -> int:
    """Copy every row into a new SQLite file at the same revision. Returns the row count."""
    engine = engine_for(source).execution_options(isolation_level="REPEATABLE READ")
    file_url = _sqlite_url(target)
    try:
        upgrade_schema(file_url, _revision(engine))
        return _copy_rows(engine, file_url)
    finally:
        engine.dispose()


def restore_postgres(source: Path, target: URL) -> int:
    """Replace everything in ``target`` with a snapshot. All of it lands, or none does.

    ``source`` is migrated in place, so pass a copy.
    """
    upgrade_schema(_sqlite_url(source))
    upgrade_schema(target)
    engine = engine_for(_sqlite_url(source))
    try:
        return _copy_rows(engine, target)
    finally:
        engine.dispose()


def has_data(url: URL) -> bool:
    engine = engine_for(url)
    try:
        tables = set(inspect(engine).get_table_names()) - {VERSION_TABLE}
        with engine.connect() as connection:
            return any(
                connection.scalar(text(f'SELECT EXISTS (SELECT 1 FROM "{table}")'))
                for table in tables
            )
    finally:
        engine.dispose()


def _sqlite_url(path: Path) -> URL:
    return make_url(f"sqlite+pysqlite:///{path}")


def _revision(engine: Engine) -> str:
    if VERSION_TABLE not in inspect(engine).get_table_names():
        raise SnapshotError("The hosted database has no schema yet. Run: souschef init")
    with engine.connect() as connection:
        return connection.execute(text(f"SELECT version_num FROM {VERSION_TABLE}")).scalar_one()


def _reflect(engine: Engine) -> MetaData:
    metadata = MetaData()
    metadata.reflect(engine)
    metadata.remove(metadata.tables[VERSION_TABLE])
    return metadata


def _copy_rows(source_engine: Engine, target_url: URL) -> int:
    target_engine = engine_for(target_url)
    try:
        source, target = _reflect(source_engine), _reflect(target_engine)
        if _columns(source) != _columns(target):
            raise SnapshotError("The two databases are not at the same schema revision")
        copied = 0
        with source_engine.connect() as reader, target_engine.begin() as writer:
            for table in reversed(target.sorted_tables):
                writer.execute(table.delete())
            for table in target.sorted_tables:
                rows = [
                    {name: _in_utc(value) for name, value in row._mapping.items()}
                    for row in reader.execute(select(source.tables[table.name]))
                ]
                if rows:
                    writer.execute(table.insert(), rows)
                copied += len(rows)
            if writer.dialect.name == "postgresql":
                _advance_sequences(writer, target)
        return copied
    finally:
        target_engine.dispose()


def _columns(metadata: MetaData) -> dict[str, set[str]]:
    return {name: set(table.columns.keys()) for name, table in metadata.tables.items()}


def _in_utc(value: object) -> object:
    """SQLite stores a datetime without its zone, and this app only ever stores UTC."""
    if not isinstance(value, datetime):
        return value
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _advance_sequences(writer: Connection, metadata: MetaData) -> None:
    """Rows copied with their ids leave the id sequence at 1, so the next insert collides."""
    for table in metadata.sorted_tables:
        if "id" not in table.columns:
            continue
        highest = writer.scalar(select(func.max(table.c.id)))
        if highest is not None:
            writer.execute(
                select(func.setval(func.pg_get_serial_sequence(table.name, "id"), highest))
            )
