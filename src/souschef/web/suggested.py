"""How the pages name what an AI proposed."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.orm import Session

from souschef.core.suggestions import read_waiting, waiting
from souschef.models import PantrySuggestion


@dataclass(frozen=True)
class Suggested:
    title: str
    count: int


def suggested_title(rows: Sequence[PantrySuggestion]) -> str:
    """Whoever it was by name, unless several did."""
    sources = {row.source for row in rows}
    return f"{sources.pop() if len(sources) == 1 else 'AI'} suggested changes"


def suggested_changes(db: Session, user_id: int) -> Suggested:
    rows = waiting(db, user_id)
    if not rows:
        return Suggested("Update from an AI chat", 0)
    return Suggested(suggested_title(rows), len(read_waiting(db, user_id)))
