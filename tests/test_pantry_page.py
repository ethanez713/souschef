"""Pantry page: the item sheet, section order, and adding another."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session
from tests.helpers import (
    check_form,
    checked_unit,
    ing,
    input_value,
    ledger,
    mark,
    pantry_add_sheet,
    pantry_row,
    plan_pasta,
    shop_add_sheet,
    shown_level,
    unit_values,
)

from souschef.core.inventory import get_or_create_item, pantry_view, physical_of, record_event
from souschef.core.matching import IngredientMatcher
from souschef.core.units import entry_label, entry_unit, format_entry_amount, to_base
from souschef.ingest.recipes.parsing import parse_and_match
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    PantryItem,
    StorageLocation,
    User,
)


def _form(page: str, action: str) -> str:
    marker = f'action="{action}"'
    start = page.index(marker)
    return page[start : page.index("</form>", start)]




def _headers(page: str) -> list[str]:
    return re.findall(r'<h2 class="group-head"><span>([^<]+)', page)


def _snapshot(session: Session, user_id: int) -> list[tuple]:
    session.expire_all()
    return [
        (
            view.ingredient.id,
            view.quantity,
            view.low,
            view.high,
            view.is_known,
            view.is_staple,
            str(view.item.location),
            view.item.restock_threshold,
        )
        for view in pantry_view(session, user_id, include_empty=True)
    ]


def _same_view(before: list[tuple], after: list[tuple]) -> None:
    assert len(after) == len(before)
    for left, right in zip(before, after, strict=True):
        assert right[0] == left[0]
        assert right[1] == pytest.approx(left[1], abs=1e-6)
        assert right[2] == pytest.approx(left[2], rel=1e-4, abs=1e-3)
        assert right[3] == pytest.approx(left[3], abs=1e-6)
        assert right[4:] == left[4:]


def test_threw_out_undo_leaves_the_pantry_view_unchanged(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    garlic = ing(seeded_session, "garlic")
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, garlic, reason=EventReason.PURCHASE, delta=4)
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=6)
    seeded_session.commit()
    before = _snapshot(seeded_session, web_user.id)

    posted = signed_in.post(f"/pantry/{garlic.id}/discard")
    assert posted.status_code == 303
    page = signed_in.get(posted.headers["location"]).text
    assert "Threw out garlic" in page
    event_id = int(posted.headers["location"].rsplit("changed=", 1)[1])
    assert f'action="/pantry/undo/{event_id}"' in page
    assert pantry_row(seeded_session, web_user, "garlic").quantity == 0

    undone = signed_in.post(f"/pantry/undo/{event_id}")
    assert undone.status_code == 303
    _same_view(before, _snapshot(seeded_session, web_user.id))


def test_keep_at_least_stores_base_units_and_clear_unsets_it(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    record_event(seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=4.5)
    seeded_session.commit()

    page = signed_in.get("/pantry").text
    floor = _form(page, f"/pantry/{chicken.id}/floor")
    assert input_value(floor, "unit") == "oz"
    assert input_value(floor, "quantity") == ""

    posted = signed_in.post(
        f"/pantry/{chicken.id}/floor", data={"quantity": "2", "unit": "oz"}
    )
    assert posted.status_code == 303
    kept = signed_in.get(posted.headers["location"]).text
    assert "Keep at least 2 oz chicken thigh" in kept
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.restock_threshold == pytest.approx(to_base(2, "oz", physical_of(chicken)))

    cleared = signed_in.post(f"/pantry/{chicken.id}/floor", data={"clear": "1"})
    assert cleared.status_code == 303
    cleared_page = signed_in.get(cleared.headers["location"]).text
    assert "Cleared the minimum for chicken thigh" in cleared_page
    assert pantry_row(seeded_session, web_user, "chicken thigh").restock_threshold is None


def test_a_cook_only_ingredient_is_not_listed(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    lemon = ing(seeded_session, "lemon")
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=6)
    record_event(seeded_session, web_user.id, lemon, reason=EventReason.COOK, delta=-1)
    seeded_session.commit()

    page = signed_in.get("/pantry").text
    assert "eggs" in page
    assert f'action="/pantry/{lemon.id}/check"' not in page
    assert 'class="list-row-title">lemon' not in page
    assert "<span>Out</span>" not in page


def test_garlic_added_fresh_lands_in_the_pantry(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    added = signed_in.post(
        "/pantry/add", data={"name": "garlic", "quantity": "3", "unit": "clove"}
    )
    assert added.status_code == 303
    assert pantry_row(seeded_session, web_user, "garlic").location == StorageLocation.PANTRY

    for name in ("yellow onion", "red onion", "shallot", "potato", "sweet potato"):
        record_event(
            seeded_session, web_user.id, ing(seeded_session, name),
            reason=EventReason.PURCHASE, delta=1,
        )
    for name in ("carrot", "scallion"):
        record_event(
            seeded_session, web_user.id, ing(seeded_session, name),
            reason=EventReason.PURCHASE, delta=1,
        )
    seeded_session.commit()

    for name in ("yellow onion", "red onion", "shallot", "potato", "sweet potato"):
        assert pantry_row(seeded_session, web_user, name).location == StorageLocation.PANTRY
    for name in ("carrot", "scallion"):
        assert pantry_row(seeded_session, web_user, name).location == StorageLocation.FRIDGE


@pytest.mark.parametrize(("juice", "fruit"), [("orange juice", "orange"), ("lemon juice", "lemon")])
def test_juice_typed_into_the_pantry_is_not_its_fruit(
    signed_in: TestClient, seeded_session: Session, web_user: User, juice: str, fruit: str
) -> None:
    added = signed_in.post("/pantry/add", data={"name": juice, "quantity": "1", "unit": "l"})
    assert added.status_code == 303
    assert pantry_row(seeded_session, web_user, juice).quantity == pytest.approx(1000)
    assert pantry_row(seeded_session, web_user, fruit) is None

    signed_in.post("/pantry/add", data={"name": juice, "quantity": "500", "unit": "ml"})
    assert pantry_row(seeded_session, web_user, juice).quantity == pytest.approx(1500)


@pytest.mark.parametrize(
    ("line", "food"), [("1/2 cup orange juice", "orange juice"), ("2 tbsp lemon juice", "lemon")]
)
def test_a_carton_of_juice_leaves_a_squeezed_lemon_a_lemon(
    signed_in: TestClient, seeded_session: Session, line: str, food: str
) -> None:
    for juice in ("orange juice", "lemon juice"):
        signed_in.post("/pantry/add", data={"name": juice, "quantity": "1", "unit": "l"})
    match = parse_and_match(line, IngredientMatcher(seeded_session)).match
    assert match is not None
    assert match.name == food


def test_an_existing_location_is_left_alone(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    potato = ing(seeded_session, "potato")
    get_or_create_item(seeded_session, web_user.id, potato, location=StorageLocation.FRIDGE)
    seeded_session.commit()

    added = signed_in.post(
        "/pantry/add", data={"name": "potato", "quantity": "2", "unit": "potato"}
    )
    assert added.status_code == 303
    row = pantry_row(seeded_session, web_user, "potato")
    assert row is not None
    assert row.location == StorageLocation.FRIDGE
    assert row.quantity == pytest.approx(2)


def test_section_order_stays_put_after_a_check(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    peas = ing(seeded_session, "frozen peas")
    beans = ing(seeded_session, "black beans")
    carrot = ing(seeded_session, "carrot")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=6)
    record_event(seeded_session, web_user.id, peas, reason=EventReason.PURCHASE, delta=200)
    record_event(seeded_session, web_user.id, beans, reason=EventReason.PURCHASE, delta=2)
    record_event(seeded_session, web_user.id, carrot, reason=EventReason.MANUAL, level=0)
    seeded_session.commit()

    order = ["Fridge", "Freezer", "Pantry", "Out"]
    page = signed_in.get("/pantry").text
    assert _headers(page) == order

    form = _form(page, f"/pantry/{eggs.id}/check")
    shown = input_value(form, "shown")
    posted = signed_in.post(
        f"/pantry/{eggs.id}/check",
        data={"quantity": shown, "shown": shown},
        headers={"HX-Request": "true"},
    )
    assert posted.status_code == 303
    fragment = signed_in.get(posted.headers["location"], headers={"HX-Request": "true"}).text
    assert _headers(fragment) == order
    assert "<html" not in fragment
    check = _form(fragment, f"/pantry/{eggs.id}/check")
    assert "/discard" not in check
    for item in (eggs, peas, beans, carrot):
        assert f'data-sheet="pantry-{item.id}"' in fragment
        assert f'id="pantry-{item.id}"' in fragment


def test_htmx_search_keeps_the_item_sheet(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    thigh = ing(seeded_session, "chicken thigh")
    record_event(seeded_session, web_user.id, thigh, reason=EventReason.PURCHASE, delta=200)
    seeded_session.commit()

    fragment = signed_in.get(
        "/pantry", params={"q": "chicken"}, headers={"HX-Request": "true"}
    ).text
    assert "<html" not in fragment
    assert f'data-sheet="pantry-{thigh.id}"' in fragment
    assert f'id="pantry-{thigh.id}"' in fragment
    assert 'name="q" value="chicken"' in fragment
    assert f'action="/pantry/{thigh.id}/discard"' in fragment


def test_add_another_toasts_each_purchase_and_keeps_the_sheet_open(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    def add_two() -> str:
        posted = signed_in.post(
            "/pantry/add",
            data={"name": "chicken thigh", "quantity": "2", "unit": "lb", "again": "1"},
        )
        assert posted.status_code == 303
        location = posted.headers["location"]
        assert location.index("again=1") < location.index("changed=")
        page = signed_in.get(location).text
        assert "Added 2 lb chicken thigh" in page
        dialog = re.search(r'<dialog class="([^"]*)" id="pantry-add"([^>]*)>', page)
        assert dialog is not None
        assert "sheet-stay" in dialog.group(1)
        assert " open" in dialog.group(2)
        assert "data-open" not in dialog.group(2)
        start = page.index("data-add-form")
        form = page[start : page.index("</form>", start)]
        assert input_value(form, "name") == ""
        assert input_value(form, "quantity") == "1"
        return page

    add_two()
    add_two()

    thigh = ing(seeded_session, "chicken thigh")
    seeded_session.expire_all()
    events = seeded_session.scalars(
        select(InventoryEvent).where(
            InventoryEvent.user_id == web_user.id,
            InventoryEvent.ingredient_id == thigh.id,
            InventoryEvent.reason == EventReason.PURCHASE,
        )
    ).all()
    assert len(events) == 2
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.quantity == pytest.approx(to_base(4, "lb", physical_of(thigh)))


def test_always_have_collapses_the_row_and_clears_the_floor(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    record_event(seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=200)
    get_or_create_item(seeded_session, web_user.id, chicken).restock_threshold = 100
    seeded_session.commit()

    posted = signed_in.post(f"/pantry/{chicken.id}/staple")
    assert posted.status_code == 303
    page = signed_in.get(posted.headers["location"]).text
    assert "Always have chicken thigh" in page
    assert 'class="list-row pantry-always" href="/settings"' in page
    assert "Always have (1)" in page
    assert f'action="/pantry/{chicken.id}/check"' not in page

    seeded_session.expire_all()
    assert ing(seeded_session, "chicken thigh").is_staple is True
    assert pantry_row(seeded_session, web_user, "chicken thigh").restock_threshold is None


def test_pantry_page_lists_stock(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    record_event(
        seeded_session, web_user.id, ing(seeded_session, "olive oil"),
        reason=EventReason.PURCHASE, delta=500,
    )
    seeded_session.commit()

    response = signed_in.get("/pantry")
    assert response.status_code == 200
    # A staple is one collapsed row, not an amount box.
    assert "Always have (1)" in response.text
    assert 'class="list-row-title">olive oil' not in response.text


def test_adding_to_pantry_through_the_form(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    response = signed_in.post(
        "/pantry/add", data={"name": "olive oil", "quantity": "750", "unit": "ml"}
    )
    assert response.status_code == 303
    assert pantry_row(seeded_session, web_user, "olive oil") is not None
    page = signed_in.get("/pantry").text
    assert "Always have (1)" in page
    assert 'class="list-row-title">olive oil' not in page


def test_unknown_ingredient_is_added_verbatim(
    signed_in: TestClient, seeded_session: Session
) -> None:
    """An off-catalog name is taken literally, not rejected or coerced.

    The user is stating what they have; the catalog does not get a veto.
    """
    response = signed_in.post(
        "/pantry/add", data={"name": "xyzzy fnord", "quantity": "1", "unit": ""}
    )
    assert response.status_code == 303
    assert "xyzzy fnord" in signed_in.get("/pantry").text
    created = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "xyzzy fnord")
    )
    assert created is not None


def test_add_does_not_coerce_to_a_fuzzy_near_match(
    signed_in: TestClient, seeded_session: Session
) -> None:
    """Typing "vinegar" must not silently become the catalog's "white vinegar"."""
    signed_in.post("/pantry/add", data={"name": "vinegar", "quantity": "1", "unit": ""})
    assert (
        seeded_session.scalar(
            select(CanonicalIngredient).where(CanonicalIngredient.name == "vinegar")
        )
        is not None
    )


def test_pantry_search_tolerates_a_typo(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    record_event(
        seeded_session, web_user.id, ing(seeded_session, "olive oil"),
        reason=EventReason.PURCHASE, delta=500,
    )
    seeded_session.commit()

    page = signed_in.get("/pantry", params={"q": "oliev"}).text
    assert "Always have (1)" in page
    assert "Nothing in the pantry matches" not in page


def test_pantry_htmx_request_returns_only_the_list(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    """A live-search keystroke swaps in the list, not the whole page chrome."""
    record_event(
        seeded_session, web_user.id, ing(seeded_session, "olive oil"),
        reason=EventReason.PURCHASE, delta=500,
    )
    seeded_session.commit()

    response = signed_in.get(
        "/pantry", params={"q": "olive"}, headers={"HX-Request": "true"}
    )
    assert "Always have (1)" in response.text
    assert "<html" not in response.text


def test_editing_a_level_keeps_the_active_search(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    oil = ing(seeded_session, "olive oil")
    record_event(seeded_session, web_user.id, oil, reason=EventReason.PURCHASE, delta=500)
    seeded_session.commit()

    response = signed_in.post(
        f"/pantry/{oil.id}/check", data={"quantity": "1", "shown": "1", "q": "olive"}
    )
    assert response.headers["location"].startswith("/pantry?q=olive&changed=")


def test_pantry_shows_a_staple_as_assumed_stocked(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    oil = ing(seeded_session, "olive oil")
    record_event(seeded_session, web_user.id, oil, reason=EventReason.PURCHASE, delta=500)
    seeded_session.commit()

    page = signed_in.get("/pantry")
    assert "Always have" in page.text
    assert f"/pantry/{oil.id}/check" not in page.text


def test_a_bunch_of_cilantro_uses_the_catalog_package(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    response = signed_in.post(
        "/pantry/add", data={"name": "cilantro", "quantity": "1", "unit": "bunch"}
    )
    assert response.status_code == 303
    row = pantry_row(seeded_session, web_user, "fresh cilantro")
    assert row is not None
    assert row.quantity == pytest.approx(30)
    cilantro = ing(seeded_session, "fresh cilantro")
    page = signed_in.get("/pantry").text
    amount, unit = shown_level(page, cilantro.id)
    assert amount == format_entry_amount(row.quantity, cilantro, "us")
    assert unit == entry_label(cilantro, "us", row.quantity)
    assert "bunch" not in check_form(page, cilantro.id)


def test_a_bag_of_spinach_is_not_stored_as_a_sack_of_cement(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    response = signed_in.post(
        "/pantry/add", data={"name": "spinach", "quantity": "1", "unit": "bag"}
    )
    assert response.status_code == 303
    row = pantry_row(seeded_session, web_user, "spinach")
    assert row is not None
    assert row.quantity == pytest.approx(142)
    assert row.quantity < 1000


def test_pantry_add_parses_packages_and_kitchen_units(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    for name, quantity, unit in (
        ("spinach", "1", "bag"),
        ("chicken thighs", "2", "lb"),
        ("milk", "1", "gal"),
    ):
        response = signed_in.post(
            "/pantry/add", data={"name": name, "quantity": quantity, "unit": unit}
        )
        assert response.status_code == 303, name

    page = signed_in.get("/pantry").text
    assert "spinach" in page
    assert "chicken thigh" in page
    assert "whole milk" in page
    assert "1 bag" not in page
    spinach = ing(seeded_session, "spinach")
    chicken = ing(seeded_session, "chicken thigh")
    milk = ing(seeded_session, "whole milk")
    spinach_row = pantry_row(seeded_session, web_user, "spinach")
    chicken_row = pantry_row(seeded_session, web_user, "chicken thigh")
    milk_row = pantry_row(seeded_session, web_user, "whole milk")
    assert spinach_row is not None and chicken_row is not None and milk_row is not None
    assert spinach_row.quantity == pytest.approx(142)
    assert chicken_row.quantity == pytest.approx(907.185, rel=0.01)
    assert milk_row.quantity == pytest.approx(3785.41, rel=0.01)
    for item, row in ((spinach, spinach_row), (chicken, chicken_row), (milk, milk_row)):
        amount, unit = shown_level(page, item.id)
        assert amount == format_entry_amount(row.quantity, item, "us")
        assert unit == entry_label(item, "us", row.quantity)


def test_an_unknown_package_asks_then_stores_the_size(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    asked = signed_in.post(
        "/pantry/add", data={"name": "gochujang", "quantity": "1", "unit": "jar"}
    )
    assert asked.status_code == 400
    assert "How much is one jar?" in asked.text
    assert 'value="gochujang"' in asked.text
    assert 'value="1"' in asked.text
    assert 'value="jar"' in asked.text
    seeded_session.expire_all()
    assert (
        seeded_session.scalar(
            select(CanonicalIngredient).where(CanonicalIngredient.name == "gochujang")
        )
        is None
    )

    saved = signed_in.post(
        "/pantry/add",
        data={
            "name": "gochujang",
            "quantity": "1",
            "unit": "jar",
            "package_qty": "454",
            "package_unit": "g",
        },
    )
    assert saved.status_code == 303
    page = signed_in.get("/pantry").text
    assert "gochujang" in page
    assert "1 jar" not in page

    seeded_session.expire_all()
    created = seeded_session.scalar(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "gochujang")
    )
    assert created is not None
    amount, unit = shown_level(page, created.id)
    assert amount == format_entry_amount(454, created, "us")
    assert unit == entry_label(created, "us", 454)
    assert created.package_qty == pytest.approx(454)
    assert created.package_unit == "g"
    assert created.base_unit == "g"
    assert pantry_row(seeded_session, web_user, "gochujang").quantity == pytest.approx(454)


def test_a_catalog_row_without_a_package_asks_before_storing(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    spinach = ing(seeded_session, "spinach")
    spinach.package_qty = None
    spinach.package_unit = None
    seeded_session.commit()

    response = signed_in.post(
        "/pantry/add", data={"name": "spinach", "quantity": "2", "unit": "bag"}
    )
    assert response.status_code == 400
    assert "How much is one bag?" in response.text
    assert 'value="spinach"' in response.text
    assert 'value="2"' in response.text
    assert pantry_row(seeded_session, web_user, "spinach") is None


def test_an_unknown_pantry_unit_names_the_accepted_ones(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    response = signed_in.post(
        "/pantry/add", data={"name": "spinach", "quantity": "1", "unit": "furlong"}
    )
    assert response.status_code == 400
    assert "furlong" in response.text
    assert "fl oz" in response.text
    assert "carton" in response.text
    assert pantry_row(seeded_session, web_user, "spinach") is None


def test_add_sheet_preselects_can_for_canned_tomatoes_and_clove_for_garlic(
    signed_in: TestClient, seeded_session: Session
) -> None:
    pantry = signed_in.get("/pantry").text
    assert 'data-picker-submit="name"' in pantry
    assert 'hx-get="/pick/ingredient"' in pantry
    assert re.search(r'name="quantity"[^>]*value="1"', pantry)
    shop = signed_in.get("/shopping").text
    assert 'hx-get="/pick/ingredient"' in shop
    assert re.search(r'name="amount"[^>]*value="1"', shop)

    tomatoes = pantry_add_sheet(signed_in, "canned tomatoes")
    assert checked_unit(tomatoes) == "can"
    garlic = pantry_add_sheet(signed_in, "garlic")
    assert checked_unit(garlic) == "clove"
    assert "1 head = 12 cloves" in garlic

    assert checked_unit(shop_add_sheet(signed_in, "canned tomatoes")) == "can"
    assert checked_unit(shop_add_sheet(signed_in, "garlic")) == "clove"

    # A known package size with no container word still leads with the package.
    spinach = pantry_add_sheet(signed_in, "spinach")
    assert unit_values(spinach) == ["pack", "g", "oz", "lb"]
    assert checked_unit(spinach) == "pack"
    assert "1 pack = 5 oz" in spinach

    beans = ing(seeded_session, "black beans")
    beans.package_noun = "tin"
    seeded_session.commit()
    tinned = pantry_add_sheet(signed_in, "black beans")
    assert checked_unit(tinned) == "tin"
    assert "can" in unit_values(tinned)


def test_two_cans_store_twice_the_package_in_base_units(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    tomatoes = ing(seeded_session, "canned diced tomatoes")
    response = signed_in.post(
        "/pantry/add",
        data={"name": "canned tomatoes", "quantity": "2", "unit": "can"},
    )
    assert response.status_code == 303
    row = pantry_row(seeded_session, web_user, "canned diced tomatoes")
    assert row is not None
    expected = to_base(
        2 * tomatoes.package_qty, tomatoes.package_unit, physical_of(tomatoes)
    )
    assert row.quantity == pytest.approx(expected)

    spinach = ing(seeded_session, "spinach")
    packs = signed_in.post(
        "/pantry/add", data={"name": "spinach", "quantity": "2", "unit": "pack"}
    )
    assert packs.status_code == 303
    leaves = pantry_row(seeded_session, web_user, "spinach")
    assert leaves is not None
    assert leaves.quantity == pytest.approx(
        to_base(2 * spinach.package_qty, spinach.package_unit, physical_of(spinach))
    )

    cloves = signed_in.post(
        "/pantry/add", data={"name": "garlic", "quantity": "2", "unit": "clove"}
    )
    assert cloves.status_code == 303
    garlic = pantry_row(seeded_session, web_user, "garlic")
    assert garlic is not None
    assert garlic.quantity == pytest.approx(2)


def test_change_saves_a_new_package_size(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    saved = signed_in.post(
        "/pantry/add",
        data={
            "name": "spinach",
            "quantity": "1",
            "unit": "bag",
            "package_qty": "10",
            "package_unit": "oz",
        },
    )
    assert saved.status_code == 303
    seeded_session.expire_all()
    updated = ing(seeded_session, "spinach")
    assert updated.package_qty == pytest.approx(10)
    assert updated.package_unit == "oz"
    row = pantry_row(seeded_session, web_user, "spinach")
    assert row is not None
    assert row.quantity == pytest.approx(to_base(10, "oz", physical_of(updated)))

    shop = signed_in.post(
        "/shopping/add",
        data={
            "name": "spinach",
            "amount": "1",
            "unit": "bag",
            "package_qty": "8",
            "package_unit": "oz",
        },
    )
    assert shop.status_code == 303
    seeded_session.expire_all()
    changed = ing(seeded_session, "spinach")
    assert changed.package_qty == pytest.approx(8)
    assert changed.package_unit == "oz"


def test_a_negative_pantry_amount_is_refused(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    response = signed_in.post(
        "/pantry/add", data={"name": "pasta", "quantity": "-1", "unit": "lb"}
    )
    assert response.status_code == 400
    assert "more than zero" in response.text
    seeded_session.expire_all()
    assert (
        seeded_session.scalar(
            select(CanonicalIngredient).where(CanonicalIngredient.name == "pasta")
        )
        is None
    )

    eggs = ing(seeded_session, "eggs")
    corrected = signed_in.post(
        f"/pantry/{eggs.id}/check", data={"quantity": "-3", "shown": "0"}
    )
    assert corrected.status_code == 400
    assert "zero or more" in corrected.text
    assert pantry_row(seeded_session, web_user, "eggs") is None


def test_a_finished_item_is_shown_as_out_rather_than_in_stock(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(
        seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=4
    )
    seeded_session.commit()
    posted = signed_in.post(
        f"/pantry/{eggs.id}/check", data={"quantity": "0", "shown": "4"}
    )
    assert posted.status_code == 303

    page = signed_in.get("/pantry").text
    assert '<span>Out</span>' in page
    form = check_form(page, eggs.id)
    assert input_value(form, "quantity") == "0"
    assert input_value(form, "shown") == "0"
    assert page.index("<span>Out</span>") < page.index(f'action="/pantry/{eggs.id}/check"')
    assert "High confidence" not in page
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 0


def test_one_audit_save_records_every_answer(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    oil = ing(seeded_session, "olive oil")
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, oil, reason=EventReason.PURCHASE, delta=100)
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=2)
    seeded_session.commit()

    oil_set = signed_in.post(
        f"/pantry/{oil.id}/check", data={"quantity": "8", "shown": "0"}
    )
    eggs_set = signed_in.post(
        f"/pantry/{eggs.id}/check", data={"quantity": "5", "shown": "0"}
    )
    assert oil_set.status_code == eggs_set.status_code == 303
    # 8 is cups for a US user; eggs stay a count. The ledger stores milliliters.
    oil_ml = to_base(8, entry_unit(oil, "us"), physical_of(oil))
    assert pantry_row(seeded_session, web_user, "olive oil").quantity == pytest.approx(oil_ml)
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 5


def test_pantry_search_does_not_offer_an_unrelated_hit(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    record_event(
        seeded_session, web_user.id, ing(seeded_session, "lemon"),
        reason=EventReason.PURCHASE, delta=1,
    )
    record_event(
        seeded_session, web_user.id, ing(seeded_session, "dried lentils"),
        reason=EventReason.PURCHASE, delta=200,
    )
    seeded_session.commit()

    page = signed_in.get("/pantry", params={"q": "lentil"}).text
    assert "dried lentils" in page
    assert "lemon" not in page.casefold()


def test_an_unchanged_check_records_one_confirm(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    garlic = ing(seeded_session, "garlic")
    record_event(seeded_session, web_user.id, garlic, reason=EventReason.PURCHASE, delta=3)
    seeded_session.commit()

    page = signed_in.get("/pantry").text
    form = check_form(page, garlic.id)
    shown = input_value(form, "shown")
    assert shown == input_value(form, "quantity")
    assert 'inputmode="decimal"' in form
    assert "/discard" not in form
    assert "edit-toggle" not in page

    posted = signed_in.post(
        f"/pantry/{garlic.id}/check",
        data={"quantity": shown, "shown": shown},
        headers={"HX-Request": "true"},
    )
    assert posted.status_code == 303
    assert posted.headers["location"].startswith("/pantry?changed=")
    fragment = signed_in.get(posted.headers["location"], headers={"HX-Request": "true"})
    assert "<html" not in fragment.text
    assert "Confirmed garlic" in fragment.text
    assert ">Undo<" in fragment.text

    events = ledger(seeded_session, web_user, garlic)
    assert [event.reason for event in events].count(EventReason.CONFIRM) == 1
    assert EventReason.MANUAL not in [event.reason for event in events]
    assert pantry_row(seeded_session, web_user, "garlic").quantity == 3


def test_an_edited_check_records_one_manual_at_that_level(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    garlic = ing(seeded_session, "garlic")
    record_event(seeded_session, web_user.id, garlic, reason=EventReason.PURCHASE, delta=3)
    seeded_session.commit()

    posted = signed_in.post(
        f"/pantry/{garlic.id}/check", data={"quantity": "5", "shown": "3"}
    )
    assert posted.status_code == 303
    page = signed_in.get(posted.headers["location"]).text
    assert "Set garlic to 5 cloves" in page

    events = ledger(seeded_session, web_user, garlic)
    manuals = [event for event in events if event.reason == EventReason.MANUAL]
    assert len(manuals) == 1
    assert manuals[0].resulting_quantity == 5
    assert EventReason.CONFIRM not in [event.reason for event in events]
    assert pantry_row(seeded_session, web_user, "garlic").quantity == 5


def test_setting_zero_moves_the_row_to_out(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    garlic = ing(seeded_session, "garlic")
    record_event(seeded_session, web_user.id, garlic, reason=EventReason.PURCHASE, delta=3)
    seeded_session.commit()

    posted = signed_in.post(
        f"/pantry/{garlic.id}/check", data={"quantity": "0", "shown": "3"}
    )
    assert posted.status_code == 303
    page = signed_in.get("/pantry").text
    assert '<span>Out</span>' in page
    assert page.index("<span>Out</span>") < page.index(f'action="/pantry/{garlic.id}/check"')
    form = check_form(page, garlic.id)
    assert input_value(form, "quantity") == "0"
    events = ledger(seeded_session, web_user, garlic)
    assert EventReason.WASTE not in [event.reason for event in events]
    assert pantry_row(seeded_session, web_user, "garlic").quantity == 0


def test_undo_voids_the_edit_restores_the_level_and_rebuilds_the_list(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    plan_pasta(seeded_session, web_user, "Undo Shop", "https://example.com/undo-shop")
    assert "spaghetti" in signed_in.get("/shopping").text

    spaghetti = ing(seeded_session, "spaghetti")
    posted = signed_in.post(
        f"/pantry/{spaghetti.id}/check", data={"quantity": "2", "shown": "0"}
    )
    assert "spaghetti" not in signed_in.get("/shopping").text
    event_id = int(posted.headers["location"].rsplit("changed=", 1)[1])
    stored = pantry_row(seeded_session, web_user, "spaghetti")
    assert stored.quantity == pytest.approx(
        to_base(2, entry_unit(spaghetti, "us"), physical_of(spaghetti))
    )

    undone = signed_in.post(f"/pantry/undo/{event_id}", data={"q": ""})
    assert undone.status_code == 303
    seeded_session.expire_all()
    assert stored.quantity == 0
    event = seeded_session.get(InventoryEvent, event_id)
    assert event is not None and event.voided_at is not None
    assert "spaghetti" in signed_in.get("/shopping").text
    stale = signed_in.get("/pantry", params={"changed": event_id})
    assert 'class="toast"' not in stale.text


def test_adding_answers_with_an_undoable_toast(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    added = signed_in.post(
        "/pantry/add", data={"name": "black beans", "quantity": "1", "unit": "can"}
    )
    assert added.status_code == 303
    assert "changed=" in added.headers["location"]
    page = signed_in.get(added.headers["location"]).text
    assert "Added 1 can black beans" in page
    event_id = int(added.headers["location"].rsplit("changed=", 1)[1])
    assert pantry_row(seeded_session, web_user, "black beans").quantity == 1

    undone = signed_in.post(f"/pantry/undo/{event_id}")
    assert undone.status_code == 303
    seeded_session.expire_all()
    assert pantry_row(seeded_session, web_user, "black beans").quantity == 0


def test_an_undo_of_someone_elses_event_changes_nothing(
    signed_in: TestClient, seeded_session: Session
) -> None:
    other = User(username="someone-else", display_name="x")
    seeded_session.add(other)
    seeded_session.flush()
    eggs = ing(seeded_session, "eggs")
    bought = record_event(seeded_session, other.id, eggs, reason=EventReason.PURCHASE, delta=12)
    seeded_session.commit()

    signed_in.post(f"/pantry/undo/{bought.id}", data={})
    seeded_session.expire_all()
    theirs = seeded_session.scalar(
        select(PantryItem).where(
            PantryItem.user_id == other.id, PantryItem.ingredient_id == eggs.id
        )
    )
    assert theirs.quantity == 12
    notice = signed_in.get("/pantry", params={"changed": bought.id})
    assert 'class="toast"' not in notice.text
    assert "Threw out" not in notice.text


def test_pantry_unit_column_is_as_wide_as_the_longest_unit_on_the_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    for name in ("spinach", "lemon"):
        record_event(
            seeded_session, web_user.id, ing(seeded_session, name),
            reason=EventReason.PURCHASE, delta=2,
        )
    seeded_session.commit()

    page = signed_in.get("/pantry").text
    widths = {int(w) for w in re.findall(r"--unit-chars: (\d+)", page)}
    labels = re.findall(r'class="qty-unit"[^>]*>([^<]*)<', page)
    assert len(widths) == 1
    assert widths.pop() == min(max(len(label) for label in labels), 7)


def test_uncertain_levels_get_a_confidence_bubble_and_home_says_check(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    """A level under 0.6, or stock that is probably gone, gets a bubble — never those words."""
    spinach = ing(seeded_session, "spinach")
    lemon = ing(seeded_session, "lemon")
    chicken = ing(seeded_session, "chicken breast")
    record_event(
        seeded_session, web_user.id, spinach,
        reason=EventReason.MANUAL, level=130, uncertainty=70,
    )
    soon = date.today() + timedelta(days=2)
    record_event(
        seeded_session, web_user.id, lemon,
        reason=EventReason.PURCHASE, delta=1, expires_on=soon,
    )
    record_event(
        seeded_session, web_user.id, chicken,
        reason=EventReason.PURCHASE, delta=500,
        expires_on=date.today() - timedelta(days=1),
    )
    seeded_session.commit()

    page = signed_in.get("/pantry").text
    assert "probably gone" not in page.casefold()
    for item in (spinach, lemon, chicken):
        assert not input_value(check_form(page, item.id), "quantity").endswith("?")
    assert mark(page, "spinach") is not None
    assert mark(page, "lemon") is None
    assert mark(page, "chicken breast") == "low"
    sub_lines = "".join(re.findall(r'class="list-row-sub">(.*?)</span>', page))
    assert 'class="conf' not in sub_lines
    assert "use soon" in page
    assert f"expires {soon.strftime('%-d %b')}" in page

    home = signed_in.get("/").text
    assert "<span>Check</span>" not in home
    assert "Least certain" not in home
    assert 'action="/pantry/' not in home


def test_a_changed_ounce_check_stores_base_grams(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    record_event(seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=4.5)
    seeded_session.commit()

    form = check_form(signed_in.get("/pantry").text, chicken.id)
    assert input_value(form, "quantity") == "0.25"
    assert input_value(form, "unit") == "oz"

    posted = signed_in.post(
        f"/pantry/{chicken.id}/check",
        data={"quantity": "2", "shown": "0.25", "unit": "oz"},
    )
    assert posted.status_code == 303
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.quantity == pytest.approx(to_base(2, "oz", physical_of(chicken)))


def test_a_tampered_pantry_unit_falls_back_to_the_amount_free_unit(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    posted = signed_in.post(
        f"/pantry/{chicken.id}/check",
        data={"quantity": "1", "shown": "0", "unit": "kg"},
    )
    assert posted.status_code == 303
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.quantity == pytest.approx(
        to_base(1, entry_unit(chicken, "us"), physical_of(chicken))
    )


def test_pantry_set_level_stores_base_grams_from_the_entry_unit(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    response = signed_in.post(
        f"/pantry/{chicken.id}/check", data={"quantity": "2", "shown": "0"}
    )
    assert response.status_code == 303
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.quantity == pytest.approx(
        to_base(2, entry_unit(chicken, "us"), physical_of(chicken))
    )

    web_user.unit_system = "metric"
    seeded_session.commit()
    response = signed_in.post(
        f"/pantry/{chicken.id}/check", data={"quantity": "250", "shown": "0"}
    )
    assert response.status_code == 303
    stored = pantry_row(seeded_session, web_user, "chicken thigh")
    assert stored is not None
    assert stored.quantity == pytest.approx(250)


def test_one_tick_saves_every_amount_typed_and_one_undo_takes_them_all_back(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    foods = [ing(seeded_session, name) for name in ("spaghetti", "white rice", "yellow onion")]
    for food in foods:
        record_event(seeded_session, web_user.id, food, reason=EventReason.PURCHASE, delta=1000)
    seeded_session.commit()
    pasta, rice, onion = foods
    before = {v.ingredient.id: v.quantity for v in pantry_view(seeded_session, web_user.id)}

    saved = signed_in.post(
        f"/pantry/{pasta.id}/check",
        data={"quantity": "0", "shown": "9", "also": [f"{rice.id}|0|g", f"{onion.id}|2|onion"]},
    )
    page = signed_in.get(saved.headers["location"]).text
    seeded_session.expire_all()
    levels = {
        v.ingredient.id: v.quantity
        for v in pantry_view(seeded_session, web_user.id, include_empty=True)
    }
    assert levels[pasta.id] == levels[rice.id] == 0
    assert 0 < levels[onion.id] < before[onion.id]
    assert "Saved 3 amounts" in page

    action = re.search(r'action="(/pantry/undo/\d+)"', page)
    assert action is not None
    others = re.findall(r'name="also" value="(\d+)"', page)
    assert len(others) == 2
    signed_in.post(action.group(1), data={"also": others})
    seeded_session.expire_all()
    after = {v.ingredient.id: v.quantity for v in pantry_view(seeded_session, web_user.id)}
    assert after == pytest.approx(before)


def test_amounts_saved_on_the_way_out_can_be_undone_on_the_next_page(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    rice = ing(seeded_session, "white rice")
    pasta = ing(seeded_session, "spaghetti")
    for food in (rice, pasta):
        record_event(
            seeded_session, web_user.id, food, reason=EventReason.PURCHASE, delta=500
        )
    seeded_session.commit()

    left = signed_in.post(
        f"/pantry/{pasta.id}/check",
        data={"quantity": "1", "unit": "oz", "also": [f"{rice.id}|0|g"], "leaving_to": "/plan"},
    )
    assert left.headers["location"].startswith("/plan?saved=")
    next_page = signed_in.get(left.headers["location"]).text
    loader = re.search(r'hx-get="(/pantry/saved[^"]+)"', next_page)
    message = signed_in.get(unescape(loader.group(1))).text
    assert "Saved 2 amounts" in message and 'name="next" value="/plan"' in message

    undo = re.search(r'action="(/pantry/undo/\d+)"', message).group(1)
    also = re.findall(r'name="also" value="(\d+)"', message)
    undone = signed_in.post(undo, data={"also": also, "next": "/plan"})
    assert undone.headers["location"] == "/plan"
    seeded_session.expire_all()
    assert pantry_row(seeded_session, web_user, "spaghetti").quantity == pytest.approx(500)
    assert pantry_row(seeded_session, web_user, "white rice").quantity == pytest.approx(500)


def test_an_unlikely_amount_keeps_the_cook_in_the_pantry(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    pasta = ing(seeded_session, "spaghetti")
    asked = signed_in.post(
        f"/pantry/{pasta.id}/check",
        data={"quantity": "900", "unit": "lb", "leaving_to": "/shopping"},
    )
    assert asked.status_code == 400
    assert "Is that right?" in asked.text and "Yes, save it" in asked.text


def test_leaving_never_goes_to_another_site(
    signed_in: TestClient, seeded_session: Session
) -> None:
    pasta = ing(seeded_session, "spaghetti")
    left = signed_in.post(
        f"/pantry/{pasta.id}/check",
        data={"quantity": "1", "unit": "lb", "leaving_to": "//evil.example/x"},
    )
    assert left.headers["location"].startswith("/?saved=")


def test_one_bad_amount_saves_none_and_names_the_food(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    rice = ing(seeded_session, "white rice")
    pasta = ing(seeded_session, "spaghetti")
    refused = signed_in.post(
        f"/pantry/{pasta.id}/check",
        data={"quantity": "1", "shown": "", "also": [f"{rice.id}|-4|g"]},
    )
    assert refused.status_code == 400
    assert "white rice: Amount has to be zero or more." in refused.text
    assert ledger(seeded_session, web_user, pasta) == []


def test_adding_with_nothing_chosen_keeps_the_form_open(signed_in: TestClient) -> None:
    refused = signed_in.post("/pantry/add", data={"quantity": "1", "again": "1"})
    assert refused.status_code == 400
    assert "Choose an ingredient first." in refused.text
    assert 'id="pantry-add"' in refused.text


def test_the_item_sheet_explains_its_mark_and_only_removes_a_minimum_that_is_set(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    record_event(
        seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=900,
        occurred_at=datetime.now(UTC) - timedelta(days=30),
    )
    seeded_session.commit()
    page = signed_in.get("/pantry").text
    assert "it may have gone off" in page
    assert "Remove the minimum" not in page

    signed_in.post(f"/pantry/{chicken.id}/floor", data={"quantity": "1", "unit": "lb"})
    assert "Remove the minimum" in signed_in.get("/pantry").text


def test_food_moved_to_the_freezer_stops_ageing_until_it_comes_out(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    chicken = ing(seeded_session, "chicken thigh")
    record_event(
        seeded_session, web_user.id, chicken, reason=EventReason.PURCHASE, delta=900,
        occurred_at=datetime.now(UTC) - timedelta(days=30),
    )
    seeded_session.commit()
    assert "it may have gone off" in signed_in.get("/pantry").text

    moved = signed_in.post(f"/pantry/{chicken.id}/location", data={"location": "freezer"})
    page = signed_in.get(moved.headers["location"]).text
    assert "Chicken thigh is in the freezer" in page
    assert "it may have gone off" not in page
    assert page.index("Freezer") < page.index(f"/pantry/{chicken.id}/check")

    signed_in.post(f"/pantry/{chicken.id}/location", data={"location": "fridge"})
    assert "it may have gone off" not in signed_in.get("/pantry").text
    refused = signed_in.post(f"/pantry/{chicken.id}/location", data={"location": "garage"})
    assert refused.status_code == 422


def test_portions_are_counted_one_by_one(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    signed_in.post(
        "/pantry/add", data={"name": "frozen chili", "quantity": "2", "unit": "portions"}
    )
    view = next(
        v for v in pantry_view(seeded_session, web_user.id) if v.ingredient.name == "frozen chili"
    )
    assert view.quantity == 2


def test_food_eaten_outside_a_recipe_comes_off_by_a_tap_or_an_amount(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=12)
    seeded_session.commit()
    used = f"/pantry/{eggs.id}/used"

    half = signed_in.post(used, data={"share": "0.5"})
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 6
    assert "Eggs: 6 eggs left" in signed_in.get(half.headers["location"]).text

    signed_in.post(used, data={"quantity": "2"})
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 4

    gone = signed_in.post(used, data={"share": "1"})
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 0
    page = signed_in.get(gone.headers["location"]).text
    assert "Used up eggs" in page
    assert used not in page

    signed_in.post(f"/pantry/undo/{gone.headers['location'].rsplit('=', 1)[1]}")
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 4


def _on_shop_list(client: TestClient, name: str) -> bool:
    return f'aria-label="{name}"' in client.get("/shopping").text


def _undo(client: TestClient, page: str) -> None:
    action = re.search(r'action="(/pantry/undo/\d+)"', page)
    assert action is not None
    fields = re.findall(r'name="(\w+)" value="([^"]*)"', _form(page, action[1]))
    client.post(action[1], data=dict(fields))


def test_marking_food_out_empties_it_and_lists_it_and_undo_puts_both_back(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=6)
    seeded_session.commit()
    assert not _on_shop_list(signed_in, "eggs")

    page = signed_in.post(f"/pantry/{eggs.id}/missing", follow_redirects=True).text

    assert pantry_row(seeded_session, web_user, "eggs").quantity == 0
    assert "Eggs is on the Shop list" in page
    assert _on_shop_list(signed_in, "eggs")

    _undo(signed_in, page)
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 6
    assert not _on_shop_list(signed_in, "eggs")


def test_food_already_out_can_be_listed_once(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=6)
    seeded_session.commit()
    signed_in.post(f"/pantry/{eggs.id}/used", data={"share": "1"})
    assert not _on_shop_list(signed_in, "eggs")

    page = signed_in.post(f"/pantry/{eggs.id}/missing", follow_redirects=True).text
    again = signed_in.post(f"/pantry/{eggs.id}/missing", follow_redirects=True).text
    assert "Eggs is already on the Shop list" in again
    assert signed_in.get("/shopping").text.count('aria-label="eggs"') == 1

    _undo(signed_in, page)
    assert not _on_shop_list(signed_in, "eggs")


def test_using_more_than_is_there_empties_it_and_nonsense_changes_nothing(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=3)
    seeded_session.commit()
    used = f"/pantry/{eggs.id}/used"

    for bad in ("", "0", "-1", "lots"):
        assert signed_in.post(used, data={"quantity": bad}).status_code == 400
    assert signed_in.post(used, data={"share": "2"}).status_code == 422
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 3

    signed_in.post(used, data={"quantity": "10"})
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 0


def test_a_removed_food_leaves_the_pantry_and_the_list_until_it_is_counted_again(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    eggs = ing(seeded_session, "eggs")
    record_event(seeded_session, web_user.id, eggs, reason=EventReason.PURCHASE, delta=2)
    seeded_session.commit()
    signed_in.post(f"/pantry/{eggs.id}/floor", data={"quantity": "6"})
    signed_in.post(f"/pantry/{eggs.id}/check", data={"quantity": "0", "shown": "2"})
    listed = re.compile(r">\s*eggs\s*<")
    assert listed.search(signed_in.get("/shopping").text)

    removed = signed_in.post(f"/pantry/{eggs.id}/remove")
    page = signed_in.get(removed.headers["location"]).text
    assert "Removed eggs from your pantry" in page
    row = f'action="/pantry/{eggs.id}/check"'
    assert row not in page
    assert not listed.search(signed_in.get("/shopping").text)

    signed_in.post(f"/pantry/undo/{removed.headers['location'].rsplit('=', 1)[1]}")
    assert row in signed_in.get("/pantry").text

    signed_in.post(f"/pantry/{eggs.id}/remove")
    signed_in.post("/pantry/add", data={"name": "eggs", "quantity": "12", "unit": "egg"})
    assert row in signed_in.get("/pantry").text
    assert pantry_row(seeded_session, web_user, "eggs").quantity == 12


def test_a_meal_that_needs_a_removed_food_asks_about_it(
    signed_in: TestClient, seeded_session: Session, web_user: User
) -> None:
    entry = plan_pasta(seeded_session, web_user, "Pasta", "https://example.com/pasta")
    food = entry.recipe.ingredients[0].ingredient
    record_event(seeded_session, web_user.id, food, reason=EventReason.PURCHASE, delta=5000)
    seeded_session.commit()
    ask = f"/shopping/check/{food.id}/have"
    signed_in.post("/shopping/generate")
    assert ask not in signed_in.get("/shopping").text

    signed_in.post(f"/pantry/{food.id}/remove")
    assert ask in signed_in.get("/shopping").text
