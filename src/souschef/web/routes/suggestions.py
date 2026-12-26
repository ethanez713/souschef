"""Routes: pantry changes an AI proposed, waiting for a person."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.config import local_date
from souschef.core.belief import aware
from souschef.core.inventory import pantry_view
from souschef.core.suggestion_format import (
    LONGEST,
    MOST_WAITING,
    FormatError,
    clean_text,
    parse_paste,
    paste_instructions,
)
from souschef.core.suggestions import (
    Applied,
    Reading,
    accept,
    applied_since,
    plain_name,
    read_as_typed,
    read_waiting,
    save_suggestions,
    skip,
    undo,
)
from souschef.core.units import InputUnitError, parse_amount, smallest_stock
from souschef.db import get_db
from souschef.models import (
    CanonicalIngredient,
    EventReason,
    InventoryEvent,
    PantrySuggestion,
    User,
)
from souschef.models.base import utcnow
from souschef.planning.shopping import settle_bought_lines
from souschef.web import auth
from souschef.web.common import restore_stocked_rows, sync_shopping
from souschef.web.suggested import suggested_title
from souschef.web.templating import render, stock_amount, viewer_units

router = APIRouter(prefix="/pantry/suggestions")

LOOK_BACK = timedelta(days=7)


@dataclass(frozen=True)
class Typed:
    """What the accept form holds: the AI's words, or the person's after a refusal."""

    food: str
    amount: str
    unit: str
    # The entry the "is it right?" was about. Sending the same one again answers it.
    asked: str = ""


def _entry(food: str, amount: float, unit: str | None) -> str:
    return f"{food}|{amount:g}|{unit or ''}"


@dataclass(frozen=True)
class Line:
    reading: Reading
    title: str
    says: str
    form: Typed

    @property
    def id(self) -> int:
        return self.reading.suggestion.id


@dataclass(frozen=True)
class AppliedLine:
    title: str
    says: str
    ids: str


def _amount(user: User, ingredient: CanonicalIngredient, level: float) -> str:
    if level < smallest_stock(ingredient.base_unit):
        return "none"
    system, show_alt = viewer_units(user)
    return stock_amount(level, ingredient, system, show_alt)


def _as_written(row: PantrySuggestion) -> str:
    amount = f"{row.amount:g}" if row.amount is not None else ""
    return " ".join(filter(None, (amount, row.unit)))


def _is_plural_of(name: str, other: str) -> bool:
    return name in (other, f"{other}s", f"{other}es")


def _line(reading: Reading, user: User) -> Line:
    row, food = reading.suggestion, reading.ingredient
    names, known_as = reading.foods, plain_name(food.name)
    if reading.gone:
        said = "None left"
    elif reading.level is not None and reading.adds:
        usual = ", the usual pack" if reading.assumed else ""
        said = f"Bought {_amount(user, food, reading.level - reading.held)}{usual}"
    elif reading.level is not None and reading.assumed:
        said = f"{_amount(user, food, reading.level)}, the usual pack"
    elif reading.level is not None:
        said = _amount(user, food, reading.level)
    elif reading.adds:
        amount = " + ".join(filter(None, map(_as_written, reading.counted)))
        said = f"Bought {amount}".strip()
    else:
        said = " + ".join(filter(None, map(_as_written, reading.counted))) or (
            "Some" if reading.question else "Still there"
        )
    if reading.is_new:
        now = "not in your pantry" if reading.gone else "new food"
    elif reading.is_same:
        now = "same as you have"
    else:
        now = f"you have {_amount(user, food, reading.held)}"

    if len(names) > 1:
        title = food.name
        kept_as = " + ".join(
            f"{_as_written(part)} {part.food}".strip() for part in reading.seen
        )
    elif reading.is_new or _is_plural_of(plain_name(names[0]), known_as):
        title, kept_as = food.name, ""
    else:
        title, kept_as = names[0], f"kept as {food.name}"
    notes = dict.fromkeys(part.note for part in reading.seen if part.note)
    says = " · ".join(filter(None, (said, now, kept_as, *notes)))

    single = reading.counted[0] if len(reading.counted) == 1 else None
    form = Typed(
        food=names[0] if len(names) == 1 else food.name,
        amount=f"{single.amount:g}" if single and single.amount is not None else "",
        unit=(single.unit or "") if single else "",
        asked=_entry(row.food, row.amount or 0.0, row.unit) if reading.unlikely else "",
    )
    return Line(reading, title, says, form)


def _applied_line(applied: Applied, user: User) -> AppliedLine:
    after = _amount(user, applied.ingredient, applied.event.resulting_quantity)
    before = _amount(user, applied.ingredient, applied.before)
    return AppliedLine(
        applied.ingredient.name,
        f"{after[:1].upper()}{after[1:]}, was {before}",
        ",".join(map(str, applied.suggestion_ids)),
    )


def _page(
    request: Request,
    db: Session,
    user: User,
    *,
    done: str = "",
    asking: int = 0,
    problem: str = "",
    typed: Typed | None = None,
    paste_error: str = "",
    pasted: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    readings = read_waiting(db, user.id)
    lines = [_line(reading, user) for reading in readings]
    rows = [row for reading in readings for row in reading.rows]
    tracked = [view.ingredient.name for view in pantry_view(db, user.id) if view.is_known]
    return render(
        request,
        "suggestions.html",
        title=suggested_title(rows) if rows else "Update from an AI chat",
        since=local_date(aware(min(row.created_at for row in rows))) if rows else None,
        lines=lines,
        groups=[
            ("", [line for line in lines if not line.reading.is_same]),
            ("Same as you have", [line for line in lines if line.reading.is_same]),
        ],
        applied=[
            _applied_line(applied, user)
            for applied in applied_since(db, user.id, utcnow() - LOOK_BACK)
        ],
        ready=[line.id for line in lines if not line.reading.question],
        toast=_done_toast(db, user, done),
        asking=asking,
        problem=problem,
        typed=typed,
        paste_error=paste_error,
        pasted=pasted,
        instructions=paste_instructions(tracked),
        longest=LONGEST,
        status_code=status_code,
    )


def _ids(text: str) -> list[int]:
    return [int(part) for part in text.split(",") if part.isdecimal()][:MOST_WAITING]


def _done_toast(db: Session, user: User, done: str) -> dict | None:
    rows = db.scalars(
        select(PantrySuggestion).where(
            PantrySuggestion.user_id == user.id,
            PantrySuggestion.id.in_(_ids(done)),
            PantrySuggestion.resolved_at.is_not(None),
        )
    ).all()
    if not rows:
        return None
    foods = {row.event_id or plain_name(row.food): row for row in rows}
    changed = [db.get(InventoryEvent, row.event_id) for row in rows if row.event_id is not None]
    what = rows[0].food if len(foods) == 1 else f"{len(foods)} foods"
    message = f"Updated {what}" if changed else f"Skipped {what}"
    if len(foods) == 1 and changed and changed[0] is not None:
        food = db.get(CanonicalIngredient, changed[0].ingredient_id)
        if food is not None:
            level = _amount(user, food, changed[0].resulting_quantity)
            message = f"Updated {food.name}: {level}"
    return {"message": message, "fields": [("ids", ",".join(str(row.id) for row in rows))]}


def _shown(db: Session, user: User, ids: str) -> list[Reading]:
    """Only what the page listed, so a change that arrived since then still waits."""
    shown = set(_ids(ids))
    return [r for r in read_waiting(db, user.id) if r.suggestion.id in shown]


def _bought_in(events: Iterable[InventoryEvent | None]) -> set[int]:
    return {
        event.ingredient_id
        for event in events
        if event is not None and event.reason == EventReason.PURCHASE
    }


def _update_shopping(db: Session, user: User, events: Iterable[InventoryEvent | None]) -> None:
    settle_bought_lines(db, user.id, _bought_in(events))
    sync_shopping(db, user.id)


def _back(done: Sequence[Reading] = ()) -> RedirectResponse:
    ids = ",".join(str(row.id) for reading in done for row in reading.rows)
    query = f"?done={ids}" if ids else ""
    return RedirectResponse(f"/pantry/suggestions{query}", status_code=303)


@router.get("", response_class=HTMLResponse)
def suggestions_page(
    request: Request,
    done: str = "",
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> HTMLResponse:
    return _page(request, db, user, done=done)


@router.post("/paste")
def paste_suggestions(
    request: Request,
    text: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    try:
        source, changes = parse_paste(text)
        save_suggestions(db, user.id, source, changes)
    except FormatError as exc:
        return _page(request, db, user, paste_error=str(exc), pasted=text, status_code=400)
    return _back()


@router.post("/accept")
def accept_shown(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    done = [reading for reading in _shown(db, user, ids) if not reading.question]
    _update_shopping(db, user, [accept(db, reading) for reading in done])
    return _back(done)


@router.post("/skip")
def skip_shown(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    done = _shown(db, user, ids)
    for reading in done:
        skip(db, reading)
    return _back(done)


@router.post("/undo")
def undo_suggestions(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    undone = undo(db, user.id, _ids(ids))
    if undone:
        restore_stocked_rows(db, user.id, _bought_in(undone))
    return _back()


@router.post("/{suggestion_id}/accept")
def accept_as_typed(
    request: Request,
    suggestion_id: int,
    food: str = Form(""),
    quantity: str = Form(""),
    unit: str = Form(""),
    asked: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """Accept one with the person's own name and amount, which settles any question."""
    shown = _shown(db, user, str(suggestion_id))
    if not shown:
        raise HTTPException(status_code=404, detail="That suggestion is not waiting any more")

    def ask(problem: str, asking_about: str = "") -> HTMLResponse:
        db.rollback()
        return _page(
            request, db, user, asking=suggestion_id, problem=problem,
            typed=Typed(food, quantity, unit, asking_about), status_code=400,
        )

    try:
        amount = parse_amount(quantity)
        name = clean_text(food, "food")
        measure = clean_text(unit, "unit")
    except (InputUnitError, FormatError) as exc:
        return ask(str(exc))
    if name is None:
        return ask("Enter the food's name.")
    if amount <= 0:
        return ask("Amount has to be more than zero.")
    reading = read_as_typed(db, shown[0], food=name, amount=amount, unit=measure)
    entry = _entry(name, amount, measure)
    if reading.unlikely and asked != entry:
        return ask(reading.question, entry)
    if reading.question and not reading.unlikely:
        return ask(reading.question)
    _update_shopping(db, user, [accept(db, reading, stated=True)])
    return _back([reading])
