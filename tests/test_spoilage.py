"""Use-soon and probably-gone nudges, and their effect on suggestions."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from tests.helpers import ing

from souschef.config import get_settings
from souschef.core.inventory import pantry_view, record_event, void_events
from souschef.core.spoilage import Freshness, freshness_by_ingredient
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    Recipe,
    RecipeIngredient,
    RecipeSource,
)
from souschef.planning.suggest import suggest

TODAY = date(2026, 6, 15)


def _at(days_ago: int) -> datetime:
    return datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC) - timedelta(days=days_ago)


def _item(session: Session, user_id: int, ingredient: CanonicalIngredient):
    return next(v.item for v in pantry_view(session, user_id) if v.ingredient.id == ingredient.id)


def _bought(session: Session, user_id: int, name: str, days_ago: int) -> CanonicalIngredient:
    """Stock an item as if bought and last looked at ``days_ago`` days before TODAY."""
    ingredient = ing(session, name)
    record_event(
        session, user_id, ingredient, reason=EventReason.PURCHASE, delta=500.0,
        occurred_at=_at(days_ago),
    )
    _item(session, user_id, ingredient).last_confirmed_at = _at(days_ago)
    return ingredient


def _status(session: Session, user_id: int, ingredient) -> Freshness | None:
    views = pantry_view(session, user_id)
    return freshness_by_ingredient(session, user_id, views, TODAY).get(ingredient.id)


def test_age_against_shelf_life_sets_the_nudge(seeded_session: Session, owner: int) -> None:
    chicken = _bought(seeded_session, owner, "chicken breast", days_ago=1)
    assert chicken.shelf_life_days == 3
    assert _status(seeded_session, owner, chicken) is None

    other = _bought(seeded_session, owner, "spinach", days_ago=6)
    assert _status(seeded_session, owner, other) == Freshness.USE_SOON


def test_old_stock_is_probably_gone_and_a_check_clears_it(
    seeded_session: Session, owner: int
) -> None:
    chicken = _bought(seeded_session, owner, "chicken breast", days_ago=21)
    assert _status(seeded_session, owner, chicken) == Freshness.PROBABLY_GONE

    _item(seeded_session, owner, chicken).last_confirmed_at = _at(0)
    assert _status(seeded_session, owner, chicken) is None


def test_a_staple_is_never_flagged(seeded_session: Session, owner: int) -> None:
    salt = _bought(seeded_session, owner, "kosher salt", days_ago=4000)
    salt.is_staple = True
    assert _status(seeded_session, owner, salt) is None


def test_an_explicit_expiry_date_overrides_shelf_life(
    seeded_session: Session, owner: int
) -> None:
    chicken = _bought(seeded_session, owner, "chicken breast", days_ago=0)
    item = _item(seeded_session, owner, chicken)
    item.expires_on = TODAY - timedelta(days=1)
    assert _status(seeded_session, owner, chicken) == Freshness.PROBABLY_GONE
    item.expires_on = TODAY + timedelta(days=2)
    assert _status(seeded_session, owner, chicken) == Freshness.USE_SOON


def test_a_recipe_asks_about_old_stock_instead_of_counting_on_it(
    seeded_session: Session, owner: int
) -> None:
    chicken = _bought(seeded_session, owner, "chicken breast", days_ago=21)
    recipe = Recipe(user_id=owner, title="Old Chicken", source=RecipeSource.MANUAL, servings=1)
    seeded_session.add(recipe)
    seeded_session.flush()
    seeded_session.add(
        RecipeIngredient(
            recipe_id=recipe.id, position=0, raw_text="200 g chicken breast",
            ingredient_id=chicken.id, quantity=200, unit="g",
        )
    )
    seeded_session.flush()

    stale = suggest(seeded_session, owner, today=TODAY)[0]
    assert stale.missing == []
    assert [food.id for food in stale.to_check] == [chicken.id]

    _item(seeded_session, owner, chicken).last_confirmed_at = _at(0)
    fresh = suggest(seeded_session, owner, today=TODAY)[0]
    assert fresh.to_check == []


def test_home_and_pantry_name_what_is_probably_gone(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    ingredient = ing(seeded_session, "chicken breast")
    three_weeks_ago = datetime.now(UTC) - timedelta(days=21)
    record_event(
        seeded_session, web_user.id, ingredient, reason=EventReason.PURCHASE, delta=500.0,
        occurred_at=three_weeks_ago,
    )
    _item(seeded_session, web_user.id, ingredient).last_confirmed_at = three_weeks_ago
    seeded_session.commit()

    pantry = signed_in.get("/pantry").text
    home = signed_in.get("/").text
    assert "probably gone" not in pantry.casefold()
    assert "probably gone" not in home.casefold()
    assert "Use soon:" not in home
    assert f'action="/pantry/{ingredient.id}/check"' not in home
    start = pantry.index(f'action="/pantry/{ingredient.id}/check"')
    form = pantry[start:pantry.index("</form>", start)]
    assert 'name="quantity"' in form
    assert "?" not in form.split('name="quantity"', 1)[1].split(">", 1)[0]
    assert 'class="conf low"' in form


def test_home_levels_use_the_pantry_card_and_return_home(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    ingredient = ing(seeded_session, "chicken breast")
    long_ago = datetime.now(UTC) - timedelta(days=400)
    record_event(
        seeded_session, web_user.id, ingredient, reason=EventReason.MANUAL, delta=500.0,
        occurred_at=long_ago,
    )
    _item(seeded_session, web_user.id, ingredient).last_confirmed_at = long_ago
    seeded_session.commit()

    home = signed_in.get("/").text
    assert f'action="/pantry/{ingredient.id}/check"' not in home
    assert 'name="next" value="/"' not in home
    assert f'id="edit{ingredient.id}"' not in home

    confirmed = signed_in.post(
        f"/pantry/{ingredient.id}/check",
        data={"quantity": "1", "shown": "1", "next": "/"},
    )
    assert confirmed.headers["location"].startswith("/?changed=")
    elsewhere = signed_in.post(
        f"/pantry/{ingredient.id}/check",
        data={"quantity": "1", "shown": "1", "next": "https://example.com/x"},
    )
    assert elsewhere.headers["location"].startswith("/?changed=")
    assert "example.com" not in elsewhere.headers["location"]


def test_a_voided_purchase_no_longer_anchors_freshness(
    seeded_session: Session, owner: int
) -> None:
    chicken = ing(seeded_session, "chicken breast")
    record_event(seeded_session, owner, chicken, reason=EventReason.PURCHASE, delta=500.0,
                 occurred_at=_at(21))
    fresh = record_event(seeded_session, owner, chicken, reason=EventReason.PURCHASE,
                         delta=500.0, occurred_at=_at(0))
    _item(seeded_session, owner, chicken).last_confirmed_at = _at(21)
    assert _status(seeded_session, owner, chicken) is None

    void_events(seeded_session, owner, [fresh.id])

    assert _status(seeded_session, owner, chicken) == Freshness.PROBABLY_GONE


def test_food_bought_in_the_evening_ages_from_that_day(
    seeded_session: Session, owner: int, monkeypatch
) -> None:
    monkeypatch.setattr(get_settings(), "timezone", "America/New_York")
    spinach = ing(seeded_session, "spinach")
    evening_of_the_fourth = datetime(2026, 3, 5, 1, 0, tzinfo=UTC)
    record_event(
        seeded_session, owner, spinach, reason=EventReason.PURCHASE, delta=500,
        occurred_at=evening_of_the_fourth,
    )
    _item(seeded_session, owner, spinach).last_confirmed_at = evening_of_the_fourth
    seeded_session.commit()
    seeded_session.expire_all()

    def on(day: date) -> Freshness | None:
        views = pantry_view(seeded_session, owner)
        return freshness_by_ingredient(seeded_session, owner, views, day).get(spinach.id)

    first_day = date(2026, 3, 4) + timedelta(days=math.ceil(spinach.shelf_life_days * 0.75))
    assert on(first_day - timedelta(days=1)) is None
    assert on(first_day) == Freshness.USE_SOON
