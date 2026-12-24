"""Schema changes apply on a fresh database, not only via the test create_all."""

from __future__ import annotations

from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text


@pytest.fixture(autouse=True)
def _on_sqlite(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOUSCHEF_DATABASE_URL", "")


def test_head_migration_adds_the_later_columns(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        command.upgrade(Config("alembic.ini"), "head")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        columns = inspect(engine)
        meal = {column["name"]: column for column in columns.get_columns("meal_plan_entry")}
        shop = {column["name"]: column for column in columns.get_columns("shopping_list_item")}
        recipe = {column["name"]: column for column in columns.get_columns("recipe")}
        user = {column["name"]: column for column in columns.get_columns("app_user")}
        ingredient = {
            column["name"]: column for column in columns.get_columns("canonical_ingredient")
        }
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one()
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert version == ScriptDirectory.from_config(Config("alembic.ini")).get_current_head()
    assert recipe["last_servings"]["nullable"] is True
    assert user["unit_system"]["nullable"] is False
    assert user["show_alt_units"]["nullable"] is False
    assert ingredient["count_noun"]["nullable"] is True
    assert ingredient["package_noun"]["nullable"] is True
    assert ingredient["package_source"]["nullable"] is True
    assert meal["skipped_at"]["nullable"] is True
    assert shop["is_stocked"]["nullable"] is False
    assert shop["is_skipped"]["nullable"] is False
    assert shop["amount_edited"]["nullable"] is False


def test_package_columns_downgrade(tmp_path: Path, monkeypatch) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "head")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        columns = inspect(engine).get_columns("canonical_ingredient")
        present = {column["name"] for column in columns}
        command.downgrade(config, "e5b8c2d14f60")
        columns = inspect(engine).get_columns("canonical_ingredient")
        restored = {column["name"] for column in columns}
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert {"package_noun", "package_source"} <= present
    assert "count_noun" in restored
    assert not {"package_noun", "package_source"} & restored


def test_is_ignored_migration_marks_existing_lines_and_downgrades(
    tmp_path: Path, monkeypatch
) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "f6c9d0a41e72")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        stamp = _at(1)
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO app_user (id, username, display_name, password_hash, is_admin, "
                "is_active, session_epoch, created_at, updated_at) "
                f"VALUES (1, 'jordan', 'Jordan', 'x', 1, 1, 0, '{stamp}', '{stamp}')"
            ))
            conn.execute(text(
                "INSERT INTO recipe (id, title, source, servings, times_cooked, is_favorite, "
                "is_archived, created_at, updated_at, user_id) "
                f"VALUES (1, 'Old', 'MANUAL', 2, 0, 0, 0, '{stamp}', '{stamp}', 1)"
            ))
            rows = [
                (1, "2 Tbsp water ($0.00)"),
                (2, "Rice, for serving"),
                (3, "1 cup chicken stock"),
                (4, "2 cups watercress"),
            ]
            for position, raw in rows:
                conn.execute(text(
                    "INSERT INTO recipe_ingredient (id, recipe_id, position, raw_text, "
                    "match_confidence, is_optional, quantity_is_vague) "
                    f"VALUES ({position}, 1, {position}, :raw, 0, 0, 0)"
                ), {"raw": raw})
        command.upgrade(config, "head")
        with engine.begin() as conn:
            stored = {
                row.raw_text: row.is_ignored
                for row in conn.execute(text(
                    "SELECT raw_text, is_ignored FROM recipe_ingredient"
                )).mappings()
            }
            conn.execute(text(
                "INSERT INTO recipe_ingredient (id, recipe_id, position, raw_text, "
                "match_confidence, is_optional, quantity_is_vague) "
                "VALUES (5, 1, 5, '1 egg', 0, 0, 0)"
            ))
            fresh = conn.execute(text(
                "SELECT is_ignored FROM recipe_ingredient WHERE id = 5"
            )).scalar_one()
        command.downgrade(config, "f6c9d0a41e72")
        restored = {column["name"] for column in inspect(engine).get_columns("recipe_ingredient")}
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert stored["2 Tbsp water ($0.00)"] in (1, True)
    assert stored["Rice, for serving"] in (1, True)
    assert stored["1 cup chicken stock"] in (0, False)
    assert stored["2 cups watercress"] in (0, False)
    assert fresh in (0, False)
    assert "is_ignored" not in restored


def test_amount_edited_defaults_false_and_drops_on_downgrade(
    tmp_path: Path, monkeypatch
) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "a8c2e5f19b34")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        stamp = _at(1)
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO app_user (id, username, display_name, password_hash, is_admin, "
                "is_active, session_epoch, created_at, updated_at) "
                f"VALUES (1, 'jordan', 'Jordan', 'x', 1, 1, 0, '{stamp}', '{stamp}')"
            ))
            conn.execute(text(
                "INSERT INTO shopping_list (id, name, status, created_at, updated_at, user_id) "
                f"VALUES (1, 'Weekly shop', 'DRAFT', '{stamp}', '{stamp}', 1)"
            ))
            conn.execute(text(
                "INSERT INTO shopping_list_item (id, shopping_list_id, label, needed_qty, "
                "source, is_checked, sort_order, is_stocked, is_skipped) "
                "VALUES (1, 1, 'rice', 1, 'RECIPE', 0, 0, 0, 0)"
            ))
        command.upgrade(config, "head")
        with engine.begin() as conn:
            stored = conn.execute(text(
                "SELECT amount_edited FROM shopping_list_item WHERE id = 1"
            )).scalar_one()
            conn.execute(text(
                "INSERT INTO shopping_list_item (id, shopping_list_id, label, needed_qty, "
                "source, is_checked, sort_order) "
                "VALUES (2, 1, 'eggs', 1, 'RECIPE', 0, 1)"
            ))
            fresh = conn.execute(text(
                "SELECT amount_edited FROM shopping_list_item WHERE id = 2"
            )).scalar_one()
        command.downgrade(config, "a8c2e5f19b34")
        restored = {column["name"] for column in inspect(engine).get_columns("shopping_list_item")}
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert stored in (0, False)
    assert fresh in (0, False)
    assert "amount_edited" not in restored


def _at(day: int, hour: int = 12) -> str:
    return f"2026-09-{day:02d} {hour:02d}:00:00.000000"


def _receipt_layout(inspector) -> dict[str, tuple]:
    """Column names, reflected types, nullability, and index names."""
    layout = {}
    for table in ("receipt", "receipt_line"):
        columns = tuple(
            (column["name"], str(column["type"]), column["nullable"])
            for column in inspector.get_columns(table)
        )
        indexes = tuple(index["name"] for index in inspector.get_indexes(table))
        layout[table] = (columns, indexes)
    return layout


def _seed_receipt(engine) -> None:
    stamp = _at(1)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO app_user (id, username, display_name, password_hash, is_admin, "
            "is_active, session_epoch, created_at, updated_at) "
            f"VALUES (1, 'jordan', 'Jordan', 'x', 1, 1, 0, '{stamp}', '{stamp}')"
        ))
        conn.execute(text(
            "INSERT INTO canonical_ingredient (id, name, category, tracking_mode, base_unit, "
            "is_staple, created_at, updated_at) "
            f"VALUES (1, 'rice', 'GRAIN', 'BULK', 'g', 0, '{stamp}', '{stamp}')"
        ))
        conn.execute(text(
            "INSERT INTO receipt (id, image_path, image_sha256, status, engine, store_name, "
            "purchased_on, total_amount, ocr_confidence, raw_ocr, created_at, updated_at, "
            "user_id) VALUES (1, 'receipts/abc.png', 'abc', 'UPLOADED', 'RAPIDOCR', 'Market', "
            f"'2026-09-01', 12.5, 0.9, 'raw', '{stamp}', '{stamp}', 1)"
        ))
        conn.execute(text(
            "INSERT INTO receipt_line (id, receipt_id, position, raw_text, ocr_confidence, "
            "parsed_description, parsed_quantity, parsed_unit, parsed_price, ingredient_id, "
            "match_confidence, is_ignored, is_confirmed) "
            "VALUES (1, 1, 0, 'RICE 1KG', 0.8, 'rice', 1, 'kg', 3.5, 1, 0.9, 0, 1)"
        ))
        conn.execute(text(
            "INSERT INTO inventory_event (id, ingredient_id, reason, delta, resulting_quantity, "
            "event_confidence, occurred_at, source_ref, user_id) "
            f"VALUES (1, 1, 'PURCHASE', 1000, 1000, 1.0, '{stamp}', 'receipt:1', 1)"
        ))


def _ledger_event(engine) -> dict:
    with engine.connect() as conn:
        row = conn.execute(text(
            "SELECT * FROM inventory_event WHERE source_ref = 'receipt:1'"
        )).mappings().one()
    return dict(row)


def _seed_before_beliefs(engine) -> None:
    stamp = _at(1)
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO app_user (id, username, display_name, password_hash, is_admin, "
            "is_active, session_epoch, created_at, updated_at) "
            f"VALUES (1, 'jordan', 'Jordan', 'x', 1, 1, 0, '{stamp}', '{stamp}')"
        ))
        conn.execute(text(
            "INSERT INTO canonical_ingredient (id, name, category, tracking_mode, base_unit, "
            f"is_staple, created_at, updated_at) VALUES (1, 'rice', 'GRAIN', 'BULK', 'g', 0, "
            f"'{stamp}', '{stamp}')"
        ))
        conn.execute(text(
            "INSERT INTO recipe (id, title, source, servings, times_cooked, is_favorite, "
            f"is_archived, created_at, updated_at, user_id) VALUES (1, 'Rice', 'MANUAL', 2, 1, 0, "
            f"0, '{stamp}', '{stamp}', 1)"
        ))
        conn.execute(text(
            "INSERT INTO meal_plan_entry (id, plan_date, slot, servings, is_locked, cooked_at, "
            f"recipe_id, created_at, updated_at, user_id) VALUES (1, '2026-09-02', 'DINNER', 2, 0, "
            f"'{_at(2)}', 1, '{stamp}', '{stamp}', 1)"
        ))
        conn.execute(text(
            "INSERT INTO pantry_item (id, ingredient_id, quantity, confidence, last_confirmed_at, "
            "cooks_since_confirmed, location, created_at, updated_at, user_id) "
            f"VALUES (1, 1, 900, 0.7, '{stamp}', 1, 'PANTRY', '{stamp}', '{stamp}', 1)"
        ))
        events = [
            (1, "PURCHASE", 1000, 1000, 1.0, _at(1), "receipt:1"),
            (2, "PURCHASE", 200, 900, 0.35, _at(2), "recipe:1"),
            (3, "COOK", -300, 900, 1.0, _at(2), "recipe:1"),
        ]
        for event_id, reason, delta, resulting, conf, when, ref in events:
            conn.execute(text(
                "INSERT INTO inventory_event (id, ingredient_id, reason, delta, "
                "resulting_quantity, event_confidence, occurred_at, source_ref, user_id) "
                f"VALUES ({event_id}, 1, '{reason}', {delta}, {resulting}, {conf}, '{when}', "
                f"'{ref}', 1)"
            ))


def test_beliefs_migration_voids_phantom_purchases_and_records_old_cooks(
    tmp_path: Path, monkeypatch
) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "c3f9a1d2e5b6")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        _seed_before_beliefs(engine)
        command.upgrade(config, "head")
        with engine.connect() as conn:
            events = {
                row.id: row
                for row in conn.execute(text("SELECT * FROM inventory_event")).mappings()
            }
            cooks = conn.execute(text("SELECT * FROM cook")).mappings().all()
            item = conn.execute(text("SELECT * FROM pantry_item")).mappings().one()
        command.downgrade(config, "c3f9a1d2e5b6")
        restored = {c["name"] for c in inspect(engine).get_columns("pantry_item")}
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert events[2]["voided_at"] is not None
    assert events[1]["voided_at"] is None and events[3]["voided_at"] is None
    assert len(cooks) == 1
    assert (cooks[0]["recipe_id"], cooks[0]["plan_entry_id"], cooks[0]["servings"]) == (1, 1, 2)
    assert events[3]["cook_id"] == cooks[0]["id"] and events[1]["cook_id"] is None
    assert item["quantity"] == 700
    assert item["low"] < 700 < item["high"] == 775
    assert {"confidence", "cooks_since_confirmed"} <= restored
    assert not {"low", "high", "belief_at"} & restored


def test_dropping_receipt_tables_leaves_the_ledger_event(
    tmp_path: Path, monkeypatch
) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "f6c9d0a41e72")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        _seed_receipt(engine)
        before = _ledger_event(engine)
        command.upgrade(config, "head")
        names = set(inspect(engine).get_table_names())
        after = _ledger_event(engine)
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert "receipt" not in names
    assert "receipt_line" not in names
    assert after == before
    assert after["source_ref"] == "receipt:1"


def test_downgrade_recreates_empty_receipt_tables(
    tmp_path: Path, monkeypatch
) -> None:
    data = tmp_path / "mig"
    data.mkdir()
    monkeypatch.setenv("SOUSCHEF_DATA_DIR", str(data))

    from souschef.config import get_settings
    from souschef.db import reset_engine

    get_settings.cache_clear()
    reset_engine()
    try:
        config = Config("alembic.ini")
        command.upgrade(config, "f6c9d0a41e72")
        engine = create_engine(f"sqlite+pysqlite:///{data / 'souschef.db'}")
        before = _receipt_layout(inspect(engine))
        _seed_receipt(engine)
        command.upgrade(config, "head")
        command.downgrade(config, "f6c9d0a41e72")
        restored = _receipt_layout(inspect(engine))
        with engine.connect() as conn:
            receipt_rows = conn.execute(text("SELECT COUNT(*) FROM receipt")).scalar_one()
            line_rows = conn.execute(text("SELECT COUNT(*) FROM receipt_line")).scalar_one()
        engine.dispose()
    finally:
        reset_engine()
        get_settings.cache_clear()

    assert "receipt" in restored and "receipt_line" in restored
    assert receipt_rows == 0
    assert line_rows == 0
    assert restored == before


def test_the_migrations_and_the_models_describe_the_same_tables(tmp_path: Path) -> None:
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import make_url

    from souschef.models import Base
    from souschef.schema import upgrade_schema

    url = make_url(f"sqlite+pysqlite:///{tmp_path / 'kitchen.db'}")
    upgrade_schema(url)
    engine = create_engine(url)
    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={"compare_type": False})
        differences = compare_metadata(context, Base.metadata)
    engine.dispose()
    assert differences == []
