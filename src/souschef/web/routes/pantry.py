"""Routes: pantry."""

from __future__ import annotations

from urllib.parse import quote_plus

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from rapidfuzz import fuzz
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.config import local_today
from souschef.core.catalog import create_ingredient, find_ingredient
from souschef.core.inventory import (
    confirm_level,
    discard_item,
    get_or_create_item,
    is_unlikely_amount,
    pantry_view,
    physical_of,
    record_event,
    save_package_size,
    stop_tracking,
    undo_event,
    use_amount,
    use_share,
)
from souschef.core.spoilage import freshness_by_ingredient
from souschef.core.units import (
    InputUnitError,
    NeedsPackage,
    UnitConversionError,
    count_noun_measure,
    entry_label,
    format_entry_amount,
    parse_amount,
    parse_input_unit,
    parse_package_answer,
    resolve_entry,
    resolve_entry_unit,
    smallest_stock,
    to_base,
)
from souschef.db import get_db
from souschef.models import CanonicalIngredient, EventReason, InventoryEvent, PantryItem, User
from souschef.models.inventory import StorageLocation
from souschef.planning.shopping import add_manual_item, live_list
from souschef.web import auth
from souschef.web.common import is_htmx, on_hand, sync_shopping
from souschef.web.forms import add_form_units, adhoc_units, kitchen_unit_message, safe_next
from souschef.web.routes.home import render_home
from souschef.web.suggested import suggested_changes
from souschef.web.templating import page_generated_at, render, stock_amount, viewer_units
from souschef.web.toasts import change_toast, unlikely_amount_question

router = APIRouter()


def _pantry_url(q: str) -> str:
    """Back to the pantry, keeping the active search so an edit doesn't drop you
    back to the full list."""
    return f"/pantry?q={quote_plus(q)}" if q.strip() else "/pantry"


def _after_pantry_edit(q: str, next_path: str) -> str:
    return safe_next(next_path) if next_path else _pantry_url(q)


def _with_param(url: str, key: str, value: object) -> str:
    base, _, fragment = url.partition("#")
    joined = f"{base}{'&' if '?' in base else '?'}{key}={value}"
    return f"{joined}#{fragment}" if fragment else joined


# Below this rapidfuzz score a name is not offered as a match. Substring hits
# always pass; the fuzzy floor only catches typos ("chikn" -> "chicken").
PANTRY_SEARCH_CUTOFF = 70

# A pantry is a few hundred foods at most, so a longer list of rows is not a real page.
_MOST_ROWS = 500

# Fridge, freezer, then the cupboard. Out follows these, and is not a location.
_SECTION_ORDER = ("fridge", "freezer", "pantry", "other")
_SHELVES = (StorageLocation.FRIDGE, StorageLocation.FREEZER, StorageLocation.PANTRY)


def _search_pantry(views: list, q: str) -> list:
    """Filter and rank pantry rows against a live search box.

    A substring hit is treated as certain and floats to the top; everything else
    is scored fuzzily so a mistyped query still finds the item. Ties keep the
    incoming alphabetical order.
    """
    needle = q.strip().lower()
    scored = []
    for view in views:
        name = view.ingredient.name.lower()
        if needle in name:
            score = 100.0
        else:
            # partial_ratio treats a shared prefix as a match ("lentil" → lemon).
            # Compare the whole name and each word so a typo still hits.
            score = max(
                fuzz.ratio(needle, name),
                *(fuzz.ratio(needle, token) for token in name.split()),
            )
        if score >= PANTRY_SEARCH_CUTOFF:
            scored.append((score, view))
    scored.sort(key=lambda item: item[0], reverse=True)
    return [view for _, view in scored]


def _group_pantry(views: list) -> tuple[dict[str, list], list, int]:
    """Fridge, freezer, pantry, then whatever is left. Staples collapse to a count.

    Out is known stock at zero (crumbs under ``smallest_stock`` count as
    zero on screen). An ingredient touched only by cooking is unknown and is omitted.
    """
    grouped: dict[str, list] = {name: [] for name in _SECTION_ORDER}
    staples = 0
    out: list = []
    for view in views:
        if view.is_staple:
            staples += 1
            continue
        if not view.is_known:
            continue
        if on_hand(view):
            grouped.setdefault(str(view.item.location), []).append(view)
        else:
            out.append(view)
    return {name: rows for name, rows in grouped.items() if rows}, out, staples


def _listed_name(db: Session, user: User, ingredient_id: int) -> str:
    listing = live_list(db, user.id) if ingredient_id else None
    rows = listing.items if listing is not None else []
    return next(
        (row.label for row in rows if row.ingredient_id == ingredient_id and not row.is_skipped),
        "",
    )


def _wanted_change(db: Session, user: User, wanted: int, changed: str, listed: int) -> dict | None:
    """The toast for "Out, add to Shop". Its Undo puts back the stock, and the list if it grew."""
    name = _listed_name(db, user, wanted)
    if not name or not (changed or listed):
        return None
    return {
        "message": f"{name.capitalize()} is on the Shop list",
        "event_id": int(changed) if changed.isdigit() else 0,
        "fields": [("listed", listed)] if listed else [],
    }


def _stock_changes(db: Session, user: User, changed: str) -> dict | None:
    """One toast, with one Undo, for every row a single tick saved."""
    ids = [int(part) for part in changed.split(",") if part.isdigit()][:_MOST_ROWS]
    changes = [change for event_id in ids if (change := _stock_change(db, user, event_id))]
    if len(changes) < 2:
        return changes[0] if changes else None
    return {
        "message": f"Saved {len(changes)} amounts",
        "event_id": changes[0]["event_id"],
        "fields": [("also", change["event_id"]) for change in changes[1:]],
    }


def _stock_change(db: Session, user: User, event_id: int) -> dict | None:
    """The undo toast for a stock edit, including the ones only the pantry page makes."""
    change = change_toast(db, user, event_id)
    if change is not None or not event_id:
        return change
    event = db.get(InventoryEvent, event_id)
    if event is None or event.user_id != user.id or event.voided_at is not None:
        return None
    ingredient = db.get(CanonicalIngredient, event.ingredient_id)
    if ingredient is None:
        return None
    message = _taken_out_message(event, ingredient, user)
    return {"message": message, "event_id": event.id} if message else None


def _taken_out_message(
    event: InventoryEvent, ingredient: CanonicalIngredient, user: User
) -> str:
    if event.reason == EventReason.WASTE:
        return f"Threw out {ingredient.name}"
    if event.reason == EventReason.REMOVED:
        return f"Removed {ingredient.name} from your pantry"
    if event.reason != EventReason.USED:
        return ""
    if event.resulting_quantity < smallest_stock(ingredient.base_unit):
        return f"Used up {ingredient.name}"
    left = stock_amount(event.resulting_quantity, ingredient, *viewer_units(user))
    return f"{ingredient.name.capitalize()}: {left} left"


def _floor_note(db: Session, user: User, ingredient_id: int) -> str:
    ingredient = db.get(CanonicalIngredient, ingredient_id)
    if ingredient is None:
        return ""
    item = db.scalar(
        select(PantryItem).where(
            PantryItem.user_id == user.id, PantryItem.ingredient_id == ingredient.id
        )
    )
    if item is None or item.restock_threshold is None:
        return ""
    system = user.unit_system or "us"
    if system not in ("us", "metric"):
        system = "us"
    amount = format_entry_amount(item.restock_threshold, ingredient, system)
    label = entry_label(ingredient, system, item.restock_threshold)
    return f"Keep at least {amount} {label} {ingredient.name}"


def _pantry_note(
    db: Session,
    user: User,
    *,
    floor: int,
    cleared: int,
    staple: int,
    moved: int,
    wanted: int,
) -> str:
    """Words for an action that is not a ledger row, so they are not taken from the URL."""
    if floor:
        return _floor_note(db, user, floor)
    if cleared:
        ingredient = db.get(CanonicalIngredient, cleared)
        return f"Cleared the minimum for {ingredient.name}" if ingredient is not None else ""
    if staple:
        ingredient = db.get(CanonicalIngredient, staple)
        if ingredient is not None and ingredient.is_staple:
            return f"Always have {ingredient.name}"
    if moved:
        item = db.scalar(
            select(PantryItem).where(
                PantryItem.user_id == user.id, PantryItem.ingredient_id == moved
            )
        )
        if item is not None:
            return f"{item.ingredient.name.capitalize()} is in the {item.location}"
    if name := _listed_name(db, user, wanted):
        return f"{name.capitalize()} is already on the Shop list"
    return ""


def _more_than_zero(quantity: str) -> float:
    value = parse_amount(quantity)
    if value <= 0:
        raise ValueError("Amount has to be more than zero.")
    return value


def _pantry_page(
    request: Request,
    db: Session,
    user: User,
    q: str,
    *,
    add_open: bool = False,
    add_error: str = "",
    add_name: str = "",
    add_quantity: str = "",
    add_unit: str = "",
    package_word: str = "",
    package_qty: str = "",
    package_unit: str = "",
    add_sure: bool = False,
    level_error: str = "",
    level_sure: dict[str, object] | None = None,
    changed: str = "",
    floor: int = 0,
    cleared: int = 0,
    staple: int = 0,
    moved: int = 0,
    wanted: int = 0,
    listed: int = 0,
    status_code: int = 200,
) -> HTMLResponse:
    views = pantry_view(db, user.id, include_empty=True)
    freshness = freshness_by_ingredient(db, user.id, views, local_today())
    if q.strip():
        views = _search_pantry(views, q)

    by_location, out, staples = _group_pantry(views)

    unit_choices, package_caption = add_form_units(
        find_ingredient(db, add_name), add_unit, user.unit_system or "us"
    )
    # A live-search keystroke swaps in only the list; a full navigation renders
    # the page around it.
    template = "pantry_list.html" if is_htmx(request) else "pantry.html"
    return render(
        request,
        template,
        status_code=status_code,
        by_location=by_location,
        suggested=suggested_changes(db, user.id),
        out=out,
        freshness=freshness,
        query=q,
        add_open=add_open,
        add_error=add_error,
        add_name=add_name,
        add_quantity=add_quantity,
        add_unit=add_unit,
        package_word=package_word,
        package_qty=package_qty,
        package_unit=package_unit,
        unit_choices=unit_choices,
        package_caption=package_caption,
        add_sure=add_sure,
        level_error=level_error,
        level_sure=level_sure,
        change=_wanted_change(db, user, wanted, changed, listed)
        or _stock_changes(db, user, changed),
        note=_pantry_note(
            db, user, floor=floor, cleared=cleared, staple=staple, moved=moved, wanted=wanted
        ),
        shelves=_SHELVES,
        staples=staples,
        generated_at=page_generated_at(),
    )


@router.get("/pantry", response_class=HTMLResponse)
def pantry_page(
    request: Request,
    q: str = "",
    changed: str = "",
    again: int = 0,
    floor: int = 0,
    cleared: int = 0,
    staple: int = 0,
    moved: int = 0,
    wanted: int = 0,
    listed: int = 0,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    return _pantry_page(
        request,
        db,
        user,
        q,
        add_open=bool(again),
        changed=changed,
        floor=floor,
        cleared=cleared,
        staple=staple,
        moved=moved,
        wanted=wanted,
        listed=listed,
    )


def _record_check(
    db: Session,
    user: User,
    ingredient: CanonicalIngredient,
    quantity: str,
    shown: str,
    unit: str | None = None,
) -> InventoryEvent:
    # The box is prefilled with a display string. Matching that string is a
    # confirm; parsing both and comparing floats would turn a tick into a
    # zero-delta correction.
    if quantity.strip() and quantity.strip() == shown.strip():
        return confirm_level(db, user.id, ingredient)
    value = parse_amount(quantity)
    if value < 0:
        raise ValueError("Amount has to be zero or more.")
    return confirm_level(
        db,
        user.id,
        ingredient,
        value,
        unit=resolve_entry_unit(ingredient, user.unit_system or "us", unit),
    )


def _check_error(
    request: Request,
    db: Session,
    user: User,
    q: str,
    next_path: str,
    message: str,
) -> HTMLResponse:
    target = safe_next(next_path) if next_path.strip() else ""
    path = target.split("?", 1)[0].split("#", 1)[0] if target else ""
    if path == "/":
        page = render_home(request, db, user, form_error=message)
        page.status_code = 400
        return page
    # htmx 2 does not swap a 4xx into #pantry-list, so the notice only shows at 200.
    status = 200 if is_htmx(request) else 400
    return _pantry_page(request, db, user, q, level_error=message, status_code=status)


def _other_rows(also: list[str]) -> list[tuple[int, str, str]]:
    """``<ingredient id>|<amount>|<unit>`` for each other row typed into before the tick."""
    rows = []
    for packed in also[:_MOST_ROWS]:
        ingredient_id, _, rest = packed.partition("|")
        amount, _, unit = rest.partition("|")
        if ingredient_id.isdigit() and amount.strip():
            rows.append((int(ingredient_id), amount, unit))
    return rows


@router.post("/pantry/{ingredient_id}/check")
def check_item(
    request: Request,
    ingredient_id: int,
    quantity: str = Form(""),
    shown: str = Form(""),
    unit: str = Form(""),
    q: str = Form(""),
    next_path: str = Form("", alias="next"),
    also: list[str] = Form([]),
    leaving_to: str = Form(""),
    sure: bool = Form(False),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """Save one row's amount, and with it every other row in ``also`` (see ``pantry.js``)."""
    rows = [(ingredient_id, quantity, unit), *_other_rows(also)]
    events: list[InventoryEvent] = []
    for row_id, amount, row_unit in rows:
        ingredient = _catalog_ingredient(db, row_id)
        try:
            events.append(
                _record_check(
                    db, user, ingredient, amount, shown if row_id == ingredient_id else "", row_unit
                )
            )
        except (UnitConversionError, ValueError) as exc:
            db.rollback()
            return _check_error(request, db, user, q, next_path, f"{ingredient.name}: {exc}")
        saved = events[-1]
        if (
            not sure
            and saved.reason == EventReason.MANUAL
            and is_unlikely_amount(ingredient, saved.resulting_quantity)
        ):
            question = unlikely_amount_question(user, ingredient, saved.resulting_quantity)
            db.rollback()
            return _pantry_page(
                request, db, user, q,
                level_error=question,
                level_sure={
                    "id": ingredient_id, "quantity": quantity, "unit": unit, "also": also,
                },
                status_code=200 if is_htmx(request) else 400,
            )
    sync_shopping(db, user.id)
    changed = ",".join(str(event.id) for event in events)
    if leaving_to:
        return RedirectResponse(
            _with_param(safe_next(leaving_to), "saved", changed), status_code=303
        )
    target = _with_param(_after_pantry_edit(q, next_path), "changed", changed)
    return RedirectResponse(target, status_code=303)


@router.get("/pantry/saved", response_class=HTMLResponse)
def saved_on_leaving(
    request: Request,
    ids: str = "",
    back: str = "",
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    """The Undo for amounts saved by leaving the pantry, shown by whichever page came next."""
    return render(
        request, "saved_toast.html", change=_stock_changes(db, user, ids), back=safe_next(back)
    )


def _take_off_list(db: Session, user: User, item_id: int) -> bool:
    listing = live_list(db, user.id)
    line = next((row for row in listing.items if row.id == item_id), None) if listing else None
    if line is None:
        return False
    line.is_skipped = True
    db.flush()
    return True


@router.post("/pantry/undo/{event_id}")
def undo_pantry_event(
    event_id: int,
    q: str = Form(""),
    next_path: str = Form("", alias="next"),
    also: list[int] = Form([]),
    listed: int = Form(0),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    undone = [undo_event(db, user.id, each) for each in (event_id, *also[:_MOST_ROWS])]
    unlisted = _take_off_list(db, user, listed)
    if unlisted or any(event is not None for event in undone):
        sync_shopping(db, user.id)
    return RedirectResponse(_after_pantry_edit(q, next_path), status_code=303)


def _catalog_ingredient(db: Session, ingredient_id: int) -> CanonicalIngredient:
    ingredient = db.get(CanonicalIngredient, ingredient_id)
    if ingredient is None:
        raise HTTPException(status_code=404, detail="No such ingredient")
    return ingredient


@router.post("/pantry/{ingredient_id}/discard")
def discard_stock(
    ingredient_id: int,
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    ingredient = _catalog_ingredient(db, ingredient_id)
    event = discard_item(db, user.id, ingredient)
    if event is None:
        return RedirectResponse(_pantry_url(q), status_code=303)
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "changed", event.id), status_code=303)


@router.post("/pantry/{ingredient_id}/remove")
def remove_from_pantry(
    ingredient_id: int,
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    event = stop_tracking(db, user.id, _catalog_ingredient(db, ingredient_id))
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "changed", event.id), status_code=303)


@router.post("/pantry/{ingredient_id}/used")
def use_stock(
    request: Request,
    ingredient_id: int,
    share: float = Form(0.0, ge=0, le=1),
    quantity: str = Form(""),
    unit: str = Form(""),
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """Food eaten outside a recipe: a share of what is there, or a typed amount."""
    ingredient = _catalog_ingredient(db, ingredient_id)
    try:
        if share:
            event = use_share(db, user.id, ingredient, share)
        else:
            entered = resolve_entry_unit(ingredient, user.unit_system or "us", unit)
            amount = to_base(_more_than_zero(quantity), entered, physical_of(ingredient))
            event = use_amount(db, user.id, ingredient, amount)
    except (UnitConversionError, ValueError) as exc:
        return _check_error(request, db, user, q, "", f"{ingredient.name}: {exc}")
    if event is None:
        return RedirectResponse(_pantry_url(q), status_code=303)
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "changed", event.id), status_code=303)


@router.post("/pantry/{ingredient_id}/missing")
def mark_missing(
    ingredient_id: int,
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """There is none left and more is wanted, whether or not a planned meal needs it."""
    ingredient = _catalog_ingredient(db, ingredient_id)
    event = use_share(db, user.id, ingredient, 1.0)
    listing = sync_shopping(db, user.id)
    url = _with_param(_pantry_url(q), "wanted", ingredient.id)
    if event is not None:
        url = _with_param(url, "changed", event.id)
    if not _listed_name(db, user, ingredient.id):
        added = add_manual_item(db, listing, ingredient.name)
        url = _with_param(url, "listed", added.id)
    return RedirectResponse(url, status_code=303)


@router.post("/pantry/{ingredient_id}/floor")
def set_restock_floor(
    request: Request,
    ingredient_id: int,
    quantity: str = Form(""),
    unit: str = Form(""),
    clear: str = Form(""),
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    ingredient = _catalog_ingredient(db, ingredient_id)
    item = get_or_create_item(db, user.id, ingredient)
    if clear:
        item.restock_threshold = None
        db.flush()
        sync_shopping(db, user.id)
        return RedirectResponse(
            _with_param(_pantry_url(q), "cleared", ingredient.id), status_code=303
        )
    try:
        item.restock_threshold = to_base(
            _more_than_zero(quantity),
            resolve_entry_unit(ingredient, user.unit_system or "us", unit),
            physical_of(ingredient),
        )
    except (UnitConversionError, ValueError) as exc:
        status = 200 if is_htmx(request) else 400
        return _pantry_page(request, db, user, q, level_error=str(exc), status_code=status)
    db.flush()
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "floor", ingredient.id), status_code=303)


@router.post("/pantry/{ingredient_id}/location")
def move_to_shelf(
    ingredient_id: int,
    location: StorageLocation = Form(...),
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    ingredient = _catalog_ingredient(db, ingredient_id)
    item = get_or_create_item(db, user.id, ingredient)
    if item.location == StorageLocation.FREEZER and location != StorageLocation.FREEZER:
        # Its shelf life starts when it comes out, not when it was bought.
        confirm_level(db, user.id, ingredient)
    item.location = location
    db.flush()
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "moved", ingredient.id), status_code=303)


@router.post("/pantry/{ingredient_id}/staple")
def mark_always_have(
    ingredient_id: int,
    q: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """Always have is a shared catalog flag. One kitchen, so write it directly."""
    ingredient = _catalog_ingredient(db, ingredient_id)
    item = db.scalar(
        select(PantryItem).where(
            PantryItem.user_id == user.id, PantryItem.ingredient_id == ingredient.id
        )
    )
    # A staple is never shopped, including from a restock floor set a moment ago.
    if item is not None:
        item.restock_threshold = None
    ingredient.is_staple = True
    db.flush()
    sync_shopping(db, user.id)
    return RedirectResponse(_with_param(_pantry_url(q), "staple", ingredient.id), status_code=303)


def _has_package(ingredient: CanonicalIngredient | None) -> bool:
    return bool(ingredient and ingredient.package_qty and ingredient.package_unit)


@router.post("/pantry/add")
def add_to_pantry(
    request: Request,
    name: str = Form(""),
    quantity: str = Form(""),
    unit: str = Form(""),
    q: str = Form(""),
    package_qty: str = Form(""),
    package_unit: str = Form(""),
    again: str = Form(""),
    sure: bool = Form(False),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    # Only an *exact* catalog or learned-alias hit reuses an existing ingredient.
    # A fuzzy near-miss is not trusted here: coercing "vinegar" into "white
    # vinegar" records the wrong thing and reads as the app fighting the user.
    # Anything else is taken literally and added as a new ingredient -- the user
    # is stating what they have, not asking the catalog for permission.
    clean_name = name.strip()

    def show(
        message: str = "",
        *,
        word: str = "",
        ask: bool = False,
    ) -> HTMLResponse:
        return _pantry_page(
            request,
            db,
            user,
            q,
            add_open=True,
            add_error=message,
            add_name=name,
            add_quantity=quantity,
            add_unit=unit,
            package_word=word,
            package_qty=package_qty,
            package_unit=package_unit,
            add_sure=ask,
            status_code=400,
        )

    if not clean_name:
        return show("Choose an ingredient first.")
    try:
        amount = parse_amount(quantity)
    except InputUnitError as exc:
        return show(str(exc))
    if amount <= 0:
        return show("Amount has to be more than zero.")

    ingredient = find_ingredient(db, clean_name)

    typed = unit
    count_noun = ingredient.count_noun if ingredient is not None else None
    if count_noun_measure(unit, count_noun):
        typed = "count"
        pack = None
    else:
        try:
            pack = parse_input_unit(unit)[1]
        except InputUnitError as exc:
            return show(str(exc))

    # A package word with no size is a question, not a row. Nothing is written
    # until the follow-up says how big one of them is. A size sent with the add
    # (the first answer, or Change) is stored on the ingredient first, then the
    # amount converts through it.
    try:
        answer = parse_package_answer(package_qty, package_unit)
    except InputUnitError as exc:
        return show(str(exc), word=pack or "package")
    if answer is not None:
        try:
            ingredient = save_package_size(db, ingredient, clean_name, answer[0], answer[1])
        except (UnitConversionError, InputUnitError) as exc:
            db.rollback()
            return show(str(exc), word=pack or "package")
    elif pack and pack != "dozen" and not _has_package(ingredient):
        return show(word=pack)

    try:
        resolved = resolve_entry(
            amount,
            typed,
            package_qty=ingredient.package_qty if ingredient is not None else None,
            package_unit=ingredient.package_unit if ingredient is not None else None,
        )
        if ingredient is None:
            base_unit, _store_unit = adhoc_units(resolved.unit or "")
            ingredient = create_ingredient(db, clean_name, base_unit=base_unit)
        event = record_event(
            db,
            user.id,
            ingredient,
            reason=EventReason.PURCHASE,
            delta=resolved.quantity,
            unit=resolved.unit,
        )
    except NeedsPackage as exc:
        db.rollback()
        return show(exc.detail, word=exc.word)
    except UnitConversionError as exc:
        db.rollback()
        if pack:
            return show(str(exc), word=pack)
        return show(kitchen_unit_message(exc, unit))
    if not sure and is_unlikely_amount(ingredient, event.delta):
        question = unlikely_amount_question(user, ingredient, event.delta)
        db.rollback()
        return show(question, ask=True)
    sync_shopping(db, user.id)
    target = _pantry_url(q)
    if again:
        target = _with_param(target, "again", 1)
    return RedirectResponse(_with_param(target, "changed", event.id), status_code=303)


@router.get("/pantry/add")
def add_to_pantry_get(_user: User = Depends(auth.current_user)) -> RedirectResponse:
    """A refresh after a failed add is a GET. Send it back to the form."""
    return RedirectResponse("/pantry", status_code=303)
