"""A typed amount is checked before it is stored: a page cannot draw an infinite one."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.models import (
    CanonicalIngredient,
    InventoryEvent,
    PantryItem,
    ShoppingListItem,
)

UNUSABLE = ["inf", "-inf", "nan", "1e999", "1e300", "two", ""]


@pytest.mark.parametrize("amount", UNUSABLE)
def test_adding_to_the_pantry_refuses(
    signed_in: TestClient, session: Session, amount: str
) -> None:
    form = {"name": "butter", "quantity": amount, "unit": "lb"}
    assert signed_in.post("/pantry/add", data=form).status_code == 400
    assert session.scalars(select(InventoryEvent)).all() == []


@pytest.mark.parametrize("amount", UNUSABLE)
def test_a_package_size_refuses(signed_in: TestClient, session: Session, amount: str) -> None:
    form = {
        "name": "butter", "quantity": "1", "unit": "pack",
        "package_qty": amount, "package_unit": "oz",
    }
    assert signed_in.post("/pantry/add", data=form).status_code == 400
    assert session.scalars(select(InventoryEvent)).all() == []


@pytest.mark.parametrize("amount", [a for a in UNUSABLE if a])
def test_adding_to_the_shopping_list_refuses(
    signed_in: TestClient, session: Session, amount: str
) -> None:
    form = {"name": "butter", "amount": amount, "unit": "lb"}
    assert signed_in.post("/shopping/add", data=form).status_code == 400
    assert session.scalars(select(ShoppingListItem)).all() == []


@pytest.mark.parametrize("amount", UNUSABLE)
def test_editing_a_shopping_amount_refuses(
    signed_in: TestClient, session: Session, amount: str
) -> None:
    signed_in.post("/shopping/add", data={"name": "butter", "amount": "2", "unit": "lb"})
    item = session.scalars(select(ShoppingListItem)).one()

    response = signed_in.post(
        f"/shopping/item/{item.id}/amount", data={"amount": amount, "unit": "lb"}
    )

    assert response.status_code == 400
    session.expire_all()
    assert session.get(ShoppingListItem, item.id).purchase_qty == 2


@pytest.mark.parametrize("amount", UNUSABLE)
@pytest.mark.parametrize("field", ["check", "floor"])
def test_a_pantry_row_refuses(
    signed_in: TestClient, session: Session, field: str, amount: str
) -> None:
    signed_in.post("/pantry/add", data={"name": "butter", "quantity": "2", "unit": "lb"})
    butter = session.scalars(
        select(CanonicalIngredient).where(CanonicalIngredient.name == "butter")
    ).one()

    response = signed_in.post(
        f"/pantry/{butter.id}/{field}", data={"quantity": amount, "unit": "lb"}
    )

    assert response.status_code == 400
    assert len(session.scalars(select(InventoryEvent)).all()) == 1
    assert session.scalars(select(PantryItem)).one().restock_threshold is None
