"""Routes: pantry changes an AI proposed, waiting for a person."""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.config import local_date
from souschef.core.inventory import pantry_view
from souschef.core.suggestion_format import (
    GONE,
    LONGEST,
    MOST_WAITING,
    FormatError,
    clean_text,
    parse_paste,
    paste_instructions,
)
from souschef.core.suggestions import (
    Reading,
    accept,
    latest_waiting,
    read,
    reword,
    save_suggestions,
    skip,
    undo,
)
from souschef.core.units import InputUnitError, parse_amount, smallest_stock
from souschef.db import get_db
from souschef.models import PantrySuggestion, User
from souschef.web import auth
from souschef.web.common import sync_shopping
from souschef.web.suggested import suggested_title
from souschef.web.templating import render, stock_amount, viewer_units

router = APIRouter(prefix="/pantry/suggestions")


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
    says: str
    form: Typed

    @property
    def id(self) -> int:
        return self.reading.suggestion.id


def _line(reading: Reading, user: User) -> Line:
    row = reading.suggestion
    system, show_alt = viewer_units(user)

    def shown(level: float) -> str:
        return stock_amount(level, reading.ingredient, system, show_alt)

    typed = f"{row.amount:g}" if row.amount is not None else ""
    if row.status == GONE:
        said = "None left"
    elif reading.level is not None:
        said = shown(reading.level)
    else:
        said = " ".join(part for part in (typed, row.unit) if part) or "Still there"
    if reading.is_new:
        now = "new food" if row.status != GONE else "not in your pantry"
    elif reading.held >= smallest_stock(reading.ingredient.base_unit):
        now = f"you have {shown(reading.held)}"
    else:
        now = "you have none"
    asked = _entry(row.food, row.amount or 0.0, row.unit) if reading.unlikely else ""
    form = Typed(row.food, typed, row.unit or "", asked)
    return Line(reading, " · ".join(filter(None, (said, now, row.note))), form)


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
    rows = latest_waiting(db, user.id)
    lines = [_line(reading, user) for reading in read(db, rows)]
    tracked = [view.ingredient.name for view in pantry_view(db, user.id) if view.is_known]
    return render(
        request,
        "suggestions.html",
        title=suggested_title(rows) if rows else "Update from an AI chat",
        since=local_date(rows[0].created_at) if rows else None,
        lines=lines,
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
    changed = any(row.event_id is not None for row in rows)
    what = rows[0].food if len(rows) == 1 else f"{len(rows)} foods"
    return {
        "message": f"Updated {what}" if changed else f"Skipped {what}",
        "fields": [("ids", ",".join(str(row.id) for row in rows))],
    }


def _back(done: list[int]) -> RedirectResponse:
    query = f"?done={','.join(map(str, done))}" if done else ""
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
    return _back([])


@router.post("/accept")
def accept_shown(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    """Only what the page listed, so a change that arrived since then still waits."""
    shown = set(_ids(ids))
    rows = [row for row in latest_waiting(db, user.id) if row.id in shown]
    done = [reading for reading in read(db, rows) if not reading.question]
    for reading in done:
        accept(db, reading)
    sync_shopping(db, user.id)
    return _back([reading.suggestion.id for reading in done])


@router.post("/skip")
def skip_shown(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    shown = set(_ids(ids))
    rows = [row for row in latest_waiting(db, user.id) if row.id in shown]
    for row in rows:
        skip(db, row)
    return _back([row.id for row in rows])


@router.post("/undo")
def undo_suggestions(
    ids: str = Form(""),
    user: User = Depends(auth.current_user),
    db: Session = Depends(get_db, scope="function"),
) -> Response:
    if undo(db, user.id, _ids(ids)):
        sync_shopping(db, user.id)
    return _back([])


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
    row = db.get(PantrySuggestion, suggestion_id)
    if row is None or row.user_id != user.id or row.resolved_at is not None:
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
    reword(row, food=name, amount=amount, unit=measure)
    reading = read(db, [row])[0]
    entry = _entry(name, amount, measure)
    if reading.unlikely and asked != entry:
        return ask(reading.question, entry)
    if reading.question and not reading.unlikely:
        return ask(reading.question)
    accept(db, reading)
    sync_shopping(db, user.id)
    return _back([row.id])
