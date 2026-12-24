"""Routes: cook."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from souschef.config import local_today
from souschef.core.cooking import record_cook, undo_cook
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
class _CookLine:
    """One recipe line in its own words, with the pantry row it draws on beside it."""

    text: str
    # The number that rescales with servings, split from the words after it.
    lead: float | None
    debit: dict | None
    unmeasured: bool
    untracked: bool

    @property
    def has_fixed_figures(self) -> bool:
        return self.lead is None and any(character.isnumeric() for character in self.text)


def _recipe_lines(
    recipe: Recipe, debits: dict[int, dict], unmeasured: dict[int, CanonicalIngredient]
) -> list[_CookLine]:
    lines: list[_CookLine] = []
    shown: set[int] = set()
    for line in recipe.ingredients:
        lead, text = split_leading_amount(line) or (None, line.raw_text)
        food = line.ingredient_id
        # Two lines of butter are one amount off the pantry, so it sits on the first.
        first = food is not None and not line.is_ignored and food not in shown
        if food is not None and first:
            shown.add(food)
        lines.append(
            _CookLine(
                text=text,
                lead=lead,
                debit=debits.get(food) if food is not None and first else None,
                unmeasured=first and food in unmeasured,
                untracked=not line.is_ignored
                and food not in debits
                and food not in unmeasured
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
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    planned = plan_entry.servings if plan_entry else 0
    servings = servings or planned or default_servings(db, recipe)
    servings = min(max(servings, 1), MAX_SERVINGS)
    requirements = recipe_requirements(db, recipe, servings=servings)
    pantry = {v.ingredient.id: v for v in pantry_view(db, user.id)}
    known = known_ingredient_ids(db, user.id)

    scale = servings / recipe.servings if recipe.servings else 1.0
    debits: dict[int, dict] = {}
    unmeasured: dict[int, CanonicalIngredient] = {}
    for req in requirements.requirements:
        # Never counted means no level to subtract from, so cooking leaves it alone.
        if req.is_staple or req.ingredient.id not in known:
            continue
        if req.quantity <= 0:
            unmeasured[req.ingredient.id] = req.ingredient
            continue
        have = pantry[req.ingredient.id].quantity if req.ingredient.id in pantry else 0.0
        row = debits.setdefault(
            req.ingredient.id, {"ingredient": req.ingredient, "quantity": 0.0, "have": have}
        )
        row["quantity"] += req.quantity
    for row in debits.values():
        row["over"] = row["quantity"] > row["have"] + 1e-6
    for measured_id in debits:
        unmeasured.pop(measured_id, None)

    today = local_today()
    cooked_on = today
    if plan_entry is not None and plan_entry.plan_date in set(_cook_dates(today)):
        cooked_on = plan_entry.plan_date
    return render(
        request,
        "cook_preview.html",
        status_code=status_code,
        recipe=recipe,
        debits=list(debits.values()),
        unmeasured=list(unmeasured.values()),
        lines=_recipe_lines(recipe, debits, unmeasured),
        scale=scale,
        servings=servings,
        entry=plan_entry,
        cook_dates=_cook_dates(today),
        cooked_on=cooked_on,
        today=today,
        error=error,
        short_count=sum(1 for row in debits.values() if row["over"]),
        max_servings=MAX_SERVINGS,
    )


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


def _posted_amounts(db: Session, form: FormData, system: str) -> _PostedAmounts | None:
    """What the cook says they used, or None when the form listed no amounts.

    ``proposed_*`` is the recipe's exact amount in base units, and ``qty_*`` is the box, which
    shows it rounded for the kitchen. A box that was not sent, or still holds the rounded
    figure, uses the exact one: debiting the figure on show turned half a tin into a whole
    one. A cleared box debits nothing.
    """
    proposed = _fields_by_ingredient(form, "proposed_")
    posted = _fields_by_ingredient(form, "qty_")
    if not proposed and not posted:
        return None
    units = _fields_by_ingredient(form, "unit_")
    used: dict[int, float] = {}
    notes: dict[int, str] = {}
    for ingredient_id in proposed.keys() | posted.keys():
        ingredient = db.get(CanonicalIngredient, ingredient_id)
        text = posted.get(ingredient_id)
        if ingredient is None or text == "":
            continue
        try:
            suggested = parse_amount(proposed[ingredient_id]) if proposed.get(ingredient_id) else 0
            if text is None:
                used[ingredient_id] = suggested
                continue
            amount = parse_amount(text)
            if amount < 0:
                raise CookFormError("Amount has to be zero or more.")
            unit = resolve_entry_unit(ingredient, system, units.get(ingredient_id))
            base = to_base(amount, unit, physical_of(ingredient))
        except ValueError as exc:
            raise CookFormError(f"{ingredient.name}: {exc}") from exc
        typed = f"{amount:.6f}".rstrip("0").rstrip(".") or "0"
        if not suggested:
            used[ingredient_id] = base
        elif typed == format_entry_amount(suggested, ingredient, system) and unit == entry_unit(
            ingredient, system, suggested
        ):
            used[ingredient_id] = suggested
        else:
            used[ingredient_id] = base
            notes[ingredient_id] = f"cook adjust: proposed {suggested:g}, used {base:g}"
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
            plan_entry=plan_entry, servings=servings, error=str(exc), status_code=400,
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
