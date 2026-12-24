"""The "Cooked X" and "Set X" messages, with their Undo."""

from __future__ import annotations

from sqlalchemy.orm import Session

from souschef.models import (
    CanonicalIngredient,
    Cook,
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    Recipe,
    User,
)
from souschef.web.templating import stock_amount, viewer_units


def cook_toast(db: Session, user: User, cook_id: int, return_to: str) -> dict | None:
    """The "Cooked X" toast with its Undo, for one of this user's live cooks."""
    if not cook_id:
        return None
    cook = db.get(Cook, cook_id)
    if cook is None or cook.user_id != user.id or cook.undone_at is not None:
        return None
    recipe = db.get(Recipe, cook.recipe_id)
    if recipe is None:
        return None
    return {
        "message": f"Cooked {recipe.title}",
        "undo": f"/recipes/{recipe.id}/cooks/{cook.id}/undo",
        "return_to": return_to,
    }


def skip_toast(db: Session, user: User, entry_id: int, return_to: str) -> dict | None:
    """The "Skipped X" toast with its Undo, for one of this user's skipped meals."""
    entry = db.get(MealPlanEntry, entry_id) if entry_id else None
    if entry is None or entry.user_id != user.id or entry.skipped_at is None:
        return None
    title = entry.recipe.title if entry.recipe is not None else entry.freeform_title
    return {
        "message": f"Skipped {title}",
        "undo": f"/plan/{entry.id}/unskip",
        "return_to": return_to,
    }


def change_toast(db: Session, user: User, event_id: int) -> dict | None:
    """The undo toast for one of this user's live stock edits.

    The words come from the ledger row, never from text in the URL. A voided
    event, or one that belongs to someone else, says nothing.
    """
    if not event_id:
        return None
    event = db.get(InventoryEvent, event_id)
    if event is None or event.user_id != user.id or event.voided_at is not None:
        return None
    ingredient = db.get(CanonicalIngredient, event.ingredient_id)
    if ingredient is None:
        return None
    name = ingredient.name
    system, show_alt = viewer_units(user)
    if event.reason == EventReason.CONFIRM:
        message = f"Confirmed {name}"
    elif event.reason == EventReason.MANUAL:
        level = stock_amount(event.resulting_quantity, ingredient, system, show_alt)
        message = f"Set {name} to {level}"
    elif event.reason == EventReason.PURCHASE:
        added = stock_amount(event.delta, ingredient, system, show_alt)
        message = f"Added {added} {name}"
    else:
        return None
    return {"message": message, "event_id": event.id}


def unlikely_amount_question(user: User, ingredient: CanonicalIngredient, quantity: float) -> str:
    amount = stock_amount(quantity, ingredient, *viewer_units(user))
    return f"{ingredient.name.capitalize()}: {amount}. Is that right?"
