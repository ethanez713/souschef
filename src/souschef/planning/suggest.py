"""Score recipes against what's actually in the kitchen.

Answers the question the user starts from: *given what I have, what should I
cook this week?* Recipes are sorted into three surfaces because the decision is
different in each case:

* **Cook now** -- nothing missing. Tonight's answer.
* **Nearly there** -- a small number of cheap, common things missing. These are
  what a weekly shop is for.
* **Reach** -- possible, but a real shopping trip.

Scoring deliberately favours food you already know. A suggester that surfaces
novel recipes every week is a discovery tool; this is a planning tool, and the
user asked for a library of recipes they are familiar with. Variety comes from
a recency penalty rather than from novelty-seeking.

Ingredients about to expire get a bonus, which is the one place the app is
opinionated about *what* to cook rather than merely what is possible. Borrowed
from Grocy's "due score", and it is the difference between a planner and a
list-maker.
"""

from __future__ import annotations

from collections.abc import Set
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from enum import StrEnum

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from souschef.config import local_today
from souschef.core.inventory import PantryView, known_ingredient_ids, pantry_view
from souschef.core.recipes import RequirementSet, is_ignorable, recipe_requirements
from souschef.core.spoilage import Freshness, freshness_by_ingredient
from souschef.models import CanonicalIngredient, Recipe

# How close to expiry an ingredient must be to count as "use me first".
EXPIRY_HORIZON_DAYS = 5
# A recipe cooked within this window is penalized, for variety's sake.
RECENCY_WINDOW_DAYS = 21

# Scoring weights. Kept as named constants so the ranking can be re-tuned
# against real use, which is the only way to know if it feels right.
W_AVAILABILITY = 1.0
W_EXPIRING = 0.35
W_FAMILIARITY = 0.20
W_FAVORITE = 0.15
W_RATING = 0.10
W_RECENCY_PENALTY = 0.30


class Surface(StrEnum):
    COOK_NOW = "cook_now"
    NEARLY_THERE = "nearly_there"
    REACH = "reach"


@dataclass
class MissingIngredient:
    ingredient: CanonicalIngredient
    needed: float
    have: float
    low: float
    high: float

    @property
    def shortfall(self) -> float:
        return max(0.0, self.needed - self.have)

    @property
    def certainty(self) -> float:
        return self.low / self.high if self.high > 0 else 1.0


def need_naming(lines: int) -> str:
    return f"{lines} {'needs' if lines == 1 else 'need'} naming"


@dataclass
class Suggestion:
    recipe: Recipe
    score: float
    surface: Surface
    missing: list[MissingIngredient] = field(default_factory=list)
    uses_expiring: list[CanonicalIngredient] = field(default_factory=list)
    availability: float = 0.0
    # Non-optional recipe lines that never resolved to a catalog ingredient.
    unidentified: int = 0
    # Ingredients nobody has counted. Not on hand, and not missing.
    to_check: list[CanonicalIngredient] = field(default_factory=list)

    @property
    def missing_count(self) -> int:
        return len(self.missing)

    @property
    def reason(self) -> str:
        """A short human explanation of why this was suggested."""
        if self.uses_expiring:
            names = ", ".join(i.name for i in self.uses_expiring[:2])
            base = f"Uses {names} before it goes off"
        elif self.surface == Surface.COOK_NOW:
            base = "You have everything"
        elif self.to_check and not self.missing:
            if len(self.to_check) == 1:
                base = f"Check {self.to_check[0].name}"
            else:
                base = f"Check {len(self.to_check)} things"
        elif not self.missing:
            base = "You have everything named"
        elif self.missing_count == 1:
            base = f"Just needs {self.missing[0].ingredient.name}"
        else:
            base = f"Needs {self.missing_count} things"
        if self.unidentified:
            return f"{base} · {need_naming(self.unidentified)}"
        return base


def nonoptional_unmatched(recipe: Recipe, requirements: RequirementSet) -> list[str]:
    """Unmatched lines the recipe actually needs.

    ``RequirementSet.unmatched`` is every unresolved line, garnish included.
    Optional extras and ignored lines stay out of readiness and the shopping list.
    """
    pool = list(requirements.unmatched)
    kept: list[str] = []
    for line in recipe.ingredients:
        if line.raw_text not in pool:
            continue
        pool.remove(line.raw_text)
        if line.ingredient_id is not None or line.is_optional or line.is_ignored:
            continue
        kept.append(line.raw_text)
    kept.extend(pool)
    return kept


def _expiring_soon(view: PantryView, today: date) -> bool:
    if view.item.expires_on is None or view.quantity <= 0:
        return False
    return 0 <= (view.item.expires_on - today).days <= EXPIRY_HORIZON_DAYS


def score_recipe(
    session: Session,
    recipe: Recipe,
    pantry: dict[int, PantryView],
    *,
    today: date | None = None,
    servings: int | None = None,
    known_ids: set[int] | None = None,
    doubtful: Set[int] = frozenset(),
    use_soon: Set[int] = frozenset(),
) -> Suggestion:
    """Score one recipe against the current pantry.

    An ingredient with no count is neither on hand nor missing, and neither is one in
    ``doubtful``: stock that would cover the recipe if it has not gone off. ``pantry``
    may omit empty rows; a known level of zero is still missing, not a check.
    """
    today = today or local_today()
    requirements = recipe_requirements(session, recipe, servings=servings)
    if known_ids is None:
        known_ids = known_ingredient_ids(session, recipe.user_id)

    considered = 0
    satisfied = 0.0
    missing: list[MissingIngredient] = []
    to_check: list[CanonicalIngredient] = []
    seen_checks: set[int] = set()
    uses_expiring: list[CanonicalIngredient] = []

    for req in requirements.requirements:
        # Staples are assumed present and optional items don't gate a recipe;
        # counting either would make everything look unmakeable.
        if req.is_staple or req.is_optional:
            continue

        view = pantry.get(req.ingredient.id)
        if view is not None and not view.is_known:
            counted = False
        elif view is not None or req.ingredient.id in known_ids:
            counted = True
        else:
            counted = False

        in_doubt = (
            view is not None
            and req.ingredient.id in doubtful
            and view.quantity > 0
            and view.quantity >= req.quantity
        )
        if not counted or in_doubt:
            if req.ingredient.id not in seen_checks:
                seen_checks.add(req.ingredient.id)
                to_check.append(req.ingredient)
            continue

        considered += 1
        have = view.quantity if view is not None else 0.0
        low = view.low if view is not None else 0.0
        high = view.high if view is not None else 0.0

        if view is not None and (view.ingredient.id in use_soon or _expiring_soon(view, today)):
            uses_expiring.append(req.ingredient)

        if req.quantity <= 0:
            # Known ingredient, vague amount: presence is all we can check.
            if have > 0:
                satisfied += 1.0
            else:
                missing.append(MissingIngredient(req.ingredient, 0.0, 0.0, low, high))
            continue

        if have >= req.quantity:
            satisfied += 1.0
        elif have > 0:
            # Partial credit: having most of what you need is meaningfully
            # closer than having none, and this keeps ranking smooth.
            satisfied += have / req.quantity
            missing.append(MissingIngredient(req.ingredient, req.quantity, have, low, high))
        else:
            missing.append(MissingIngredient(req.ingredient, req.quantity, 0.0, low, high))

    unmatched = [
        text for text in nonoptional_unmatched(recipe, requirements) if not is_ignorable(text)
    ]
    # A recipe with nothing to check is not a recipe you can definitely cook --
    # it is a recipe we failed to understand (import broke, every line was
    # unmatched, or the ingredient list is empty). Scoring that as fully
    # available would promote the least-trustworthy entries straight to
    # "Cook now", so absence of evidence is scored as absence of availability.
    availability = (satisfied / considered) if considered else 0.0

    score = W_AVAILABILITY * availability
    if uses_expiring:
        score += W_EXPIRING * min(1.0, len(uses_expiring) / 2.0)
    if recipe.times_cooked:
        score += W_FAMILIARITY * min(1.0, recipe.times_cooked / 5.0)
    if recipe.is_favorite:
        score += W_FAVORITE
    if recipe.rating:
        score += W_RATING * (recipe.rating / 5.0)

    if recipe.last_cooked_at is not None:
        last = recipe.last_cooked_at
        if last.tzinfo is None:
            last = last.replace(tzinfo=UTC)
        days_ago = (datetime.now(UTC) - last).days
        if days_ago < RECENCY_WINDOW_DAYS:
            score -= W_RECENCY_PENALTY * (1 - days_ago / RECENCY_WINDOW_DAYS)

    if not considered and not to_check:
        surface = Surface.REACH
    elif not missing and not unmatched and not to_check:
        surface = Surface.COOK_NOW
    elif len(missing) + len(unmatched) <= 3:
        surface = Surface.NEARLY_THERE
    else:
        surface = Surface.REACH

    return Suggestion(
        recipe=recipe,
        score=round(score, 4),
        surface=surface,
        missing=missing,
        uses_expiring=uses_expiring,
        availability=round(availability, 4),
        unidentified=len(unmatched),
        to_check=to_check,
    )


def probably_gone_ids(
    session: Session, user_id: int, views: list[PantryView], today: date
) -> set[int]:
    """Ingredients whose stock has outlived its shelf life: worth a look before relying on it."""
    return {
        ingredient_id
        for ingredient_id, status in freshness_by_ingredient(
            session, user_id, views, today
        ).items()
        if status == Freshness.PROBABLY_GONE
    }


def suggest(
    session: Session,
    user_id: int,
    *,
    limit: int = 20,
    today: date | None = None,
    include_archived: bool = False,
) -> list[Suggestion]:
    """Rank one user's library against their pantry."""
    views = pantry_view(session, user_id)
    freshness = freshness_by_ingredient(session, user_id, views, today or local_today())
    gone = {food for food, status in freshness.items() if status == Freshness.PROBABLY_GONE}
    soon = {food for food, status in freshness.items() if status == Freshness.USE_SOON}
    pantry = {v.ingredient.id: v for v in views}
    known = known_ingredient_ids(session, user_id)

    query = (
        select(Recipe)
        .options(selectinload(Recipe.ingredients))
        .where(Recipe.user_id == user_id)
    )
    if not include_archived:
        query = query.where(Recipe.is_archived.is_(False))

    suggestions = [
        score_recipe(
            session, recipe, pantry, today=today, known_ids=known, doubtful=gone, use_soon=soon
        )
        for recipe in session.scalars(query)
    ]
    suggestions.sort(key=lambda s: s.score, reverse=True)
    return suggestions[:limit]


def rescue(suggestions: list[Suggestion], planned: Set[int]) -> Suggestion | None:
    """A recipe for food that wants using and that no planned meal uses, one item short at most."""
    fits = [
        replace(suggestion, uses_expiring=spare)
        for suggestion in suggestions
        if suggestion.missing_count <= 1
        and (spare := [food for food in suggestion.uses_expiring if food.id not in planned])
    ]
    return min(fits, key=lambda suggestion: suggestion.missing_count, default=None)


def by_surface(suggestions: list[Suggestion]) -> dict[Surface, list[Suggestion]]:
    grouped: dict[Surface, list[Suggestion]] = {s: [] for s in Surface}
    for suggestion in suggestions:
        grouped[suggestion.surface].append(suggestion)
    return grouped
