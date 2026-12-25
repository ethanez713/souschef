"""Check first is the one place the list asks about stock."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import ing, mark, shop_item_id, shown_level

from souschef.core.inventory import physical_of, record_event
from souschef.core.recipes import save_imported_recipe
from souschef.core.units import to_base
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    MealSlot,
    PantryItem,
    RecipeSource,
    ShoppingListItem,
    User,
)
from souschef.models.planning import ItemSource
from souschef.planning.shopping import check_first_rows, live_list
from souschef.web.common import horizon


def _plan(session: Session, user: User, title: str, ingredients: list[str], url: str) -> None:
    recipe = save_imported_recipe(
        session,
        user.id,
        RawRecipe(title=title, ingredients=ingredients, servings=1, source_url=url),
        source=RecipeSource.URL,
    )
    session.add(
        MealPlanEntry(
            user_id=user.id,
            plan_date=date.today(),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=1,
        )
    )
    session.commit()


def _events(session: Session, user_id: int, ingredient_id: int) -> list[InventoryEvent]:
    return list(
        session.scalars(
            select(InventoryEvent)
            .where(
                InventoryEvent.user_id == user_id,
                InventoryEvent.ingredient_id == ingredient_id,
            )
            .order_by(InventoryEvent.id)
        )
    )




def test_have_it_on_an_unknown_writes_one_manual_and_drops_the_row(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    _plan(
        seeded_session,
        web_user,
        "Thighs",
        ["200 g chicken thigh"],
        "https://example.com/check-have",
    )

    page = signed_in.get("/shopping").text
    assert '<span>Check first</span><span class="group-side"><span class="count">1</span>' in page
    assert f'action="/shopping/check/{chicken.id}/have"' in page
    assert 'action="/shopping/item/' not in page

    posted = signed_in.post(f"/shopping/check/{chicken.id}/have")
    assert posted.status_code == 303

    seeded_session.expire_all()
    events = _events(seeded_session, web_user.id, chicken.id)
    assert len(events) == 1
    assert events[0].reason == EventReason.MANUAL
    package = to_base(
        float(chicken.package_qty), chicken.package_unit, physical_of(chicken)
    )
    assert events[0].resulting_quantity == pytest.approx(max(200, package))

    after = signed_in.get("/shopping").text
    assert f'action="/shopping/check/{chicken.id}/have"' not in after
    assert "Check first" not in after
    assert "chicken thigh" not in after


def test_need_it_writes_manual_zero_and_the_line_survives_a_rebuild(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    _plan(
        seeded_session,
        web_user,
        "Thighs",
        ["200 g chicken thigh"],
        "https://example.com/check-need",
    )

    posted = signed_in.post(f"/shopping/check/{chicken.id}/need")
    assert posted.status_code == 303

    seeded_session.expire_all()
    events = _events(seeded_session, web_user.id, chicken.id)
    assert [(event.reason, event.resulting_quantity) for event in events] == [
        (EventReason.MANUAL, 0)
    ]

    page = signed_in.get("/shopping").text
    item_id = shop_item_id(page, "chicken thigh")
    assert f'action="/shopping/check/{chicken.id}/need"' not in page

    signed_in.post("/shopping/generate")
    again = signed_in.get("/shopping").text
    assert shop_item_id(again, "chicken thigh") == item_id
    assert "chicken thigh" in again


def test_still_right_on_an_audit_row_writes_confirm_and_drops_it(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    rice = ing(seeded_session, "white rice")
    record_event(seeded_session, web_user.id, rice, reason=EventReason.PURCHASE, delta=500)
    item = seeded_session.scalar(select(PantryItem).where(PantryItem.ingredient_id == rice.id))
    assert item is not None
    item.belief_at = datetime.now(UTC) - timedelta(days=90)
    _plan(
        seeded_session,
        web_user,
        "Rice Bowl",
        ["480 g white rice"],
        "https://example.com/check-still",
    )

    start, end = horizon()
    rows = check_first_rows(seeded_session, web_user.id, covers_from=start, covers_to=end)
    assert [row.ingredient.id for row in rows] == [rice.id]
    assert rows[0].kind.value == "audit"

    page = signed_in.get("/shopping").text
    assert '<span>Check first</span><span class="group-side"><span class="count">1</span>' in page
    assert f'action="/shopping/check/{rice.id}/still"' in page
    assert "Still right" in page

    posted = signed_in.post(f"/shopping/check/{rice.id}/still")
    assert posted.status_code == 303

    seeded_session.expire_all()
    reasons = [event.reason for event in _events(seeded_session, web_user.id, rice.id)]
    assert reasons == [EventReason.PURCHASE, EventReason.CONFIRM]

    after = signed_in.get("/shopping").text
    assert f'action="/shopping/check/{rice.id}/still"' not in after
    assert "Check first" not in after
    assert "white rice" not in after


def test_the_audit_page_is_gone(signed_in: TestClient) -> None:
    assert signed_in.get("/audit").status_code == 404


def test_a_stale_buy_line_for_unknown_stock_is_not_shown_or_counted(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    _plan(seeded_session, web_user, "Stale", ["200 g chicken thigh"], "https://example.com/stale")
    signed_in.get("/shopping")
    listing = live_list(seeded_session, web_user.id)
    assert listing is not None
    seeded_session.add(
        ShoppingListItem(
            shopping_list_id=listing.id, ingredient_id=chicken.id, label="chicken thigh",
            needed_qty=200, needed_unit="g", source=ItemSource.RECIPE,
        )
    )
    seeded_session.commit()

    page = signed_in.get("/shopping").text

    assert f'action="/shopping/check/{chicken.id}/need"' in page
    assert 'action="/shopping/item/' not in page
    assert '<span class="num">0</span> to get' in page


def test_old_stock_the_plan_counts_on_is_asked_about_everywhere(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    _plan(
        seeded_session, web_user, "Thighs", ["1 pound chicken thighs"],
        "https://example.com/old-thighs",
    )
    chicken = ing(seeded_session, "chicken thigh")
    record_event(
        seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=907,
        occurred_at=datetime.now(UTC) - timedelta(days=30),
    )
    seeded_session.commit()

    assert "Check 1: chicken thigh" in signed_in.get("/").text
    page = signed_in.get("/shopping").text
    asked = page.split('id="check-first"', 1)[1]
    assert "need 1 lb · have 2 lb? · for Thighs" in asked

    signed_in.post(f"/shopping/check/{chicken.id}/need")
    assert "Missing 1: chicken thigh" in signed_in.get("/").text
    assert shop_item_id(signed_in.get("/shopping").text, "chicken thigh")


def test_the_check_list_offers_to_let_an_ai_look(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    way_in = 'href="/pantry/suggestions"'
    assert way_in not in signed_in.get("/shopping").text
    _plan(
        seeded_session, web_user, "Thighs", ["1 pound chicken thighs"],
        "https://example.com/ai-look",
    )
    assert way_in in signed_in.get("/shopping").text.split('id="check-first"', 1)[1]


def test_have_it_is_a_guess_that_is_not_asked_about_again_this_week(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    package = to_base(float(chicken.package_qty), chicken.package_unit, physical_of(chicken))
    _plan(
        seeded_session, web_user, "Thighs", [f"{package:.0f} g chicken thigh"],
        "https://example.com/check-guess",
    )
    ask = f'action="/shopping/check/{chicken.id}/'

    posted = signed_in.post(f"/shopping/check/{chicken.id}/have")
    assert "on hand: about" in signed_in.get(posted.headers["location"]).text
    assert ask not in signed_in.get("/shopping").text
    assert mark(signed_in.get("/pantry").text, "chicken thigh") == "med"

    shown = shown_level(signed_in.get("/pantry").text, chicken.id)[0]
    signed_in.post(f"/pantry/{chicken.id}/check", data={"quantity": shown, "shown": shown})
    assert mark(signed_in.get("/pantry").text, "chicken thigh") is None


def test_a_guess_is_asked_about_once_the_answer_is_old(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    rice = ing(seeded_session, "white rice")
    _plan(seeded_session, web_user, "Rice", ["900 g white rice"], "https://example.com/old-guess")
    signed_in.post(f"/shopping/check/{rice.id}/have")
    seeded_session.expire_all()
    event = _events(seeded_session, web_user.id, rice.id)[0]
    answered = datetime.now(UTC) - timedelta(days=8)
    item = seeded_session.scalar(select(PantryItem).where(PantryItem.ingredient_id == rice.id))
    event.occurred_at = item.belief_at = item.last_confirmed_at = answered
    seeded_session.commit()

    assert f'action="/shopping/check/{rice.id}/' in signed_in.get("/shopping").text


def test_a_refused_amount_says_why_on_the_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    _plan(
        seeded_session, web_user, "Thighs", ["200 g chicken thigh"],
        "https://example.com/check-refused",
    )
    amount = f"/shopping/check/{chicken.id}/amount"
    tapped = {"HX-Request": "true"}

    negative = signed_in.post(amount, data={"amount": "-1", "unit": "lb"}, headers=tapped)
    assert negative.status_code == 200
    assert "Amount has to be zero or more." in negative.text
    assert signed_in.post(amount, data={"amount": "-1", "unit": "lb"}).status_code == 400

    typed = {"amount": "5000", "unit": "lb"}
    unlikely = signed_in.post(amount, data=typed, headers=tapped)
    assert "Is that right?" in unlikely.text
    assert "Yes, set it" in unlikely.text
    assert _events(seeded_session, web_user.id, chicken.id) == []
    assert signed_in.post(amount, data={**typed, "sure": "1"}).status_code == 303
