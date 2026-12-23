"""What a hosted install adds: a Postgres address, a kitchen timezone, and moving house."""

from __future__ import annotations

import argparse
import os
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from sqlalchemy import func, make_url, select

from souschef import config as config_module
from souschef import storage as storage_module
from souschef.cli import cmd_backup, cmd_init, cmd_restore
from souschef.config import Settings, ensure_local_secrets, local_today
from souschef.db import reset_engine, session_scope
from souschef.logconfig import scrub
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    PantryItem,
    Recipe,
    RecipeIngredient,
    User,
)

POSTGRES = os.environ.get("SOUSCHEF_TEST_DATABASE_URL", "")
WHEN = datetime(2026, 3, 4, 23, 30, 15, 123456, tzinfo=UTC)


def _fresh_settings() -> Settings:
    config_module.get_settings.cache_clear()
    storage_module.reset_storage()
    reset_engine()
    return config_module.get_settings()


@pytest.fixture
def switch(tmp_path, monkeypatch) -> Iterator:  # noqa: ANN001
    """Point the app at SQLite ("") or at a Postgres URL, keeping one data directory."""
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("SOUSCHEF_CONFIG_DIR", str(tmp_path / "config"))

    def to(url: str) -> Settings:
        monkeypatch.setenv("SOUSCHEF_DATABASE_URL", url)
        return _fresh_settings()

    yield to
    monkeypatch.undo()
    _fresh_settings()


@pytest.mark.parametrize("scheme", ["postgres", "postgresql"])
def test_a_provider_url_selects_the_installed_driver(switch, scheme) -> None:  # noqa: ANN001
    settings = switch(f"{scheme}://cook:p%40ss@db.example.test/kitchen?sslmode=require")
    url = settings.sqlalchemy_url
    assert url.drivername == "postgresql+psycopg"
    assert url.password == "p@ss"
    assert url.query["sslmode"] == "require"


def test_the_database_password_is_never_shown(switch) -> None:  # noqa: ANN001
    settings = switch("postgresql://cook:hunter2@db.example.test/kitchen")
    assert settings.database_label == "db.example.test/kitchen"
    assert "hunter2" not in repr(settings)
    assert "hunter2" not in scrub("cannot reach postgresql://cook:hunter2@db.example.test/kitchen")


def test_a_hosted_server_never_invents_an_encryption_key(switch, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.delenv("SOUSCHEF_SECRET_KEY", raising=False)
    settings = switch("postgresql://cook:pw@db.example.test/kitchen")
    assert ensure_local_secrets() == []
    assert not settings.config_dir.exists()


def test_today_is_the_kitchens_date_not_the_servers(monkeypatch) -> None:  # noqa: ANN001
    class DinnerTime(datetime):
        @classmethod
        def now(cls, tz=None):  # noqa: ANN001, ANN206
            return datetime(2026, 3, 5, 1, 0, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(config_module, "datetime", DinnerTime)
    monkeypatch.setattr(config_module.get_settings(), "timezone", "America/New_York")
    assert local_today().isoformat() == "2026-03-04"


@pytest.mark.skipif(not POSTGRES, reason="needs SOUSCHEF_TEST_DATABASE_URL")
def test_a_kitchen_moves_to_postgres_and_back(switch) -> None:  # noqa: ANN001
    import psycopg

    base = make_url(POSTGRES)
    moved = base.set(database=f"{base.database}_moved")
    with psycopg.connect(POSTGRES, autocommit=True) as admin:
        admin.execute(f'DROP DATABASE IF EXISTS "{moved.database}" WITH (FORCE)')
        admin.execute(f'CREATE DATABASE "{moved.database}"')
    hosted = moved.render_as_string(hide_password=False)
    long_line = "1 cup chopped parsley, " + "plus more for serving " * 40

    try:
        switch("")
        assert cmd_init(argparse.Namespace()) == 0
        with session_scope() as db:
            user = User(username="cook", display_name="Cook", password_hash="!")
            db.add(user)
            db.flush()
            rice = db.scalar(
                select(CanonicalIngredient).where(CanonicalIngredient.name == "white rice")
            )
            db.add(PantryItem(user_id=user.id, ingredient_id=rice.id, quantity=750.5))
            db.add(
                InventoryEvent(
                    user_id=user.id, ingredient_id=rice.id, reason=EventReason.PURCHASE,
                    delta=750.5, occurred_at=WHEN,
                )
            )
            db.add(
                Recipe(
                    user_id=user.id, title="Tabbouleh",
                    ingredients=[RecipeIngredient(raw_text=long_line)],
                )
            )
        assert cmd_backup(argparse.Namespace(keep=14)) == 0
        [local] = storage_module.get_storage().keys("backups")

        switch(hosted)
        assert cmd_restore(argparse.Namespace(snapshot=local)) == 0
        _assert_kitchen(long_line)
        with session_scope() as db:
            owner = db.scalar(select(User.id))
            db.add(Recipe(user_id=owner, title="Added while hosted"))

        assert cmd_backup(argparse.Namespace(keep=14)) == 0
        [returned] = [
            key for key in storage_module.get_storage().keys("backups") if "hosted-" in key
        ]

        switch("")
        assert cmd_restore(argparse.Namespace(snapshot=returned)) == 0
        _assert_kitchen(long_line)
        with session_scope() as db:
            assert db.scalar(select(func.count()).select_from(Recipe)) == 2
        assert cmd_init(argparse.Namespace()) == 0
    finally:
        reset_engine()
        with psycopg.connect(POSTGRES, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{moved.database}" WITH (FORCE)')


def _assert_kitchen(long_line: str) -> None:
    with session_scope() as db:
        assert db.scalar(select(PantryItem.quantity)) == 750.5
        assert db.scalar(select(InventoryEvent.occurred_at)).replace(tzinfo=UTC) == WHEN
        assert db.scalar(select(RecipeIngredient.raw_text)) == long_line
        assert db.scalar(select(func.count()).select_from(CanonicalIngredient)) > 100
