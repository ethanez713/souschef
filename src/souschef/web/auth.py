"""The one account every request acts as.

The lowest-id user owns the kitchen. The first request creates that
account when the database has none.
"""

from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.db import get_db
from souschef.models import User


def sole_user(db: Session) -> User:
    """Lowest-id account, created on first use."""
    user = db.scalar(select(User).order_by(User.id))
    if user is None:
        user = User(username="owner", display_name="owner")
        db.add(user)
        db.flush()
    return user


def current_user(request: Request, db: Session = Depends(get_db, scope="function")) -> User:
    """FastAPI dependency: every request acts as the sole account."""
    user = sole_user(db)
    request.state.user = user
    return user
