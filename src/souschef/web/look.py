"""Presentation lookups for the Market Kitchen design (docs/DESIGN.md).

Purely decorative: a hue and an icon for a recipe's generated cover, an aisle or a
pantry location. Nothing here affects what the app believes or buys.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HUES = ("basil", "tomato", "saffron", "blueberry", "plum", "wheat", "teal", "paprika")


@dataclass(frozen=True)
class Look:
    hue: str
    icon: str


# First keyword hit wins, so the specific dish beats its protein ("chicken soup" is a soup).
_DISHES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("soup", ("soup", "stew", "chili", "ramen", "pho", "broth", "chowder", "bisque")),
    ("soup", ("curry", "dal", "masala")),
    ("salad", ("salad", "slaw", "bowl")),
    ("pizza", ("pizza", "flatbread")),
    ("sandwich", ("taco", "burrito", "quesadilla", "sandwich", "wrap", "burger", "toast")),
    ("egg", ("egg", "shakshuka", "frittata", "omelet", "omelette", "quiche")),
    ("wheat", ("pasta", "spaghetti", "noodle", "linguine", "penne", "lasagna", "bread", "gnocchi")),
    ("cooking-pot", ("risotto", "rice", "paella", "pilaf", "braise")),
    ("fish", ("fish", "salmon", "cod", "tuna", "shrimp", "prawn", "halibut", "trout")),
    ("drumstick", ("chicken", "turkey", "duck", "wings")),
    ("beef", ("beef", "steak", "pork", "lamb", "sausage", "meatball")),
    ("cake-slice", ("cake", "pie", "tart", "brownie", "muffin")),
    ("cookie", ("cookie", "biscuit")),
    ("carrot", ("vegetable", "roast", "carrot", "squash", "bean", "lentil", "tofu")),
)


def recipe_cover(recipe: object) -> Look:
    """A stable hue (by id) and a food glyph (by title) for a recipe without a photo."""
    title = str(getattr(recipe, "title", "") or "").lower()
    words = set(re.findall(r"[a-z]+", title))
    icon = "utensils"
    for glyph, keys in _DISHES:
        if any(key in words or f"{key}s" in words for key in keys):
            icon = glyph
            break
    ident = getattr(recipe, "id", None) or sum(map(ord, title))
    return Look(HUES[int(ident) % len(HUES)], icon)


_AISLES: dict[str, Look] = {
    "produce": Look("basil", "carrot"),
    "meat": Look("tomato", "beef"),
    "seafood": Look("teal", "fish"),
    "dairy": Look("blueberry", "milk"),
    "bakery": Look("wheat", "croissant"),
    "baking": Look("wheat", "cake-slice"),
    "spices": Look("paprika", "flame"),
    "canned goods": Look("plum", "package"),
    "soup": Look("tomato", "soup"),
    "frozen": Look("blueberry", "snowflake"),
    "beer & wine": Look("plum", "wine"),
    "rice & grains": Look("wheat", "wheat"),
    "pasta": Look("saffron", "wheat"),
    "cereal": Look("wheat", "wheat"),
    "condiments": Look("saffron", "droplet"),
    "oils & vinegars": Look("saffron", "droplet"),
    "international": Look("paprika", "globe"),
    "needs naming": Look("saffron", "circle-help"),
    "check first": Look("saffron", "list-checks"),
    "in basket": Look("basil", "shopping-basket"),
}

_LOCATIONS: dict[str, Look] = {
    "fridge": Look("blueberry", "refrigerator"),
    "freezer": Look("teal", "snowflake"),
    "pantry": Look("wheat", "package"),
    "out": Look("tomato", "circle-alert"),
}


def aisle_look(name: str) -> Look:
    return _AISLES.get(name.strip().lower(), Look("neutral", "shopping-basket"))


def location_look(name: str) -> Look:
    return _LOCATIONS.get(name.strip().lower(), Look("neutral", "archive"))


def slug(text: str) -> str:
    """An anchor id for a section, so chips can jump to it."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"
