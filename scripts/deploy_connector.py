"""Put the pantry connector on Vercel, where an AI service can reach it with a token.

    pyrun python scripts/deploy_connector.py [--issue NAME ...] [--revoke NAME ...]

The app stays behind Vercel's login; this is a second project that holds only
``connector/``. Each AI service gets a token under its own name, and that name is what the
app shows ("Claude suggested changes"). Tokens are kept in ``.secrets/connector_tokens/``;
Vercel gets their digests, and a database role that can only read stock and add suggestions.

After each upload the site is requested the way a stranger would. Any answer but a refusal
pauses the project.
"""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import os
import re
import secrets
import subprocess
import sys
import time
from typing import Any

import deploy_vercel as base
import httpx
import psycopg
from deploy_vercel import DeployError
from sqlalchemy import make_url
from sqlalchemy.exc import SQLAlchemyError

from souschef.config import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT))
from connector import access, server, store

FIRST_NAMES = ("Claude", "Grok")
TOKENS_DIR = base.SECRETS_DIR / "connector_tokens"
# The address AI services use is open; every other address of the project keeps the login.
LOGIN_FOR_OTHER_URLS = {"deploymentType": "prod_deployment_urls_and_all_previews"}

SHARED = ("__init__.py", "core/__init__.py", "core/suggestion_format.py")
SHIPPED = ("__init__.py", "server.py", "store.py")

# On every site it hosts, Vercel answers these itself with a redirect to its dashboard, which
# asks for the account that owns the project.
DASHBOARD_PATHS = ("/_logs", "/_src")
STRANGER_PATHS = (
    "/", "/mcp", "/mcp/", "/api", "/api/index", "/api/index.py", "/healthz", "/docs",
    "/connector/server.py", "/souschef/core/suggestion_format.py", "/requirements.txt",
    "/vercel.json", "/robots.txt", *DASHBOARD_PATHS,
    "/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
)
STRANGER_HEADERS: tuple[dict[str, str], ...] = (
    {},
    {"Authorization": "Bearer " + "A" * 46},
    {"X-API-Key": "A" * 46},
    {"Authorization": "Basic YTpi"},
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--issue", action="append", default=[], metavar="NAME")
    parser.add_argument("--revoke", action="append", default=[], metavar="NAME")
    args = parser.parse_args()
    try:
        deploy(issue=args.issue, revoke=args.revoke)
    except (
        DeployError, access.AccessError, SQLAlchemyError, psycopg.Error, httpx.HTTPError,
        subprocess.CalledProcessError,
    ) as exc:
        print(f"Deploy failed: {exc}", file=sys.stderr)
        return 1
    return 0


def deploy(*, issue: list[str], revoke: list[str]) -> None:
    if not base.SECRETS_DIR.is_dir():
        raise DeployError(f"{base.SECRETS_DIR} does not exist; link it to the secrets vault first")
    tokens = keep_tokens(issue, revoke)
    database_url = prepare_role()

    vercel = base.vercel_token()
    api = httpx.Client(
        base_url="https://api.vercel.com",
        headers={"Authorization": f"Bearer {vercel}"},
        timeout=30,
    )
    # The repository is public, so a name anyone could derive from it would invite floods
    # that count against the account's free usage.
    name = base._secret(
        "connector_project", generate=lambda: f"souschef-connector-{secrets.token_hex(5)}"
    )
    project = base.ensure_project(
        api, name, framework=None, protection=LOGIN_FOR_OTHER_URLS
    )
    host = base.production_host(api, project["id"])
    base.set_environment(
        api,
        project["id"],
        secret={
            store.DATABASE_URL: database_url,
            server.TOKENS: json.dumps({who: _digest(token) for who, token in tokens.items()}),
        },
        plain={},
    )
    base.upload(vercel, project, fill_bundle)
    refuse_strangers(api, project["id"], host)
    for token in tokens.values():
        check_answers(host, token)
    print(f"Live at https://{host}/mcp, with a token for {', '.join(tokens) or 'nobody'}")
    print(f"The tokens are in {TOKENS_DIR}")


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def keep_tokens(issue: list[str], revoke: list[str]) -> dict[str, str]:
    TOKENS_DIR.mkdir(mode=0o700, exist_ok=True)
    for who in revoke:
        (TOKENS_DIR / _checked_name(who)).unlink(missing_ok=True)
    known = [path.name for path in TOKENS_DIR.iterdir()]
    for who in issue or ([] if known or revoke else FIRST_NAMES):
        path = TOKENS_DIR / _checked_name(who)
        if not path.exists():
            path.touch(mode=0o600)
            path.write_text(f"sc_{secrets.token_urlsafe(32)}\n", encoding="utf-8")
    return {
        path.name: path.read_text(encoding="utf-8").strip()
        for path in sorted(TOKENS_DIR.iterdir())
    }


def _checked_name(who: str) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 -]{0,28}", who):
        raise DeployError(f"{who!r} is not a name to show: use up to 29 letters and digits")
    return who


def prepare_role() -> str:
    """The connector's own sign-in to the hosted database, tried out before it is used."""
    from souschef.config import Settings
    from souschef.db import engine_for

    owner = base._secret("database_url", "Postgres connection string")
    password = base._secret("connector_db_password", generate=lambda: secrets.token_hex(32))
    engine = engine_for(Settings(database_url=owner).sqlalchemy_url)
    try:
        access.set_up_role(engine, password)
    finally:
        engine.dispose()
    url = access.as_connector(make_url(owner), password)
    os.environ[store.DATABASE_URL] = url
    store.read_pantry()
    with psycopg.connect(url, connect_timeout=10) as db:
        db.execute(store.SUGGEST, ("deploy check", "nothing", "gone", None, None, None, None))
        db.rollback()
    return url


def fill_bundle(folder: str) -> None:
    base.export_commit(folder, "HEAD:connector/bundle")
    base.export_commit(folder, "HEAD", *(f"connector/{name}" for name in SHIPPED))
    base.export_commit(folder, "HEAD:src", *(f"souschef/{name}" for name in SHARED))


def stop_if_challenged(response: httpx.Response) -> None:
    """Vercel's flood protection answers for the site, which then shows nothing about it."""
    if response.headers.get("x-vercel-mitigated") == "challenge":
        raise DeployError(
            "uploaded, but Vercel is challenging this network after too many requests, so "
            "nothing could be checked. Run this again in an hour"
        )


def is_refusal(path: str, response: httpx.Response) -> bool:
    if path in DASHBOARD_PATHS and response.is_redirect:
        return httpx.URL(response.headers["location"]).host == "vercel.com"
    return response.status_code in (401, 403)


def refuse_strangers(
    api: httpx.Client, project_id: str, host: str, *, visitor: httpx.Client | None = None
) -> None:
    visitor = visitor or httpx.Client(timeout=30)
    ask = json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_pantry"}}
    )
    for path, sent, method in itertools.product(
        STRANGER_PATHS, STRANGER_HEADERS, ("POST", "GET")
    ):
        for _attempt in range(base.PUBLISH_ATTEMPTS):
            try:
                response = visitor.request(
                    method, f"https://{host}{path}", headers=sent, follow_redirects=False,
                    content=ask if method == "POST" else None,
                )
            except httpx.TransportError as exc:
                answer = f"no answer ({exc})"
            else:
                stop_if_challenged(response)
                if is_refusal(path, response):
                    break
                answer = f"a {response.status_code}"
                if not base.is_not_published_yet(response):
                    base._pause(api, project_id, path, answer, expected="a refusal")
            time.sleep(base.PUBLISH_WAIT_SECONDS)
        else:
            base._pause(api, project_id, path, answer, expected="a refusal")


def check_answers(host: str, token: str) -> None:
    message: dict[str, Any] = {
        "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "read_pantry"},
    }
    answer = ""
    for _attempt in range(10):
        response = httpx.post(
            f"https://{host}/mcp", json=message, timeout=60,
            headers={"Authorization": f"Bearer {token}"},
        )
        stop_if_challenged(response)
        if response.status_code == 200 and not response.json()["result"]["isError"]:
            return
        answer = str(response.status_code)
        time.sleep(3)
    raise DeployError(f"uploaded and closed to strangers, but a real token gets {answer}")


if __name__ == "__main__":
    raise SystemExit(main())
