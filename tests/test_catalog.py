"""Typing the same food twice means the same food, however it is spelled."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.catalog import create_ingredient, find_ingredient
from souschef.models import CanonicalIngredient

# Each of these normalizes to a different lookup key, or to none at all.
AWKWARD = ["豆腐", "Kewpie (mayo)", "mac or cheese", "A/B sauce", "Jalapeño Tajín!"]


def _named(session: Session, name: str) -> list[CanonicalIngredient]:
    return list(
        session.scalars(select(CanonicalIngredient).where(CanonicalIngredient.name == name))
    )


@pytest.mark.parametrize("name", AWKWARD)
def test_a_name_is_found_again_as_written(seeded_session: Session, name: str) -> None:
    created = create_ingredient(seeded_session, name)
    assert find_ingredient(seeded_session, f" {name.upper()} ") is created


def test_a_near_miss_is_a_new_food(seeded_session: Session) -> None:
    assert find_ingredient(seeded_session, "zzz butter spread") is None


@pytest.mark.parametrize("name", AWKWARD)
@pytest.mark.parametrize(
    ("path", "form"),
    [
        ("/pantry/add", {"quantity": "1"}),
        ("/settings/staples", {}),
    ],
)
def test_adding_a_name_twice_keeps_one_food(
    signed_in: TestClient, session: Session, name: str, path: str, form: dict[str, str]
) -> None:
    for _ in range(2):
        assert signed_in.post(path, data={"name": name, **form}).status_code == 303
    assert len(_named(session, name)) == 1
