"""The app has no sign-in, so the deploy must not leave it open to the public."""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from types import ModuleType

import httpx
import pytest

from souschef.config import REPO_ROOT


@pytest.fixture(scope="module")
def deploy() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "deploy_vercel", REPO_ROOT / "scripts" / "deploy_vercel.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _client(respond) -> httpx.Client:  # noqa: ANN001
    return httpx.Client(transport=httpx.MockTransport(respond), base_url="https://api.vercel.com")


LOGIN = httpx.Response(302, headers={"location": "https://vercel.com/sso-api?url=x"})


@pytest.mark.parametrize(
    ("exposed_path", "answer"),
    [
        ("/", httpx.Response(200, text="Tonight's dinner")),
        ("/static/app.css", httpx.Response(200, text="body {}")),
        ("/healthz", httpx.Response(401, headers={"x-request-id": "ab12"})),
        ("/pantry", httpx.Response(302, headers={"location": "/shopping"})),
    ],
)
def test_an_open_site_is_paused(deploy, exposed_path, answer) -> None:  # noqa: ANN001
    calls: list[str] = []

    def vercel(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(200)

    visitor = _client(lambda r: answer if r.url.path == exposed_path else LOGIN)
    with pytest.raises(deploy.DeployError, match="paused"):
        deploy.refuse_strangers(_client(vercel), "prj_1", "kitchen.vercel.app", visitor=visitor)
    assert calls == ["POST /v1/projects/prj_1/pause"]


@pytest.mark.parametrize("answer", [LOGIN, httpx.Response(401, text="Authentication Required")])
def test_a_site_behind_the_login_stays_up(deploy, answer) -> None:  # noqa: ANN001
    def vercel(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected {request.url.path}")

    deploy.refuse_strangers(
        _client(vercel), "prj_1", "kitchen.vercel.app", visitor=_client(lambda _r: answer)
    )


NOT_PUBLISHED = httpx.Response(404, headers={"x-vercel-error": "DEPLOYMENT_NOT_FOUND"})


def test_a_new_address_is_given_time_to_appear(deploy, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(deploy, "PUBLISH_WAIT_SECONDS", 0)
    answers = iter([NOT_PUBLISHED, NOT_PUBLISHED])

    def vercel(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected {request.url.path}")

    visitor = _client(lambda _r: next(answers, LOGIN))
    deploy.refuse_strangers(_client(vercel), "prj_1", "kitchen.vercel.app", visitor=visitor)


@pytest.mark.parametrize(
    "answer",
    [
        NOT_PUBLISHED,
        httpx.Response(404),
        httpx.Response(
            404, headers={"x-vercel-error": "DEPLOYMENT_NOT_FOUND", "x-request-id": "ab12"}
        ),
    ],
)
def test_an_address_that_never_shows_the_login_is_paused(
    deploy, monkeypatch, answer  # noqa: ANN001
) -> None:
    monkeypatch.setattr(deploy, "PUBLISH_WAIT_SECONDS", 0)
    calls: list[str] = []

    def vercel(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200)

    with pytest.raises(deploy.DeployError, match="paused"):
        deploy.refuse_strangers(
            _client(vercel), "prj_1", "kitchen.vercel.app", visitor=_client(lambda _r: answer)
        )
    assert calls == ["/v1/projects/prj_1/pause"]


def _raising(times: int) -> Callable[[httpx.Request], httpx.Response]:
    failures = iter(range(times))

    def visit(request: httpx.Request) -> httpx.Response:
        if next(failures, None) is not None:
            raise httpx.ConnectTimeout("timed out", request=request)
        return LOGIN

    return visit


def test_a_dropped_connection_is_tried_again(deploy, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(deploy, "PUBLISH_WAIT_SECONDS", 0)
    vercel = _client(lambda request: pytest.fail(f"unexpected {request.url.path}"))
    deploy.refuse_strangers(
        vercel, "prj_1", "kitchen.vercel.app", visitor=_client(_raising(2))
    )


def test_a_site_that_cannot_be_checked_is_paused(deploy, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(deploy, "PUBLISH_WAIT_SECONDS", 0)
    calls: list[str] = []

    def vercel(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200)

    with pytest.raises(deploy.DeployError, match="paused"):
        deploy.refuse_strangers(
            _client(vercel), "prj_1", "kitchen.vercel.app", visitor=_client(_raising(10_000))
        )
    assert calls == ["/v1/projects/prj_1/pause"]


def test_a_failed_pause_says_so(deploy, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.setattr(deploy, "PUBLISH_WAIT_SECONDS", 0)
    with pytest.raises(deploy.DeployError, match="could NOT be paused"):
        deploy.refuse_strangers(
            _client(lambda _r: httpx.Response(500)),
            "prj_1",
            "kitchen.vercel.app",
            visitor=_client(lambda _r: httpx.Response(200)),
        )


@pytest.mark.parametrize("applied", [None, {"deploymentType": "preview"}])
def test_nothing_is_uploaded_when_the_login_does_not_cover_production(
    deploy, monkeypatch, applied  # noqa: ANN001
) -> None:
    monkeypatch.setattr(deploy.subprocess, "run", lambda *a, **k: pytest.fail("uploaded"))
    monkeypatch.setattr(deploy, "prepare_database", lambda *a, **k: pytest.fail("migrated"))
    monkeypatch.setattr(deploy, "vercel_token", lambda: "token")
    monkeypatch.setattr(deploy, "_secret", lambda *a, **k: "secret")
    monkeypatch.setattr(deploy, "SECRETS_DIR", REPO_ROOT)
    project = {"id": "prj_1", "accountId": "team_1", "ssoProtection": applied}
    api = _client(lambda _r: httpx.Response(200, json=project))
    monkeypatch.setattr(deploy.httpx, "Client", lambda **_k: api)
    with pytest.raises(deploy.DeployError, match="does not cover every address"):
        deploy.deploy(with_local_kitchen=False)
