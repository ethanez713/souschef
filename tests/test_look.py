"""Decorative lookups for the Market Kitchen design: covers, aisles, pantry locations."""

from __future__ import annotations

from types import SimpleNamespace

from souschef.web.look import HUES, aisle_look, location_look, recipe_cover, slug


def test_a_cover_is_stable_and_follows_the_dish() -> None:
    curry = SimpleNamespace(id=3, title="Chicken tikka masala")
    assert recipe_cover(curry) == recipe_cover(curry)
    assert recipe_cover(curry).icon == "soup"
    assert recipe_cover(SimpleNamespace(id=4, title="Roast chicken")).icon == "drumstick"
    assert recipe_cover(SimpleNamespace(id=5, title="Black bean tacos")).icon == "sandwich"
    assert recipe_cover(SimpleNamespace(id=6, title="Grandma's thing")).icon == "utensils"


def test_cover_hues_spread_across_the_palette() -> None:
    hues = {recipe_cover(SimpleNamespace(id=i, title="x")).hue for i in range(len(HUES))}
    assert hues == set(HUES)


def test_unknown_aisles_and_locations_fall_back_to_neutral() -> None:
    assert aisle_look("Produce").hue == "basil"
    assert aisle_look("Mystery aisle").hue == "neutral"
    assert location_look("fridge").icon == "refrigerator"
    assert location_look("garage").hue == "neutral"


def test_slug_makes_an_anchor() -> None:
    assert slug("Beer & Wine") == "beer-wine"
    assert slug("&&") == "section"
