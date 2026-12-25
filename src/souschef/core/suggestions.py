"""Pantry changes an AI proposed: hold them, and apply the ones a person accepts."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import groupby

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
    usual_pack,
    void_events,
)
from souschef.core.matching import IngredientMatcher, normalize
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

HOW_MUCH = "How much is there? Enter an amount like 12 oz."
HOW_MANY = "How many are there?"
SAME_AMOUNT = 0.02


@dataclass(frozen=True)
class Reading:
    """What the AI's looks at one food come to, against the pantry as it is."""

    # Everything waiting about this food, oldest first. Settling the reading settles it all.
    rows: tuple[PantrySuggestion, ...]
    # The rows of the last look that said anything, which is what is shown.
    seen: tuple[PantrySuggestion, ...]
    # The rows the amount is added up from. An earlier look's, when the last gave no amount.
    counted: tuple[PantrySuggestion, ...]
    # Not saved anywhere yet when ``is_new``.
    ingredient: CanonicalIngredient
    is_new: bool = False
    gone: bool = False
    # In base units. None for food that is gone, and for "still there" with no amount.
    level: float | None = None
    # ``level`` is one usual pack, because nobody said how much.
    assumed: bool = False
    held: float = 0.0
    # What a person has to settle before it can be accepted.
    question: str = ""
    # The question is only "is that right?", so accepting from the form answers it.
    unlikely: bool = False

    @property
    def suggestion(self) -> PantrySuggestion:
        return self.rows[-1]

    @property
    def foods(self) -> list[str]:
        """The AI's names for it: red and yellow pepper can both be bell pepper."""
        return list({plain_name(row.food): row.food for row in self.seen}.values())

    @property
    def is_same(self) -> bool:
        """Accepting it would leave the pantry as it is."""
        if self.question or self.assumed:
            return False
        if self.gone:
            return self.held <= 0
        return self.level is None or (
            self.held > 0 and abs(self.level - self.held) <= SAME_AMOUNT * self.held
        )


@dataclass(frozen=True)
class Applied:
    """A change that was accepted, for looking back over."""

    event: InventoryEvent
    ingredient: CanonicalIngredient
    suggestion_ids: tuple[int, ...]

    @property
    def before(self) -> float:
        return self.event.resulting_quantity - self.event.delta


def plain_name(food: str) -> str:
    return normalize(food) or food.strip().casefold()


def save_suggestions(
    session: Session, user_id: int, source: str, changes: Sequence[Change]
) -> list[PantrySuggestion]:
    if len(waiting(session, user_id)) + len(changes) > MOST_WAITING:
        raise FormatError("Too many suggestions are waiting. Accept or skip some first.")
    look = utcnow()
    rows = [
        PantrySuggestion(
            created_at=look, user_id=user_id, source=source, food=change.food, status=change.status,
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


def read_waiting(session: Session, user_id: int) -> list[Reading]:
    """One reading per food, however many looks and names it was suggested under."""
    rows = waiting(session, user_id)
    if not rows:
        return []
    matcher = IngredientMatcher(session)
    by_food: dict[int | str, list[PantrySuggestion]] = {}
    for row in rows:
        food = matcher.match_exact(row.food).ingredient_id or plain_name(row.food)
        by_food.setdefault(food, []).append(row)
    known, held = _pantry_of(session, user_id, [key for key in by_food if isinstance(key, int)])
    readings = [
        _read(
            tuple(group),
            known.get(food) if isinstance(food, int) else None,
            held.get(food, 0.0) if isinstance(food, int) else 0.0,
        )
        for food, group in by_food.items()
    ]
    return sorted(readings, key=lambda reading: reading.suggestion.id)


def read_as_typed(
    session: Session, reading: Reading, *, food: str, amount: float, unit: str | None
) -> Reading:
    """The person's own words for it, which replace everything the AI said."""
    row = reading.suggestion
    row.food, row.amount, row.unit, row.status = food, amount, unit, HAVE
    # A look of its own, so an undo does not add it to what the AI counted beside it.
    row.created_at = utcnow()
    found = IngredientMatcher(session).match_exact(food).ingredient_id
    known, held = _pantry_of(session, row.user_id, [found] if found else [])
    typed = _read((row,), known.get(found or 0), held.get(found or 0, 0.0))
    return replace(typed, rows=reading.rows)


def _pantry_of(
    session: Session, user_id: int, food_ids: Sequence[int]
) -> tuple[dict[int, CanonicalIngredient], dict[int, float]]:
    foods = session.scalars(
        select(CanonicalIngredient).where(CanonicalIngredient.id.in_(food_ids))
    )
    items = session.scalars(
        select(PantryItem).where(
            PantryItem.user_id == user_id, PantryItem.ingredient_id.in_(food_ids)
        )
    )
    return {food.id: food for food in foods}, {i.ingredient_id: i.quantity for i in items}


def _read(
    rows: tuple[PantrySuggestion, ...], known: CanonicalIngredient | None, held: float
) -> Reading:
    seen: tuple[PantrySuggestion, ...] = ()
    counted: tuple[PantrySuggestion, ...] = ()
    ran_out = False
    for _look, group in groupby(rows, key=_look_of):
        # An AI that lists one food twice in one place repeated itself. In two places, or
        # under two names, there is more of it.
        seen = tuple({(plain_name(row.food), row.place): row for row in group}.values())
        there = [row for row in seen if row.status == HAVE]
        measured = tuple(row for row in there if row.amount is not None)
        if not there:
            counted, ran_out = (), True
        elif measured:
            counted, ran_out = measured, False

    ingredient = known or CanonicalIngredient(name=rows[-1].food, base_unit="count")
    reading = Reading(rows, seen, counted, ingredient, is_new=known is None, held=held)
    if all(row.status == GONE for row in seen):
        return replace(reading, gone=True)
    if not counted:
        if held >= smallest_stock(ingredient.base_unit) and not ran_out:
            return reading
        pack = usual_pack(ingredient)
        if not pack:
            counted_food = known is not None and known.base_unit == "count"
            return replace(reading, question=HOW_MANY if counted_food else HOW_MUCH)
        return replace(reading, level=pack, assumed=True)
    try:
        if known is None:
            ingredient.base_unit = _base_unit_of_new(counted[0].unit)
        level = sum(_in_base_units(row, ingredient) for row in counted)
    except NeedsPackage as exc:
        question = f"How much is in one {exc.word}? Enter an amount like 12 oz."
        return replace(reading, question=question)
    except InputUnitError as exc:
        return replace(reading, question=str(exc))
    except UnitConversionError:
        return replace(reading, question=HOW_MUCH)
    if is_unlikely_amount(ingredient, level):
        return replace(
            reading, level=level, question="That is a lot. Is it right?", unlikely=True
        )
    return replace(reading, level=level)


def _look_of(row: PantrySuggestion) -> datetime:
    """An AI's reply is saved in one go, so its rows share their time."""
    return row.created_at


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


def accept(
    session: Session, reading: Reading, *, stated: bool = False
) -> InventoryEvent | None:
    """Write the change to the ledger. The caller has settled ``reading.question``.

    ``stated`` is for an amount the person typed. The AI's is an estimate.
    """
    suggestion, user_id = reading.suggestion, reading.suggestion.user_id
    ingredient = reading.ingredient
    event = None
    if reading.gone:
        if reading.held > 0:
            event = use_share(session, user_id, ingredient, 1.0)
    elif reading.level is None or (reading.is_same and not stated):
        event = confirm_level(session, user_id, ingredient)
    else:
        if reading.is_new:
            ingredient = create_ingredient(
                session, suggestion.food, base_unit=ingredient.base_unit
            )
        _shelve(session, user_id, ingredient, suggestion.place, is_new=reading.held <= 0)
        event = set_level(session, user_id, ingredient, reading.level, guess=not stated)
    if event is not None:
        event.source_ref = f"suggestion:{suggestion.id}"
        event.note = f"suggested by {suggestion.source}"
    _resolve(session, reading, event)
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


def skip(session: Session, reading: Reading) -> None:
    _resolve(session, reading, None)


def _resolve(session: Session, reading: Reading, event: InventoryEvent | None) -> None:
    now = utcnow()
    for row in reading.rows:
        row.resolved_at = now
        row.event_id = event.id if event is not None else None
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


def applied_since(session: Session, user_id: int, since: datetime) -> list[Applied]:
    """The last accepted change to each food, newest first."""
    found = session.execute(
        select(InventoryEvent, CanonicalIngredient, PantrySuggestion.id)
        .join(PantrySuggestion, PantrySuggestion.event_id == InventoryEvent.id)
        .join(CanonicalIngredient, CanonicalIngredient.id == InventoryEvent.ingredient_id)
        .where(
            InventoryEvent.user_id == user_id,
            InventoryEvent.voided_at.is_(None),
            InventoryEvent.delta != 0,
            PantrySuggestion.resolved_at >= since,
        )
        .order_by(InventoryEvent.id.desc(), PantrySuggestion.id)
    ).all()
    last: dict[int, Applied] = {}
    for (event, ingredient), group in groupby(found, key=lambda row: (row[0], row[1])):
        change = Applied(event, ingredient, tuple(row_id for *_rest, row_id in group))
        last.setdefault(ingredient.id, change)
    return list(last.values())
