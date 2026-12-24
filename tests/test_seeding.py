"""Reloading the catalog over a kitchen somebody already uses."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.inventory import record_event, save_package_size
from souschef.core.seeding import seed_ingredients
from souschef.models import CanonicalIngredient, EventReason


@pytest.fixture
def catalog(tmp_path: Path) -> Path:
    path = tmp_path / "ingredients.json"
    _write(path, name="gochujang")
    return path


def _write(path: Path, **record: object) -> None:
    base = {"base_unit": "g", "package_qty": 500, "package_unit": "g", "is_staple": False}
    path.write_text(json.dumps({"ingredients": [base | record]}), encoding="utf-8")


def _gochujang(session: Session) -> CanonicalIngredient:
    found = session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "gochujang")
    )
    assert found is not None
    return found


@pytest.mark.parametrize("chosen", [True, False])
def test_a_reload_keeps_the_always_have_list(
    session: Session, catalog: Path, chosen: bool
) -> None:
    _write(catalog, name="gochujang", is_staple=not chosen)
    seed_ingredients(session, catalog)
    _gochujang(session).is_staple = chosen

    seed_ingredients(session, catalog)

    assert _gochujang(session).is_staple is chosen


def test_a_reload_keeps_a_package_size_the_user_typed(session: Session, catalog: Path) -> None:
    seed_ingredients(session, catalog)
    save_package_size(session, _gochujang(session), "gochujang", 200, "g")

    seed_ingredients(session, catalog)

    assert (_gochujang(session).package_qty, _gochujang(session).package_unit) == (200, "g")


def test_a_reload_keeps_a_typed_size_from_before_sizes_were_marked(
    session: Session, catalog: Path
) -> None:
    seed_ingredients(session, catalog)
    _gochujang(session).package_qty = 200

    for _ in range(2):
        seed_ingredients(session, catalog)

    assert _gochujang(session).package_qty == 200


def test_a_reload_updates_a_package_size_from_a_new_source(
    session: Session, catalog: Path
) -> None:
    seed_ingredients(session, catalog)
    _write(catalog, name="gochujang", package_qty=1000, package_source="Open Food Facts")

    seed_ingredients(session, catalog)

    assert _gochujang(session).package_qty == 1000


def test_a_reload_never_changes_the_unit_a_ledger_is_written_in(
    session: Session, catalog: Path, owner: int
) -> None:
    mine = CanonicalIngredient(name="gochujang", base_unit="count")
    session.add(mine)
    session.flush()
    record_event(session, owner, mine, reason=EventReason.PURCHASE, delta=2)

    seed_ingredients(session, catalog)

    assert _gochujang(session).base_unit == "count"
