"""an AI can say food was bought, not only that it is there or gone

Revision ID: a9d3e6f1c742
Revises: e7a4c2d91b36
Create Date: 2026-12-25

"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "a9d3e6f1c742"
down_revision: str | Sequence[str] | None = "e7a4c2d91b36"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NAME = "ck_pantry_suggestion_status"


def _allow(statuses: str) -> None:
    with op.batch_alter_table("pantry_suggestion") as batch_op:
        batch_op.drop_constraint(op.f(NAME), type_="check")
        batch_op.create_check_constraint(op.f(NAME), f"status IN ({statuses})")


def upgrade() -> None:
    _allow("'have', 'gone', 'bought'")


def downgrade() -> None:
    # What a bought row did to the pantry is in the ledger, not here.
    op.execute("DELETE FROM pantry_suggestion WHERE status = 'bought'")
    _allow("'have', 'gone'")
