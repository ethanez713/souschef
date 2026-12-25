"""Put the committed app on Vercel, reachable only by whoever owns the Vercel account.

    pyrun python scripts/deploy_vercel.py [--with-local-kitchen]

SousChef has no sign-in, so Vercel's login is the only thing between the kitchen and the
public. It is required before the first upload, and after each one the site is requested
anonymously: if the app answers, the project is paused.

The first run signs in to Vercel in a browser and asks for the Postgres connection string;
both are kept in ``.secrets/``. The database is backed up to this machine and migrated before
the upload.
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import httpx
from sqlalchemy.exc import SQLAlchemyError

from souschef import config as souschef_config
from souschef.config import REPO_ROOT
from souschef.snapshots import SnapshotError, has_data

PROJECT = "souschef"
VERCEL_CLI = "vercel@69.8.0"
SECRETS_DIR = REPO_ROOT / ".secrets"
LOGIN_FOR_EVERY_URL = {"deploymentType": "all"}
PUBLISH_ATTEMPTS = 30
PUBLISH_WAIT_SECONDS = 1


class DeployError(RuntimeError):
    pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--with-local-kitchen",
        action="store_true",
        help="copy this machine's kitchen into the hosted database, if that is still empty",
    )
    args = parser.parse_args()
    try:
        deploy(with_local_kitchen=args.with_local_kitchen)
    except (
        DeployError, SnapshotError, SQLAlchemyError, httpx.HTTPError, subprocess.CalledProcessError
    ) as exc:
        print(f"Deploy failed: {exc}", file=sys.stderr)
        return 1
    return 0


def deploy(*, with_local_kitchen: bool) -> None:
    if not SECRETS_DIR.is_dir():
        raise DeployError(f"{SECRETS_DIR} does not exist; link it to the secrets vault first")
    token = vercel_token()
    database_url = _secret("database_url", "Postgres connection string")
    encryption_key = _secret("secret_key", generate=lambda: secrets.token_hex(32))

    api = httpx.Client(
        base_url="https://api.vercel.com",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    project = ensure_project(api)
    require_login(api, project["id"])
    host = production_host(api, project["id"])

    prepare_database(database_url, with_local_kitchen=with_local_kitchen)
    set_environment(
        api,
        project["id"],
        secret={
            "SOUSCHEF_DATABASE_URL": database_url,
            "SOUSCHEF_SECRET_KEY": encryption_key,
        },
        plain={
            "SOUSCHEF_ALLOWED_HOSTS": host,
            "SOUSCHEF_TIMEZONE": Path("/etc/timezone").read_text(encoding="utf-8").strip(),
        },
    )
    upload(token, project)
    refuse_strangers(api, project["id"], host)
    check_health(api, project["id"], host)
    print(f"Live at https://{host} (sign in with the Vercel account that owns it)")


def _secret(name: str, prompt: str = "", *, generate: Any = None) -> str:
    path = SECRETS_DIR / name
    if path.is_file():
        return path.read_text(encoding="utf-8").strip()
    value = generate() if generate else getpass.getpass(f"{prompt} (hidden): ").strip()
    if not value:
        raise DeployError(f"no {name} given")
    path.touch(mode=0o600)
    path.write_text(value + "\n", encoding="utf-8")
    return value


def _vercel_cli(*arguments: str) -> list[str]:
    config = str(SECRETS_DIR / "vercel-cli")
    return [
        "npm", "exec", "--yes", f"--package={VERCEL_CLI}", "--", "vercel", "-Q", config, *arguments
    ]


def vercel_token() -> str:
    """The CLI's own login. It lasts hours, and any command renews it."""
    login = SECRETS_DIR / "vercel-cli" / "auth.json"
    if not login.is_file():
        subprocess.run(_vercel_cli("login"), check=True)
    subprocess.run(_vercel_cli("whoami"), check=True, stdout=subprocess.DEVNULL)
    return json.loads(login.read_text(encoding="utf-8"))["token"]


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.is_error:
        reason = body.get("error", {}).get("message") or response.reason_phrase
        raise DeployError(f"Vercel refused {response.request.url.path}: {reason}")
    return body


def ensure_project(
    api: httpx.Client,
    name: str = PROJECT,
    *,
    framework: str | None = "fastapi",
    protection: dict[str, str] = LOGIN_FOR_EVERY_URL,
) -> dict[str, Any]:
    found = api.get(f"/v9/projects/{name}")
    if found.status_code != 404:
        return _json(found)
    return _json(
        api.post(
            "/v11/projects",
            json={"name": name, "framework": framework, "ssoProtection": protection},
        )
    )


def require_login(api: httpx.Client, project_id: str) -> None:
    project = _json(
        api.patch(f"/v9/projects/{project_id}", json={"ssoProtection": LOGIN_FOR_EVERY_URL})
    )
    applied = (project.get("ssoProtection") or {}).get("deploymentType")
    if applied != LOGIN_FOR_EVERY_URL["deploymentType"]:
        raise DeployError(f"Vercel's login does not cover every address (it reports {applied!r})")


def production_host(api: httpx.Client, project_id: str) -> str:
    domains = _json(api.get(f"/v9/projects/{project_id}/domains", params={"redirects": "false"}))
    names = [domain["name"] for domain in domains["domains"] if not domain.get("gitBranch")]
    if not names:
        raise DeployError("the project has no production address yet")
    return min(names, key=len)


def prepare_database(database_url: str, *, with_local_kitchen: bool) -> None:
    from souschef.cli import cmd_backup, cmd_init, cmd_restore
    from souschef.schema import upgrade_schema

    local_snapshot = None
    if with_local_kitchen:
        _use_database("")
        if cmd_backup(argparse.Namespace(keep=14)) != 0:
            raise DeployError("there is no local kitchen to copy")
        from souschef.storage import get_storage

        local_snapshot = max(k for k in get_storage().keys("backups") if "/souschef-" in k)

    _use_database(database_url)
    url = souschef_config.get_settings().sqlalchemy_url
    if has_data(url):
        if local_snapshot:
            raise DeployError(
                "the hosted database is not empty; replace it with `souschef restore` instead"
            )
        cmd_backup(argparse.Namespace(keep=14))
    upgrade_schema(url)
    if local_snapshot:
        cmd_restore(argparse.Namespace(snapshot=local_snapshot))
    cmd_init(argparse.Namespace())


def _use_database(url: str) -> None:
    from souschef.db import reset_engine

    os.environ["SOUSCHEF_DATABASE_URL"] = url
    souschef_config.get_settings.cache_clear()
    reset_engine()


def set_environment(
    api: httpx.Client, project_id: str, *, secret: dict[str, str], plain: dict[str, str]
) -> None:
    """Production only: a preview build must not reach the real kitchen."""
    variables = [
        {"key": key, "value": value, "type": kind, "target": ["production"]}
        for kind, group in (("sensitive", secret), ("plain", plain))
        for key, value in group.items()
    ]
    result = _json(
        api.post(f"/v10/projects/{project_id}/env", params={"upsert": "true"}, json=variables)
    )
    if result.get("failed"):
        raise DeployError(f"Vercel did not store every setting: {len(result['failed'])} failed")


def export_commit(folder: str, tree: str = "HEAD", *paths: str) -> None:
    """Copy what is committed, never the working directory: that holds the local kitchen."""
    archive = subprocess.run(
        ["git", "archive", tree, *paths], cwd=REPO_ROOT, check=True, capture_output=True
    )
    subprocess.run(["tar", "-x", "-C", folder], input=archive.stdout, check=True)


def upload(
    token: str, project: dict[str, Any], fill: Callable[[str], None] = export_commit
) -> None:
    with tempfile.TemporaryDirectory() as export:
        fill(export)
        subprocess.run(
            _vercel_cli("deploy", "--prod", "--yes"),
            cwd=export,
            check=True,
            env={k: v for k, v in os.environ.items() if not k.startswith("SOUSCHEF_")}
            | {
                "VERCEL_TOKEN": token,
                "VERCEL_ORG_ID": project["accountId"],
                "VERCEL_PROJECT_ID": project["id"],
                "VERCEL_TELEMETRY_DISABLED": "1",
            },
        )


def is_vercel_login(response: httpx.Response) -> bool:
    if "x-request-id" in response.headers:  # set by the app on everything it answers
        return False
    if response.is_redirect:
        return httpx.URL(response.headers["location"]).host == "vercel.com"
    return response.status_code == 401


def is_not_published_yet(response: httpx.Response) -> bool:
    """Vercel's own 404, which a new address gives for a moment after the upload."""
    return (
        response.status_code == 404
        and response.headers.get("x-vercel-error") == "DEPLOYMENT_NOT_FOUND"
        and "x-request-id" not in response.headers
    )


def refuse_strangers(
    api: httpx.Client, project_id: str, host: str, *, visitor: httpx.Client | None = None
) -> None:
    visitor = visitor or httpx.Client(timeout=30)
    for path in ("/", "/healthz", "/pantry", "/static/app.css"):
        for _attempt in range(PUBLISH_ATTEMPTS):
            try:
                response = visitor.get(f"https://{host}{path}", follow_redirects=False)
            except httpx.TransportError as exc:
                answer = f"no answer ({exc})"
            else:
                if is_vercel_login(response):
                    break
                answer = f"a {response.status_code}"
                if not is_not_published_yet(response):
                    _pause(api, project_id, path, answer)
            time.sleep(PUBLISH_WAIT_SECONDS)
        else:
            _pause(api, project_id, path, answer)


def _pause(
    api: httpx.Client,
    project_id: str,
    path: str,
    answer: str,
    *,
    expected: str = "Vercel's login",
) -> NoReturn:
    found = f"{path} gave a visitor who was not signed in {answer} instead of {expected}"
    try:
        _json(api.post(f"/v1/projects/{project_id}/pause"))
    except (DeployError, httpx.HTTPError) as exc:
        raise DeployError(
            f"{found}, and the project could NOT be paused: {exc}. Pause it in the Vercel "
            "dashboard now"
        ) from exc
    raise DeployError(f"{found}, so the project is paused (resume it in the Vercel dashboard)")


def check_health(api: httpx.Client, project_id: str, host: str) -> None:
    """Look past the login with a pass that is revoked straight afterwards."""
    pass_url = f"/v1/projects/{project_id}/protection-bypass"
    temporary = secrets.token_hex(16)
    _json(api.patch(pass_url, json={"generate": {"secret": temporary, "note": "deploy check"}}))
    try:
        for _attempt in range(10):
            response = httpx.get(
                f"https://{host}/healthz",
                headers={"x-vercel-protection-bypass": temporary},
                timeout=60,
            )
            if response.status_code == 200 and response.json() == {"status": "ok"}:
                return
            time.sleep(3)
        raise DeployError(f"uploaded, but /healthz says {response.status_code}")
    finally:
        _json(api.patch(pass_url, json={"revoke": {"secret": temporary, "regenerate": False}}))


if __name__ == "__main__":
    raise SystemExit(main())
