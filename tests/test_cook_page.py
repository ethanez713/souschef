"""The cook screen debits the pantry in one tap, and Undo puts it back."""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    ing,
    input_value,
    ledger,
    pantry_level,
    pasta_recipe,
)

from souschef.core.cooking import same_amount_of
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
    assert "Adjust or swap" in page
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

    spaghetti, cream_line = page.split("heavy cream", 1)
    assert "not tracked" in spaghetti.split("pound spaghetti", 1)[1]
    assert "not tracked" not in cream_line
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


def test_a_staple_is_on_the_cook_page_but_has_no_amount_to_change(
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

    page = signed_in.get(f"/recipes/{recipe.id}/cook").text
    assert "tablespoons olive oil" in page
    assert f"qty_{ing(seeded_session, 'olive oil').id}" not in page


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


def _recipe_of(session: Session, user: User, lines: list[str], servings: int = 4) -> Recipe:
    recipe = save_imported_recipe(
        session,
        user.id,
        RawRecipe(title="Dinner", ingredients=lines, servings=servings, source_url=None),
        source=RecipeSource.MANUAL,
    )
    session.commit()
    return recipe


def _stock(session: Session, user: User, name: str, amount: float) -> CanonicalIngredient:
    food = ing(session, name)
    record_event(session, user.id, food, reason=EventReason.PURCHASE, delta=amount)
    session.commit()
    return food


def _boxes(page: str) -> dict[str, str]:
    """What a browser would post from the cook form if nothing were touched."""
    fields = re.findall(r"<input[^>]*>", page.split('id="cook-form"', 1)[1])
    named = [
        (re.search(r'name="([^"]+)"', tag), re.search(r'value="([^"]*)"', tag))
        for tag in fields
        if 'type="radio"' not in tag
    ]
    return {name[1]: value[1] if value else "" for name, value in named if name}


@pytest.mark.parametrize(
    ("food", "line", "stocked", "servings", "left"),
    [
        ("canned diced tomatoes", "1 can diced tomatoes", 2, 2, 1.5),
        ("yellow onion", "1 yellow onion", 1, 2, 0.5),
        ("ground beef", "1 kg ground beef", 2000, 4, 1000),
    ],
)
def test_an_untouched_form_debits_the_recipe_and_not_the_rounded_box(
    signed_in: TestClient,
    seeded_session: Session,
    web_user: User,
    food: str,
    line: str,
    stocked: float,
    servings: int,
    left: float,
) -> None:
    item = _stock(seeded_session, web_user, food, stocked)
    recipe = _recipe_of(seeded_session, web_user, [line])
    page = signed_in.get(f"/recipes/{recipe.id}/cook?servings={servings}").text

    signed_in.post(f"/recipes/{recipe.id}/cooked", data=_boxes(page))

    assert _levels(seeded_session, web_user.id)[item.id][0] == pytest.approx(left)


def test_half_an_item_is_still_in_the_pantry(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    _stock(seeded_session, web_user, "canned diced tomatoes", 0.5)
    page = signed_in.get("/pantry").text
    assert "½ can" in page or 'value="0.5"' in page
    assert ">Out<" not in page


def test_a_line_that_cannot_be_measured_is_asked_about_and_can_be_answered(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    ginger = _stock(seeded_session, web_user, "ginger", 100)
    recipe = _recipe_of(seeded_session, web_user, ["2 knobs ginger"])

    page = signed_in.get(f"/recipes/{recipe.id}/cook").text
    assert "how much?" in page
    untouched = _boxes(page)
    assert untouched[f"qty_{ginger.id}"] == ""

    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={**untouched, f"qty_{ginger.id}": "1", f"unit_{ginger.id}": "oz"},
    )
    left = _levels(seeded_session, web_user.id)[ginger.id][0]
    assert left == pytest.approx(100 - 28.35, abs=0.1)


def test_every_line_is_scaled_or_says_it_is_not(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = _recipe_of(
        seeded_session,
        web_user,
        ["1 tablespoon garam masala", "8 ounces carrots (about 2 medium)", "salt to taste"],
        servings=8,
    )
    page = signed_in.get(f"/recipes/{recipe.id}/cook?servings=4").text
    assert re.search(r'data-lead="1\.0">½</span>\s*tablespoon garam masala', page)
    carrots, salt = page.split("8 ounces carrots", 1)[1].split("salt to taste", 1)
    assert "× ½" in carrots
    assert "data-times" not in salt.split("</div>", 1)[0]


def _counted(session: Session, user: User, name: str, level: float):
    food = ing(session, name)
    record_event(session, user.id, food, reason=EventReason.MANUAL, level=level)
    return food


def test_a_swap_takes_the_food_that_was_used_and_leaves_the_other(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    brown = _counted(seeded_session, web_user, "brown rice", 900)
    white = _counted(seeded_session, web_user, "white rice", 900)
    recipe = _recipe_of(seeded_session, web_user, ["200 g brown rice"])

    swapped = signed_in.get(
        f"/recipes/{recipe.id}/cook/swap/{brown.id}", params={"food": "white rice", "servings": 8}
    ).text
    assert "white rice instead of brown rice" in swapped
    assert input_value(swapped, f"swap_{brown.id}") == "white rice"
    assert float(input_value(swapped, f"proposed_{brown.id}")) == 400

    fields = {name: input_value(swapped, f"{name}_{brown.id}") for name in ("swap", "proposed")}
    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={"servings": 8, **{f"{name}_{brown.id}": value for name, value in fields.items()}},
    )
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, brown.id) == 900
    assert pantry_level(seeded_session, web_user.id, white.id) == 500
    assert ledger(seeded_session, web_user, white)[-1].note == "used instead of brown rice"

    back = signed_in.get(f"/recipes/{recipe.id}/cook/swap/{brown.id}").text
    assert "instead of brown rice (" not in back
    assert f'name="swap_{brown.id}"' not in back


def test_a_swap_for_a_food_nobody_counts_takes_nothing_off(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    brown = _counted(seeded_session, web_user, "brown rice", 900)
    recipe = _recipe_of(seeded_session, web_user, ["200 g brown rice"])
    for food in ("white rice", "moon rice"):
        swapped = signed_in.get(
            f"/recipes/{recipe.id}/cook/swap/{brown.id}", params={"food": food}
        ).text
        assert "Not tracked, so nothing comes off" in swapped
        signed_in.post(f"/recipes/{recipe.id}/cooked", data={f"swap_{brown.id}": food})
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, brown.id) == 900


def test_a_food_standing_in_for_two_others_is_taken_off_once_for_each(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    brown = _counted(seeded_session, web_user, "brown rice", 900)
    white = _counted(seeded_session, web_user, "white rice", 900)
    arborio = _counted(seeded_session, web_user, "arborio rice", 900)
    recipe = _recipe_of(seeded_session, web_user, ["200 g brown rice", "100 g arborio rice"])
    signed_in.post(
        f"/recipes/{recipe.id}/cooked",
        data={
            f"swap_{brown.id}": "white rice", f"proposed_{brown.id}": "200",
            f"swap_{arborio.id}": "white rice", f"proposed_{arborio.id}": "100",
        },
    )
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, white.id) == 600


@pytest.mark.parametrize(
    ("asked", "used", "amount", "expected"),
    [
        ("kidney beans", "cannellini beans", 2, 2),
        ("ground beef", "chicken thigh", 454, 454),
        ("whole milk", "heavy cream", 240, 240),
        ("lemon", "lime", 1, 84 / 67),
        ("yellow onion", "white rice", 0, 0),
    ],
)
def test_the_same_amount_of_another_food(
    seeded_session: Session, asked: str, used: str, amount: float, expected: float
) -> None:
    got = same_amount_of(ing(seeded_session, used), ing(seeded_session, asked), amount)
    assert got == pytest.approx(expected)
