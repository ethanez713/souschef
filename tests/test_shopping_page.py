"""The shopping list page."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    basket_html,
    ing,
    outside_sheets,
    pantry_level,
    plan_pasta,
    plan_sauce,
    row_leads,
    shop_item_id,
    to_get,
    undo_form,
)

from souschef.core.inventory import get_or_create_item, record_event, set_level
from souschef.core.recipes import save_imported_recipe
from souschef.ingest.recipes.jsonld import RawRecipe
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    MealSlot,
    PantryItem,
    RecipeSource,
    ShoppingListItem,
    User,
)
from souschef.web.common import sync_shopping


def test_shopping_list_generates_from_the_plan(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Pasta Night",
            ingredients=["1 pound spaghetti"],
            servings=4,
            source_url="https://example.com/pn",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=date.today() + timedelta(days=1),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=4,
        )
    )
    seeded_session.commit()

    assert signed_in.post("/shopping/generate").status_code == 303
    page = signed_in.get("/shopping")
    assert "spaghetti" in page.text
    assert "Pasta Night" in page.text  # the list says why


def test_shopping_page_rebuilds_from_the_plan_without_a_button(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Auto Shop",
            ingredients=["1 pound spaghetti"],
            servings=4,
            source_url="https://example.com/auto-shop",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=date.today() + timedelta(days=1),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=4,
        )
    )
    seeded_session.commit()

    page = signed_in.get("/shopping")
    assert "spaghetti" in page.text
    assert "Rebuild from plan" not in page.text
    assert "Build from this" not in page.text


def test_two_same_day_shopping_gets_write_nothing(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Quiet Shop", "https://example.com/quiet-shop")
    assert "spaghetti" in signed_in.get("/shopping").text

    from sqlalchemy import event

    from souschef.db import get_engine

    writes: list[str] = []

    def hear(conn, cursor, statement, parameters, context, executemany):
        text = statement.decode() if isinstance(statement, bytes) else statement
        verb = text.lstrip().split(None, 1)[0].upper()
        if verb in {"INSERT", "UPDATE", "DELETE"}:
            writes.append(text)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", hear)
    try:
        first = signed_in.get("/shopping")
        second = signed_in.get("/shopping")
    finally:
        event.remove(engine, "before_cursor_execute", hear)

    assert first.status_code == 200
    assert second.status_code == 200
    assert writes == []


def test_check_twice_leaves_the_item_checked(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Tick Twice", "https://example.com/tick-twice")
    page = signed_in.get("/shopping")
    item_id = shop_item_id(page.text, "spaghetti")

    assert signed_in.post(
        f"/shopping/item/{item_id}/check", data={"checked": "1"}
    ).status_code == 303
    assert signed_in.post(
        f"/shopping/item/{item_id}/check", data={"checked": "1"}
    ).status_code == 303

    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None and item.is_checked is True


def test_checking_a_stale_item_is_a_404(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    entry = plan_pasta(seeded_session, web_user, "Stale Tick", "https://example.com/stale-tick")
    page = signed_in.get("/shopping")
    item_id = shop_item_id(page.text, "spaghetti")
    assert signed_in.post(f"/plan/{entry.id}/remove").status_code == 303

    missing = signed_in.post(f"/shopping/item/{item_id}/check", data={"checked": "1"})

    assert missing.status_code == 404
    assert "That item is no longer on the list" in missing.text
    assert 'class="toast"' in missing.text


def test_an_audit_correction_drops_a_covered_item_on_the_next_shop_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Audit Shop", "https://example.com/audit-shop")
    assert "spaghetti" in signed_in.get("/shopping").text

    spaghetti = ing(seeded_session, "spaghetti")
    corrected = signed_in.post(
        f"/pantry/{spaghetti.id}/check", data={"quantity": "2", "shown": "0"}
    )
    assert corrected.status_code == 303
    assert "spaghetti" not in signed_in.get("/shopping").text


def test_marking_a_staple_drops_its_row_until_it_is_cleared(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Staple Shop", "https://example.com/staple-shop")
    assert "spaghetti" in signed_in.get("/shopping").text

    marked = signed_in.post("/settings/staples", data={"name": "spaghetti"})
    assert marked.status_code == 303
    assert "spaghetti" not in signed_in.get("/shopping").text

    spaghetti = ing(seeded_session, "spaghetti")
    cleared = signed_in.post(f"/settings/staples/{spaghetti.id}/clear")
    assert cleared.status_code == 303
    assert "spaghetti" in signed_in.get("/shopping").text


def test_correcting_a_recipe_match_puts_the_ingredient_on_the_next_shop_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Gochujang Dish",
            ingredients=["2 Tbsp gochujang"],
            servings=2,
            source_url="https://example.com/gochujang-shop",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    line = recipe.ingredients[0]
    assert line.ingredient_id is None
    planned = signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": date.today().isoformat()},
    )
    assert planned.status_code == 303
    assert "spaghetti" not in signed_in.get("/shopping").text

    corrected = signed_in.post(
        f"/recipes/{recipe.id}/match",
        data={"raw_text": line.raw_text, "name": "spaghetti"},
    )
    assert corrected.status_code == 303
    assert "spaghetti" in signed_in.get("/shopping").text


def test_an_empty_shopping_page_has_nothing_to_check_first(signed_in: TestClient) -> None:
    assert "Check first" not in signed_in.get("/shopping").text


def test_shopping_add_keeps_a_known_package_and_asks_for_an_unknown_one(
    signed_in: TestClient, seeded_session: Session
) -> None:
    added = signed_in.post(
        "/shopping/add", data={"name": "spinach", "amount": "1", "unit": "bag"}
    )
    assert added.status_code == 303
    page = signed_in.get("/shopping").text
    assert "1 × 5 oz" in page
    assert "spinach" in page

    asked = signed_in.post(
        "/shopping/add", data={"name": "gochujang", "amount": "1", "unit": "jar"}
    )
    assert asked.status_code == 400
    assert "How much is one jar?" in asked.text
    assert 'value="gochujang"' in asked.text
    seeded_session.expire_all()
    assert (
        seeded_session.scalar(
            select(ShoppingListItem).where(ShoppingListItem.label == "gochujang")
        )
        is None
    )
    assert (
        seeded_session.scalar(
            select(CanonicalIngredient).where(CanonicalIngredient.name == "gochujang")
        )
        is None
    )

    saved = signed_in.post(
        "/shopping/add",
        data={
            "name": "gochujang",
            "amount": "1",
            "unit": "jar",
            "package_qty": "454",
            "package_unit": "g",
        },
    )
    assert saved.status_code == 303
    again = signed_in.get("/shopping").text
    assert "gochujang" in again
    assert "1 × 1 lb" in again
    seeded_session.expire_all()
    created = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "gochujang")
    )
    assert created is not None
    assert created.package_qty == pytest.approx(454)
    assert created.package_unit == "g"
    assert created.base_unit == "g"


def test_shopping_rows_lead_with_the_name_and_ticked_rows_sit_in_the_basket(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Row Layout",
            ingredients=["1 pound spaghetti"],
            servings=1,
            source_url="https://example.com/row-layout",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.add(
        MealPlanEntry(
            user_id=web_user.id,
            plan_date=date.today(),
            slot=MealSlot.DINNER,
            recipe_id=recipe.id,
            servings=1,
        )
    )
    record_event(
        seeded_session,
        web_user.id,
        ing(seeded_session, "spaghetti"),
        reason=EventReason.MANUAL,
        level=0,
    )
    seeded_session.commit()
    signed_in.get("/shopping")
    assert signed_in.post("/shopping/add", data={"name": "paper towels"}).status_code == 303

    before = signed_in.get("/shopping").text
    assert row_leads(before) == ["paper towels", "spaghetti"]
    assert to_get(before) == "2"
    assert "for Row Layout" in before
    assert "for added by you" not in before
    assert "needs " not in outside_sheets(before)
    assert "shop-skip" not in before
    assert ">Have it<" in before
    assert ">Edit amount<" in before
    assert ">Remove<" in before
    assert "to buy" not in before
    assert basket_html(before) is None
    assert '<span>Other</span><span class="group-side"><span class="count">1</span>' in before
    assert '<span>Pasta</span><span class="group-side"><span class="count">1</span>' in before

    item_id = shop_item_id(before, "spaghetti")
    assert signed_in.post(
        f"/shopping/item/{item_id}/check", data={"checked": "1"}
    ).status_code == 303
    after = signed_in.get("/shopping").text
    basket = basket_html(after)
    assert basket is not None
    assert " open" in basket.split(">", 1)[0]
    assert row_leads(after) == ["paper towels", "spaghetti"]
    assert to_get(after) == "1"
    assert ">spaghetti<" in basket
    assert "paper towels" not in basket
    assert f'action="/shopping/item/{item_id}/check"' in basket
    assert 'name="checked" value="0"' in basket
    assert '<span>Pasta</span>' not in after
    assert 'hx-select="#shop-list"' in after
    assert 'id="shop-list"' in after

    seeded_session.expire_all()
    towels = seeded_session.scalar(
        select(ShoppingListItem).where(ShoppingListItem.label == "paper towels")
    )
    assert towels is not None
    towels.is_stocked = True
    seeded_session.commit()
    stocked = signed_in.get("/shopping").text
    assert to_get(stocked) == "0"
    assert row_leads(stocked) == ["paper towels", "spaghetti"]
    stocked_basket = basket_html(stocked)
    assert stocked_basket is not None
    assert "paper towels" not in stocked_basket


def test_have_it_stocks_one_package_and_a_later_one_offers_always_have(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_sauce(seeded_session, web_user)
    sauce = ing(seeded_session, "worcestershire sauce")
    page = signed_in.get("/shopping")
    item_id = shop_item_id(page.text, "worcestershire sauce")
    seeded_session.expire_all()
    row = seeded_session.get(ShoppingListItem, item_id)
    assert row is not None
    assert row.needed_qty == pytest.approx(9)

    sheet = re.search(rf'id="shop-item-{item_id}".*?</dialog>', page.text, re.S)
    assert sheet is not None
    assert "needs " in sheet.group(0)
    assert ">Have it<" in sheet.group(0)

    first = signed_in.post(f"/shopping/item/{item_id}/have")
    assert first.status_code == 303
    marked = signed_in.get(first.headers["location"])
    assert "Marked worcestershire sauce as on hand" in marked.text
    assert "Always have" not in marked.text
    assert f"/shopping/item/{item_id}/check" not in marked.text
    assert row_leads(marked.text) == []

    seeded_session.expire_all()
    held = seeded_session.scalar(
        select(PantryItem).where(
            PantryItem.user_id == web_user.id,
            PantryItem.ingredient_id == sauce.id,
        )
    )
    assert held is not None
    assert held.quantity == pytest.approx(296)
    events = seeded_session.scalars(
        select(InventoryEvent).where(
            InventoryEvent.user_id == web_user.id,
            InventoryEvent.ingredient_id == sauce.id,
        )
    ).all()
    have_it = [event for event in events if event.note == "have it"]
    assert len(have_it) == 1
    assert have_it[0].reason == EventReason.MANUAL
    assert have_it[0].resulting_quantity == pytest.approx(296)

    have_it[0].occurred_at = datetime.now(UTC) - timedelta(days=1)
    record_event(
        seeded_session,
        web_user.id,
        sauce,
        reason=EventReason.WASTE,
        delta=-held.quantity,
        note="used up",
    )
    seeded_session.commit()
    assert signed_in.post("/shopping/generate").status_code == 303
    again = signed_in.get("/shopping")
    new_id = shop_item_id(again.text, "worcestershire sauce")
    second = signed_in.post(f"/shopping/item/{new_id}/have")
    assert second.status_code == 303
    offer = signed_in.get(second.headers["location"])
    assert "Marked worcestershire sauce as on hand" in offer.text
    assert "Always have worcestershire sauce" in offer.text
    action = re.search(r'action="(/shopping/ingredient/\d+/always)"', offer.text)
    assert action is not None

    assert signed_in.post(action.group(1)).status_code == 303
    seeded_session.expire_all()
    assert seeded_session.get(CanonicalIngredient, sauce.id).is_staple is True


def test_have_it_undo_restores_the_line_and_the_pantry_level(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_sauce(seeded_session, web_user)
    sauce = ing(seeded_session, "worcestershire sauce")
    page = signed_in.get("/shopping")
    item_id = shop_item_id(page.text, "worcestershire sauce")
    seeded_session.expire_all()
    before = pantry_level(seeded_session, web_user.id, sauce.id)

    posted = signed_in.post(f"/shopping/item/{item_id}/have")
    assert posted.status_code == 303
    marked = signed_in.get(posted.headers["location"])
    assert "Marked worcestershire sauce as on hand" in marked.text
    action, fields = undo_form(marked.text)
    assert action.startswith("/pantry/undo/")
    assert fields["next"] == "/shopping"
    assert row_leads(marked.text) == []
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, sauce.id) > before

    undone = signed_in.post(action, data=fields)
    assert undone.status_code == 303
    assert undone.headers["location"] == "/shopping"
    restored = signed_in.get(undone.headers["location"]).text
    assert "worcestershire sauce" in row_leads(restored)
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, sauce.id) == pytest.approx(before)
    event = seeded_session.get(InventoryEvent, int(action.rsplit("/", 1)[-1]))
    assert event is not None and event.voided_at is not None

    again = signed_in.post(action, data=fields)
    assert again.status_code == 303
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, sauce.id) == pytest.approx(before)
    assert "worcestershire sauce" in row_leads(signed_in.get("/shopping").text)


def test_remove_then_undo_restores_the_shopping_row(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Undo Shop", "https://example.com/undo-shop")
    page = signed_in.get("/shopping").text
    item_id = shop_item_id(page, "spaghetti")
    assert "shop-skip" not in page

    removed = signed_in.post(f"/shopping/item/{item_id}/skip")
    assert removed.status_code == 303
    gone = signed_in.get(removed.headers["location"])
    assert "Removed spaghetti" in gone.text
    assert f'action="/shopping/item/{item_id}/unskip"' in gone.text
    assert "spaghetti" not in row_leads(gone.text)

    assert signed_in.post(f"/shopping/item/{item_id}/unskip").status_code == 303
    back = signed_in.get("/shopping").text
    assert shop_item_id(back, "spaghetti") == item_id
    seeded_session.expire_all()
    restored = seeded_session.get(ShoppingListItem, item_id)
    assert restored is not None
    assert restored.is_skipped is False


def test_edited_shopping_amount_survives_a_rebuild(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Edit Amount", "https://example.com/edit-amount")
    page = signed_in.get("/shopping").text
    item_id = shop_item_id(page, "spaghetti")

    edited = signed_in.post(
        f"/shopping/item/{item_id}/amount",
        data={"amount": "3", "unit": "lb"},
    )
    assert edited.status_code == 303
    assert "Updated spaghetti" in signed_in.get(edited.headers["location"]).text

    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    assert item.purchase_qty == pytest.approx(3)
    assert item.purchase_unit == "lb"
    assert item.amount_edited is True

    assert signed_in.post("/shopping/generate").status_code == 303
    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    assert item.purchase_qty == pytest.approx(3)
    assert item.purchase_unit == "lb"
    assert item.amount_edited is True
    assert "3 lb" in signed_in.get("/shopping").text


def test_edit_amount_undo_restores_the_previous_amount(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Undo Amount", "https://example.com/undo-amount")
    page = signed_in.get("/shopping").text
    item_id = shop_item_id(page, "spaghetti")
    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    previous_qty = item.purchase_qty
    previous_unit = item.purchase_unit
    assert previous_qty is not None
    assert item.amount_edited is False

    edited = signed_in.post(
        f"/shopping/item/{item_id}/amount",
        data={"amount": "3", "unit": "lb"},
    )
    assert edited.status_code == 303
    shown = signed_in.get(edited.headers["location"])
    assert "Updated spaghetti" in shown.text
    action, fields = undo_form(shown.text)
    assert action == f"/shopping/item/{item_id}/amount/undo"
    assert fields["amount_edited"] == "0"
    assert float(fields["qty"]) == pytest.approx(previous_qty)
    assert fields["unit"] == (previous_unit or "")

    undone = signed_in.post(action, data=fields)
    assert undone.status_code == 303
    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    assert item.amount_edited is False
    assert item.purchase_qty == pytest.approx(previous_qty)
    assert item.purchase_unit == previous_unit

    again = signed_in.post(action, data=fields)
    assert again.status_code == 303
    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    assert item.amount_edited is False
    assert item.purchase_qty == pytest.approx(previous_qty)
    assert item.purchase_unit == previous_unit

    first = signed_in.post(
        f"/shopping/item/{item_id}/amount", data={"amount": "3", "unit": "lb"}
    )
    assert first.status_code == 303
    second = signed_in.post(
        f"/shopping/item/{item_id}/amount", data={"amount": "5", "unit": "kg"}
    )
    assert second.status_code == 303
    stacked = signed_in.get(second.headers["location"])
    undo_action, undo_fields = undo_form(stacked.text)
    assert undo_fields["amount_edited"] == "1"
    assert float(undo_fields["qty"]) == pytest.approx(3)
    assert undo_fields["unit"] == "lb"
    assert signed_in.post(undo_action, data=undo_fields).status_code == 303
    seeded_session.expire_all()
    item = seeded_session.get(ShoppingListItem, item_id)
    assert item is not None
    assert item.purchase_qty == pytest.approx(3)
    assert item.purchase_unit == "lb"
    assert item.amount_edited is True


def test_adding_an_item_answers_with_a_toast(signed_in: TestClient) -> None:
    added = signed_in.post("/shopping/add", data={"name": "onion"})
    assert added.status_code == 303
    page = signed_in.get(added.headers["location"]).text
    assert 'class="toast"' in page
    assert 'data-toast' in page
    assert "Added yellow onion to the list" in page


def test_stocking_more_than_three_lines_names_three_then_the_rest(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Four Things", "https://example.com/four-things")
    for name in ("onion", "spinach", "ground beef"):
        added = signed_in.post("/shopping/add", data={"name": name})
        assert added.status_code == 303
    page = signed_in.get("/shopping").text
    for label in ("spaghetti", "yellow onion", "spinach", "ground beef"):
        assert signed_in.post(
            f"/shopping/item/{shop_item_id(page, label)}/check", data={"checked": "1"}
        ).status_code == 303

    stocked = signed_in.post("/shopping/stock")
    assert stocked.status_code == 303
    names = parse_qs(urlparse(stocked.headers["location"]).query)["added"]
    assert len(names) == 4
    followed = signed_in.get(stocked.headers["location"]).text
    toast = re.search(
        r'<div class="toast" role="status" data-toast>\s*<span>(.*?)</span>', followed
    )
    assert toast is not None
    assert toast.group(1) == f"Added {', '.join(names[:3])} and 1 more to the pantry."
    assert "notice good" not in followed


def test_stock_undo_voids_both_purchases_and_leaves_rows_ticked(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Undo Stock", "https://example.com/undo-stock")
    assert signed_in.post("/shopping/add", data={"name": "onion"}).status_code == 303
    page = signed_in.get("/shopping").text
    pasta_id = shop_item_id(page, "spaghetti")
    onion_id = shop_item_id(page, "yellow onion")
    assert signed_in.post(
        f"/shopping/item/{pasta_id}/check", data={"checked": "1"}
    ).status_code == 303
    assert signed_in.post(
        f"/shopping/item/{onion_id}/check", data={"checked": "1"}
    ).status_code == 303
    pasta = ing(seeded_session, "spaghetti")
    onion = ing(seeded_session, "yellow onion")
    seeded_session.expire_all()
    before = {
        pasta.id: pantry_level(seeded_session, web_user.id, pasta.id),
        onion.id: pantry_level(seeded_session, web_user.id, onion.id),
    }

    stocked = signed_in.post("/shopping/stock")
    assert stocked.status_code == 303
    followed = signed_in.get(stocked.headers["location"])
    assert "to the pantry." in followed.text
    action, fields = undo_form(followed.text)
    assert action == "/shopping/stock/undo"
    event_ids = [int(part) for part in fields["stocked"].split(",")]
    assert len(event_ids) == 2
    seeded_session.expire_all()
    assert pantry_level(seeded_session, web_user.id, pasta.id) > before[pasta.id]
    assert pantry_level(seeded_session, web_user.id, onion.id) > before[onion.id]

    undone = signed_in.post(action, data=fields)
    assert undone.status_code == 303
    seeded_session.expire_all()
    events = seeded_session.scalars(
        select(InventoryEvent).where(InventoryEvent.id.in_(event_ids))
    ).all()
    assert len(events) == 2
    assert {event.reason for event in events} == {EventReason.PURCHASE}
    assert all(event.voided_at is not None for event in events)
    assert pantry_level(seeded_session, web_user.id, pasta.id) == pytest.approx(before[pasta.id])
    assert pantry_level(seeded_session, web_user.id, onion.id) == pytest.approx(before[onion.id])
    rows = [
        row
        for row in seeded_session.scalars(select(ShoppingListItem)).all()
        if row.label in {"spaghetti", "yellow onion"} and not row.is_skipped
    ]
    assert {row.label for row in rows} == {"spaghetti", "yellow onion"}
    assert all(row.is_checked and not row.is_stocked for row in rows)

    again = signed_in.post(action, data=fields)
    assert again.status_code == 303
    seeded_session.expire_all()
    events = seeded_session.scalars(
        select(InventoryEvent).where(InventoryEvent.id.in_(event_ids))
    ).all()
    assert all(event.voided_at is not None for event in events)
    rows = [
        row
        for row in seeded_session.scalars(select(ShoppingListItem)).all()
        if row.label in {"spaghetti", "yellow onion"} and not row.is_skipped
    ]
    assert all(row.is_checked and not row.is_stocked for row in rows)


def test_shopping_list_offers_a_copy(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(
            title="Shop Copy",
            ingredients=["1 pound spaghetti"],
            servings=2,
            source_url="https://example.com/shop-copy",
        ),
        source=RecipeSource.URL,
    )
    seeded_session.commit()
    signed_in.post(
        "/plan/add",
        data={"recipe_id": recipe.id, "servings": 2, "plan_date": date.today().isoformat()},
    )

    page = signed_in.get("/shopping").text
    assert "Copy list" in page
    assert 'id="shop-plain"' in page
    css = signed_in.get("/static/app.css").text
    assert "@media print" in css
    assert ".sticky-bar" in css.split("@media print", 1)[1].split("}", 1)[0]


def test_a_line_with_accented_capitals_can_be_named_from_the_list(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    recipe = save_imported_recipe(
        seeded_session,
        web_user.id,
        RawRecipe(title="Pancakes", ingredients=["1 cup BLÅBÄR ZZQ"], servings=2),
        source=RecipeSource.MANUAL,
    )
    seeded_session.commit()
    signed_in.post(
        "/plan/add", data={"recipe_id": recipe.id, "plan_date": date.today().isoformat()}
    )
    row = seeded_session.scalars(
        select(ShoppingListItem).where(ShoppingListItem.ingredient_id.is_(None))
    ).one()
    named = signed_in.post(f"/shopping/item/{row.id}/name", data={"name": "butter"})
    assert named.status_code == 303
    seeded_session.refresh(recipe.ingredients[0])
    assert recipe.ingredients[0].ingredient.name == "butter"


def _ticked(client: TestClient, session: Session, name: str, **amount: str) -> int:
    client.post("/shopping/add", data={"name": name, **amount})
    item_id = shop_item_id(client.get("/shopping").text, name)
    client.post(f"/shopping/item/{item_id}/check", data={"checked": "1"})
    session.expire_all()
    return item_id


def test_a_stocked_trip_leaves_the_basket_and_can_be_bought_again(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    _ticked(signed_in, seeded_session, "coffee")
    _ticked(signed_in, seeded_session, "olive oil")
    signed_in.post("/shopping/stock")

    assert basket_html(signed_in.get("/shopping").text) is None
    assert signed_in.post("/shopping/add", data={"name": "coffee"}).status_code == 303
    assert row_leads(signed_in.get("/shopping").text) == ["coffee"]


def test_undoing_a_trip_puts_hand_added_rows_back_in_the_basket(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    _ticked(signed_in, seeded_session, "sandwich bread")
    stocked = signed_in.post("/shopping/stock").headers["location"]
    action, fields = undo_form(signed_in.get(stocked).text)
    signed_in.post(action, data=fields)

    basket = basket_html(signed_in.get("/shopping").text)
    assert basket is not None
    assert "sandwich bread" in basket


def test_last_weeks_eggs_do_not_hide_this_weeks_minimum(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    _ticked(signed_in, seeded_session, "eggs", amount="12", unit="count")
    signed_in.post("/shopping/stock")
    item = get_or_create_item(seeded_session, web_user.id, eggs)
    item.restock_threshold = 6
    set_level(seeded_session, web_user.id, eggs, 2)
    seeded_session.commit()
    sync_shopping(seeded_session, web_user.id)
    seeded_session.commit()

    page = signed_in.get("/shopping").text
    assert row_leads(page) == ["eggs"]
    assert basket_html(page) is None


def test_a_tub_is_a_unit_the_list_accepts(signed_in: TestClient, seeded_session: Session) -> None:
    form = {"name": "greek yogurt", "amount": "1", "unit": "tub"}
    assert signed_in.post("/shopping/add", data=form).status_code == 303


@pytest.mark.parametrize("name", ["orange juice", "lemon juice", "dried apples"])
def test_a_typed_item_is_listed_as_itself(
    signed_in: TestClient, seeded_session: Session, name: str
) -> None:
    assert signed_in.post("/shopping/add", data={"name": name}).status_code == 303
    assert [row.label for row in seeded_session.scalars(select(ShoppingListItem))] == [name]
