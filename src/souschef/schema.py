"""Bring a database to the schema this code expects."""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import URL, inspect

from souschef.config import REPO_ROOT
from souschef.db import engine_for
from souschef.models import Base


def upgrade_schema(url: URL, revision: str = "head") -> None:
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.attributes["url"] = url
    if url.get_backend_name() != "sqlite" and _is_empty(url):
        # Revisions up to b1e4c8a07d53 repair old SQLite rows with SQLite-only SQL, so a new
        # Postgres database starts from the models. Every later revision runs on both.
        engine = engine_for(url)
        Base.metadata.create_all(engine)
        engine.dispose()
        command.stamp(config, "head")
        return
    command.upgrade(config, revision)


def _is_empty(url: URL) -> bool:
    engine = engine_for(url)
    try:
        return not inspect(engine).get_table_names()
    finally:
        engine.dispose()
