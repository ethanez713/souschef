"""The public connector: nothing without a token, and little with one."""

from __future__ import annotations

import hashlib
import importlib
import io
import itertools
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import psycopg
import pytest
from connector import access, server, store
from sqlalchemy import make_url, text
from sqlalchemy.orm import Session

from souschef.config import REPO_ROOT, get_settings
from souschef.core.catalog import find_ingredient
from souschef.core.inventory import set_level
from souschef.core.suggestion_format import MOST_WAITING, Change, FormatError
from souschef.core.suggestions import latest_waiting
from souschef.models import User

TOKEN = "sc_" + "k3Jx9" * 8
OTHER = "sc_" + "Qw7Lp" * 8


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Unread(io.BytesIO):
    def read(self, *_args: Any) -> bytes:
        raise AssertionError("the body was read")


class FakeStore:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def read_pantry(self) -> dict[str, Any]:
        self.calls.append(("read",))
        return {"foods": [{"food": "eggs"}], "always_have": ["salt"]}

    def suggest(self, source: str, changes: list[Change]) -> None:
        self.calls.append(("suggest", source, changes))


@pytest.fixture
def kitchen(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()
    monkeypatch.setattr(server, "store", fake)
    monkeypatch.setenv(
        server.TOKENS, json.dumps({"Claude": _digest(TOKEN), "Grok": _digest(OTHER)})
    )
    return fake


def _request(
    body: bytes | io.BytesIO = b"",
    *,
    method: str = "POST",
    path: str = "/mcp",
    query: str = "",
    **headers: str,
) -> tuple[str, dict[str, str], bytes]:
    stream = body if isinstance(body, io.BytesIO) else io.BytesIO(body)
    environ = {
        "REQUEST_METHOD": method, "PATH_INFO": path, "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(stream.getvalue())), "wsgi.input": stream,
    } | {f"HTTP_{name.upper()}": value for name, value in headers.items()}
    seen: dict[str, Any] = {}

    def start(status: str, sent: list[tuple[str, str]]) -> None:
        seen.update(status=status, headers=dict(sent))

    answer = b"".join(server.app(environ, start))
    return seen["status"], seen["headers"], answer


def _call(method: str, params: dict | None = None, **headers: str) -> tuple[str, dict[str, Any]]:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": 7, "method": method}
    if params is not None:
        message["params"] = params
    headers = {"authorization": f"Bearer {TOKEN}"} | headers
    status, _headers, body = _request(json.dumps(message).encode(), **headers)
    return status, json.loads(body)


def _modern(method: str, params: dict | None = None, **headers: str) -> tuple[str, dict[str, Any]]:
    meta = {
        "io.modelcontextprotocol/protocolVersion": server.MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    sent = {"mcp_protocol_version": server.MODERN, "mcp_method": method}
    if params and "name" in params:
        sent["mcp_name"] = params["name"]
    return _call(method, {"_meta": meta} | (params or {}), **(sent | headers))


NO_TOKEN: list[dict[str, str]] = [
    {},
    {"authorization": ""},
    {"authorization": "Bearer"},
    {"authorization": "Bearer "},
    {"authorization": f"Bearer {TOKEN[:-1]}"},
    {"authorization": f"Bearer {TOKEN}x"},
    {"authorization": f"Bearer {TOKEN.upper()}"},
    {"authorization": f"Bearer {TOKEN},{OTHER}"},
    {"authorization": f"Bearer {_digest(TOKEN)}"},
    {"authorization": f"Basic {TOKEN}"},
    {"authorization": TOKEN},
    {"authorization": "Bearer " + "a" * 100_000},
    {"authorization": "Bearer \udcff\udcfe"},
    {"authorization": "Bearer null", "x_api_key": TOKEN},
    {"x_api_key": ""},
    {"x_api_key": "Claude"},
    {"x_api_key": _digest(TOKEN)},
    {"cookie": f"token={TOKEN}; authorization=Bearer {TOKEN}"},
    {"x_auth_token": TOKEN},
    {"x_forwarded_authorization": f"Bearer {TOKEN}"},
]
PATHS = (
    "/", "/mcp", "/mcp/", "//mcp", "/MCP", "/sse", "/healthz", "/docs", "/openapi.json",
    "/api/index.py", "/requirements.txt", "/vercel.json", "/.env", "/../mcp",
    "/.well-known/oauth-protected-resource", "/.well-known/oauth-authorization-server",
)


class TestNothingWithoutAToken:
    def test_every_request_gets_the_same_refusal_unread(self, kitchen: FakeStore) -> None:
        body = json.dumps(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "token": TOKEN,
             "params": {"name": "read_pantry", "arguments": {"token": TOKEN}}}
        ).encode()
        methods = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "X")
        answers = {
            (status, tuple(sorted(headers.items())), answer)
            for method, path, sent in itertools.product(methods, PATHS, NO_TOKEN)
            for status, headers, answer in [
                _request(Unread(body), method=method, path=path, query=f"token={TOKEN}", **sent)
            ]
        }
        assert len(answers) == 1
        status, _headers, answer = answers.pop()
        assert (status, answer) == ("401 Unauthorized", b'{"error": "unauthorized"}')
        assert kitchen.calls == []

    @pytest.mark.parametrize(
        "setting",
        [None, "", "not json", "[]", "{}", '"x"', '{"Claude": null}', '{"Claude": ""}',
         json.dumps({"Claude": TOKEN}), '{"Claude": 5}'],
    )
    def test_a_missing_or_broken_token_setting_lets_nobody_in(
        self, kitchen: FakeStore, monkeypatch: pytest.MonkeyPatch, setting: str | None
    ) -> None:
        if setting is None:
            monkeypatch.delenv(server.TOKENS)
        else:
            monkeypatch.setenv(server.TOKENS, setting)
        for sent in [*NO_TOKEN, {"authorization": f"Bearer {TOKEN}"}, {"x_api_key": TOKEN}]:
            assert _request(Unread(), **sent)[0] == "401 Unauthorized"

    def test_a_revoked_token_stops_working(
        self, kitchen: FakeStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(server.TOKENS, json.dumps({"Grok": _digest(OTHER)}))
        assert _request(authorization=f"Bearer {TOKEN}")[0] == "401 Unauthorized"
        assert server.token_owner({"HTTP_X_API_KEY": OTHER}) == "Grok"

    def test_the_edge_turns_away_requests_with_no_token_header(self) -> None:
        config = json.loads((REPO_ROOT / "connector/bundle/vercel.json").read_text())
        deny, everything = config["routes"]
        assert deny["mitigate"] == {"action": "deny"}
        assert {rule["key"] for rule in deny["missing"]} == {"authorization", "x-api-key"}
        assert deny["src"] == everything["src"] == "/(.*)"


class TestWithAToken:
    def test_only_a_post_to_mcp_is_answered(self, kitchen: FakeStore) -> None:
        sent = {"authorization": f"bearer {TOKEN}"}
        for path in PATHS:
            assert _request(path=path, **sent)[0][:3] == ("400" if path == "/mcp" else "404")
        for method in ("GET", "DELETE", "OPTIONS"):
            assert _request(method=method, **sent)[0][:3] == "405"
        assert _request(origin="https://evil.example", **sent)[0][:3] == "403"

    def test_too_large_a_body_is_not_read(self, kitchen: FakeStore) -> None:
        body = Unread(b"x" * (server.MOST_BODY_BYTES + 1))
        assert _request(body, authorization=f"Bearer {TOKEN}")[0][:3] == "413"

    @pytest.mark.parametrize(
        "body",
        [b"", b"{", b"[]", b"null", b"[" * 100_000, b"\xff\xfe", b'{"jsonrpc":"2.0"}',
         b'{"jsonrpc":"2.0","id":null,"method":"ping"}', b'{"jsonrpc":"2.0","id":1,"method":5}',
         b'{"jsonrpc":"2.0","id":1,"method":"ping","params":[]}'],
    )
    def test_a_malformed_message_is_refused(self, kitchen: FakeStore, body: bytes) -> None:
        status, _headers, answer = _request(body, authorization=f"Bearer {TOKEN}")
        assert status == "400 Bad Request" and json.loads(answer)["error"]["code"] < 0

    def test_a_failure_says_nothing_about_itself(
        self, kitchen: FakeStore, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        def fail() -> None:
            raise RuntimeError("postgresql://owner:hunter2@db")

        monkeypatch.setattr(kitchen, "read_pantry", fail)
        status, answer = _call("tools/call", {"name": "read_pantry"})
        assert (status[:3], answer) == ("500", {"error": "internal error"})
        output = "".join(capsys.readouterr())
        assert "hunter2" not in output and TOKEN not in output

    def test_suggestions_carry_the_name_the_token_was_issued_under(
        self, kitchen: FakeStore
    ) -> None:
        arguments = {"changes": [{"food": "eggs", "status": "gone"}], "source": "Mallory"}
        _status, answer = _call(
            "tools/call", {"name": "suggest_pantry_changes", "arguments": arguments},
            authorization=f"Bearer {OTHER}",
        )
        assert answer["result"]["isError"] is False
        assert kitchen.calls == [("suggest", "Grok", [Change("eggs", "gone")])]

    def test_bad_changes_are_explained_and_not_kept(self, kitchen: FakeStore) -> None:
        for arguments in ({}, {"changes": []}, {"changes": [{"food": "eggs", "status": "?"}]}):
            _status, answer = _call(
                "tools/call", {"name": "suggest_pantry_changes", "arguments": arguments}
            )
            assert answer["result"]["isError"] is True
        assert kitchen.calls == []


class TestBothKindsOfClient:
    def test_an_initialize_client(self, kitchen: FakeStore) -> None:
        for asked, agreed in (("2025-06-18", "2025-06-18"), ("2024-01-01", "2025-11-25")):
            _status, answer = _call("initialize", {"protocolVersion": asked})
            assert answer["result"]["protocolVersion"] == agreed
        note = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode()
        status, _headers, body = _request(note, authorization=f"Bearer {TOKEN}")
        assert (status, body) == ("202 Accepted", b"")
        assert _call("ping")[1]["result"] == {}
        tools = _call("tools/list", {})[1]["result"]["tools"]
        assert [tool["name"] for tool in tools] == ["read_pantry", "suggest_pantry_changes"]
        said = _call("tools/call", {"name": "read_pantry"})[1]["result"]["content"][0]["text"]
        assert json.loads(said)["always_have"] == ["salt"]
        status, answer = _call("resources/list")
        assert (status, answer["error"]["code"]) == ("200 OK", -32601)

    def test_a_client_that_sends_its_version_each_time(self, kitchen: FakeStore) -> None:
        found = _modern("server/discover")[1]["result"]
        assert found["resultType"] == "complete" and server.MODERN in found["supportedVersions"]
        assert {"ttlMs", "cacheScope", "tools"} <= set(_modern("tools/list")[1]["result"])
        called = _modern("tools/call", {"name": "read_pantry", "arguments": {}})[1]["result"]
        assert (called["resultType"], called["isError"]) == ("complete", False)

    def test_its_mistakes_get_the_codes_it_expects(self, kitchen: FakeStore) -> None:
        def code(answer: tuple[str, dict[str, Any]]) -> tuple[str, int]:
            return answer[0][:3], answer[1]["error"]["code"]

        assert code(_modern("tools/list", mcp_method="tools/call")) == ("400", -32020)
        assert code(_modern("tools/list", mcp_protocol_version="2025-11-25")) == ("400", -32020)
        wrong_name = _modern("tools/call", {"name": "read_pantry"}, mcp_name="other")
        assert code(wrong_name) == ("400", -32020)
        assert code(_modern("nope")) == ("404", -32601)
        assert code(_modern("tools/call", {"name": "drop"})) == ("400", -32602)
        version = {"io.modelcontextprotocol/protocolVersion": "1900-01-01"}
        assert code(_call("tools/list", {"_meta": version})) == ("400", -32022)
        assert kitchen.calls == []


@pytest.fixture
def role_url(seeded_session: Session, monkeypatch: pytest.MonkeyPatch) -> str:
    """The connector's own sign-in to the test database."""
    from souschef.db import get_engine

    engine = get_engine()
    if engine.dialect.name != "postgresql":
        pytest.skip("roles need Postgres")
    access.set_up_role(engine, "throwaway")
    url = access.as_connector(make_url(get_settings().database_url), "throwaway")
    monkeypatch.setenv(store.DATABASE_URL, url)
    return url


class TestDatabaseRole:
    def test_it_can_do_the_two_things_it_is_for(
        self, role_url: str, seeded_session: Session, user: User
    ) -> None:
        eggs = find_ingredient(seeded_session, "eggs")
        assert eggs is not None
        set_level(seeded_session, user.id, eggs, 12)
        seeded_session.commit()
        assert [food["food"] for food in store.read_pantry()["foods"]] == ["eggs"]
        change = Change("eggs", "have", 6.0, "count", "fridge", "half a carton")
        store.suggest("Claude", [change])
        kept = latest_waiting(seeded_session, user.id)[0]
        assert (kept.source, kept.food, kept.amount) == ("Claude", "eggs", 6.0)

    def test_what_waits_is_capped(
        self, role_url: str, seeded_session: Session, user: User
    ) -> None:
        seeded_session.commit()
        for _ in range(MOST_WAITING // 100):
            store.suggest("Claude", [Change(f"food {n}", "gone") for n in range(100)])
        with pytest.raises(FormatError, match="Too many"):
            store.suggest("Claude", [Change("eggs", "gone")])

    @pytest.mark.parametrize(
        "attempt",
        [
            "SELECT * FROM pantry_item",
            "SELECT food FROM pantry_suggestion",
            "SELECT username FROM app_user",
            "SELECT * FROM recipe",
            "SELECT * FROM stored_credential",
            "SELECT * FROM app_setting",
            "UPDATE pantry_item SET quantity = 0",
            "UPDATE pantry_suggestion SET resolved_at = now()",
            "DELETE FROM pantry_suggestion",
            "DELETE FROM inventory_event",
            "TRUNCATE pantry_item",
            "DROP TABLE pantry_suggestion",
            "CREATE TABLE mine (id int)",
            "INSERT INTO pantry_suggestion (user_id, source, food, status, created_at, event_id) "
            "VALUES (1, 'x', 'x', 'gone', now(), 1)",
            "INSERT INTO inventory_event (user_id) VALUES (1)",
            "SELECT setval('pantry_suggestion_id_seq', 1)",
            "CREATE ROLE other",
            "SELECT pg_read_file('/etc/passwd')",
            "COPY pantry_item TO PROGRAM 'id'",
        ],
    )
    def test_it_can_do_nothing_else(self, role_url: str, attempt: str) -> None:
        with (
            psycopg.connect(role_url) as db,
            pytest.raises(psycopg.errors.InsufficientPrivilege),
        ):
            db.execute(attempt)

    def test_setting_it_up_again_takes_back_anything_extra(self, role_url: str) -> None:
        from souschef.db import get_engine

        engine = get_engine()
        with engine.begin() as db:
            db.execute(text(f"GRANT ALL ON recipe TO {access.ROLE}"))
            db.execute(text(f"GRANT UPDATE (quantity) ON pantry_item TO {access.ROLE}"))
            assert access.excess_access(db)
        access.set_up_role(engine, "throwaway")
        with engine.begin() as db:
            assert access.excess_access(db) == []

    def test_access_that_comes_from_everyone_stops_the_setup(self, role_url: str) -> None:
        from souschef.db import get_engine

        engine = get_engine()
        with engine.begin() as db:
            db.execute(text("GRANT SELECT ON recipe TO PUBLIC"))
        try:
            with pytest.raises(access.AccessError, match=r"SELECT recipe\."):
                access.set_up_role(engine, "throwaway")
        finally:
            with engine.begin() as db:
                db.execute(text("REVOKE ALL ON recipe FROM PUBLIC"))


@pytest.fixture
def deploy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO_ROOT / "scripts"))
    module = importlib.import_module("deploy_connector")
    monkeypatch.setattr(module, "TOKENS_DIR", tmp_path / "tokens")
    monkeypatch.setattr(module.base, "PUBLISH_WAIT_SECONDS", 0)
    return module


def _client(respond: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(respond), base_url="https://api.vercel.com")


class TestDeploy:
    def test_the_connector_itself_passes_the_stranger_check(
        self, deploy: ModuleType, kitchen: FakeStore
    ) -> None:
        def unexpected(request: httpx.Request) -> httpx.Response:
            raise AssertionError(f"unexpected {request.url.path}")

        visitor = httpx.Client(transport=httpx.WSGITransport(app=server.app))
        deploy.refuse_strangers(_client(unexpected), "prj_1", "c.vercel.app", visitor=visitor)
        assert kitchen.calls == []

    @pytest.mark.parametrize("status", [200, 202, 302, 404, 500])
    @pytest.mark.parametrize("path", ["/", "/requirements.txt"])
    def test_any_other_answer_pauses_the_project(
        self, deploy: ModuleType, path: str, status: int
    ) -> None:
        calls: list[str] = []

        def vercel(request: httpx.Request) -> httpx.Response:
            calls.append(f"{request.method} {request.url.path}")
            return httpx.Response(200)

        visitor = _client(lambda r: httpx.Response(status if r.url.path == path else 401))
        with pytest.raises(deploy.DeployError, match="paused"):
            deploy.refuse_strangers(_client(vercel), "prj_1", "c.vercel.app", visitor=visitor)
        assert calls == ["POST /v1/projects/prj_1/pause"]

    def test_only_vercel_s_own_redirects_are_let_past(self, deploy: ModuleType) -> None:
        def to(url: str) -> httpx.Response:
            return httpx.Response(307, headers={"location": url})

        dashboard = to("https://vercel.com/deployments/c.vercel.app/logs")
        assert deploy.is_refusal("/_logs", dashboard)
        assert not deploy.is_refusal("/mcp", dashboard)
        assert not deploy.is_refusal("/_logs", to("https://vercel.com.evil.example/"))
        assert not deploy.is_refusal("/_src", httpx.Response(200))

    def test_a_flood_challenge_is_not_taken_for_a_refusal(self, deploy: ModuleType) -> None:
        challenge = httpx.Response(403, headers={"x-vercel-mitigated": "challenge"})
        with pytest.raises(deploy.DeployError, match="nothing could be checked"):
            deploy.refuse_strangers(
                _client(lambda _r: httpx.Response(500)), "prj_1", "c.vercel.app",
                visitor=_client(lambda _r: challenge),
            )

    def test_tokens_are_long_private_and_revocable(self, deploy: ModuleType) -> None:
        first = deploy.keep_tokens([], [])
        assert list(first) == ["Claude", "Grok"] and len(set(first.values())) == 2
        assert all(len(token) >= 46 for token in first.values())
        modes = {path.stat().st_mode & 0o777 for path in deploy.TOKENS_DIR.iterdir()}
        assert (modes, deploy.TOKENS_DIR.stat().st_mode & 0o777) == ({0o600}, 0o700)
        assert deploy.keep_tokens([], []) == first
        assert deploy.keep_tokens([], ["Grok"]) == {"Claude": first["Claude"]}
        assert deploy.keep_tokens(["Grok"], [])["Grok"] != first["Grok"]
        with pytest.raises(deploy.DeployError):
            deploy.keep_tokens(["../../x"], [])

    def test_the_bundle_holds_only_the_connector(self, deploy: ModuleType, tmp_path: Path) -> None:
        bundle = tmp_path / "bundle"
        bundle.mkdir()
        deploy.fill_bundle(str(bundle))
        files = {str(p.relative_to(bundle)) for p in bundle.rglob("*") if p.is_file()}
        assert files == {
            "api/index.py", "requirements.in", "requirements.txt", "vercel.json",
            "connector/__init__.py", "connector/server.py", "connector/store.py",
            "souschef/__init__.py", "souschef/core/__init__.py",
            "souschef/core/suggestion_format.py",
        }
        load = "import sys; sys.path.insert(0, '.'); from api.index import app; print(app.__name__)"
        ran = subprocess.run(
            [sys.executable, "-I", "-c", load], cwd=bundle, capture_output=True, text=True
        )
        assert ran.stdout == "app\n", ran.stderr


def test_the_connector_pins_the_app_s_database_driver() -> None:
    pin = (REPO_ROOT / "connector/bundle/requirements.in").read_text().strip()
    assert f'"{pin}"' in (REPO_ROOT / "pyproject.toml").read_text()
