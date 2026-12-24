"""Reading what a form posted."""

from __future__ import annotations

from fastapi import Request
from sqlalchemy.orm import Session
from starlette.datastructures import FormData

from souschef.core.catalog import find_ingredient
from souschef.core.units import (
    NeedsPackage,
    UnitChip,
    UnitConversionError,
    add_unit_choices,
    base_unit_for,
    package_caption,
    parse_input_unit,
)


def safe_next(value: str | None) -> str:
    """A same-origin path to return to after a form post.

    The share target's query string contains a full URL, so ``://`` is only
    rejected in the path. An absolute or scheme-relative value is dropped.
    """
    if not value:
        return "/"
    value = value.strip()
    if (
        not value.startswith("/")
        or value.startswith("//")
        or value.startswith("/\\")
        or "\\" in value
        or "\r" in value
        or "\n" in value
        or "\x00" in value
    ):
        return "/"
    path = value.split("?", 1)[0].split("#", 1)[0]
    if "://" in path:
        return "/"
    return value


async def posted_form(request: Request) -> FormData:
    """The whole form, for a route whose field names carry ids.

    Read here so the route itself can stay a plain function: an ``async`` one would run
    its database work on the event loop and hold up every other request.
    """
    return await request.form()


def form_text(form: FormData, name: str) -> str:
    value = form.get(name)
    return value.strip() if isinstance(value, str) else ""


def whole_number(text: str) -> int | None:
    """Digits only, and few enough to fit the database's integer columns."""
    text = text.strip()
    if not text.isascii() or not text.isdecimal() or len(text) > 9:
        return None
    return int(text)


def kitchen_unit_message(exc: UnitConversionError, unit: str) -> str:
    """The bag message, for a count-word we also can't weigh (a bunch, a head)."""
    text = str(exc)
    if "Don't know how much" in text:
        return text
    if "per-item weight" in text:
        word = unit.strip().lower().rstrip(".") or "of that"
        return f"Don't know how much one {word} weighs. Enter grams, ounces, pounds, or a count."
    return text


def add_form_units(
    db: Session, name: str, posted_unit: str, system: str
) -> tuple[list[UnitChip], str]:
    """Unit chips and the package caption for an add sheet that already names an ingredient."""
    ingredient = find_ingredient(db, name)
    if ingredient is None:
        return [], ""
    return add_unit_choices(ingredient, posted_unit), package_caption(ingredient, system or "us")


def adhoc_units(unit: str) -> tuple[str, str | None]:
    """Base unit and the input unit for a typed pantry item that is not a package.

    An empty field is a count. A package word is not a base unit — the caller
    records it through the ingredient's package. An unknown word raises
    ``InputUnitError``, whose message names the units the form accepts.
    """
    measure, pack = parse_input_unit(unit)
    if pack:
        raise NeedsPackage(pack)
    if measure is None:
        return "count", None
    return base_unit_for(measure), unit.strip() or None
