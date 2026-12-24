"""Settings."""

from __future__ import annotations

import re
from datetime import date, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    check_form,
    ing,
    input_value,
    outside_sheets,
)

from souschef.core.inventory import physical_of, record_event
from souschef.core.recipes import save_imported_recipe
from souschef.core.units import to_base
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    MealPlanEntry,
    MealSlot,
    Recipe,
    RecipeSource,
    StoredCredential,
    User,
)
from souschef.web.common import household_size


def test_nyt_cookie_is_stored_encrypted(
    signed_in: TestClient, seeded_session: Session
) -> None:
    """The plaintext cookie must not be recoverable from the database alone."""
    secret = "NYT-S=super-secret-session-value"
    assert signed_in.post("/settings/nyt-cookie", data={"cookie": secret}).status_code == 303

    seeded_session.expire_all()
    credential = seeded_session.scalar(select(StoredCredential))
    assert credential is not None
    assert secret.encode() not in credential.ciphertext

    from souschef.core.crypto import decrypt

    assert decrypt(credential.ciphertext) == secret


def test_settings_page_never_shows_the_cookie_back(
    signed_in: TestClient, seeded_session: Session
) -> None:
    secret = "NYT-S=super-secret-session-value"
    signed_in.post("/settings/nyt-cookie", data={"cookie": secret})
    page = signed_in.get("/settings")
    assert "super-secret-session-value" not in page.text
    assert "active" in page.text


def test_cookie_can_be_removed(signed_in: TestClient, seeded_session: Session) -> None:
    signed_in.post("/settings/nyt-cookie", data={"cookie": "NYT-S=x"})
    assert signed_in.post("/settings/nyt-cookie/delete").status_code == 303
    seeded_session.expire_all()
    assert seeded_session.scalar(select(StoredCredential)) is None


def test_an_unknown_staple_is_shown_on_the_settings_page(
    signed_in: TestClient, seeded_session: Session
) -> None:
    response = signed_in.post("/settings/staples", data={"name": "garam masala"})
    assert response.status_code == 303
    assert "garam masala" in signed_in.get("/settings").text
    seeded_session.expire_all()
    created = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "garam masala")
    )
    assert created is not None
    assert created.is_staple


def test_pages_follow_the_signed_in_unit_system(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Unit Systems",
            ingredients=["1 pound spaghetti", "2 tsp smoked paprika", "1 cup whole milk"],
            servings=1,
            source_url="https://example.com/unit-systems",
        ),
        source=RecipeSource.URL,
    )
    chicken = ing(seeded_session, "chicken thigh")
    pasta = ing(seeded_session, "spaghetti")
    record_event(seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=907)
    record_event(
        seeded_session,
        web_user.id,
        pasta,
        reason=EventReason.PURCHASE,
        delta=to_base(1, "pound", physical_of(pasta)),
    )
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=date.today() + timedelta(days=1),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=2,
        )
    )
    seeded_session.commit()

    pantry = signed_in.get("/pantry").text
    chicken_form = check_form(pantry, chicken.id)
    assert input_value(chicken_form, "quantity") == "2"
    assert ">lb<" in chicken_form
    assert "Set to…" not in pantry
    assert "907 g" not in pantry

    recipe_page = signed_in.get(f"/recipes/{recipe.id}").text
    assert 'need <span class="num">2 tsp</span>' in recipe_page
    assert 'need <span class="num">1 cup</span>' in recipe_page
    assert 'need <span class="num">1 lb</span>' in recipe_page
    assert 'have <span class="num">1 lb</span>' in recipe_page

    shopping = signed_in.get("/shopping").text
    assert "1 box" in shopping
    assert "needs 1 lb" in shopping
    assert "needs 1 lb" not in outside_sheets(shopping)
    assert "454 g" not in shopping

    web_user.unit_system = "metric"
    seeded_session.commit()

    pantry = signed_in.get("/pantry").text
    chicken_form = check_form(pantry, chicken.id)
    assert input_value(chicken_form, "quantity") == "905"
    assert ">g<" in chicken_form
    assert "2 lb" not in pantry

    recipe_page = signed_in.get(f"/recipes/{recipe.id}").text
    assert 'need <span class="num">9.9 ml</span>' in recipe_page
    assert 'need <span class="num">237 ml</span>' in recipe_page
    assert 'need <span class="num">454 g</span>' in recipe_page
    assert 'have <span class="num">454 g</span>' in recipe_page

    shopping = signed_in.get("/shopping").text
    assert "1 box" in shopping
    assert "needs 454 g" in shopping
    assert "needs 454 g" not in outside_sheets(shopping)


def test_a_new_plan_starts_at_the_household_size_until_the_recipe_has_its_own(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    dahl = Recipe(user_id=web_user.id, title="Dahl", source=RecipeSource.MANUAL, servings=8)
    seeded_session.add(dahl)
    seeded_session.commit()
    page = f"/recipes/{dahl.id}"
    starts_at = re.compile(r'data-servings="50">.*?<span class="num">(\d+)</span>', re.S)

    def shown() -> str:
        return starts_at.search(signed_in.get(page).text).group(1)

    assert shown() == "8"
    signed_in.post("/settings/household", data={"people": "2"})
    assert input_value(signed_in.get("/settings").text, "people") == "2"
    assert shown() == "2"

    signed_in.post(f"{page}/servings", data={"servings": "4"})
    assert shown() == "4"


def test_the_household_size_is_a_whole_number_or_blank(
    signed_in: TestClient, seeded_session: Session
) -> None:
    signed_in.post("/settings/household", data={"people": "3"})
    for bad in ("0", "2.5", "51", "two"):
        refused = signed_in.post("/settings/household", data={"people": bad})
        assert refused.status_code == 400
        assert "whole number from 1 to 50" in refused.text
    assert household_size(seeded_session) == 3
    signed_in.post("/settings/household", data={"people": ""})
    seeded_session.expire_all()
    assert household_size(seeded_session) is None
