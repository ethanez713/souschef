"""Pantry changes an AI proposed: hold them, and apply the ones a person accepts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.core.catalog import create_ingredient
from souschef.core.inventory import (
    confirm_level,
    get_or_create_item,
    is_unlikely_amount,
    physical_of,
    set_level,
    use_share,
    void_events,
)
from souschef.core.matching import IngredientMatcher
from souschef.core.suggestion_format import GONE, HAVE, MOST_WAITING, Change, FormatError
from souschef.core.units import (
    InputUnitError,
    NeedsPackage,
    UnitConversionError,
    base_unit_for,
    count_noun_measure,
    parse_input_unit,
    resolve_entry,
    smallest_stock,
    to_base,
)
from souschef.models import (
    CanonicalIngredient,
    InventoryEvent,
    PantryItem,
    PantrySuggestion,
    StorageLocation,
)
from souschef.models.base import utcnow


@dataclass(frozen=True)
class Reading:
    """What a suggestion means against the pantry as it is."""

    suggestion: PantrySuggestion
    # Not saved anywhere yet when ``is_new``.
    ingredient: CanonicalIngredient
    is_new: bool = False
    # In base units. None for food that is gone, and for "have it" with no amount.
    level: float | None = None
    held: float = 0.0
    # What a person has to settle before it can be accepted.
    question: str = ""
    # The question is only "is that right?", so accepting from the form answers it.
    unlikely: bool = False


def save_suggestions(
    session: Session, user_id: int, source: str, changes: Sequence[Change]
) -> list[PantrySuggestion]:
    if len(waiting(session, user_id)) + len(changes) > MOST_WAITING:
        raise FormatError("Too many suggestions are waiting. Accept or skip some first.")
    rows = [
        PantrySuggestion(
            user_id=user_id, source=source, food=change.food, status=change.status,
            amount=change.amount, unit=change.unit, place=change.place, note=change.note,
        )
        for change in changes
    ]
    session.add_all(rows)
    session.flush()
    return rows


def waiting(session: Session, user_id: int) -> list[PantrySuggestion]:
    return list(
        session.scalars(
            select(PantrySuggestion)
            .where(PantrySuggestion.user_id == user_id, PantrySuggestion.resolved_at.is_(None))
            .order_by(PantrySuggestion.id)
        )
    )


def latest_waiting(session: Session, user_id: int) -> list[PantrySuggestion]:
    """The last word on each food: an AI that looks again repeats itself."""
    newest = {row.food.casefold(): row for row in waiting(session, user_id)}
    return sorted(newest.values(), key=lambda row: row.id)


def read(session: Session, suggestions: Sequence[PantrySuggestion]) -> list[Reading]:
    if not suggestions:
        return []
    matcher = IngredientMatcher(session)
    found = [matcher.match_exact(row.food).ingredient_id for row in suggestions]
    known = {
        food.id: food
        for food in session.scalars(
            select(CanonicalIngredient).where(CanonicalIngredient.id.in_(set(found) - {None}))
        )
    }
    held = {
        item.ingredient_id: item.quantity
        for item in session.scalars(
            select(PantryItem).where(
                PantryItem.user_id == suggestions[0].user_id, PantryItem.ingredient_id.in_(known)
            )
        )
    }
    return [
        _read(row, known.get(food or 0), held.get(food or 0, 0.0))
        for row, food in zip(suggestions, found, strict=True)
    ]


def _read(
    suggestion: PantrySuggestion, known: CanonicalIngredient | None, held: float
) -> Reading:
    ingredient = known or CanonicalIngredient(name=suggestion.food, base_unit="count")
    reading = Reading(suggestion, ingredient, is_new=known is None, held=held)
    if suggestion.status == GONE:
        return reading
    if suggestion.amount is None:
        there = held >= smallest_stock(ingredient.base_unit)
        return reading if there else replace(reading, question="How much is there?")
    try:
        if known is None:
            ingredient.base_unit = _base_unit_of_new(suggestion.unit)
        level = _in_base_units(suggestion, ingredient)
    except NeedsPackage as exc:
        question = f"How much is in one {exc.word}? Enter an amount like 12 oz."
        return replace(reading, question=question)
    except (InputUnitError, UnitConversionError) as exc:
        return replace(reading, question=str(exc))
    if is_unlikely_amount(ingredient, level):
        return replace(
            reading, level=level, question="That is a lot. Is it right?", unlikely=True
        )
    return replace(reading, level=level)


def _base_unit_of_new(unit: str | None) -> str:
    measure, pack = parse_input_unit(unit)
    if pack and pack != "dozen":
        raise NeedsPackage(pack)
    return base_unit_for(measure or "count")


def _in_base_units(suggestion: PantrySuggestion, ingredient: CanonicalIngredient) -> float:
    amount, unit = suggestion.amount or 0.0, suggestion.unit
    if count_noun_measure(unit, ingredient.count_noun):
        unit = "count"
    resolved = resolve_entry(
        amount, unit, package_qty=ingredient.package_qty, package_unit=ingredient.package_unit
    )
    if resolved.unit is None and ingredient.base_unit != "count":
        raise InputUnitError(f"{amount:g} of what? Add a unit.")
    return to_base(resolved.quantity, resolved.unit or "count", physical_of(ingredient))


def accept(session: Session, reading: Reading) -> InventoryEvent | None:
    """Write the change to the ledger. The caller has settled ``reading.question``."""
    suggestion, user_id = reading.suggestion, reading.suggestion.user_id
    ingredient = reading.ingredient
    event = None
    if suggestion.status == GONE:
        if reading.held > 0:
            event = use_share(session, user_id, ingredient, 1.0)
    elif reading.level is None:
        event = confirm_level(session, user_id, ingredient)
    else:
        if reading.is_new:
            ingredient = create_ingredient(
                session, suggestion.food, base_unit=ingredient.base_unit
            )
        _shelve(session, user_id, ingredient, suggestion.place, is_new=reading.held <= 0)
        event = set_level(session, user_id, ingredient, reading.level, guess=True)
    if event is not None:
        event.source_ref = f"suggestion:{suggestion.id}"
        event.note = f"suggested by {suggestion.source}"
    _resolve(session, suggestion, event)
    return event


def _shelve(
    session: Session,
    user_id: int,
    ingredient: CanonicalIngredient,
    place: str | None,
    *,
    is_new: bool,
) -> None:
    """Food already on a shelf stays where the user keeps it."""
    item = get_or_create_item(session, user_id, ingredient)
    if place and is_new:
        item.location = StorageLocation(place)


def skip(session: Session, suggestion: PantrySuggestion) -> None:
    _resolve(session, suggestion, None)


def _resolve(
    session: Session, suggestion: PantrySuggestion, event: InventoryEvent | None
) -> None:
    now = utcnow()
    for row in waiting(session, suggestion.user_id):
        if row.id <= suggestion.id and row.food.casefold() == suggestion.food.casefold():
            row.resolved_at = now
    suggestion.resolved_at = now
    suggestion.event_id = event.id if event is not None else None
    session.flush()


def undo(session: Session, user_id: int, suggestion_ids: Sequence[int]) -> int:
    """Put suggestions back to waiting and take their changes out of the pantry."""
    rows = session.scalars(
        select(PantrySuggestion).where(
            PantrySuggestion.user_id == user_id,
            PantrySuggestion.id.in_(suggestion_ids),
            PantrySuggestion.resolved_at.is_not(None),
        )
    ).all()
    void_events(session, user_id, [row.event_id for row in rows if row.event_id is not None])
    for row in rows:
        row.resolved_at = None
        row.event_id = None
    session.flush()
    return len(rows)


def reword(
    suggestion: PantrySuggestion, *, food: str, amount: float | None, unit: str | None
) -> None:
    """The person's own words for it, before accepting."""
    suggestion.food = food
    suggestion.amount = amount
    suggestion.unit = unit
    suggestion.status = HAVE
