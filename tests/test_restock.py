"""The minimum a cook sets for an item, against the plan and the Always have list."""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.orm import Session

from souschef.core.catalog import create_ingredient
from souschef.core.inventory import get_or_create_item, record_event
from souschef.core.recipes import create_manual_recipe
from souschef.models import CanonicalIngredient, EventReason, MealPlanEntry
from souschef.models.planning import ItemSource
from souschef.planning.shopping import build_shopping_list

TODAY = date(2026, 5, 4)


@pytest.fixture
def ghee(session: Session, owner: int) -> CanonicalIngredient:
    """100 g on hand, with a minimum of 400 g."""
    ghee = create_ingredient(session, "ghee", base_unit="g")
    record_event(session, owner, ghee, reason=EventReason.PURCHASE, delta=100)
    get_or_create_item(session, owner, ghee).restock_threshold = 400
    session.flush()
    return ghee


def _list(session: Session, owner: int) -> list[tuple[str, float, ItemSource]]:
    listing = build_shopping_list(session, owner, covers_from=TODAY, covers_to=TODAY)
    return [(item.label, item.needed_qty, item.source) for item in listing.items]


def _plan(session: Session, owner: int, line: str) -> None:
    recipe = create_manual_recipe(
        session, owner, title="Dal", servings=4, total_minutes=None, source_url=None,
        ingredient_lines=[line], instructions=None,
    )
    session.add(
        MealPlanEntry(user_id=owner, plan_date=TODAY, recipe_id=recipe.id, servings=4)
    )
    session.flush()


def test_an_item_below_its_minimum_is_listed(
    session: Session, owner: int, ghee: CanonicalIngredient
) -> None:
    assert _list(session, owner) == [("ghee", 300, ItemSource.RESTOCK)]


def test_a_meal_the_pantry_covers_does_not_hide_a_low_item(
    session: Session, owner: int, ghee: CanonicalIngredient
) -> None:
    _plan(session, owner, "50 g ghee")
    assert _list(session, owner) == [("ghee", 300, ItemSource.RESTOCK)]


def test_a_meal_that_buys_the_item_keeps_its_own_amount(
    session: Session, owner: int, ghee: CanonicalIngredient
) -> None:
    _plan(session, owner, "150 g ghee")
    assert _list(session, owner) == [("ghee", 50, ItemSource.RECIPE)]


def test_an_always_have_item_is_never_listed(
    session: Session, owner: int, ghee: CanonicalIngredient
) -> None:
    ghee.is_staple = True
    assert _list(session, owner) == []
