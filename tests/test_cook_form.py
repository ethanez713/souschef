"""What the cook and plan forms do with a resent, edited or malformed post."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.config import local_today
from souschef.core.catalog import create_ingredient
from souschef.core.inventory import pantry_view, record_event
from souschef.core.recipes import create_manual_recipe
from souschef.models import Cook, EventReason, MealPlanEntry, MealSlot, Recipe, User


@dataclass
class Kitchen:
    """500 g of ghee, and a recipe planned today that uses 50 g of it."""

    client: TestClient
    session: Session
    user_id: int
    ghee_id: int
    recipe_id: int
    entry_id: int

    def cook(self, **form: object) -> int:
        return self.client.post(f"/recipes/{self.recipe_id}/cooked", data=form).status_code

    def ghee_left(self) -> float:
        self.session.expire_all()
        return pantry_view(self.session, self.user_id)[0].quantity

    def cooks(self) -> int:
        self.session.expire_all()
        return len(self.session.scalars(select(Cook)).all())


@pytest.fixture
def kitchen(signed_in: TestClient, session: Session, web_user: User) -> Kitchen:
    ghee = create_ingredient(session, "ghee", base_unit="g")
    record_event(session, web_user.id, ghee, reason=EventReason.PURCHASE, delta=500)
    recipe = create_manual_recipe(
        session, web_user.id, title="Dal", servings=4, total_minutes=None, source_url=None,
        ingredient_lines=["50 g ghee"], instructions=None,
    )
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=local_today(), slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=4,
    )
    session.add(entry)
    session.commit()
    return Kitchen(signed_in, session, web_user.id, ghee.id, recipe.id, entry.id)


def test_a_second_tap_on_the_same_meal_debits_once(kitchen: Kitchen) -> None:
    for _ in range(2):
        response = kitchen.client.post(
            f"/recipes/{kitchen.recipe_id}/cooked",
            data={"entry_id": kitchen.entry_id, "next": "/plan"},
        )
        cook = kitchen.session.scalars(select(Cook)).one()
        assert response.headers["location"] == f"/plan?cooked_cook={cook.id}"
    assert kitchen.ghee_left() == pytest.approx(450)


def test_a_meal_can_be_cooked_again_after_undo(kitchen: Kitchen) -> None:
    kitchen.cook(entry_id=kitchen.entry_id)
    cook = kitchen.session.scalars(select(Cook)).one()
    kitchen.client.post(f"/recipes/{kitchen.recipe_id}/cooks/{cook.id}/undo")
    kitchen.cook(entry_id=kitchen.entry_id)
    assert kitchen.cooks() == 2
    assert kitchen.ghee_left() == pytest.approx(450)


@pytest.mark.parametrize(
    "form",
    [
        {"servings": "abc"},
        {"servings": "-3"},
        {"cooked_on": "someday"},
        {"qty": "inf"},
        {"qty": "-5"},
        {"qty": "some"},
        {"qty": "1", "proposed": "nan"},
    ],
)
def test_a_malformed_field_is_explained_and_debits_nothing(
    kitchen: Kitchen, form: dict[str, str]
) -> None:
    named = {
        f"{key}_{kitchen.ghee_id}" if key in ("qty", "proposed") else key: value
        for key, value in form.items()
    }
    assert kitchen.cook(**named) == 400
    assert kitchen.cooks() == 0
    assert kitchen.ghee_left() == pytest.approx(500)


def test_a_cleared_amount_debits_nothing(kitchen: Kitchen) -> None:
    assert kitchen.cook(**{f"qty_{kitchen.ghee_id}": ""}) == 303
    assert kitchen.cooks() == 1
    assert kitchen.ghee_left() == pytest.approx(500)


@pytest.mark.parametrize("entry_id", ["abc", "999999", "9" * 40])
def test_an_unknown_meal_is_not_found(kitchen: Kitchen, entry_id: str) -> None:
    assert kitchen.cook(entry_id=entry_id) == 404
    assert kitchen.cooks() == 0


@pytest.mark.parametrize(
    ("form", "status"),
    [
        ({"recipe_id": "abc", "plan_date": "2026-05-04"}, 404),
        ({"plan_date": "someday"}, 400),
        ({"plan_date": "2026-05-04", "servings": "lots"}, 303),
    ],
)
def test_planning_a_malformed_meal_is_refused_or_defaulted(
    kitchen: Kitchen, form: dict[str, str], status: int
) -> None:
    posted = {"recipe_id": str(kitchen.recipe_id), **form}
    assert kitchen.client.post("/plan/add", data=posted).status_code == status
    kitchen.session.expire_all()
    recipe = kitchen.session.get(Recipe, kitchen.recipe_id)
    assert recipe is not None
    planned = kitchen.session.scalars(
        select(MealPlanEntry).where(MealPlanEntry.id != kitchen.entry_id)
    ).all()
    assert [entry.servings for entry in planned] == ([4] if status == 303 else [])
