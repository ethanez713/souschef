"""The two things the connector does in the database, as the role ``access.py`` sets up."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

import psycopg

from souschef.core.suggestion_format import MOST_WAITING, Change, FormatError

DATABASE_URL = "SOUSCHEF_CONNECTOR_DATABASE_URL"
MOST_FOODS = 1_000

# One kitchen, and the app acts for the first account.
OWNER = "SELECT min(id) FROM app_user"

FOODS = f"""
    SELECT food.name, item.quantity, food.base_unit, item.location, item.last_confirmed_at::date
    FROM pantry_item AS item
    JOIN canonical_ingredient AS food ON food.id = item.ingredient_id
    WHERE item.user_id = ({OWNER}) AND item.quantity > 0 AND NOT food.is_staple
    ORDER BY food.name
    LIMIT {MOST_FOODS}
"""
ALWAYS = f"SELECT name FROM canonical_ingredient WHERE is_staple ORDER BY name LIMIT {MOST_FOODS}"
WAITING = f"""
    SELECT count(*) FROM pantry_suggestion
    WHERE user_id = ({OWNER}) AND resolved_at IS NULL
"""
SUGGEST = f"""
    INSERT INTO pantry_suggestion
        (user_id, source, food, status, amount, unit, place, note, created_at)
    VALUES (({OWNER}), %s, %s, %s, %s, %s, %s, %s, now())
"""


def _connect() -> psycopg.Connection[Any]:
    # Neon's pooler hands each transaction a different connection, where a statement prepared
    # on the last one does not exist.
    return psycopg.connect(
        os.environ[DATABASE_URL], connect_timeout=10, prepare_threshold=None
    )


def read_pantry() -> dict[str, Any]:
    with _connect() as db:
        foods = db.execute(FOODS).fetchall()
        always = db.execute(ALWAYS).fetchall()
    return {
        "foods": [
            {
                "food": name,
                "amount": round(quantity, 1),
                "unit": unit,
                "place": place.lower(),
                "last_checked": checked.isoformat(),
            }
            for name, quantity, unit, place, checked in foods
        ],
        "always_have": [name for (name,) in always],
    }


def suggest(source: str, changes: Sequence[Change]) -> None:
    with _connect() as db:
        row = db.execute(WAITING).fetchone()
        if row is None or row[0] + len(changes) > MOST_WAITING:
            raise FormatError(
                "Too many suggestions are waiting. Ask the person to accept or skip some first."
            )
        with db.cursor() as cursor:
            cursor.executemany(
                SUGGEST,
                [
                    (source, c.food, c.status, c.amount, c.unit, c.place, c.note)
                    for c in changes
                ],
            )
