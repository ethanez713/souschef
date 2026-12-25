"""Find the food a typed name means, or add it to the catalog."""

from __future__ import annotations

from sqlalchemy.orm import Session

from souschef.core.matching import IngredientMatcher
from souschef.models import CanonicalIngredient, IngredientCategory


def find_ingredient(session: Session, name: str) -> CanonicalIngredient | None:
    """The food this name already means. A near miss is not offered as an answer."""
    found = IngredientMatcher(session).match_exact(name).ingredient_id
    return None if found is None else session.get(CanonicalIngredient, found)


def find_stocked(session: Session, name: str) -> CanonicalIngredient | None:
    """The food a cook who has ``name`` at home means: a carton of orange juice is not oranges."""
    found = IngredientMatcher(session).match_stocked(name).ingredient_id
    return None if found is None else session.get(CanonicalIngredient, found)


def create_ingredient(
    session: Session, name: str, *, base_unit: str = "count"
) -> CanonicalIngredient:
    ingredient = CanonicalIngredient(
        name=name.strip(), category=IngredientCategory.OTHER, base_unit=base_unit
    )
    session.add(ingredient)
    session.flush()
    return ingredient
