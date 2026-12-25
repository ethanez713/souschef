"""pantry changes proposed by an AI

Revision ID: e7a4c2d91b36
Revises: d2f6b9e3a714
Create Date: 2026-12-25

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e7a4c2d91b36"
down_revision: str | Sequence[str] | None = "d2f6b9e3a714"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "pantry_suggestion",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(), nullable=False),
        sa.Column("food", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("amount", sa.Float(), nullable=True),
        sa.Column("unit", sa.String(), nullable=True),
        sa.Column("place", sa.String(), nullable=True),
        sa.Column("note", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("event_id", sa.Integer(), nullable=True),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "status IN ('have', 'gone')", name=op.f("ck_pantry_suggestion_status")
        ),
        sa.CheckConstraint(
            "amount IS NULL OR amount > 0", name=op.f("ck_pantry_suggestion_amount")
        ),
        sa.ForeignKeyConstraint(
            ["event_id"], ["inventory_event.id"],
            name=op.f("fk_pantry_suggestion_event_id_inventory_event"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["app_user.id"],
            name=op.f("fk_pantry_suggestion_user_id_app_user"), ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_pantry_suggestion")),
    )
    op.create_index(op.f("ix_pantry_suggestion_user_id"), "pantry_suggestion", ["user_id"])
    op.create_index(op.f("ix_pantry_suggestion_resolved_at"), "pantry_suggestion", ["resolved_at"])


def downgrade() -> None:
    op.drop_table("pantry_suggestion")
