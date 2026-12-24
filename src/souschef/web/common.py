"""Helpers shared by more than one router."""

from __future__ import annotations

from datetime import date, timedelta

from fastapi import HTTPException, Request
from sqlalchemy.orm import Session

from souschef import logconfig
from souschef.config import local_today
from souschef.core.inventory import PantryView
from souschef.core.units import smallest_stock
from souschef.models import AppSetting, MealPlanEntry, Recipe, ShoppingList, User
from souschef.planning.shopping import build_shopping_list
from souschef.web.forms import whole_number

PLAN_DAYS = 10
# Uncooked meals stay visible this long, and a cook can be logged back this far.
PAST_DAYS = 7
# The ``AppSetting`` key. There is one kitchen, so it is not a column on the account.
HOUSEHOLD_SIZE = "household_size"

log = logconfig.get_logger("souschef.web")


def is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def on_hand(view: PantryView) -> bool:
    return not view.is_staple and view.quantity >= smallest_stock(view.ingredient.base_unit)


def horizon() -> tuple[date, date]:
    today = local_today()
    return today, today + timedelta(days=PLAN_DAYS - 1)


def sync_shopping(db: Session, user_id: int) -> ShoppingList:
    start, end = horizon()
    return build_shopping_list(db, user_id, covers_from=start, covers_to=end)


def owned[Row: (Recipe, MealPlanEntry)](
    db: Session, model: type[Row], obj_id: int, user: User, what: str
) -> Row:
    """Fetch a user-owned row by id, or 404.

    "Belongs to someone else" and "does not exist" deliberately return the same
    404. Distinguishing them would let one user probe which ids are real in
    another user's kitchen, and there is nothing useful to do with the
    difference anyway.
    """
    obj = db.get(model, obj_id)
    if obj is None or obj.user_id != user.id:
        raise HTTPException(status_code=404, detail=f"No such {what}")
    return obj


def request_hostname(request: Request) -> str:
    """The Host header without its port, lowercased; bracketed IPv6 loses its brackets."""
    host = request.headers.get("host", "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def household_size(db: Session) -> int | None:
    setting = db.get(AppSetting, HOUSEHOLD_SIZE)
    return whole_number(setting.value) if setting is not None and setting.value else None


def default_servings(db: Session, recipe: Recipe) -> int:
    """Where a new plan or cook starts: this recipe's last batch, else the household."""
    return recipe.last_servings or household_size(db) or recipe.servings or 4
