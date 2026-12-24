"""What the recipe page tells you about a dish before you cook or plan it."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    ing,
    plan_recipe,
    row_titles,
)

from souschef.core.inventory import record_event
from souschef.core.recipes import save_imported_recipe
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    CanonicalIngredient,
    Cook,
    EventReason,
    IngredientAlias,
    MealPlanEntry,
    MealSlot,
    Recipe,
    RecipeIngredient,
    RecipeSource,
    User,
)
from souschef.web.templating import _fractions


def _recipe(session: Session, user_id: int, line: str, name: str, grams: float) -> Recipe:
    ingredient = session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == name)
    )
    assert ingredient is not None, name
    recipe = Recipe(user_id=user_id, title="Test dish", servings=2, source=RecipeSource.MANUAL)
    session.add(recipe)
    session.flush()
    session.add(
        RecipeIngredient(
            recipe_id=recipe.id, position=0, raw_text=line,
            ingredient_id=ingredient.id, quantity=grams, unit="g",
        )
    )
    session.commit()
    return recipe


@pytest.mark.parametrize(
    ("typed", "shown"),
    [
        ("1 1/2 lb chicken thighs", "1½ lb chicken thighs"),
        ("1/2 cup heavy cream", "½ cup heavy cream"),
        ("2 3/4 cups flour", "2¾ cups flour"),
        ("1 (14 oz) can tomatoes", "1 (14 oz) can tomatoes"),
        ("open 24/7", "open 24/7"),
        ("1/5 of the dough", "1/5 of the dough"),
    ],
)
def test_typed_fractions_show_as_glyphs(typed: str, shown: str) -> None:
    assert _fractions(typed) == shown


def test_recipe_page_shows_fraction_glyphs_but_posts_the_raw_line(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _recipe(seeded_session, web_user.id, "1 1/2 lb chicken thigh", "chicken thigh", 680)

    page = signed_in.get(f"/recipes/{recipe.id}").text

    assert "1½ lb chicken thigh" in page
    assert 'value="1 1/2 lb chicken thigh"' in page


def test_recipe_page_says_when_it_is_planned(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _recipe(seeded_session, web_user.id, "200 g rice", "white rice", 200)
    today = date.today()
    seeded_session.add_all(
        MealPlanEntry(
            user_id=web_user.id, recipe_id=recipe.id, plan_date=today + timedelta(days=offset),
            slot=MealSlot.DINNER, servings=2,
        )
        for offset in (1, -2)
    )
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}").text

    assert "planned tomorrow" in page
    assert "Yesterday" not in page


def _saved(session: Session, user_id: int, title: str, ingredients: list[str], **kwargs) -> Recipe:
    recipe = save_imported_recipe(
        session,
        user_id,
        RawRecipe(
            title=title,
            ingredients=ingredients,
            servings=kwargs.get("servings", 4),
            instructions=kwargs.get("instructions"),
            source_url=f"https://example.com/{title.replace(' ', '-').lower()}",
        ),
        source=RecipeSource.URL,
    )
    session.commit()
    return recipe


def test_recipe_page_offers_one_cook_and_one_plan(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _saved(
        seeded_session,
        web_user.id,
        "Paprika Chicken",
        ["2 tsp smoked paprika", "1 pound chicken thighs"],
        instructions="Toast the paprika.\n\nSear the chicken.",
    )

    page = signed_in.get(f"/recipes/{recipe.id}").text

    assert page.count(">Cook</a>") == 1
    assert page.count(">Plan</button>") == 1
    assert "Wrong match" not in page
    assert "I cooked this" not in page
    assert 'class="list-row-title">2 tsp smoked paprika</span>' in page
    assert '<ol class="method">' in page
    assert ">Edit</a>" in page
    assert ">Archive</button>" in page
    assert "Which day?" in page


def test_servings_stepper_is_remembered_on_the_plan(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _saved(seeded_session, web_user.id, "Remember Servings", ["1 pound spaghetti"])

    posted = signed_in.post(f"/recipes/{recipe.id}/servings", data={"servings": "3"})

    assert posted.status_code == 303
    assert posted.headers["location"] == f"/recipes/{recipe.id}"
    seeded_session.expire_all()
    assert seeded_session.get(Recipe, recipe.id).last_servings == 3
    page = signed_in.get(f"/recipes/{recipe.id}").text
    assert 'name="servings" value="3"' in page

    for bad in ("0", "51", "nope"):
        assert signed_in.post(
            f"/recipes/{recipe.id}/servings", data={"servings": bad}
        ).status_code == 303
    seeded_session.expire_all()
    assert seeded_session.get(Recipe, recipe.id).last_servings == 3


def test_planning_from_the_recipe_toasts_the_days(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _saved(seeded_session, web_user.id, "Plan Toast", ["1 pound spaghetti"])
    days = [date.today() + timedelta(days=1), date.today() + timedelta(days=2)]

    planned = signed_in.post(
        "/plan/add",
        data={
            "recipe_id": str(recipe.id),
            "servings": "4",
            "plan_date": [day.isoformat() for day in days],
            "next": f"/recipes/{recipe.id}",
        },
    )

    assert planned.status_code == 303
    assert planned.headers["location"] == (
        f"/recipes/{recipe.id}?planned={days[0].isoformat()},{days[1].isoformat()}"
    )
    labels = ", ".join(day.strftime("%a %-d") for day in days)
    assert f"Planned for {labels}" in signed_in.get(planned.headers["location"]).text

    plain = signed_in.post(
        "/plan/add",
        data={
            "recipe_id": str(recipe.id),
            "servings": "4",
            "plan_date": (date.today() + timedelta(days=3)).isoformat(),
        },
    )
    assert plain.headers["location"].startswith("/plan?added=")

    again = signed_in.post(
        "/plan/add",
        data={
            "recipe_id": str(recipe.id),
            "servings": "4",
            "plan_date": days[0].isoformat(),
            "next": f"/recipes/{recipe.id}/",
        },
    )
    assert again.headers["location"] == f"/recipes/{recipe.id}"


def test_naming_a_line_from_the_sheet_relinks_it_and_teaches_the_alias(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _saved(seeded_session, web_user.id, "Name Zzqx", ["2 Tbsp zzqx"])

    page = signed_in.get(f"/recipes/{recipe.id}").text

    assert 'id="needs-naming"' in page
    assert 'data-picker-submit="name"' in page
    assert f'action="/recipes/{recipe.id}/match"' in page
    assert f'action="/recipes/{recipe.id}/ignore"' in page

    named = signed_in.post(
        f"/recipes/{recipe.id}/match",
        data={"raw_text": "2 Tbsp zzqx", "name": "chicken thigh"},
    )
    assert named.status_code == 303
    seeded_session.expire_all()
    line = seeded_session.get(Recipe, recipe.id).ingredients[0]
    assert line.ingredient.name == "chicken thigh"
    learned = seeded_session.scalars(select(IngredientAlias)).all()
    assert any(alias.raw_text.casefold() == "zzqx" for alias in learned)
    assert not any("tbsp" in alias.raw_text.casefold() for alias in learned)


def test_ignoring_a_line_drops_the_needs_naming_badge(
    signed_in: TestClient, seeded_session: Session, web_user
) -> None:
    recipe = _saved(seeded_session, web_user.id, "Ignore Zzqx", ["2 Tbsp zzqx"])
    assert '<span class="badge warn">Needs naming</span>' in signed_in.get(
        f"/recipes/{recipe.id}"
    ).text

    ignored = signed_in.post(
        f"/recipes/{recipe.id}/ignore", data={"raw_text": "2 Tbsp zzqx"}
    )

    assert ignored.status_code == 303
    assert ignored.headers["location"] == f"/recipes/{recipe.id}?toast=Ignored"
    page = signed_in.get(ignored.headers["location"]).text
    assert "Ignored" in page
    assert "Needs naming" not in page
    seeded_session.expire_all()
    assert seeded_session.get(Recipe, recipe.id).ingredients[0].is_ignored is True
    assert signed_in.post(
        f"/recipes/{recipe.id}/ignore", data={"raw_text": "no such line"}
    ).status_code == 404


def test_recipe_pages_render(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Test Pasta",
            ingredients=["1 pound spaghetti", "2 tablespoons olive oil"],
            instructions="Boil. Toss.",
            servings=2,
            source_url="https://example.com/pasta",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    assert "Test Pasta" in signed_in.get("/recipes").text

    detail = signed_in.get(f"/recipes/{recipe.id}")
    assert detail.status_code == 200
    assert "spaghetti" in detail.text
    assert "Boil." in detail.text


def test_staples_show_as_staples_on_a_recipe(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Oiled Pasta",
            ingredients=["1 pound spaghetti", "2 tablespoons olive oil"],
            servings=2,
            source_url="https://example.com/oiled",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    page = signed_in.get(f"/recipes/{recipe.id}")
    assert "Always have" in page.text
    assert "olive oil" in page.text
    assert "Wrong match" not in page.text
    assert "Change match" in page.text
    assert f'action="/recipes/{recipe.id}/match"' in page.text


def test_missing_recipe_is_404(signed_in: TestClient) -> None:
    assert signed_in.get("/recipes/99999").status_code == 404


def test_a_recipe_can_be_planned_from_its_own_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Plan From Detail",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/plan-from-detail",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}")
    assert 'action="/plan/add"' in page.text
    assert 'name="plan_date"' in page.text


def test_recipes_can_be_searched_and_a_shared_url_prefills_the_importer(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    for title in ("Lemon Chicken", "Bean Stew"):
        save_imported_recipe(
            seeded_session,
            web_user.id,
            RawRecipe(
                title=title,
                ingredients=["1 pound spaghetti"],
                servings=2,
                source_url=f"https://example.com/{title.replace(' ', '-')}",
            ),
            source=RecipeSource.URL,
        )
    seeded_session.commit()

    found = signed_in.get("/recipes", params={"q": "lemon"}).text
    assert "Lemon Chicken" in found
    assert "Bean Stew" not in found

    shared = signed_in.get("/recipes", params={"import_url": "https://cooking.nytimes.com/recipes/9"})
    assert 'value="https://cooking.nytimes.com/recipes/9"' in shared.text
    assert 'id="import-recipe"' in shared.text
    assert "data-open" in shared.text


def test_a_wrong_recipe_match_can_be_corrected_on_the_recipe(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Mirin Dish",
            ingredients=["2 Tbsp zzqx"],
            servings=2,
            source_url="https://example.com/mirin",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    line = recipe.ingredients[0]
    assert line.ingredient_id is None
    before = signed_in.get(f"/recipes/{recipe.id}").text
    assert "Wrong match" not in before
    assert f'action="/recipes/{recipe.id}/match"' in before
    assert "steak" not in before

    corrected = signed_in.post(
        f"/recipes/{recipe.id}/match",
        data={"raw_text": line.raw_text, "name": "zzqx"},
    )
    assert corrected.status_code == 303
    seeded_session.expire_all()
    saved = seeded_session.get(Recipe, recipe.id)
    assert saved.ingredients[0].ingredient.name == "zzqx"
    learned = seeded_session.scalars(select(IngredientAlias)).all()
    assert any(alias.raw_text.casefold() == "zzqx" for alias in learned)
    assert not any("tbsp" in alias.raw_text.casefold() for alias in learned)

    signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": date.today().isoformat()},
    )
    assert "steak" not in signed_in.get("/shopping").text.casefold()


def test_recipe_naming_uses_the_picker(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Naming",
            ingredients=["1 pound spaghetti", "2 Tbsp zzqx mystery"],
            servings=2,
            source_url="https://example.com/naming",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    page = signed_in.get(f"/recipes/{recipe.id}").text
    assert "<datalist" not in page
    assert page.count('data-picker-submit="name"') >= 2

    saved = signed_in.post(
        f"/recipes/{recipe.id}/match",
        data={"raw_text": "2 Tbsp zzqx mystery", "name": "paprika"},
    )
    assert saved.status_code == 303
    assert "Saved. That line is now paprika." in signed_in.get(saved.headers["location"]).text


def test_recipe_search_matches_an_ingredient(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Weeknight Pasta",
            ingredients=["3 cloves garlic"],
            servings=2,
            source_url="https://example.com/weeknight-pasta",
        ),
        source=RecipeSource.URL,
    )
    save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Plain Toast",
            ingredients=["1 slice bread"],
            servings=1,
            source_url="https://example.com/plain-toast",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()

    found = signed_in.get("/recipes", params={"q": "garlic"}).text
    assert "Weeknight Pasta" in found
    assert "Plain Toast" not in found


def test_recipe_page_agrees_with_the_list_about_spoiled_stock(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Old Chicken",
            ingredients=["1 pound chicken thighs", "1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/old-chicken",
        ),
        source=RecipeSource.URL,
    )
    record_event(
        seeded_session,
        web_user.id,
        ing(seeded_session, "chicken thigh"),
        reason=EventReason.PURCHASE,
        delta=907,
        occurred_at=datetime.now(UTC) - timedelta(days=60),
    )
    record_event(
        seeded_session,
        web_user.id,
        ing(seeded_session, "spaghetti"),
        reason=EventReason.MANUAL,
        level=0,
    )
    seeded_session.commit()

    assert "Missing 1 · check 1" in signed_in.get("/recipes").text

    page = signed_in.get(f"/recipes/{recipe.id}").text
    assert '<span class="badge warn">Check</span>' in page
    assert "probably gone" not in page.casefold()
    assert "Wrong match" not in page
    assert "have none" in page
    assert 'class="badge good"' not in page
    assert 'have <span class="num">2 lb</span>?' in page


def test_the_form_creates_a_recipe(signed_in: TestClient, seeded_session: Session) -> None:
    blank = signed_in.post(
        "/recipes",
        data={"title": "  ", "servings": "2", "ingredients": "1 pound spaghetti"},
    )
    assert blank.status_code == 400
    assert "Enter a title." in blank.text

    page = signed_in.get("/recipes").text
    assert 'href="/recipes/new"' in page
    assert "Add a recipe" in page
    assert "Paste recipe" in page
    form = signed_in.get("/recipes/new")
    assert form.status_code == 200
    assert "Add a recipe" in form.text
    for name in ("title", "servings", "minutes", "source_url", "ingredients", "method"):
        assert f'name="{name}"' in form.text

    created = signed_in.post(
        "/recipes",
        data={
            "title": "Weeknight noodles",
            "servings": "2",
            "minutes": "25",
            "source_url": "https://example.com/noodles",
            "ingredients": "1 pound spaghetti\n2 tablespoons olive oil",
            "method": "Boil the water.\nToss.",
        },
    )
    assert created.status_code == 303
    seeded_session.expire_all()
    recipe = seeded_session.scalar(select(Recipe).where(Recipe.title == "Weeknight noodles"))
    assert recipe is not None
    assert recipe.source == RecipeSource.MANUAL
    assert recipe.external_id is None
    assert recipe.servings == 2
    assert recipe.total_minutes == 25
    assert recipe.source_url == "https://example.com/noodles"
    assert recipe.instructions == "Boil the water.\n\nToss."
    assert [line.raw_text for line in recipe.ingredients] == [
        "1 pound spaghetti",
        "2 tablespoons olive oil",
    ]
    assert all(line.ingredient_id is not None for line in recipe.ingredients)

    detail = signed_in.get(created.headers["location"])
    assert detail.status_code == 200
    assert "Weeknight noodles" in detail.text
    assert 'class="toast"' in detail.text
    assert f'href="/recipes/{recipe.id}/edit"' in detail.text


def test_editing_one_line_rematches_only_that_line(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    onion = ing(seeded_session, "yellow onion")
    spaghetti = ing(seeded_session, "spaghetti")
    recipe = Recipe(
        user_id=web_user.id,
        title="Onion stew",
        servings=4,
        source=RecipeSource.MANUAL,
        instructions="Simmer.",
    )
    seeded_session.add(recipe)
    seeded_session.flush()
    first = RecipeIngredient(
        recipe_id=recipe.id,
        position=0,
        raw_text="2 onions",
        ingredient_id=spaghetti.id,
        match_confidence=0.42,
        quantity=2,
        unit="count",
    )
    second = RecipeIngredient(
        recipe_id=recipe.id,
        position=1,
        raw_text="2 onions",
        ingredient_id=onion.id,
        match_confidence=0.17,
        quantity=2,
        unit="count",
    )
    seeded_session.add_all([
        first,
        second,
        RecipeIngredient(
            recipe_id=recipe.id,
            position=2,
            raw_text="1 carrot",
            match_confidence=0.05,
        ),
    ])
    seeded_session.commit()
    first_id, second_id = first.id, second.id

    saved = signed_in.post(
        f"/recipes/{recipe.id}",
        data={
            "title": "Onion stew",
            "servings": "4",
            "minutes": "",
            "ingredients": "2 onions\n2 onions\n1 lb chicken breast",
            "method": "Simmer.",
        },
    )
    assert saved.status_code == 303

    seeded_session.expire_all()
    lines = list(seeded_session.get(Recipe, recipe.id).ingredients)
    assert [line.raw_text for line in lines] == [
        "2 onions",
        "2 onions",
        "1 lb chicken breast",
    ]
    kept = {line.id: line for line in lines}
    assert kept[first_id].ingredient_id == spaghetti.id
    assert kept[first_id].match_confidence == pytest.approx(0.42)
    assert kept[second_id].ingredient_id == onion.id
    assert kept[second_id].match_confidence == pytest.approx(0.17)
    changed = next(line for line in lines if line.id not in {first_id, second_id})
    assert changed.ingredient is not None
    assert changed.ingredient.name == "chicken breast"


def test_editing_a_planned_recipe_updates_the_shopping_list(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    created = signed_in.post(
        "/recipes",
        data={
            "title": "Planned stew",
            "servings": "4",
            "ingredients": "1 pound spaghetti\n2 onions",
            "method": "Simmer.",
        },
    )
    assert created.status_code == 303
    seeded_session.expire_all()
    recipe = seeded_session.scalar(select(Recipe).where(Recipe.title == "Planned stew"))
    assert recipe is not None
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=date.today(),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=4,
        )
    )
    seeded_session.commit()

    before = signed_in.get("/shopping").text
    assert "spaghetti" in before
    assert "yellow onion" in before
    assert "chicken breast" not in before

    edited = signed_in.post(
        f"/recipes/{recipe.id}",
        data={
            "title": "Planned stew",
            "servings": "4",
            "ingredients": "1 pound spaghetti\n1 lb chicken breast",
            "method": "Simmer.",
        },
    )
    assert edited.status_code == 303
    after = signed_in.get("/shopping").text
    assert "spaghetti" in after
    assert "chicken breast" in after
    assert "yellow onion" not in after


def test_archive_hides_the_recipe_and_undo_restores_it(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    from souschef.planning.suggest import suggest

    recipe = Recipe(
        user_id=web_user.id,
        title="Archive Me Stew",
        servings=2,
        source=RecipeSource.MANUAL,
        last_cooked_at=datetime(2024, 6, 1, tzinfo=UTC),
    )
    seeded_session.add(recipe)
    seeded_session.flush()
    entry = MealPlanEntry(
        user_id=web_user.id,
        plan_date=date.today(),
        slot=MealSlot.DINNER,
        recipe_id=recipe.id,
        servings=2,
    )
    cook = Cook(
        user_id=web_user.id,
        recipe_id=recipe.id,
        servings=2,
        cooked_at=datetime.now(UTC),
    )
    seeded_session.add_all([entry, cook])
    seeded_session.commit()
    assert recipe.title in signed_in.get("/recipes").text
    assert recipe.title in row_titles(signed_in.get("/pick/recipe").text)

    archived = signed_in.post(f"/recipes/{recipe.id}/archive")
    assert archived.status_code == 303
    page = signed_in.get(archived.headers["location"])
    assert page.status_code == 200
    assert 'class="toast"' in page.text
    assert "Undo" in page.text
    assert f'action="/recipes/{recipe.id}/restore"' in page.text
    list_html = page.text.split('id="recipe-list"', 1)[1]
    listed, _, put_away = list_html.partition('<details class="put-away"')
    assert recipe.title not in listed
    assert recipe.title in put_away
    assert recipe.title not in row_titles(signed_in.get("/pick/recipe").text)
    assert recipe.title not in signed_in.get("/pick/recipe", params={"q": "Archive Me"}).text

    seeded_session.expire_all()
    assert all(item.recipe.id != recipe.id for item in suggest(seeded_session, web_user.id))
    assert seeded_session.get(MealPlanEntry, entry.id) is not None
    assert seeded_session.get(Cook, cook.id) is not None
    assert seeded_session.get(Recipe, recipe.id).is_archived is True
    plan = signed_in.get("/plan").text
    assert f'value="r:{recipe.id}"' not in plan
    assert recipe.title in plan

    restored = signed_in.post(f"/recipes/{recipe.id}/restore")
    assert restored.status_code == 303
    seeded_session.expire_all()
    assert seeded_session.get(Recipe, recipe.id).is_archived is False
    assert recipe.title in signed_in.get("/recipes").text
    assert any(item.recipe.id == recipe.id for item in suggest(seeded_session, web_user.id))


def test_food_nobody_has_counted_is_a_question_on_the_recipe_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(title="Uncounted", ingredients=["1 pound spaghetti"], servings=1),
        source=RecipeSource.MANUAL,
    )
    seeded_session.commit()
    page = signed_in.get(f"/recipes/{recipe.id}").text
    assert "not counted" in page
    assert '<span class="badge warn">Check</span>' in page
    assert "have none" not in page


def test_an_archived_recipe_can_be_found_and_restored(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = plan_recipe(seeded_session, web_user, "Easy Meatloaf", "https://example.com/meatloaf")
    signed_in.post(f"/recipes/{recipe.id}/archive")

    assert "Archived (1)" in signed_in.get("/recipes").text
    found = signed_in.get("/recipes?q=meatloaf").text
    assert "No recipe matches" not in found
    assert f'action="/recipes/{recipe.id}/restore"' in found

    signed_in.post(f"/recipes/{recipe.id}/restore")
    page = signed_in.get("/recipes").text
    assert "Archived (" not in page
    assert "Easy Meatloaf" in page


def test_every_answer_on_the_naming_sheet_is_saved_together(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    raws = ["2 Tbsp zzqx", "1 cup wibble", "a glug of plonk", "3 blorps"]
    recipe = _saved(seeded_session, web_user.id, "Four Strangers", raws)

    signed_in.post(
        f"/recipes/{recipe.id}/names",
        data={
            "raw_text": raws,
            "name": ["chicken thigh", "", "", "yellow onion"],
            "ignore": ["a glug of plonk"],
        },
    )

    seeded_session.expire_all()
    lines = {line.raw_text: line for line in seeded_session.get(Recipe, recipe.id).ingredients}
    assert lines["2 Tbsp zzqx"].ingredient.name == "chicken thigh"
    assert lines["3 blorps"].ingredient.name == "yellow onion"
    assert lines["a glug of plonk"].is_ignored is True
    assert lines["1 cup wibble"].ingredient is None
    assert "1 line needs naming" in signed_in.get(f"/recipes/{recipe.id}").text


def test_a_note_for_next_time_shows_on_the_recipe_and_while_cooking(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = _saved(seeded_session, web_user.id, "Meatloaf", ["1 lb ground beef"])
    save = f"/recipes/{recipe.id}/notes"
    assert "Add a note" in signed_in.get(f"/recipes/{recipe.id}").text

    signed_in.post(save, data={"notes": " Less salt <next> time\r\n10 min longer "})
    kept = "Less salt &lt;next&gt; time\n10 min longer"
    assert kept in signed_in.get(f"/recipes/{recipe.id}").text
    assert kept in signed_in.get(f"/recipes/{recipe.id}/cook").text

    assert signed_in.post(save, data={"notes": "x" * 2001}).status_code == 400
    assert kept in signed_in.get(f"/recipes/{recipe.id}").text

    signed_in.post(save, data={"notes": "  "})
    assert "Add a note" in signed_in.get(f"/recipes/{recipe.id}").text
