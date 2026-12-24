"""The cook screen debits the pantry in one tap, and Undo puts it back."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    ing,
    pasta_recipe,
)

from souschef.core.inventory import get_or_create_item, pantry_view, physical_of, record_event
from souschef.core.recipes import save_imported_recipe
from souschef.core.units import entry_unit, to_base
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    CanonicalIngredient,
    Cook,
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    MealSlot,
    Recipe,
    RecipeSource,
    ShoppingListItem,
    User,
)


def _levels(session: Session, user_id: int) -> dict[int, tuple[float, float, float]]:
    session.expire_all()
    return {
        view.ingredient.id: (view.quantity, view.low, view.high)
        for view in pantry_view(session, user_id)
    }


def test_cook_screen_is_one_done_tap(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Cook Screen",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/cook-screen",
        ),
        source=RecipeSource.URL,
    )
    entry = MealPlanEntry(
        user_id=web_user.id,
        plan_date=date.today(),
        slot=MealSlot.DINNER,
        recipe_id=recipe.id,
        servings=2,
    )
    seeded_session.add(entry)
    seeded_session.commit()
    pasta = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "spaghetti")
    )
    assert pasta is not None
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=454.0)
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}/cook?entry={entry.id}").text

    assert page.count(">Done — update pantry</button>") == 1
    assert "About to cook" not in page
    assert "Subtract from pantry" not in page
    assert "I cooked this" not in page
    assert "Adjust amounts" in page
    assert f'name="qty_{pasta.id}"' in page
    assert f'name="unit_{pasta.id}"' in page
    assert f'name="entry_id" value="{entry.id}"' in page


def test_undo_restores_the_pantry_and_a_second_undo_is_a_no_op(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Undo Cook",
            ingredients=["1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/undo-cook",
        ),
        source=RecipeSource.URL,
    )
    entry = MealPlanEntry(
        user_id=web_user.id,
        plan_date=date.today(),
        slot=MealSlot.DINNER,
        recipe_id=recipe.id,
        servings=1,
    )
    seeded_session.add(entry)
    pasta = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "spaghetti")
    )
    assert pasta is not None
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=1000)
    seeded_session.commit()
    before = _levels(seeded_session, web_user.id)

    cooked = signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={"servings": "1", "entry_id": str(entry.id), "cooked_on": date.today().isoformat()},
    )

    assert cooked.status_code == 303
    assert cooked.headers["location"] == f"/recipes/{recipe.id}?cooked=1"
    seeded_session.expire_all()
    cook = seeded_session.scalar(select(Cook).where(Cook.recipe_id == recipe.id))
    assert cook is not None
    events = seeded_session.scalars(
        select(InventoryEvent).where(InventoryEvent.cook_id == cook.id)
    ).all()
    assert len(events) == 1
    assert seeded_session.get(Recipe, recipe.id).times_cooked == 1
    assert seeded_session.get(MealPlanEntry, entry.id).cooked_at is not None
    debited = _levels(seeded_session, web_user.id)
    assert debited[pasta.id][0] < before[pasta.id][0] - 100
    page = signed_in.get(cooked.headers["location"]).text
    assert "Pantry updated" in page
    assert "Cooked today" in page
    undo_action = f'action="/recipes/{recipe.id}/cooks/{cook.id}/undo"'
    assert page.count(undo_action) == 2

    undone = signed_in.post(f"/recipes/{recipe.id}/cooks/{cook.id}/undo")

    assert undone.status_code == 303
    assert undone.headers["location"] == f"/recipes/{recipe.id}"
    seeded_session.expire_all()
    restored = _levels(seeded_session, web_user.id)
    assert restored.keys() == before.keys()
    for ingredient_id, triple in before.items():
        assert restored[ingredient_id] == pytest.approx(triple, rel=1e-4, abs=1e-3)
    assert seeded_session.get(MealPlanEntry, entry.id).cooked_at is None
    assert seeded_session.get(Recipe, recipe.id).times_cooked == 0
    assert "Cooked today" not in signed_in.get(f"/recipes/{recipe.id}").text
    marked = seeded_session.get(Cook, cook.id)
    assert marked is not None and marked.undone_at is not None
    undone_at = marked.undone_at

    again = signed_in.post(f"/recipes/{recipe.id}/cooks/{cook.id}/undo")

    assert again.status_code == 303
    seeded_session.expire_all()
    assert seeded_session.get(Cook, cook.id).undone_at == undone_at
    assert seeded_session.get(Recipe, recipe.id).times_cooked == 0
    assert seeded_session.get(MealPlanEntry, entry.id).cooked_at is None
    still = _levels(seeded_session, web_user.id)
    for ingredient_id, triple in restored.items():
        assert still[ingredient_id] == pytest.approx(triple, rel=1e-4, abs=1e-3)


def test_uncounted_stock_is_listed_as_not_tracked_not_short(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Uncounted Cook",
            ingredients=["1 pound spaghetti", "1 cup heavy cream"],
            servings=2,
            source_url="https://example.com/uncounted-cook",
        ),
        source=RecipeSource.URL,
    )
    cream = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "heavy cream")
    )
    record_event(seeded_session, web_user.id, cream, reason=EventReason.PURCHASE, delta=500.0)
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}/cook").text

    tracked = page.split("Not tracked", 1)
    assert len(tracked) == 2
    assert "1 pound spaghetti" in tracked[1]
    assert "heavy cream" in tracked[0]
    assert "short in your pantry" not in page


def test_cook_preview_shows_what_will_be_subtracted(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Pasta Test",
            ingredients=["1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/pasta-preview",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}/cook")
    assert page.status_code == 200
    assert ">Done — update pantry</button>" in page.text
    assert "spaghetti" in page.text
    assert "About to cook" not in page.text
    assert "Subtract from pantry" not in page.text


def test_cook_preview_logs_an_edit(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Pasta Test",
            ingredients=["1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/pasta-edit",
        ),
        source=RecipeSource.URL,
    )
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=1000)
    seeded_session.commit()

    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={"servings": 1, f"proposed_{pasta.id}": "300", f"qty_{pasta.id}": "100"},
    )
    seeded_session.expire_all()
    event = seeded_session.scalars(
        select(InventoryEvent)
        .where(InventoryEvent.reason == EventReason.COOK)
        .order_by(InventoryEvent.id.desc())
    ).first()
    assert event is not None
    assert event.note is not None
    # The posted 100 is pounds, the entry unit, and the ledger stays in grams.
    used = to_base(100, entry_unit(pasta, "us"), physical_of(pasta))
    assert "proposed 300" in event.note
    assert f"used {used:g}" in event.note


def test_marking_cooked_debits_the_pantry(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Pasta Test",
            ingredients=["1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/pasta",
        ),
        source=RecipeSource.URL,
    )
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=1000)
    seeded_session.commit()

    response = signed_in.post(f"/recipes/{recipe.id}/cooked", data={"servings": 1})
    assert response.status_code == 303

    seeded_session.expire_all()
    item = get_or_create_item(seeded_session, web_user.id, pasta)
    assert item.quantity < 1000
    assert seeded_session.get(Recipe, recipe.id).times_cooked == 1


def test_cook_preview_omits_staples(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Oiled Pasta",
            ingredients=["1 pound spaghetti", "2 tablespoons olive oil"],
            servings=2,
            source_url="https://example.com/oiled-preview",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}/cook")
    assert "spaghetti" in page.text
    assert "olive oil" not in page.text


def test_cooking_never_debits_a_staple(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Oil Test",
            ingredients=["2 tablespoons olive oil"],
            servings=1,
            source_url="https://example.com/oil",
        ),
        source=RecipeSource.URL,
    )
    oil = ing(seeded_session, "olive oil")
    record_event(seeded_session, web_user.id, oil, reason=EventReason.PURCHASE, delta=500)
    seeded_session.commit()

    signed_in.post(f"/recipes/{recipe.id}/cooked", data={"servings": 1})

    seeded_session.expire_all()
    assert get_or_create_item(seeded_session, web_user.id, oil).quantity == 500
    assert not seeded_session.scalars(
        select(InventoryEvent).where(InventoryEvent.reason == EventReason.COOK)
    ).all()


def test_cooking_confirms_on_the_recipe_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Confirm Cook",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/confirm-cook",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    response = signed_in.post(f"/recipes/{recipe.id}/cooked", data={"servings": 1})
    assert response.headers["location"] == f"/recipes/{recipe.id}?cooked=1"
    assert "Pantry updated" in signed_in.get(response.headers["location"]).text


def test_cooked_closes_entry_from_its_entry_id(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    pasta = ing(seeded_session, "spaghetti")
    seeded_session.commit()
    tomorrow = date.today() + timedelta(days=1)
    signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": tomorrow.isoformat()},
    )
    entry = seeded_session.scalar(
        select(MealPlanEntry).where(MealPlanEntry.recipe_id == recipe.id)
    )
    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={
            "servings": "2",
            "entry_id": str(entry.id),
            "cooked_on": date.today().isoformat(),
        },
    )
    seeded_session.expire_all()
    assert entry.cooked_at is not None
    assert f"/recipes/{recipe.id}/cook?entry={entry.id}" not in signed_in.get("/plan").text
    listed = seeded_session.scalars(
        select(ShoppingListItem).where(ShoppingListItem.ingredient_id == pasta.id)
    ).all()
    assert not listed


def test_cook_preview_scales_to_the_servings_asked_for(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=1000)
    seeded_session.commit()

    assert f'name="qty_{pasta.id}"' in signed_in.get(f"/recipes/{recipe.id}/cook").text
    half = signed_in.get(f"/recipes/{recipe.id}/cook", params={"servings": 2}).text
    assert 'value="2"' in half
    assert f'name="proposed_{pasta.id}" value="200.0"' in half


def test_cooking_remembers_the_servings_on_the_recipe_and_the_entry(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = pasta_recipe(seeded_session, web_user)
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, pasta, reason=EventReason.PURCHASE, delta=1000)
    entry = MealPlanEntry(
        user_id=web_user.id, plan_date=date.today(), slot=MealSlot.DINNER,
        recipe_id=recipe.id, servings=4,
    )
    seeded_session.add(entry)
    seeded_session.commit()

    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={"servings": "3", "entry_id": str(entry.id), "cooked_on": date.today().isoformat()},
    )
    seeded_session.expire_all()
    assert recipe.last_servings == 3
    assert entry.servings == 3
    assert entry.cooked_at is not None

    page = signed_in.get(f"/recipes/{recipe.id}/cook").text
    assert f'name="proposed_{pasta.id}" value="300.0"' in page
