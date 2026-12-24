"""The Jinja environment, its filters, and the one way a route renders a page."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from jinja2 import pass_context

from souschef.core.units import (
    UnitConversionError,
    dimension_of,
    entry_form_unit,
    entry_label,
    exact_entry_amount,
    format_entry_amount,
    format_quantity,
    kitchen_number,
    normalize_unit,
    smallest_stock,
)
from souschef.models import CanonicalIngredient, User
from souschef.planning.next_step import readiness_chip, recipe_readiness
from souschef.planning.shopping import is_package_count
from souschef.web.static_files import content_hash

WEB_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


def viewer_units(user: User | None) -> tuple[str, bool]:
    """The unit system to show amounts in, and whether to add the other one."""
    if user is None:
        return "us", False
    system = user.unit_system if user.unit_system in ("us", "metric") else "us"
    return system, bool(user.show_alt_units)


def _user_system(context: dict) -> tuple[str, bool]:
    return viewer_units(context.get("user"))


def _format_for(
    value: float,
    unit: str,
    ingredient: CanonicalIngredient | None,
    system: str,
    show_alt: bool,
    *,
    noun: str | None = None,
    name: str | None = None,
) -> str:
    return format_quantity(
        value,
        unit,
        system=system,
        show_alt=show_alt,
        noun=ingredient.count_noun if ingredient is not None and noun is None else noun,
        name=(ingredient.name if ingredient is not None else "") if name is None else name,
    )


@pass_context
def _quantity(
    context: dict,
    value: float,
    ingredient: CanonicalIngredient,
    unit: str | None = None,
    round_count: bool = False,
) -> str:
    """A quantity in the viewer's unit system.

    ``unit`` defaults to the ingredient's base unit. A named count word ("clove",
    "head") is kept as written instead of being restated in the base count.
    """
    system, show_alt = _user_system(context)
    chosen = unit or ingredient.base_unit
    shown = float(value)
    normalized = normalize_unit(chosen)
    if round_count and dimension_of(normalized) == "count":
        shown = float(round(shown))
    if unit and dimension_of(normalized) == "count" and normalized != "count":
        return format_quantity(shown, normalized, noun=normalized, name="")
    return _format_for(shown, chosen, ingredient, system, show_alt)


def stock_amount(
    quantity: float, ingredient: CanonicalIngredient, system: str, show_alt: bool
) -> str:
    """Pantry levels. "0.4 g" reads as out, and half an onion does not."""
    if 0 < quantity < smallest_stock(ingredient.base_unit):
        return "out"
    return _format_for(float(quantity), ingredient.base_unit, ingredient, system, show_alt)


@pass_context
def _stock(context: dict, quantity: float, ingredient: CanonicalIngredient) -> str:
    system, show_alt = _user_system(context)
    return stock_amount(float(quantity), ingredient, system, show_alt)


def _entry_value(value: float | None) -> float | None:
    if value is None:
        return None
    return float(value)


@pass_context
def _unit_label(context: dict, ingredient: CanonicalIngredient, value: float | None = None) -> str:
    system, _show_alt = _user_system(context)
    return entry_label(ingredient, system, _entry_value(value))


@pass_context
def _form_unit(context: dict, ingredient: CanonicalIngredient, value: float | None = None) -> str:
    system, _show_alt = _user_system(context)
    return entry_form_unit(ingredient, system, _entry_value(value))


@pass_context
def _entry_amount(context: dict, value: float, ingredient: CanonicalIngredient) -> str:
    system, _show_alt = _user_system(context)
    return format_entry_amount(float(value), ingredient, system)


@pass_context
def _entry_exact(context: dict, value: float, ingredient: CanonicalIngredient) -> float:
    system, _show_alt = _user_system(context)
    return exact_entry_amount(float(value), ingredient, system)


def _plain_amount(qty: float) -> str:
    if abs(qty - round(qty)) < 0.05:
        return str(int(round(qty)))
    return f"{qty:g}"


def _count_prefix(
    qty: float, ingredient: CanonicalIngredient | None, system: str, show_alt: bool
) -> str:
    if ingredient is None:
        return f"{_plain_amount(qty)}×"
    formatted = _format_for(qty, "count", ingredient, system, show_alt)
    if " dozen" in formatted:
        return formatted
    # The amount keeps the count noun even when that noun is the food ("2 onions").
    if ingredient.count_noun:
        return formatted
    return f"{_plain_amount(qty)}×"


def _package_noun(ingredient: object | None) -> str:
    return (getattr(ingredient, "package_noun", None) or "").strip()


def _one_count_package(ingredient: object | None) -> bool:
    """A package that is one counted item, not a bag of several."""
    if ingredient is None:
        return False
    qty = getattr(ingredient, "package_qty", None)
    unit = (getattr(ingredient, "package_unit", None) or "").strip()
    noun = (getattr(ingredient, "count_noun", None) or "").strip()
    if not qty:
        return False
    return float(qty) == 1 and unit == "count" and bool(noun)


def purchase_form_unit(item: object) -> str:
    """The unit box word: the noun the row already shows, else the stored unit."""
    unit = (getattr(item, "purchase_unit", None) or "").strip()
    ingredient = getattr(item, "ingredient", None)
    if ingredient is None:
        return unit
    if is_package_count(unit):
        noun = _package_noun(ingredient)
        if noun:
            return noun
        if _one_count_package(ingredient):
            return (ingredient.count_noun or "").strip()
        return "pack" if ingredient.package_qty else unit
    if unit in {"", "count"}:
        noun = (getattr(ingredient, "count_noun", None) or "").strip()
        if noun:
            return noun
    return unit


def purchase_qty_text(item: object, *, system: str, show_alt: bool) -> str:
    """The amount in front of a shopping-list name, in the viewer's unit system."""
    qty = getattr(item, "purchase_qty", None)
    if not qty:
        return ""
    unit = (getattr(item, "purchase_unit", None) or "").strip()
    ingredient = getattr(item, "ingredient", None)
    amount = float(qty)
    if is_package_count(unit):
        packages = int(round(amount))
        # A container word is the thing you pick up ("1 bottle"), not the recipe measure.
        noun = _package_noun(ingredient)
        if noun:
            return _format_for(
                float(packages), "count", ingredient, system, show_alt, noun=noun, name=""
            )
        # One count per package is the item itself: "1 onion", not "1 × 1 onion".
        if _one_count_package(ingredient):
            return _format_for(float(packages), "count", ingredient, system, show_alt)
        if ingredient is not None and ingredient.package_qty and ingredient.package_unit:
            size = _format_for(
                ingredient.package_qty,
                ingredient.package_unit,
                ingredient,
                system,
                show_alt,
            )
            return f"{packages} × {size}"
        return f"{packages}×"
    measure = unit or (ingredient.base_unit if ingredient is not None else "count")
    if measure == "count":
        return _count_prefix(amount, ingredient, system, show_alt)
    try:
        dimension_of(measure)
    except UnitConversionError:
        return f"{_plain_amount(amount)} {measure}".strip()
    return _format_for(amount, measure, ingredient, system, show_alt)


def purchase_need_text(item: object, *, system: str, show_alt: bool) -> str:
    """The recipe shortfall under a package line. Empty when the line is the shortfall."""
    if not is_package_count(getattr(item, "purchase_unit", None)):
        return ""
    needed = getattr(item, "needed_qty", None) or 0
    if needed <= 0:
        return ""
    ingredient = getattr(item, "ingredient", None)
    if ingredient is None:
        return ""
    amount = _format_for(needed, ingredient.base_unit, ingredient, system, show_alt)
    return f"needs {amount}"


@pass_context
def _shop_qty(context: dict, item: object) -> str:
    system, show_alt = _user_system(context)
    return purchase_qty_text(item, system=system, show_alt=show_alt)


@pass_context
def _shop_need(context: dict, item: object) -> str:
    system, show_alt = _user_system(context)
    return purchase_need_text(item, system=system, show_alt=show_alt)


_VULGAR = {
    "1/2": "½", "1/3": "⅓", "2/3": "⅔", "1/4": "¼", "3/4": "¾",
    "1/8": "⅛", "3/8": "⅜", "5/8": "⅝", "7/8": "⅞",
}
_TYPED_FRACTION = re.compile(r"\b(?:(\d+) )?([1-7]/[2348])\b")


def _fractions(text: str) -> str:
    # In the body font the space in "1 1/2" is too narrow to see, so it reads "11/2".
    def glyph(match: re.Match[str]) -> str:
        whole, fraction = match.groups()
        if fraction not in _VULGAR:
            return match.group(0)
        return f"{whole or ''}{_VULGAR[fraction]}"

    return _TYPED_FRACTION.sub(glyph, text or "")


STATIC_DIR = WEB_DIR.parent / "static"


def _static_url(name: str) -> str:
    # Static files carry no Cache-Control, so browsers keep a stylesheet for a
    # heuristic share of its age. The hash in the URL makes an edit a new URL.
    return f"/static/{name}?v={content_hash(STATIC_DIR / name)}"


templates.env.globals["static_url"] = _static_url
templates.env.filters["quantity"] = _quantity
templates.env.filters["stock"] = _stock
templates.env.filters["unit_label"] = _unit_label
templates.env.filters["form_unit"] = _form_unit
templates.env.filters["entry_amount"] = _entry_amount
templates.env.filters["entry_exact"] = _entry_exact
templates.env.filters["kitchen_number"] = kitchen_number
templates.env.filters["shop_qty"] = _shop_qty
templates.env.filters["shop_need"] = _shop_need
templates.env.filters["shop_unit"] = purchase_form_unit
templates.env.globals["recipe_readiness"] = recipe_readiness
templates.env.globals["readiness_chip"] = readiness_chip
templates.env.filters["fractions"] = _fractions
THEME_COOKIE = "theme"
THEMES = ("light", "dark", "auto")


def _theme(request: Request) -> str:
    chosen = request.cookies.get(THEME_COOKIE, "")
    return chosen if chosen in THEMES else "light"


def page_generated_at() -> str:
    # The offline banner quotes this on a cached shopping or pantry page.
    return datetime.now(UTC).isoformat()


def render(request: Request, template: str, *, status_code: int = 200, **context) -> HTMLResponse:
    # `user` is injected rather than passed by each route: the nav needs it on
    # every page, and a route that forgot it would render without the tab bar.
    context.setdefault("user", getattr(request.state, "user", None))
    context.setdefault("theme", _theme(request))
    return templates.TemplateResponse(request, template, context, status_code=status_code)
