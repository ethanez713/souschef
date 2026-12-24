"""Recipe persistence and requirement computation.

The important function here is :func:`recipe_requirements`, which converts a
recipe into "how much of each canonical ingredient, in base units". Everything
downstream -- suggestions, shopping lists, cooking -- is built on it, so it has
to be careful about the things that don't convert:

* vague amounts ("salt to taste") contribute nothing
* unconvertible units (a "cup" of something with no density) are reported as
  unknown rather than guessed at
* unmatched lines are surfaced, never silently dropped
* ignored lines (plain water, "to serve", or a cook's Ignore) are omitted from
  both the totals and the unmatched list

Reporting these instead of hiding them is what keeps a recipe from quietly
looking cookable when it isn't.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.catalog import create_ingredient, find_ingredient
from souschef.core.inventory import physical_of
from souschef.core.matching import IngredientMatcher
from souschef.core.units import (
    InputUnitError,
    UnitConversionError,
    dimension_of,
    parse_input_unit,
    to_base,
)
from souschef.ingest.recipes.jsonld import RawRecipe, unescape_text
from souschef.ingest.recipes.parsing import parse_all, parse_and_match, parse_line
from souschef.logconfig import get_logger
from souschef.models import CanonicalIngredient, Recipe, RecipeIngredient, RecipeSource
from souschef.models.ingredient import AliasSource

log = get_logger("souschef.recipes")

_PLAIN_WATER = re.compile(
    r"^(?:[\d\s/.\u00bc\u00bd\u00be\u2150-\u215e-]*"
    r"(?:cups?|c|tbsps?|tsps?|tablespoons?|teaspoons?|ml|l|liters?|oz|ounces?|quarts?|pints?)?\.?\s*)"
    r"(?:(?:cold|warm|hot|boiling|ice|ice-cold|lukewarm|tap|filtered|more|extra)\s+)*water$"
)
_SERVING_SUFFIX = re.compile(r"\b(?:to serve|for serving)\W*$")


def is_ignorable(raw_text: str) -> bool:
    """Lines that never gate a recipe: plain water, and anything "to serve" / "for serving"."""
    text = re.sub(r"\([^)]*\)", " ", raw_text.lower())
    if _SERVING_SUFFIX.search(text.strip()):
        return True
    head = text.split(",", 1)[0].strip()
    return bool(_PLAIN_WATER.match(re.sub(r"\s+", " ", head)))


@dataclass
class Requirement:
    ingredient: CanonicalIngredient
    quantity: float  # base units; 0.0 when the amount is vague
    is_staple: bool
    is_optional: bool
    is_vague: bool
    raw_text: str


@dataclass
class RequirementSet:
    requirements: list[Requirement] = field(default_factory=list)
    # Lines we could not resolve to a canonical ingredient.
    unmatched: list[str] = field(default_factory=list)
    # Matched, but the amount could not be converted to base units.
    unconvertible: list[str] = field(default_factory=list)

    def as_map(self, *, include_staples: bool = True) -> dict[int, float]:
        """Ingredient id -> total base-unit quantity, merging duplicate lines.

        Recipes routinely list the same ingredient twice ("2 tbsp oil, divided"
        then "1 tbsp oil for the pan"), so summing rather than overwriting is
        required for the totals to be right.
        """
        totals: dict[int, float] = {}
        for req in self.requirements:
            if not include_staples and req.is_staple:
                continue
            if req.quantity <= 0:
                continue
            totals[req.ingredient.id] = totals.get(req.ingredient.id, 0.0) + req.quantity
        return totals


def repair_stored_text(session: Session, recipe: Recipe) -> None:
    """Decode HTML entities already saved on a recipe.

    Import used to keep the source encoding, so an instruction read back as
    ``3&quot;``. Unescape is stable once the text is plain, so a later read
    does not write again.
    """
    changed = False
    for attr in ("title", "description", "instructions"):
        value = getattr(recipe, attr)
        if not isinstance(value, str):
            continue
        decoded = unescape_text(value)
        if decoded != value:
            setattr(recipe, attr, decoded)
            changed = True
    for line in recipe.ingredients:
        decoded = unescape_text(line.raw_text)
        if decoded is not None and decoded != line.raw_text:
            line.raw_text = decoded
            changed = True
    if changed:
        session.flush()


def _may_lack_amount(line: RecipeIngredient) -> bool:
    return (
        line.quantity is None
        and line.quantity_is_vague
        and any(character.isnumeric() for character in line.raw_text)
    )


def rematch_unmatched(session: Session, recipe: Recipe) -> None:
    """Give stored lines the match the catalog can make now.

    Import matched each line once and saved the result. A later improvement to
    matching would otherwise never reach those rows. Only a line with no
    ingredient is linked, so a correction the user already made stays put, and
    nothing here is written back into the alias table. A missing amount is
    filled when a re-parse finds one; an amount already stored is left alone.

    Loading the parser takes over a second, so a page view reaches it only when
    a line has something left to find.
    """
    pending = [
        line for line in recipe.ingredients if line.ingredient_id is None or _may_lack_amount(line)
    ]
    if not pending:
        return

    matcher = IngredientMatcher(session)
    changed = False
    for line in pending:
        parsed = parse_and_match(line.raw_text, matcher)
        was_unmatched = line.ingredient_id is None
        if was_unmatched and parsed.match and parsed.match.is_match:
            line.ingredient_id = parsed.match.ingredient_id
            line.match_confidence = parsed.match.confidence
            changed = True
        if line.quantity is None and parsed.quantity is not None and (
            was_unmatched or line.quantity_is_vague
        ):
            line.quantity = parsed.quantity
            line.unit = parsed.unit
            line.quantity_is_vague = parsed.quantity_is_vague
            changed = True

    if changed:
        session.flush()


_LEADING_AMOUNT = re.compile(
    r"^\s*(?:(?P<whole>\d+)\s+(?P<top>\d+)/(?P<bottom>\d+)"
    r"|(?P<num>\d+)/(?P<den>\d+)"
    r"|(?P<int>\d*)\s?(?P<glyph>[¼½¾⅓⅔⅛⅜⅝⅞])"
    r"|(?P<plain>\d+(?:\.\d+)?))(?![\d/.–-])"
)


def split_leading_amount(line: RecipeIngredient) -> tuple[float, str] | None:
    """``(amount, rest)`` when the line's one number can be rescaled where it stands.

    None when another figure on the line ("120 g/4 oz", "8 ounces carrots (about 2)")
    would be left at the recipe's own servings beside a scaled one.
    """
    found = _LEADING_AMOUNT.match(line.raw_text)
    if found is None or line.quantity is None:
        return None
    if found["plain"]:
        amount = float(found["plain"])
    elif found["glyph"]:
        amount = float(found["int"] or 0) + unicodedata.numeric(found["glyph"])
    elif found["whole"]:
        amount = float(found["whole"]) + float(found["top"]) / (float(found["bottom"]) or 1)
    else:
        amount = float(found["num"]) / (float(found["den"]) or 1)
    rest = line.raw_text[found.end() :]
    if abs(amount - line.quantity) > 0.01 or any(ch.isnumeric() for ch in rest):
        return None
    return amount, rest


def _line_in_base_units(line: RecipeIngredient, ingredient: CanonicalIngredient) -> float:
    """What a line asks for in the ingredient's base unit.

    "1 can tomato paste" is one retail package when the paste is stocked by weight. A
    package word that contradicts the catalog's own ("1 jar" of something sold in tubs)
    is not guessed at.
    """
    physical = physical_of(ingredient)
    quantity = line.quantity or 0.0
    try:
        _measure, package_word = parse_input_unit(line.unit)
    except InputUnitError:
        package_word = None
    if (
        package_word
        and ingredient.base_unit != "count"
        and ingredient.package_qty
        and ingredient.package_noun in (None, package_word)
    ):
        return to_base(quantity * ingredient.package_qty, ingredient.package_unit, physical)
    return to_base(quantity, line.unit, physical)


def recipe_requirements(
    session: Session,
    recipe: Recipe,
    *,
    servings: int | None = None,
) -> RequirementSet:
    """What a recipe needs, scaled to the servings actually being cooked."""
    repair_stored_text(session, recipe)
    rematch_unmatched(session, recipe)
    scale = 1.0
    if servings and recipe.servings:
        scale = servings / recipe.servings

    result = RequirementSet()

    for line in recipe.ingredients:
        if line.is_ignored:
            continue
        if line.ingredient_id is None:
            result.unmatched.append(line.raw_text)
            continue

        ingredient = line.ingredient
        if ingredient is None:
            result.unmatched.append(line.raw_text)
            continue

        if line.quantity_is_vague or line.quantity is None:
            # Known ingredient, unknown amount. Recorded at zero so it still
            # counts toward "do I have this at all?" without polluting totals.
            result.requirements.append(
                Requirement(ingredient, 0.0, ingredient.is_staple, line.is_optional, True,
                            line.raw_text)
            )
            continue

        try:
            base = _line_in_base_units(line, ingredient) * scale
        except UnitConversionError as exc:
            log.warning(
                "Recipe %d: %r needs %s but %r has no density or per-item weight (%s)",
                recipe.id, line.raw_text[:60], line.unit, ingredient.name, exc,
            )
            result.unconvertible.append(line.raw_text)
            result.requirements.append(
                Requirement(ingredient, 0.0, ingredient.is_staple, line.is_optional, True,
                            line.raw_text)
            )
            continue

        result.requirements.append(
            Requirement(ingredient, base, ingredient.is_staple, line.is_optional, False,
                        line.raw_text)
        )

    return result


def find_saved_recipe(
    session: Session,
    user_id: int,
    *,
    source: RecipeSource,
    external_id: str | None = None,
    source_url: str | None = None,
) -> Recipe | None:
    """The row a re-import of this source would update, scoped to one kitchen."""
    if external_id:
        found = session.scalar(
            select(Recipe).where(
                Recipe.user_id == user_id,
                Recipe.source == source,
                Recipe.external_id == external_id,
            )
        )
        if found is not None:
            return found
    if source_url:
        return session.scalar(
            select(Recipe).where(
                Recipe.user_id == user_id, Recipe.source_url == source_url
            )
        )
    return None


def _matched_lines(
    session: Session,
    texts: list[str],
    title: str,
) -> list[RecipeIngredient]:
    """Parse and match lines the way an import does. The caller inserts them."""
    matcher = IngredientMatcher(session)
    parsed_lines = parse_all(texts, matcher)
    unmatched = [p.raw_text for p in parsed_lines if not (p.match and p.match.is_match)]
    if unmatched:
        # A gap in the catalog, not a transient failure: these lines are
        # invisible to pantry checks until the ingredient exists or is aliased.
        log.warning(
            "Recipe %r: %d of %d ingredient lines did not match the catalog: %s",
            title, len(unmatched), len(parsed_lines), "; ".join(unmatched[:5]),
        )

    lines: list[RecipeIngredient] = []
    for position, parsed in enumerate(parsed_lines):
        match = parsed.match
        lines.append(
            RecipeIngredient(
                position=position,
                raw_text=parsed.raw_text,
                ingredient_id=match.ingredient_id if match and match.is_match else None,
                match_confidence=match.confidence if match else 0.0,
                quantity=parsed.quantity,
                unit=parsed.unit,
                preparation=parsed.preparation,
                is_optional=parsed.is_optional,
                is_ignored=is_ignorable(parsed.raw_text),
                quantity_is_vague=parsed.quantity_is_vague,
            )
        )
    return lines


def _reload_ingredients(session: Session, recipe: Recipe) -> None:
    """Read back lines written by id.

    Inserts that bypass the relationship leave the loaded collection empty, and
    a shop-list rebuild in this same session would then treat the meal as
    ingredient-free.
    """
    session.flush()
    session.refresh(recipe, attribute_names=["ingredients"])


def save_imported_recipe(
    session: Session,
    user_id: int,
    raw: RawRecipe,
    *,
    source: RecipeSource,
    external_id: str | None = None,
) -> Recipe:
    """Persist an imported recipe into one user's library.

    Re-importing the same source recipe updates that user's existing row rather
    than creating a duplicate. The de-duplication lookups are scoped to the
    owner: unscoped, a second user importing a recipe someone else already has
    would silently edit the first user's copy instead of getting their own.
    """
    existing = find_saved_recipe(
        session,
        user_id,
        source=source,
        external_id=external_id,
        source_url=raw.source_url,
    )

    recipe = existing or Recipe(user_id=user_id)
    recipe.title = unescape_text(raw.title) or raw.title
    recipe.source = source
    recipe.source_url = raw.source_url
    recipe.external_id = external_id
    recipe.author = unescape_text(raw.author)
    recipe.description = unescape_text(raw.description)
    recipe.instructions = unescape_text(raw.instructions)
    recipe.image_url = raw.image_url
    recipe.servings = raw.servings or 4
    recipe.total_minutes = raw.total_minutes

    if existing is None:
        session.add(recipe)
    else:
        recipe.is_archived = False
        # Re-import replaces the ingredient lines wholesale.
        recipe.ingredients.clear()
    session.flush()

    texts = [unescape_text(item) or item for item in raw.ingredients]
    for line in _matched_lines(session, texts, recipe.title):
        line.recipe_id = recipe.id
        session.add(line)
    _reload_ingredients(session, recipe)
    return recipe


def create_manual_recipe(
    session: Session,
    user_id: int,
    *,
    title: str,
    servings: int,
    total_minutes: int | None,
    source_url: str | None,
    ingredient_lines: list[str],
    instructions: str | None,
) -> Recipe:
    """Save a recipe typed into the form. Always a new row, matched like an import."""
    recipe = Recipe(
        user_id=user_id,
        title=title,
        source=RecipeSource.MANUAL,
        source_url=source_url,
        servings=servings,
        total_minutes=total_minutes,
        instructions=instructions,
    )
    session.add(recipe)
    session.flush()
    for line in _matched_lines(session, ingredient_lines, title):
        line.recipe_id = recipe.id
        session.add(line)
    _reload_ingredients(session, recipe)
    return recipe


def edit_recipe(
    session: Session,
    recipe: Recipe,
    *,
    title: str,
    servings: int,
    total_minutes: int | None,
    source_url: str | None,
    ingredient_lines: list[str],
    instructions: str | None,
) -> bool:
    """Apply a form edit. Unchanged lines keep the match they already have.

    Raw text is compared as a multiset: two copies of one line each keep their
    own ingredient and confidence, and rewriting one of them re-matches only
    that copy. Returns true when a line was added or dropped.
    """
    recipe.title = title
    recipe.servings = servings
    recipe.total_minutes = total_minutes
    recipe.source_url = source_url
    recipe.instructions = instructions

    pools: dict[str, list[RecipeIngredient]] = {}
    for line in list(recipe.ingredients):
        pools.setdefault(line.raw_text, []).append(line)

    fresh: list[tuple[int, str]] = []
    for position, text in enumerate(ingredient_lines):
        pool = pools.get(text)
        if pool:
            line = pool.pop(0)
            line.position = position
        else:
            fresh.append((position, text))

    removed = [line for pool in pools.values() for line in pool]
    for line in removed:
        recipe.ingredients.remove(line)

    if fresh:
        created = _matched_lines(
            session, [text for _, text in fresh], recipe.title
        )
        for (position, _), line in zip(fresh, created, strict=True):
            line.position = position
            line.recipe_id = recipe.id
            recipe.ingredients.append(line)

    _reload_ingredients(session, recipe)
    return bool(fresh or removed)


class LineNameError(ValueError):
    """The cook's name could not be applied to the recipe line."""


def _base_unit_for_named_line(unit: str) -> str:
    """Base unit for an ingredient named from a recipe line.

    Recipe lines use count words ("clove", "bunch") that the add form treats as
    packages. A recognised dimension wins here, and an unknown word stays a count
    so naming the line still saves.
    """
    cleaned = unit.strip()
    if not cleaned:
        return "count"
    try:
        dim = dimension_of(cleaned)
    except UnitConversionError as exc:
        if "Don't know how much" in str(exc):
            raise
        return "count"
    return {"mass": "g", "volume": "ml"}.get(dim, "count")


def name_recipe_lines(
    session: Session,
    raw_text: str,
    name: str,
    lines: list[RecipeIngredient],
) -> CanonicalIngredient:
    """Point these lines at the food the cook named, and remember the alias.

    Exact catalog hits are reused. Anything else is stored under the name they
    typed — a fuzzy guess is how mirin became steak. The alias is the parsed
    ingredient name, not the whole line, so "2 tbsp mirin" does not become the key.
    """
    clean = name.strip()
    if not clean:
        raise LineNameError("Enter the ingredient this line actually is.")
    ingredient = find_ingredient(session, clean) or create_ingredient(
        session, clean, base_unit=_base_unit_for_named_line(lines[0].unit or "")
    )

    parsed_name = parse_line(raw_text).name.strip()
    if parsed_name and parsed_name.casefold() != raw_text.strip().casefold():
        IngredientMatcher(session).learn(parsed_name, ingredient.id, source=AliasSource.MANUAL)
    for line in lines:
        line.ingredient_id = ingredient.id
        line.match_confidence = 1.0
    session.flush()
    return ingredient
