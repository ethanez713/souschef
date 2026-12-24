"""Matcher regression tests.

The cases here are the ones that were actually wrong during development, not a
sampling of easy wins. The canned-vs-fresh pairs matter most: getting those
backwards silently records the wrong food in the pantry, which is worse than
failing to match at all, because nothing surfaces it for review.
"""

from __future__ import annotations

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.matching import (
    AUTO_ACCEPT,
    IngredientMatcher,
    MatchMethod,
    head_segment,
    normalize,
    strip_noise,
)
from souschef.ingest.recipes.parsing import parse_and_match
from souschef.models import IngredientAlias
from souschef.models.ingredient import AliasSource

# (text, expected canonical name)
RECIPE_CASES = [
    ("extra-virgin olive oil, divided", "olive oil"),
    ("2 cloves garlic, minced", "garlic"),
    ("1 large yellow onion, finely diced", "yellow onion"),
    ("freshly ground black pepper", "black pepper"),
    ("4 boneless skinless chicken breasts", "chicken breast"),
    ("flat-leaf parsley, roughly chopped", "fresh parsley"),
    ("3 tablespoons unsalted butter, softened", "butter"),
    ("kosher salt and freshly ground pepper", "kosher salt"),
    ("grated Parmigiano-Reggiano", "parmesan cheese"),
    ("1/2 cup heavy cream", "heavy cream"),
    ("2 cups all-purpose flour", "all-purpose flour"),
    ("2 tablespoons whole wheat flour", "whole wheat flour"),
    ("1 cup whole milk", "whole milk"),
    ("1/2 cup brown sugar, packed", "brown sugar"),
    ("1 cup frozen peas", "frozen peas"),
    ("2 cups chicken stock", "chicken stock"),
    ("1 tablespoon sesame oil", "sesame oil"),
    ("2 tablespoons soy sauce", "soy sauce"),
    ("1 bunch scallions, thinly sliced", "scallion"),
    ("juice of 1 lemon", "lemon"),
    ("1 pound ground beef", "ground beef"),
    ("1 large red pepper", "bell pepper"),
    ("1 teaspoon red pepper flakes", "red pepper flakes"),
    # Journal strings. Each one was "Couldn't identify" after 74918fc.
    ("1 cup long-grain white rice (uncooked)", "white rice"),
    ("1 medium white or yellow onion, finely diced", "yellow onion"),
    ("1 tbsp cornflour / corn starch", "cornstarch"),
    ("1/2 tsp baking soda / bi-carb", "baking soda"),
    ("Dash of white pepper ((or black))", "black pepper"),
    ("2 large egg yolks", "eggs"),
    ("1 (28-ounce) can crushed, or finely diced tomatoes", "canned crushed tomatoes"),
    ("6 oz bittersweet chocolate or semisweet chocolate chips", "chocolate chips"),
    ("2-3 tsp coconut sugar (or other sweetener)", "coconut sugar"),
    ("4 (6- to 8-oz.) boneless, skinless chicken breasts", "chicken breast"),
    ("Lemon wedges, for serving", "lemon"),
    ("1 can puréed tomatoes", "canned crushed tomatoes"),
    ("2 tsp paprika", "paprika"),
]

# The pairs that distinguish a preserved product from its fresh counterpart.
# These share a token set and are separable only by word order and by refusing
# to strip catalog-meaningful words.
CANNED_VS_FRESH_CASES = [
    ("1 (28-ounce) can crushed tomatoes", "canned crushed tomatoes"),
    ("one 14.5 ounce can diced tomatoes", "canned diced tomatoes"),
    ("1 can diced tomatoes, drained", "canned diced tomatoes"),
    ("2 large tomatoes, diced", "tomato"),
    ("3 tomatoes, roughly chopped", "tomato"),
    ("1 can black beans, rinsed and drained", "black beans"),
    ("1 can of tuna, drained", "canned tuna"),
]


@pytest.fixture
def matcher(seeded_session: Session) -> IngredientMatcher:
    return IngredientMatcher(seeded_session)


@pytest.mark.parametrize(("text", "expected"), RECIPE_CASES)
def test_matches_recipe_lines(matcher: IngredientMatcher, text: str, expected: str) -> None:
    result = matcher.match(text)
    assert result.name == expected, f"{text!r} -> {result.name!r}"
    assert result.confidence >= AUTO_ACCEPT


@pytest.mark.parametrize(("text", "expected"), CANNED_VS_FRESH_CASES)
def test_preserved_and_fresh_forms_do_not_collapse(
    matcher: IngredientMatcher, text: str, expected: str
) -> None:
    """Canned and fresh are not substitutable; conflating them corrupts the pantry."""
    result = matcher.match(text)
    assert result.name == expected, f"{text!r} -> {result.name!r}"


def test_catalog_words_survive_noise_stripping(matcher: IngredientMatcher) -> None:
    """A word used in any ingredient name is identity-bearing and must not be stripped."""
    protected = matcher._protected
    for word in ("crushed", "diced", "ground", "whole", "frozen", "brown", "heavy"):
        assert word in protected
        assert strip_noise(f"{word} tomatoes", protected).startswith(word)

    # ...while words the catalog never uses are still stripped as noise.
    stripped = strip_noise("finely chopped fresh parsley, roughly torn", protected)
    for generic in ("finely", "roughly", "torn"):
        assert generic not in stripped
    assert "parsley" in stripped


def test_head_segment_splits_product_from_preparation() -> None:
    assert head_segment("2 large tomatoes, diced") == "2 large tomatoes"
    assert head_segment("1 can diced tomatoes, drained") == "1 can diced tomatoes"
    # No comma: the whole line is the product.
    assert head_segment("1 (28-ounce) can crushed tomatoes") == "1 (28-ounce) can crushed tomatoes"
    # A leading comma would leave nothing useful, so fall back to the full line.
    assert head_segment(", drained") == ", drained"


def test_unmatchable_text_returns_no_match(matcher: IngredientMatcher) -> None:
    for text in ("", "   ", "xyzzy quux fnord"):
        assert not matcher.match(text).is_match


@pytest.mark.parametrize(
    "text",
    [
        "1 Tbsp sake",
        "ground coffee",
        "ginger snaps",
        "deviled egg",
        "1 cup bean sprouts",
        "2-3 fresh green chilies",
    ],
)
def test_a_shared_word_is_not_another_food(matcher: IngredientMatcher, text: str) -> None:
    """token_set_ratio scores a shared modifier as a perfect match."""
    assert not matcher.match(text).is_match


@pytest.mark.parametrize(
    "text",
    [
        "1 cup cream",
        "1 cup grated cheese",
        "1 lb chicken",
        "1 lb beef",
        "1 can beans",
        "1 cup coconut",
        "2 tbsp vinegar",
        "1 cup apple juice",
        "1/2 cup cherry juice",
    ],
)
def test_a_general_name_is_a_question_not_one_of_its_kinds(
    matcher: IngredientMatcher, text: str
) -> None:
    """Cream is not sour cream. Guessing would debit the wrong food when it is cooked."""
    assert not matcher.match(text).is_match


@pytest.mark.parametrize(
    ("text", "expected"),
    [("juice of 1 lemon", "lemon"), ("2 tbsp lime juice", "lime"), ("3 egg whites", "eggs")],
)
def test_a_squeezed_fruit_or_part_of_an_egg_is_the_whole_one(
    matcher: IngredientMatcher, text: str, expected: str
) -> None:
    assert matcher.match(text).name == expected


def test_white_onion_is_not_silently_yellow(matcher: IngredientMatcher) -> None:
    """The onion line names both. A line that only says white onion does not."""
    assert not matcher.match("1 medium white onion").is_match


def test_a_typed_name_is_exact(matcher: IngredientMatcher, seeded_session: Session) -> None:
    """'This is' / 'Wrong match' must not fuzzy back onto the row being corrected."""
    paprika = matcher.match_exact("paprika")
    smoked = matcher.match_exact("smoked paprika")
    assert paprika.name == "paprika"
    assert paprika.method == MatchMethod.NAME_EXACT
    assert smoked.name == "smoked paprika"
    assert smoked.ingredient_id != paprika.ingredient_id
    assert not matcher.match_exact("no such spice").is_match

    # A seed alias left over from when smoked paprika was an alias of paprika.
    paprika_id = paprika.ingredient_id
    assert paprika_id is not None
    matcher.learn("smoked paprika", paprika_id, source=AliasSource.SEED)
    seeded_session.flush()
    assert matcher.match_exact("smoked paprika").name == "smoked paprika"
    assert IngredientMatcher(seeded_session).match_exact("smoked paprika").name == "smoked paprika"


def _alias_owners(session: Session, text: str) -> set[int]:
    from souschef.models.ingredient import IngredientAlias

    return set(
        session.scalars(
            select(IngredientAlias.ingredient_id).where(IngredientAlias.normalized_text == text)
        )
    )


def test_reseeding_prunes_a_dropped_seed_alias_and_keeps_a_taught_one(
    matcher: IngredientMatcher, seeded_session: Session
) -> None:
    """An upgraded database still holds seed aliases the seed file no longer lists."""
    from souschef.core.seeding import seed_ingredients

    paprika_id = matcher.match_exact("paprika").ingredient_id
    matcher.learn("smoked paprika", paprika_id, source=AliasSource.SEED)
    matcher.learn("pimenton", paprika_id, source=AliasSource.MANUAL)
    seeded_session.flush()

    seed_ingredients(seeded_session)

    assert paprika_id not in _alias_owners(seeded_session, "smoked paprika")
    assert _alias_owners(seeded_session, "pimenton") == {paprika_id}

    # A correction the user actually made does outrank the catalog name.
    matcher.learn("smoked paprika", paprika_id, source=AliasSource.MANUAL)
    seeded_session.flush()
    assert matcher.match_exact("smoked paprika").name == "paprika"
    assert IngredientMatcher(seeded_session).match_exact("smoked paprika").name == "paprika"


def test_an_imports_own_guess_is_never_taken_as_vocabulary(
    matcher: IngredientMatcher, seeded_session: Session
) -> None:
    """A database can hold guesses an import stored, some seen often enough to look confirmed."""
    paprika_id = matcher.match_exact("paprika").ingredient_id
    assert paprika_id is not None
    for text in ("smoked paprika", "mystery dust"):
        for _ in range(3):
            matcher.learn(text, paprika_id, source=AliasSource.RECIPE)
    seeded_session.flush()

    fresh = IngredientMatcher(seeded_session)
    assert fresh.match_exact("smoked paprika").name == "smoked paprika"
    assert not fresh.match("mystery dust").is_match


def test_importing_teaches_the_matcher_nothing(seeded_session: Session, owner: int) -> None:
    from souschef.core.recipes import create_manual_recipe

    before = len(seeded_session.scalars(select(IngredientAlias)).all())
    create_manual_recipe(
        seeded_session, owner, title="Eggs", servings=1, total_minutes=None, source_url=None,
        ingredient_lines=["2 large eggs, beaten"], instructions=None,
    )
    assert len(seeded_session.scalars(select(IngredientAlias)).all()) == before


def test_learning_is_idempotent(matcher: IngredientMatcher, seeded_session: Session) -> None:
    ing_id = matcher._by_name["olive oil"]
    first = matcher.learn("fancy oil", ing_id, source=AliasSource.MANUAL)
    seeded_session.flush()
    second = matcher.learn("fancy oil", ing_id, source=AliasSource.MANUAL)
    seeded_session.flush()

    assert first.id == second.id
    assert second.times_confirmed == 2


def test_normalize_is_stable() -> None:
    assert normalize("Extra-Virgin Olive Oil!") == "extra virgin olive oil"
    assert normalize("  MULTIPLE   SPACES  ") == "multiple spaces"
    assert normalize("") == ""


@pytest.mark.parametrize(
    ("line", "food"),
    [
        ("2 tins chopped tomatoes", "canned diced tomatoes"),
        ("2 chopped tomatoes", "tomato"),
        ("6 bone-in, skin-on chicken thighs", "chicken thigh"),
        ("1 bunch of fresh oregano", "fresh oregano"),
        ("1 tsp oregano", "dried oregano"),
        ("2 stock cubes", "stock cube"),
    ],
)
def test_the_form_of_a_food_decides_which_food_it_is(
    seeded_session: Session, line: str, food: str
) -> None:
    match = parse_and_match(line, IngredientMatcher(seeded_session)).match
    assert match is not None
    assert match.name == food
