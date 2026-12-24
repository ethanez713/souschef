"""Importing and pasting a recipe through the page."""

from __future__ import annotations

from html import escape
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.models import (
    Recipe,
    RecipeSource,
)


def test_import_is_blocked_while_external_calls_are_disabled(signed_in: TestClient) -> None:
    """Dev and test runs must not be able to reach a real site by accident."""
    response = signed_in.post(
        "/recipes/import", data={"url": "https://example.com/some-recipe"}
    )
    assert "external calls are disabled" in response.text.lower()


def test_pasted_recipe_is_reviewed_then_saved_with_its_ingredients(
    signed_in: TestClient, seeded_session: Session
) -> None:
    text = (Path(__file__).parent / "fixtures" / "paste_headings.txt").read_text(encoding="utf-8")
    assert "Paste the recipe text" in signed_in.get("/recipes").text

    review = signed_in.post("/recipes/paste", data={"text": text})
    assert review.status_code == 200
    assert "Skillet Chili" in review.text
    assert "1 lb ground beef" in review.text
    assert "Save recipe" in review.text
    assert 'name="edit"' in review.text
    assert seeded_session.scalar(select(Recipe).where(Recipe.title == "Skillet Chili")) is None

    saved = signed_in.post("/recipes/paste", data={"text": text, "save": "1"})
    assert saved.status_code == 303

    seeded_session.expire_all()
    recipe = seeded_session.scalar(select(Recipe).where(Recipe.title == "Skillet Chili"))
    assert recipe is not None
    assert recipe.source == RecipeSource.MANUAL
    assert recipe.servings == 4
    assert len(recipe.ingredients) == 5
    assert recipe.ingredients[0].raw_text == "1 lb ground beef"
    assert recipe.ingredients[4].raw_text == "1 tbsp chili powder"

    detail = signed_in.get(saved.headers["location"])
    assert detail.status_code == 200
    assert "Skillet Chili" in detail.text
    assert "1 lb ground beef" in detail.text


@pytest.mark.parametrize(
    "shared",
    ["https://cooking.nytimes.com/recipes/123", "https://example.com/r?id=5&lang=en#steps"],
)
def test_share_target_prefills_the_importer_with_the_whole_url(
    signed_in: TestClient, shared: str
) -> None:
    response = signed_in.get("/share", params={"text": f"Look at this {shared} yum"})
    assert response.status_code == 303
    page = signed_in.get(response.headers["location"]).text
    assert f'name="url" type="url" value="{escape(shared)}"' in page


def test_share_target_without_a_url_falls_back(signed_in: TestClient) -> None:
    response = signed_in.get("/share", params={"text": "no link here"})
    assert response.headers["location"] == "/recipes"


def test_reopening_a_preview_goes_back_to_the_importer(signed_in: TestClient) -> None:
    for path in ("/recipes/paste", "/recipes/import"):
        assert signed_in.get(path).headers["location"] == "/recipes?import=1"
