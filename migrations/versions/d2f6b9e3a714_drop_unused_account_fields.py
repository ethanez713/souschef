"""drop invites, sign-in fields, meal locks, and recipe ratings and favorites

Revision ID: d2f6b9e3a714
Revises: b1e4c8a07d53
Create Date: 2026-12-24

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2f6b9e3a714"
down_revision: str | Sequence[str] | None = "b1e4c8a07d53"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_table("invite")
    # Not batch mode: on SQLite that drops and rebuilds the table, and every kitchen row
    # cascades from app_user.
    for column in ("password_hash", "is_admin", "is_active", "last_login_at", "session_epoch"):
        op.drop_column("app_user", column)
    op.drop_column("meal_plan_entry", "is_locked")
    op.drop_column("recipe", "rating")
    op.drop_column("recipe", "is_favorite")


def downgrade() -> None:
    off, on = sa.false(), sa.true()
    op.add_column(
        "recipe", sa.Column("is_favorite", sa.Boolean(), nullable=False, server_default=off)
    )
    op.add_column("recipe", sa.Column("rating", sa.Integer(), nullable=True))
    op.add_column(
        "meal_plan_entry", sa.Column("is_locked", sa.Boolean(), nullable=False, server_default=off)
    )
    for column in (
        sa.Column("password_hash", sa.String(length=255), nullable=False, server_default="!"),
        sa.Column("is_admin", sa.Boolean(), nullable=False, server_default=on),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=on),
        sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("session_epoch", sa.Integer(), nullable=False, server_default="0"),
    ):
        op.add_column("app_user", column)

    op.create_table(
        "invite",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("created_by_id", sa.Integer(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("redeemed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("redeemed_by_id", sa.Integer(), nullable=True),
        sa.Column("note", sa.String(length=120), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["created_by_id"], ["app_user.id"],
            name=op.f("fk_invite_created_by_id_app_user"), ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["redeemed_by_id"], ["app_user.id"],
            name=op.f("fk_invite_redeemed_by_id_app_user"), ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_invite")),
    )
    op.create_index(op.f("ix_invite_code_hash"), "invite", ["code_hash"], unique=True)
    op.create_index(op.f("ix_invite_created_by_id"), "invite", ["created_by_id"], unique=False)
