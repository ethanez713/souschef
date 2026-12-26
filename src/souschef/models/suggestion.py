"""Pantry changes an AI proposed."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import CheckConstraint, Float, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from souschef.models.base import Base, OwnedMixin, utcnow


class PantrySuggestion(Base, OwnedMixin):
    """One proposed change, waiting until someone accepts or skips it.

    The hosted connector may only insert here, so nothing it writes counts as stock: the
    pantry changes when a person accepts the row and the app writes the ledger event.
    """

    __tablename__ = "pantry_suggestion"
    __table_args__ = (
        CheckConstraint("status IN ('have', 'gone', 'bought')", name="status"),
        CheckConstraint("amount IS NULL OR amount > 0", name="amount"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)

    # Who proposed it, as the screen names them: "Claude".
    source: Mapped[str] = mapped_column()
    food: Mapped[str] = mapped_column()
    status: Mapped[str] = mapped_column()
    # All there is, or what was bought, in `unit` as the AI wrote it. None: it could not tell.
    amount: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column()
    place: Mapped[str | None] = mapped_column()
    note: Mapped[str | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(default=utcnow)

    resolved_at: Mapped[datetime | None] = mapped_column(index=True)
    # What accepting it wrote. None on a resolved row: it was skipped, or changed nothing.
    event_id: Mapped[int | None] = mapped_column(
        ForeignKey("inventory_event.id", ondelete="SET NULL")
    )
