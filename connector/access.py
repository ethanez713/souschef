"""The database role the connector signs in as, and proof of what it cannot do.

Run by the deploy script and the tests as the database's owner. Never shipped.
"""

from __future__ import annotations

from sqlalchemy import URL, Connection, text
from sqlalchemy.engine import Engine

ROLE = "souschef_connector"

MAY_READ: dict[str, tuple[str, ...]] = {
    "app_user": ("id",),
    "canonical_ingredient": ("id", "name", "base_unit", "is_staple"),
    "pantry_item": ("user_id", "ingredient_id", "quantity", "location", "last_confirmed_at"),
    "pantry_suggestion": ("user_id", "resolved_at"),
}
MAY_ADD: dict[str, tuple[str, ...]] = {
    "pantry_suggestion": (
        "user_id", "source", "food", "status", "amount", "unit", "place", "note", "created_at",
    ),
}
MAY_COUNT_WITH = "pantry_suggestion_id_seq"


class AccessError(RuntimeError):
    pass


def set_up_role(engine: Engine, password: str) -> None:
    """Create the role if needed, and leave it with exactly the access listed above."""
    if not (password.isascii() and password.isalnum()):
        raise AccessError("the role's password has to be plain letters and digits")
    with engine.begin() as db:
        if not db.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": ROLE}):
            db.execute(text(f"CREATE ROLE {ROLE}"))
        db.execute(
            text(
                f"ALTER ROLE {ROLE} WITH LOGIN NOCREATEDB NOCREATEROLE NOINHERIT "
                f"CONNECTION LIMIT 20 PASSWORD '{password}'"
            )
        )
        db.execute(text(f"ALTER ROLE {ROLE} SET statement_timeout = '8s'"))
        db.execute(text("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
        db.execute(text(f"REVOKE ALL ON SCHEMA public FROM {ROLE}"))
        for kind in ("TABLES", "SEQUENCES", "FUNCTIONS"):
            db.execute(text(f"REVOKE ALL ON ALL {kind} IN SCHEMA public FROM {ROLE}"))
        for table, present in _columns(db).items():
            names = ", ".join(f'"{column}"' for column in present)
            db.execute(text(f'REVOKE ALL ({names}) ON "{table}" FROM {ROLE}'))
        db.execute(text(f"GRANT USAGE ON SCHEMA public TO {ROLE}"))
        for verb, allowed in (("SELECT", MAY_READ), ("INSERT", MAY_ADD)):
            for table, columns in allowed.items():
                db.execute(text(f"GRANT {verb} ({', '.join(columns)}) ON {table} TO {ROLE}"))
        db.execute(text(f"GRANT USAGE ON SEQUENCE {MAY_COUNT_WITH} TO {ROLE}"))
        found = excess_access(db)
        if found:
            raise AccessError(f"the connector's role can do more than it should: {found}")


def _columns(db: Connection) -> dict[str, list[str]]:
    rows = db.execute(
        text(
            "SELECT table_name::text, array_agg(column_name::text) "
            "FROM information_schema.columns WHERE table_schema = 'public' GROUP BY table_name"
        )
    )
    return {table: columns for table, columns in rows}


def excess_access(db: Connection) -> list[str]:
    """Anything the role can do beyond the lists above, however it came by it."""
    held = db.execute(
        text(
            "SELECT verb, table_name::text, column_name::text "
            "FROM information_schema.columns, "
            "unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'REFERENCES']) AS verb "
            "WHERE table_schema = 'public' AND has_column_privilege("
            "CAST(:r AS name), format('public.%I', table_name), column_name::text, verb)"
        ),
        {"r": ROLE},
    )
    allowed = {"SELECT": MAY_READ, "INSERT": MAY_ADD}
    found = [
        f"{verb} {table}.{column}"
        for verb, table, column in held
        if column not in allowed.get(verb, {}).get(table, ())
    ]
    whole = db.execute(
        text(
            "SELECT verb, relname::text FROM pg_class, "
            "unnest(ARRAY['DELETE', 'TRUNCATE', 'TRIGGER']) AS verb "
            "WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p', 'v', 'm') "
            "AND has_table_privilege(CAST(:r AS name), oid, verb)"
        ),
        {"r": ROLE},
    )
    found += [f"{verb} {table}" for verb, table in whole]
    role = db.execute(
        text(
            "SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, "
            "(SELECT count(*) FROM pg_auth_members WHERE member = pg_roles.oid) "
            "FROM pg_roles WHERE rolname = :r"
        ),
        {"r": ROLE},
    ).one()
    if any(role):
        found.append(f"role powers {tuple(role)}")
    if db.scalar(text("SELECT has_schema_privilege(:r, 'public', 'CREATE')"), {"r": ROLE}):
        found.append("CREATE in public")
    return found


def as_connector(owner_url: URL, password: str) -> str:
    """The owner's address with the connector's sign-in, for psycopg."""
    return owner_url.set(
        drivername="postgresql", username=ROLE, password=password
    ).render_as_string(hide_password=False)
