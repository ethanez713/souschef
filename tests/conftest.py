"""Shared fixtures.

Tests run against a real SQLite file in a temp directory rather than in-memory, or against
the Postgres database in SOUSCHEF_TEST_DATABASE_URL, so they exercise a production engine.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import make_url, text
from sqlalchemy.orm import Session


def _throwaway_database_url() -> str:
    """Postgres when SOUSCHEF_TEST_DATABASE_URL is set, otherwise SQLite.

    Every test empties every table, so only a server on this machine is accepted.
    """
    url = os.environ.get("SOUSCHEF_TEST_DATABASE_URL", "")
    if url and make_url(url).host not in {"127.0.0.1", "localhost"}:
        raise RuntimeError("SOUSCHEF_TEST_DATABASE_URL must point at this machine")
    return url


@pytest.fixture(scope="session", autouse=True)
def _isolate_settings(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Point the app at a throwaway data dir before anything imports settings."""
    data_dir = tmp_path_factory.mktemp("souschef-data")
    os.environ["SOUSCHEF_DATA_DIR"] = str(data_dir)
    os.environ["SOUSCHEF_CONFIG_DIR"] = str(tmp_path_factory.mktemp("souschef-config"))
    os.environ["SOUSCHEF_NO_EXTERNAL"] = "true"
    os.environ["SOUSCHEF_SECRET_KEY"] = "0" * 64
    os.environ["SOUSCHEF_DATABASE_URL"] = _throwaway_database_url()

    for name in ("SOUSCHEF_TIMEZONE", "SOUSCHEF_ALLOWED_HOSTS"):
        os.environ.pop(name, None)

    from souschef.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def _schema(_isolate_settings: None) -> None:
    from souschef.db import get_engine
    from souschef.models import Base

    Base.metadata.create_all(get_engine())


@pytest.fixture
def session(_schema: None) -> Iterator[Session]:
    """A session rolled back after each test, so tests can't leak into each other."""
    from souschef.db import get_engine
    from souschef.models import Base

    engine = get_engine()
    if engine.dialect.name == "postgresql":
        tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
        with engine.begin() as connection:
            connection.execute(text(f"TRUNCATE {tables} RESTART IDENTITY"))
    else:
        Base.metadata.drop_all(engine)
        Base.metadata.create_all(engine)

    from souschef.db import get_session_factory

    db = get_session_factory()()
    try:
        yield db
    finally:
        db.rollback()
        db.close()


def _make_user(session: Session, username: str, *, is_admin: bool = False):
    """Insert an account directly."""
    from souschef.models import User

    user = User(
        username=username,
        display_name=username,
        password_hash="not-a-usable-hash",
        is_admin=is_admin,
    )
    session.add(user)
    session.flush()
    return user


@pytest.fixture
def user(session: Session):
    """The account that owns whatever a test creates."""
    return _make_user(session, "tester", is_admin=True)


@pytest.fixture
def other_user(session: Session):
    """A second account, for proving one user cannot reach another's data."""
    return _make_user(session, "intruder")


@pytest.fixture
def owner(user) -> int:
    """Shorthand for the owning user's id, which most core calls take."""
    return user.id


# The account web tests act as. Deliberately a different username from the
# `user` fixture, so a test can hold both that account and somebody else's data.
WEB_USERNAME = "webuser"


@pytest.fixture
def client(seeded_session: Session) -> Iterator[TestClient]:
    """A TestClient against the real app and the real test database.

    The host guard refuses the client's default host (``testserver``). Loopback
    is what a real local run sends, so tests use that and do not special-case
    the test host.
    """
    from souschef.web.app import app

    # The app opens its own sessions against the same test database.
    seeded_session.commit()
    yield TestClient(app, base_url="http://127.0.0.1", follow_redirects=False)


@pytest.fixture
def signed_in(client: TestClient, seeded_session: Session) -> TestClient:
    """Ensure the web account exists and is the lowest-id active user."""
    from sqlalchemy import select

    from souschef.models import User

    existing = seeded_session.scalar(
        select(User).where(User.is_active.is_(True)).order_by(User.id)
    )
    if existing is None:
        seeded_session.add(
            User(
                username=WEB_USERNAME,
                display_name=WEB_USERNAME,
                password_hash="not-a-usable-hash",
                is_admin=True,
            )
        )
        seeded_session.commit()
    return client


@pytest.fixture
def web_user(signed_in: TestClient, session: Session):
    """The account requests act as, for seeding data it should see."""
    from sqlalchemy import select

    from souschef.models import User

    session.expire_all()
    user = session.scalar(select(User).where(User.username == WEB_USERNAME))
    assert user is not None
    lowest = session.scalar(select(User).where(User.is_active.is_(True)).order_by(User.id))
    assert lowest is not None and lowest.id == user.id
    return user


@pytest.fixture
def seeded_session(session: Session) -> Session:
    """A session with the real ingredient catalog loaded.

    Uses the shipped seed file rather than a hand-built fixture: the matcher's
    behaviour depends on the actual catalog vocabulary, so testing against a
    toy catalog would prove nothing about production.
    """
    from souschef.core.seeding import seed_ingredients

    seed_ingredients(session)
    session.commit()
    return session


@pytest.fixture(scope="session")
def seed_path() -> Path:
    from souschef.core.seeding import SEED_PATH

    return SEED_PATH
