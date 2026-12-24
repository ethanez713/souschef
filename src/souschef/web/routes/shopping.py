"""Routes: shopping."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from souschef.config import local_today
from souschef.core.inventory import (
    confirm_level,
    is_unlikely_amount,
    live_events,
    physical_of,
    set_level,
    void_events,
)
from souschef.core.recipes import LineNameError, name_recipe_lines
from souschef.core.units import (
    InputUnitError,
    NeedsPackage,
    UnitConversionError,
    parse_amount,
    resolve_entry_unit,
    to_base,
)
from souschef.db import get_db
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    MealPlanEntry,
    Recipe,
    RecipeIngredient,
    ShoppingList,
    ShoppingListItem,
    User,
)
from souschef.models.planning import ItemSource
from souschef.planning.shopping import (
    NEEDS_NAMING_AISLE,
    CheckKind,
    CheckRow,
    ShoppingError,
    add_manual_item,
    check_first_rows,
    edited_purchase,
    live_list,
    stock_ticked_items,
    stockable,
)
from souschef.web import auth
from souschef.web.common import horizon, is_htmx, sync_shopping
from souschef.web.forms import add_form_units, kitchen_unit_message
from souschef.web.templating import (
    page_generated_at,
    purchase_qty_text,
    render,
    stock_amount,
    viewer_units,
)
from souschef.web.toasts import unlikely_amount_question

router = APIRouter()


def _shop_line(item: ShoppingListItem, user: User) -> str:
    system = user.unit_system or "us"
    qty = purchase_qty_text(item, system=system, show_alt=bool(user.show_alt_units))
    if qty:
        return f"{qty} {item.label}"
    return item.label


def _shopping_copy(by_aisle: dict[str, list], user: User) -> str:
    blocks = []
    for aisle, items in by_aisle.items():
        lines = [aisle, *(f"- {_shop_line(item, user)}" for item in items)]
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _aisle_sort_key(item: ShoppingListItem, *, checked_last: bool = False) -> tuple:
    aisle = item.aisle or "Other"
    # Needs naming is the group you deal with before walking the aisles.
    return (
        aisle != NEEDS_NAMING_AISLE,
        aisle,
        bool(item.is_checked) if checked_last else False,
        item.sort_order,
        item.id,
    )


def _group_aisles(
    items: list[ShoppingListItem], *, checked_last: bool = False
) -> dict[str, list[ShoppingListItem]]:
    grouped: dict[str, list[ShoppingListItem]] = {}
    for item in sorted(items, key=lambda row: _aisle_sort_key(row, checked_last=checked_last)):
        grouped.setdefault(item.aisle or "Other", []).append(item)
    return grouped


_NOT_ON_LIST = "That item is no longer on the list"
_HAVE_IT_NOTE = "have it"
_NEED_IT_NOTE = "need it"
_SET_AMOUNT_NOTE = "set amount"


def _missing_item(request: Request) -> HTMLResponse:
    return render(
        request,
        "error.html",
        status_code=404,
        title="Not found",
        detail=_NOT_ON_LIST,
        toast_message=_NOT_ON_LIST,
    )


def _item_on_list(
    db: Session, listing: ShoppingList | None, item_id: int
) -> ShoppingListItem | None:
    item = db.get(ShoppingListItem, item_id)
    if listing is None or item is None or item.shopping_list_id != listing.id:
        return None
    return item


def _shop_redirect(**params: str) -> RedirectResponse:
    query = urlencode([(key, value) for key, value in params.items() if value])
    return RedirectResponse("/shopping" + (f"?{query}" if query else ""), status_code=303)


def _toast(
    message: str,
    *,
    undo: str = "",
    extra_label: str = "",
    extra_action: str = "",
    return_to: str = "",
    fields: list[tuple[str, str]] | None = None,
) -> dict:
    return {
        "message": message,
        "undo": undo,
        "extra_label": extra_label,
        "extra_action": extra_action,
        "return_to": return_to,
        "fields": fields or [],
    }


def _pantry_added_message(names: list[str]) -> str:
    shown = names[:3]
    extra = len(names) - len(shown)
    listed = ", ".join(shown)
    if extra:
        listed = f"{listed} and {extra} more"
    return f"Added {listed} to the pantry."


def _parse_amount_undo(
    qty: str, unit: str, edited: str
) -> tuple[float | None, str, bool] | None:
    """Previous amount fields, or None when the form is not a real undo."""
    if edited not in {"0", "1"}:
        return None
    unit_text = unit.strip()
    if len(unit_text) > 32:
        return None
    text = qty.strip()
    if not text:
        quantity: float | None = None
    else:
        try:
            quantity = parse_amount(text)
        except InputUnitError:
            return None
        if quantity < 0:
            return None
    return quantity, unit_text, edited == "1"


def _amount_undo_fields(qty: str, unit: str, edited: str) -> list[tuple[str, str]] | None:
    restored = _parse_amount_undo(qty, unit, edited)
    if restored is None:
        return None
    quantity, unit_text, flag = restored
    return [
        ("qty", "" if quantity is None else str(quantity)),
        ("unit", unit_text),
        ("amount_edited", "1" if flag else "0"),
    ]


def _purchase_events(db: Session, user_id: int, raw: str) -> list[InventoryEvent]:
    """This user's live purchase events named by a comma-separated id list."""
    wanted: list[int] = []
    seen: set[int] = set()
    for part in raw.split(","):
        text = part.strip()
        if not text.isdigit():
            continue
        try:
            event_id = int(text)
        except ValueError:
            continue
        if event_id in seen:
            continue
        seen.add(event_id)
        wanted.append(event_id)
    if not wanted:
        return []
    found = {
        event.id: event
        for event in db.scalars(
            live_events(user_id).where(
                InventoryEvent.id.in_(wanted),
                InventoryEvent.reason == EventReason.PURCHASE,
            )
        )
    }
    return [found[event_id] for event_id in wanted if event_id in found]


def _have_toast(db: Session, user: User, have: str, always: str) -> dict | None:
    if not have.isdigit():
        return None
    event = db.get(InventoryEvent, int(have))
    if (
        event is None
        or event.user_id != user.id
        or event.voided_at is not None
        or event.reason != EventReason.MANUAL
        or event.note != _HAVE_IT_NOTE
    ):
        return None
    ingredient = db.get(CanonicalIngredient, event.ingredient_id)
    if ingredient is None:
        return None
    extra_label = ""
    extra_action = ""
    if always.isdigit():
        offered = db.get(CanonicalIngredient, int(always))
        if offered is not None and not offered.is_staple:
            extra_label = f"Always have {offered.name}"
            extra_action = f"/shopping/ingredient/{offered.id}/always"
    system, show_alt = viewer_units(user)
    amount = stock_amount(event.resulting_quantity, ingredient, system, show_alt)
    return _toast(
        f"Marked {ingredient.name} as on hand: about {amount}",
        undo=f"/pantry/undo/{event.id}",
        extra_label=extra_label,
        extra_action=extra_action,
        return_to="/shopping",
    )


def _ledger_toast(
    db: Session,
    user: User,
    raw: str,
    *,
    reason: EventReason,
    note: str | None,
    message: str,
) -> dict | None:
    """Undo toast for one check-first edit, named by the ledger row rather than the URL."""
    if not raw.isdigit():
        return None
    event = db.get(InventoryEvent, int(raw))
    if (
        event is None
        or event.user_id != user.id
        or event.voided_at is not None
        or event.reason != reason
        or (note is not None and event.note != note)
    ):
        return None
    ingredient = db.get(CanonicalIngredient, event.ingredient_id)
    if ingredient is None:
        return None
    return _toast(
        message.format(name=ingredient.name),
        undo=f"/pantry/undo/{event.id}",
        return_to="/shopping",
    )


def _edited_toast(
    db: Session,
    listing: ShoppingList | None,
    edited: str,
    prev_qty: str,
    prev_unit: str,
    prev_edited: str | None,
) -> dict | None:
    if not edited.isdigit() or listing is None:
        return None
    item = _item_on_list(db, listing, int(edited))
    if item is None:
        return None
    fields = (
        _amount_undo_fields(prev_qty, prev_unit, prev_edited)
        if prev_edited is not None
        else None
    )
    undo = f"/shopping/item/{item.id}/amount/undo" if fields else ""
    return _toast(f"Updated {item.label}", undo=undo, fields=fields)


def _added_toast(db: Session, user: User, names: list[str], stocked: str) -> dict:
    events = _purchase_events(db, user.id, stocked)
    fields = [("stocked", ",".join(str(event.id) for event in events))] if events else None
    undo = "/shopping/stock/undo" if events else ""
    return _toast(_pantry_added_message(names), undo=undo, fields=fields)


def _toast_from_query(
    request: Request, db: Session, user: User, listing: ShoppingList | None
) -> dict | None:
    params = request.query_params
    removed = params.get("removed", "")
    if removed.isdigit() and listing is not None:
        item = db.get(ShoppingListItem, int(removed))
        if item is not None and item.shopping_list_id == listing.id and item.is_skipped:
            return _toast(f"Removed {item.label}", undo=f"/shopping/item/{item.id}/unskip")
    have = params.get("have", "")
    if have:
        return _have_toast(db, user, have, params.get("always", ""))
    need = params.get("need", "")
    if need:
        return _ledger_toast(
            db, user, need, reason=EventReason.MANUAL, note=_NEED_IT_NOTE,
            message="Marked {name} as none",
        )
    still = params.get("still", "")
    if still:
        return _ledger_toast(
            db, user, still, reason=EventReason.CONFIRM, note=None,
            message="Confirmed {name}",
        )
    amount_set = params.get("amount_set", "")
    if amount_set:
        return _ledger_toast(
            db, user, amount_set, reason=EventReason.MANUAL, note=_SET_AMOUNT_NOTE,
            message="Set {name}",
        )
    edited = params.get("edited", "")
    if edited:
        return _edited_toast(
            db,
            listing,
            edited,
            params.get("prev_qty", ""),
            params.get("prev_unit", ""),
            params.get("prev_edited") if "prev_edited" in params else None,
        )
    staple = params.get("staple", "")
    if staple:
        return _toast(f"Always have {staple}")
    named = params.get("named", "")
    if named:
        return _toast(f"Named as {named}")
    added = params.getlist("added")
    if added:
        return _added_toast(db, user, added, params.get("stocked", ""))
    listed = params.get("listed", "")
    if listed:
        return _toast(f"Added {listed} to the list")
    return None


def _earlier_have_it(db: Session, user_id: int, ingredient_id: int) -> bool:
    found = db.scalar(
        select(InventoryEvent.id)
        .where(
            InventoryEvent.user_id == user_id,
            InventoryEvent.ingredient_id == ingredient_id,
            InventoryEvent.reason == EventReason.MANUAL,
            InventoryEvent.note == _HAVE_IT_NOTE,
            InventoryEvent.voided_at.is_(None),
        )
        .limit(1)
    )
    return found is not None


def _on_hand_level(ingredient: CanonicalIngredient, needed_qty: float) -> float:
    """Base units Have it records: one catalog package, or the need if larger.

    The need alone would be eaten by the cook that put the line here, and the
    item would be back on next week's list.
    """
    package = 0.0
    if ingredient.package_qty and ingredient.package_unit:
        package = to_base(
            float(ingredient.package_qty),
            ingredient.package_unit,
            physical_of(ingredient),
        )
    return max(float(needed_qty or 0.0), package)


def _list_for_page(db: Session, user_id: int):
    """The live list. A build runs only when nothing is stored or the window rolled past today."""
    active = live_list(db, user_id)
    today = local_today()
    if active is None or active.covers_from is None or active.covers_from < today:
        return sync_shopping(db, user_id)
    return active


@dataclass(frozen=True)
class ShopCounts:
    to_get: int
    in_basket: int
    check_count: int


def _current_checks(db: Session, user_id: int) -> list[CheckRow]:
    start, end = horizon()
    return check_first_rows(db, user_id, covers_from=start, covers_to=end)


def _buy_lines(listing: ShoppingList, checks: list[CheckRow]) -> list[ShoppingListItem]:
    """The list's rows, less any recipe line for stock that is waiting on a check.

    A list stored before that stock became unknown still carries its buy line
    until the next rebuild, and an item cannot be both asked about and bought.
    """
    asking = {check.ingredient.id for check in checks if check.kind == CheckKind.UNKNOWN}
    return [
        item
        for item in listing.items
        if not item.is_skipped
        and not (
            item.source == ItemSource.RECIPE
            and not item.is_checked
            and item.ingredient_id in asking
        )
    ]


def shop_counts(
    db: Session,
    user_id: int,
    listing: ShoppingList | None = None,
    *,
    checks: list[CheckRow] | None = None,
) -> ShopCounts:
    """The shopping page's to-get, basket, and check counts. Home reads the same ones."""
    if listing is None:
        listing = _list_for_page(db, user_id)
    if checks is None:
        checks = _current_checks(db, user_id)
    visible = _buy_lines(listing, checks)
    return ShopCounts(
        to_get=sum(1 for item in visible if not item.is_checked and not item.is_stocked),
        in_basket=sum(
            1
            for item in visible
            if item.is_checked and not item.is_stocked and stockable(item)
        ),
        check_count=len(checks),
    )


def _render_shopping(
    request: Request,
    db: Session,
    user: User,
    *,
    add_error: str = "",
    add_name: str = "",
    add_amount: str = "",
    add_unit: str = "",
    package_word: str = "",
    package_qty: str = "",
    package_unit: str = "",
    amount_error: str = "",
    amount_for: int = 0,
    amount_value: str = "",
    amount_unit: str = "",
    name_error: str = "",
    name_for: int = 0,
    check_error: str = "",
    check_sure: bool = False,
    check_for: int = 0,
    check_amount: str = "",
    check_unit: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    start, end = horizon()
    active = _list_for_page(db, user.id)
    check_rows = _current_checks(db, user.id)
    has_plan = (
        db.scalar(
            select(func.count())
            .select_from(MealPlanEntry)
            .where(
                MealPlanEntry.user_id == user.id,
                MealPlanEntry.plan_date >= start,
                MealPlanEntry.plan_date <= end,
                MealPlanEntry.recipe_id.is_not(None),
                MealPlanEntry.cooked_at.is_(None),
                MealPlanEntry.skipped_at.is_(None),
            )
        )
        or 0
    ) > 0

    visible = _buy_lines(active, check_rows)
    # Checked rows leave their aisle for the basket. The copy still lists every row,
    # including ones that still need a name.
    by_aisle = _group_aisles([item for item in visible if not item.is_checked])
    basket = sorted(
        (item for item in visible if item.is_checked),
        key=_aisle_sort_key,
    )
    copy_groups = _group_aisles(visible, checked_last=True)
    counts = shop_counts(db, user.id, active, checks=check_rows)
    unit_choices, package_caption = add_form_units(
        db, add_name, add_unit, user.unit_system or "us"
    )

    # htmx 2 does not swap a 4xx, so a refused form would look like a dead button.
    return render(
        request,
        "shopping.html",
        status_code=200 if is_htmx(request) else status_code,
        shopping_list=active,
        items=visible,
        by_aisle=by_aisle,
        basket=basket,
        to_get=counts.to_get,
        copy_text=_shopping_copy(copy_groups, user),
        has_plan=has_plan,
        pending_stock=counts.in_basket,
        check_rows=check_rows,
        check_error=check_error,
        check_sure=check_sure,
        check_for=check_for,
        check_amount=check_amount,
        check_unit=check_unit,
        add_error=add_error,
        add_name=add_name,
        add_amount=add_amount,
        add_unit=add_unit,
        package_word=package_word,
        package_qty=package_qty,
        package_unit=package_unit,
        unit_choices=unit_choices,
        package_caption=package_caption,
        shop_toast=_toast_from_query(request, db, user, active),
        amount_error=amount_error,
        amount_for=amount_for,
        amount_value=amount_value,
        amount_unit=amount_unit,
        name_error=name_error,
        name_for=name_for,
        generated_at=page_generated_at(),
    )


@router.get("/shopping", response_class=HTMLResponse)
def shopping_page(
    request: Request,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    return _render_shopping(request, db, user)


@router.post("/shopping/generate")
def generate_shopping(
    user: User = Depends(auth.current_user), db: Session = Depends(get_db, scope="function")
) -> Response:
    sync_shopping(db, user.id)
    return RedirectResponse("/shopping", status_code=303)


@router.post("/shopping/item/{item_id}/check")
def check_shopping_item(
    request: Request,
    item_id: int,
    checked: str = Form(pattern=r"^[01]$"),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    # A list item carries no owner of its own; ownership lives on the parent
    # list, so that is what gets checked.
    listing = live_list(db, user.id)
    item = _item_on_list(db, listing, item_id)
    if item is None:
        return _missing_item(request)
    item.is_checked = checked == "1"
    db.flush()
    return RedirectResponse("/shopping", status_code=303)


@router.post("/shopping/stock")
def stock_shopping(
    request: Request,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    listing = live_list(db, user.id) or sync_shopping(db, user.id)
    try:
        names, event_ids = stock_ticked_items(db, user.id, listing)
    except (ShoppingError, UnitConversionError) as exc:
        db.rollback()
        return _render_shopping(request, db, user, add_error=str(exc), status_code=400)
    sync_shopping(db, user.id)
    pairs = [("added", name) for name in names]
    if event_ids:
        pairs.append(("stocked", ",".join(str(event_id) for event_id in event_ids)))
    query = urlencode(pairs)
    return RedirectResponse("/shopping" + (f"?{query}" if query else ""), status_code=303)


def _restore_stocked_rows(db: Session, user_id: int, ingredient_ids: set[int]) -> None:
    """Clear the stock mark, then rebuild so a covered line can come back ticked.

    Stocking rebuilds and drops a recipe row once the purchase covers it. The
    row is gone, so the tick it had is put on the row the rebuild creates.
    A row that is still on the list keeps whatever tick the shopper left.
    """
    listing = live_list(db, user_id)
    still_there: set[int] = set()
    if listing is not None:
        for item in listing.items:
            if item.ingredient_id in ingredient_ids:
                if item.is_stocked and item.source == ItemSource.MANUAL:
                    item.is_skipped = False
                item.is_stocked = False
                if item.ingredient_id is not None:
                    still_there.add(item.ingredient_id)
        db.flush()
    rebuilt = sync_shopping(db, user_id)
    for item in rebuilt.items:
        if item.ingredient_id not in ingredient_ids or item.is_skipped:
            continue
        item.is_stocked = False
        if item.ingredient_id not in still_there:
            item.is_checked = True
    db.flush()


@router.post("/shopping/stock/undo")
def undo_stock_shopping(
    stocked: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    events = _purchase_events(db, user.id, stocked)
    if events:
        voided = void_events(db, user.id, [event.id for event in events])
        _restore_stocked_rows(db, user.id, {event.ingredient_id for event in voided})
    return RedirectResponse("/shopping", status_code=303)


@router.post("/shopping/add")
def add_shopping_item(
    request: Request,
    name: str = Form(""),
    amount: str = Form(""),
    unit: str = Form(""),
    package_qty: str = Form(""),
    package_unit: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    def show(message: str = "", *, word: str = "") -> HTMLResponse:
        return _render_shopping(
            request,
            db,
            user,
            add_error=message,
            add_name=name,
            add_amount=amount,
            add_unit=unit,
            package_word=word,
            package_qty=package_qty,
            package_unit=package_unit,
            status_code=400,
        )

    parsed: float | None = None
    if amount.strip():
        try:
            parsed = parse_amount(amount)
        except InputUnitError as exc:
            return show(str(exc))
    listing = live_list(db, user.id) or sync_shopping(db, user.id)
    try:
        item = add_manual_item(
            db,
            listing,
            name,
            amount=parsed,
            unit=unit.strip() or None,
            package_qty=package_qty,
            package_unit=package_unit,
        )
    except NeedsPackage as exc:
        return show(exc.detail, word=exc.word)
    except ShoppingError as exc:
        return show(str(exc))
    return _shop_redirect(listed=item.label)


def _amount_error(
    request: Request,
    db: Session,
    user: User,
    item_id: int,
    message: str,
    amount: str,
    unit: str,
) -> HTMLResponse:
    return _render_shopping(
        request,
        db,
        user,
        amount_error=message,
        amount_for=item_id,
        amount_value=amount,
        amount_unit=unit,
        status_code=400,
    )


@router.post("/shopping/item/{item_id}/have")
def have_shopping_item(
    request: Request,
    item_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if item is None:
        return _missing_item(request)
    ingredient = item.ingredient
    if ingredient is None:
        return _render_shopping(
            request,
            db,
            user,
            add_error=f"{item.label} isn't in the catalog.",
            status_code=400,
        )
    ingredient_id = ingredient.id
    earlier = _earlier_have_it(db, user.id, ingredient_id)
    try:
        event = set_level(
            db,
            user.id,
            ingredient,
            _on_hand_level(ingredient, item.needed_qty),
            note=_HAVE_IT_NOTE,
            guess=True,
        )
    except (UnitConversionError, ValueError) as exc:
        db.rollback()
        return _render_shopping(request, db, user, add_error=str(exc), status_code=400)
    sync_shopping(db, user.id)
    return _shop_redirect(have=str(event.id), always=str(ingredient_id) if earlier else "")


def _check_of(
    db: Session, user_id: int, ingredient_id: int, kind: CheckKind | None = None
) -> CheckRow | None:
    for row in _current_checks(db, user_id):
        if row.ingredient.id == ingredient_id and kind in (None, row.kind):
            return row
    return None


def _check_amount_error(
    request: Request,
    db: Session,
    user: User,
    ingredient_id: int,
    message: str,
    amount: str,
    unit: str,
    *,
    ask: bool = False,
) -> HTMLResponse:
    return _render_shopping(
        request,
        db,
        user,
        check_error=message,
        check_sure=ask,
        check_for=ingredient_id,
        check_amount=amount,
        check_unit=unit,
        status_code=400,
    )


@router.post("/shopping/check/{ingredient_id}/have")
def have_check(
    request: Request,
    ingredient_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    row = _check_of(db, user.id, ingredient_id, CheckKind.UNKNOWN)
    if row is None:
        return _missing_item(request)
    ingredient = row.ingredient
    earlier = _earlier_have_it(db, user.id, ingredient.id)
    try:
        event = set_level(
            db,
            user.id,
            ingredient,
            _on_hand_level(ingredient, row.needed),
            note=_HAVE_IT_NOTE,
            guess=True,
        )
    except (UnitConversionError, ValueError) as exc:
        db.rollback()
        return _render_shopping(
            request,
            db,
            user,
            check_error=str(exc),
            check_for=ingredient.id,
            status_code=400,
        )
    sync_shopping(db, user.id)
    return _shop_redirect(have=str(event.id), always=str(ingredient.id) if earlier else "")


@router.post("/shopping/check/{ingredient_id}/need")
def need_check(
    request: Request,
    ingredient_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    row = _check_of(db, user.id, ingredient_id)
    if row is None:
        return _missing_item(request)
    try:
        event = set_level(db, user.id, row.ingredient, 0, note=_NEED_IT_NOTE)
    except (UnitConversionError, ValueError) as exc:
        db.rollback()
        return _render_shopping(
            request, db, user, check_error=str(exc), check_for=row.ingredient.id, status_code=400
        )
    sync_shopping(db, user.id)
    return _shop_redirect(need=str(event.id))


@router.post("/shopping/check/{ingredient_id}/still")
def still_check(
    request: Request,
    ingredient_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    row = _check_of(db, user.id, ingredient_id, CheckKind.AUDIT)
    if row is None:
        return _missing_item(request)
    event = confirm_level(db, user.id, row.ingredient)
    sync_shopping(db, user.id)
    return _shop_redirect(still=str(event.id))


@router.post("/shopping/check/{ingredient_id}/amount")
def amount_check(
    request: Request,
    ingredient_id: int,
    amount: str = Form(""),
    unit: str = Form(""),
    sure: bool = Form(False),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    row = _check_of(db, user.id, ingredient_id)
    if row is None:
        return _missing_item(request)
    try:
        parsed = parse_amount(amount)
    except InputUnitError as exc:
        return _check_amount_error(request, db, user, ingredient_id, str(exc), amount, unit)
    if parsed < 0:
        return _check_amount_error(
            request, db, user, ingredient_id, "Amount has to be zero or more.", amount, unit
        )
    try:
        event = set_level(
            db,
            user.id,
            row.ingredient,
            parsed,
            unit=resolve_entry_unit(row.ingredient, user.unit_system or "us", unit),
            note=_SET_AMOUNT_NOTE,
        )
    except (UnitConversionError, ValueError) as exc:
        db.rollback()
        return _check_amount_error(request, db, user, ingredient_id, str(exc), amount, unit)
    if not sure and is_unlikely_amount(row.ingredient, event.resulting_quantity):
        question = unlikely_amount_question(user, row.ingredient, event.resulting_quantity)
        db.rollback()
        return _check_amount_error(
            request, db, user, ingredient_id, question, amount, unit, ask=True
        )
    sync_shopping(db, user.id)
    return _shop_redirect(amount_set=str(event.id))


@router.post("/shopping/item/{item_id}/amount")
def edit_shopping_amount(
    request: Request,
    item_id: int,
    amount: str = Form(""),
    unit: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if item is None:
        return _missing_item(request)
    unit_text = unit.strip()
    try:
        parsed = parse_amount(amount)
    except InputUnitError as exc:
        return _amount_error(request, db, user, item.id, str(exc), amount, unit)
    if parsed <= 0:
        return _amount_error(
            request, db, user, item.id, "Amount has to be more than zero.", amount, unit
        )
    if not unit_text:
        return _amount_error(request, db, user, item.id, "Enter a unit.", amount, unit)
    if len(unit_text) > 32:
        return _amount_error(request, db, user, item.id, "Unit is too long.", amount, unit)
    try:
        purchase_qty, purchase_unit = edited_purchase(item.ingredient, parsed, unit_text)
    except (NeedsPackage, InputUnitError) as exc:
        return _amount_error(request, db, user, item.id, str(exc), amount, unit)
    previous_qty = "" if item.purchase_qty is None else str(item.purchase_qty)
    previous_unit = item.purchase_unit or ""
    previous_edited = "1" if item.amount_edited else "0"
    item.purchase_qty = purchase_qty
    item.purchase_unit = purchase_unit
    item.amount_edited = True
    db.flush()
    return _shop_redirect(
        edited=str(item.id),
        prev_qty=previous_qty,
        prev_unit=previous_unit,
        prev_edited=previous_edited,
    )


@router.post("/shopping/item/{item_id}/amount/undo")
def undo_shopping_amount(
    item_id: int,
    qty: str = Form(""),
    unit: str = Form(""),
    amount_edited: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    restored = _parse_amount_undo(qty, unit, amount_edited)
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if restored is None or item is None:
        return RedirectResponse("/shopping", status_code=303)
    quantity, unit_text, edited = restored
    item.purchase_qty = quantity
    item.purchase_unit = unit_text or None
    item.amount_edited = edited
    if edited:
        db.flush()
    else:
        sync_shopping(db, user.id)
    return RedirectResponse("/shopping", status_code=303)


@router.post("/shopping/item/{item_id}/skip")
def skip_shopping_item(
    request: Request,
    item_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if item is None:
        return _missing_item(request)
    kept = item.id
    item.is_skipped = True
    item.is_checked = False
    db.flush()
    sync_shopping(db, user.id)
    return _shop_redirect(removed=str(kept))


@router.post("/shopping/item/{item_id}/unskip")
def unskip_shopping_item(
    request: Request,
    item_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if item is None:
        return _missing_item(request)
    item.is_skipped = False
    db.flush()
    sync_shopping(db, user.id)
    return RedirectResponse("/shopping", status_code=303)


def _unnamed_recipe_lines(db: Session, user_id: int, raw_text: str) -> list[RecipeIngredient]:
    """Every still-unnamed line of this kitchen whose text matches the row."""
    unnamed = db.scalars(
        select(RecipeIngredient)
        .join(Recipe)
        .where(Recipe.user_id == user_id, RecipeIngredient.ingredient_id.is_(None))
        .order_by(Recipe.id, RecipeIngredient.position)
    )
    # Not SQL's lower(): SQLite's leaves every letter outside ASCII as it is.
    return [line for line in unnamed if line.raw_text.casefold() == raw_text.casefold()]


@router.post("/shopping/item/{item_id}/name")
def name_shopping_item(
    request: Request,
    item_id: int,
    name: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    item = _item_on_list(db, live_list(db, user.id), item_id)
    if item is None:
        return _missing_item(request)
    if item.ingredient_id is not None or item.source != ItemSource.RECIPE:
        return _render_shopping(
            request,
            db,
            user,
            add_error="Only an unnamed recipe line can be named from here.",
            status_code=400,
        )
    lines = _unnamed_recipe_lines(db, user.id, item.label)
    if not lines:
        return _render_shopping(
            request,
            db,
            user,
            name_error="That line is no longer on a recipe.",
            name_for=item.id,
            status_code=400,
        )
    try:
        ingredient = name_recipe_lines(db, item.label, name, lines)
    except LineNameError as exc:
        return _render_shopping(
            request,
            db,
            user,
            name_error=str(exc),
            name_for=item.id,
            status_code=400,
        )
    except UnitConversionError as exc:
        return _render_shopping(
            request,
            db,
            user,
            name_error=kitchen_unit_message(exc, lines[0].unit or ""),
            name_for=item.id,
            status_code=400,
        )
    was_ticked = item.is_checked
    rebuilt = sync_shopping(db, user.id)
    if was_ticked:
        for row in rebuilt.items:
            if row.ingredient_id == ingredient.id and not row.is_skipped:
                row.is_checked = True
    return _shop_redirect(named=ingredient.name)


@router.post("/shopping/ingredient/{ingredient_id}/always")
def always_have_ingredient(
    request: Request,
    ingredient_id: int,
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    ingredient = db.get(CanonicalIngredient, ingredient_id)
    if ingredient is None:
        return render(
            request,
            "error.html",
            status_code=404,
            title="Not found",
            detail="No such ingredient",
        )
    ingredient.is_staple = True
    db.flush()
    sync_shopping(db, user.id)
    return _shop_redirect(staple=ingredient.name)
