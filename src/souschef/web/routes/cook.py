"""Routes: cook."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from souschef.config import local_today
from souschef.core.catalog import find_ingredient
from souschef.core.cooking import record_cook, same_amount_of, undo_cook
from souschef.core.inventory import known_ingredient_ids, pantry_view, physical_of
from souschef.core.recipes import recipe_requirements, split_leading_amount
from souschef.core.units import (
    entry_unit,
    format_entry_amount,
    parse_amount,
    resolve_entry_unit,
    to_base,
)
from souschef.db import get_db
from souschef.models import CanonicalIngredient, Cook, MealPlanEntry, Recipe, User
from souschef.models.recipe import MAX_SERVINGS
from souschef.web import auth
from souschef.web.common import PAST_DAYS, default_servings, owned, sync_shopping
from souschef.web.forms import form_text, posted_form, safe_next, whole_number
from souschef.web.templating import render

router = APIRouter()


def _cook_dates(today: date | None = None) -> list[date]:
    """Today, then back through the days a missed cook can still be logged."""
    today = today or local_today()
    return [today - timedelta(days=offset) for offset in range(PAST_DAYS + 1)]


def _parse_cook_date(raw: str, today: date | None = None) -> date | None:
    text = raw.strip()
    if not text:
        return None
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return None
    if day not in set(_cook_dates(today)):
        return None
    return day


def _cook_when(cooked_on: date) -> datetime:
    if cooked_on >= local_today():
        return datetime.now(UTC)
    noon = datetime.min.time().replace(hour=12)
    return datetime.combine(cooked_on, noon, tzinfo=UTC)


def _open_plan_entry(db: Session, user_id: int, recipe_id: int, day: date) -> MealPlanEntry | None:
    """That day's still-open plan entry for this recipe, if the cook should close it."""
    return db.scalar(
        select(MealPlanEntry)
        .where(
            MealPlanEntry.user_id == user_id,
            MealPlanEntry.recipe_id == recipe_id,
            MealPlanEntry.plan_date == day,
            MealPlanEntry.cooked_at.is_(None),
            MealPlanEntry.skipped_at.is_(None),
        )
        .order_by(MealPlanEntry.id)
    )


@dataclass(frozen=True)
class _Slot:
    """What one of the recipe's foods takes off the pantry: itself, or what was used instead.

    The recipe's own food names the form fields, so two foods swapped for the same one
    stay apart.
    """

    asked: CanonicalIngredient
    food: CanonicalIngredient | None
    name: str
    # Base units of ``food``, or 0 when the recipe doesn't say or it can't be converted.
    quantity: float
    # Without a count there is no level to subtract from, so cooking leaves it alone.
    counted: bool
    have: float

    @property
    def id(self) -> int:
        return self.asked.id

    @property
    def swapped(self) -> bool:
        return self.food is not self.asked

    @property
    def short(self) -> bool:
        return self.counted and self.quantity > self.have + 1e-6


def _slots(
    db: Session, user: User, recipe: Recipe, servings: int, swaps: dict[int, str]
) -> dict[int, _Slot]:
    """Every food the recipe names, less the ones always in the kitchen."""
    foods: dict[int, CanonicalIngredient] = {}
    amounts: dict[int, float] = {}
    for req in recipe_requirements(db, recipe, servings=servings).requirements:
        if req.is_staple:
            continue
        foods[req.ingredient.id] = req.ingredient
        amounts[req.ingredient.id] = amounts.get(req.ingredient.id, 0.0) + max(0.0, req.quantity)
    levels = {view.ingredient.id: view.quantity for view in pantry_view(db, user.id)}
    known = known_ingredient_ids(db, user.id)

    slots: dict[int, _Slot] = {}
    for asked_id, asked in foods.items():
        name = swaps.get(asked_id, "")
        food = find_ingredient(db, name) if name else asked
        slots[asked_id] = _Slot(
            asked=asked,
            food=food,
            name=food.name if food is not None else name,
            quantity=same_amount_of(food, asked, amounts[asked_id]) if food is not None else 0.0,
            counted=food is not None and not food.is_staple and food.id in known,
            have=levels.get(food.id, 0.0) if food is not None else 0.0,
        )
    return slots


@dataclass(frozen=True)
class _CookLine:
    """One recipe line in its own words, with the pantry row it draws on beside it."""

    text: str
    # The number that rescales with servings, split from the words after it.
    lead: float | None
    slot: _Slot | None
    untracked: bool

    @property
    def has_fixed_figures(self) -> bool:
        return self.lead is None and any(character.isnumeric() for character in self.text)


def _recipe_lines(recipe: Recipe, slots: dict[int, _Slot]) -> list[_CookLine]:
    lines: list[_CookLine] = []
    shown: set[int] = set()
    for line in recipe.ingredients:
        lead, text = split_leading_amount(line) or (None, line.raw_text)
        slot = slots.get(line.ingredient_id or 0) if not line.is_ignored else None
        # Two lines of butter are one amount off the pantry, so it sits on the first.
        first = slot is not None and slot.id not in shown
        if slot is not None:
            shown.add(slot.id)
        lines.append(
            _CookLine(
                text=text,
                lead=lead,
                slot=slot if first else None,
                untracked=not line.is_ignored
                and (slot is None or not slot.counted)
                and not (line.ingredient and line.ingredient.is_staple),
            )
        )
    return lines


def _cook_page(
    request: Request,
    db: Session,
    user: User,
    recipe: Recipe,
    *,
    plan_entry: MealPlanEntry | None = None,
    servings: int = 0,
    swaps: dict[int, str] | None = None,
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    planned = plan_entry.servings if plan_entry else 0
    servings = servings or planned or default_servings(db, recipe)
    servings = min(max(servings, 1), MAX_SERVINGS)
    slots = _slots(db, user, recipe, servings, swaps or {})

    today = local_today()
    cooked_on = today
    if plan_entry is not None and plan_entry.plan_date in set(_cook_dates(today)):
        cooked_on = plan_entry.plan_date
    return render(
        request,
        "cook_preview.html",
        status_code=status_code,
        recipe=recipe,
        slots=list(slots.values()),
        lines=_recipe_lines(recipe, slots),
        scale=servings / recipe.servings if recipe.servings else 1.0,
        servings=servings,
        entry=plan_entry,
        cook_dates=_cook_dates(today),
        cooked_on=cooked_on,
        today=today,
        error=error,
        short_count=sum(1 for slot in slots.values() if slot.short),
        max_servings=MAX_SERVINGS,
    )


@router.get("/recipes/{recipe_id}/cook/swap/{ingredient_id}", response_class=HTMLResponse)
def swap_food(
    request: Request,
    recipe_id: int,
    ingredient_id: int,
    food: str = "",
    servings: int = Query(1, ge=1, le=MAX_SERVINGS),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    """One food's amount and box, for ``food`` instead. Blank goes back to the recipe's own."""
    recipe = owned(db, Recipe, recipe_id, user, "recipe")
    slots = _slots(db, user, recipe, servings, {ingredient_id: food.strip()})
    if ingredient_id not in slots:
        raise HTTPException(status_code=404, detail="No such ingredient")
    return render(request, "cook_swap.html", slot=slots[ingredient_id], servings=servings)


@router.get("/recipes/{recipe_id}/cook", response_class=HTMLResponse)
def cook_preview(
    request: Request,
    recipe_id: int,
    entry: int = 0,
    servings: int = 0,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    recipe = owned(db, Recipe, recipe_id, user, "recipe")
    plan_entry = None
    if entry:
        plan_entry = owned(db, MealPlanEntry, entry, user, "plan entry")
        if plan_entry.recipe_id != recipe.id:
            raise HTTPException(status_code=404, detail="No such plan entry")
    return _cook_page(request, db, user, recipe, plan_entry=plan_entry, servings=servings)


class CookFormError(ValueError):
    """A field on the cook form the page can show a message for."""


@dataclass(frozen=True)
class _PostedAmounts:
    """Per-ingredient amounts from the cook form, in base units, with why each differs."""

    used: dict[int, float]
    notes: dict[int, str]


def _fields_by_ingredient(form: FormData, prefix: str) -> dict[int, str]:
    found: dict[int, str] = {}
    for key in form:
        ingredient_id = whole_number(key.removeprefix(prefix)) if key.startswith(prefix) else None
        if ingredient_id is not None:
            found[ingredient_id] = form_text(form, key)
    return found


def _is_the_box_as_shown(
    amount: float, unit: str, suggested: float, ingredient: CanonicalIngredient, system: str
) -> bool:
    if not suggested or unit != entry_unit(ingredient, system, suggested):
        return False
    typed = f"{amount:.6f}".rstrip("0").rstrip(".") or "0"
    return typed == format_entry_amount(suggested, ingredient, system)


def _posted_amounts(db: Session, form: FormData, system: str) -> _PostedAmounts | None:
    """What the cook says they used, or None when the form listed no amounts.

    ``proposed_*`` is the recipe's exact amount in base units, and ``qty_*`` is the box, which
    shows it rounded for the kitchen. A box that was not sent, or still holds the rounded
    figure, uses the exact one: debiting the figure on show turned half a tin into a whole
    one. A cleared box debits nothing. ``swap_*`` names the food used instead, and the box
    is then an amount of that food.
    """
    proposed = _fields_by_ingredient(form, "proposed_")
    posted = _fields_by_ingredient(form, "qty_")
    swaps = _fields_by_ingredient(form, "swap_")
    if not proposed and not posted and not swaps:
        return None
    units = _fields_by_ingredient(form, "unit_")
    used: dict[int, float] = {}
    notes: dict[int, str] = {}
    for asked_id in proposed.keys() | posted.keys():
        asked = db.get(CanonicalIngredient, asked_id)
        ingredient = find_ingredient(db, swaps[asked_id]) if asked_id in swaps else asked
        text = posted.get(asked_id)
        if asked is None or ingredient is None or text == "":
            continue
        why = [f"used instead of {asked.name}"] if ingredient is not asked else []
        try:
            suggested = parse_amount(proposed[asked_id]) if proposed.get(asked_id) else 0
            base = suggested
            if text is not None:
                amount = parse_amount(text)
                if amount < 0:
                    raise CookFormError("Amount has to be zero or more.")
                unit = resolve_entry_unit(ingredient, system, units.get(asked_id))
                if not _is_the_box_as_shown(amount, unit, suggested, ingredient, system):
                    base = to_base(amount, unit, physical_of(ingredient))
                    if suggested:
                        why.append(f"cook adjust: proposed {suggested:g}, used {base:g}")
        except ValueError as exc:
            raise CookFormError(f"{ingredient.name}: {exc}") from exc
        used[ingredient.id] = used.get(ingredient.id, 0.0) + base
        if why:
            notes[ingredient.id] = "; ".join([*filter(None, [notes.get(ingredient.id)]), *why])
    return _PostedAmounts(used, notes)


def _live_cook_of(db: Session, entry: MealPlanEntry) -> Cook | None:
    return db.scalar(
        select(Cook)
        .where(Cook.plan_entry_id == entry.id, Cook.undone_at.is_(None))
        .order_by(Cook.id.desc())
    )


def _after_cook(recipe: Recipe, cook: Cook | None, back: str) -> RedirectResponse:
    """Plan and Home log a past meal in one tap and stay put, with a toast to undo it."""
    if not back:
        return RedirectResponse(f"/recipes/{recipe.id}?cooked=1", status_code=303)
    target = safe_next(back)
    if cook is not None:
        target += f"{'&' if '?' in target else '?'}cooked_cook={cook.id}"
    return RedirectResponse(target, status_code=303)


@router.post("/recipes/{recipe_id}/cooked")
def mark_cooked(
    request: Request,
    recipe_id: int,
    form: FormData = Depends(posted_form),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    recipe = owned(db, Recipe, recipe_id, user, "recipe")
    back = form_text(form, "next")
    plan_entry = None
    if entry_text := form_text(form, "entry_id"):
        plan_entry = owned(db, MealPlanEntry, whole_number(entry_text) or 0, user, "plan entry")
        if plan_entry.recipe_id != recipe.id:
            raise HTTPException(status_code=404, detail="No such plan entry")
        if plan_entry.cooked_at is not None:
            # A second tap or a resent form. The meal is already off the pantry.
            return _after_cook(recipe, _live_cook_of(db, plan_entry), back)

    servings = 0
    try:
        if servings_text := form_text(form, "servings"):
            posted_servings = whole_number(servings_text)
            if posted_servings is None:
                raise CookFormError(f"Servings is a whole number from 1 to {MAX_SERVINGS}.")
            servings = min(posted_servings, MAX_SERVINGS)
        cooked_on = local_today()
        if date_text := form_text(form, "cooked_on"):
            chosen = _parse_cook_date(date_text)
            if chosen is None:
                raise CookFormError("Pick a day from today back to a week ago.")
            cooked_on = chosen
        amounts = _posted_amounts(db, form, user.unit_system or "us")
    except CookFormError as exc:
        return _cook_page(
            request, db, user, recipe,
            plan_entry=plan_entry, servings=servings, swaps=_fields_by_ingredient(form, "swap_"),
            error=str(exc), status_code=400,
        )
    if amounts is None:
        requirements = recipe_requirements(db, recipe, servings=servings or None)
        amounts = _PostedAmounts(requirements.as_map(), {})

    # Without an entry_id the day on the form decides which plan entry closes,
    # so logging Thursday from the recipe page still attaches to Thursday.
    cook = record_cook(
        db,
        user.id,
        recipe,
        amounts.used,
        when=_cook_when(cooked_on),
        servings=servings,
        plan_entry=plan_entry or _open_plan_entry(db, user.id, recipe.id, cooked_on),
        notes=amounts.notes,
    )
    if servings:
        recipe.last_servings = servings
    db.flush()
    sync_shopping(db, user.id)
    return _after_cook(recipe, cook, back)


@router.post("/recipes/{recipe_id}/cooks/{cook_id}/undo")
def undo_marked_cook(
    recipe_id: int,
    cook_id: int,
    next_path: str = Form("", alias="next"),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    recipe = owned(db, Recipe, recipe_id, user, "recipe")
    cook = db.get(Cook, cook_id)
    if cook is None or cook.user_id != user.id or cook.recipe_id != recipe.id:
        raise HTTPException(status_code=404, detail="No such cook")
    undo_cook(db, user.id, cook.id)
    sync_shopping(db, user.id)
    target = safe_next(next_path) if next_path.strip() else f"/recipes/{recipe.id}"
    return RedirectResponse(target, status_code=303)
