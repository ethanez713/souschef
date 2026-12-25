"""The account a kitchen belongs to.

Pantry, recipes, plan and shopping list hang off one user. The
ingredient catalog is shared reference data.
"""

from __future__ import annotations

from sqlalchemy.orm import Mapped, mapped_column

from souschef.models.base import Base, TimestampMixin


class User(Base, TimestampMixin):
    __tablename__ = "app_user"

    id: Mapped[int] = mapped_column(primary_key=True)

    # Stored casefolded so "Ethan" and "ethan" cannot become two accounts;
    # `display_name` keeps whatever capitalization was typed.
    username: Mapped[str] = mapped_column(unique=True, index=True)
    display_name: Mapped[str] = mapped_column()

    # Display only; stored quantities are always base units.
    unit_system: Mapped[str] = mapped_column(default="us", server_default="us")
    show_alt_units: Mapped[bool] = mapped_column(default=False, server_default="0")

    def __repr__(self) -> str:
        return f"<User {self.id} {self.username!r}>"
