"""The hosted pantry connector: a public MCP server that does nothing without a token.

The app itself has no sign-in and stays behind Vercel's login, which an AI service cannot
pass. This is a separate deployment holding none of the app: it can list the pantry and leave
suggestions for a person to accept. Its database role can do no more than that either
(``access.py``), so neither a stolen token nor a bug here can change stock.

``app`` is plain WSGI and speaks both kinds of MCP client: 2026-07-28, where each request
carries its own version, and the earlier ones that open with ``initialize``.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from connector import store
from souschef.core.suggestion_format import (
    CHANGES_SCHEMA,
    RECEIPT_RULE,
    VIDEO_RULE,
    FormatError,
    parse_changes,
)

TOKENS = "SOUSCHEF_CONNECTOR_TOKENS"
MOST_BODY_BYTES = 128 * 1024
LONGEST_TOKEN = 200

MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26")
META = "io.modelcontextprotocol/"
ORIGINS = {"https://claude.ai", "https://claude.com", "https://grok.com"}

PARSE_ERROR, INVALID_REQUEST, NO_SUCH_METHOD = -32700, -32600, -32601
INVALID_PARAMS, INTERNAL_ERROR = -32602, -32603
HEADER_MISMATCH, UNSUPPORTED_VERSION = -32020, -32022

SERVER_INFO = {"name": "souschef-pantry", "title": "SousChef pantry", "version": "1.1.0"}
INSTRUCTIONS = (
    "SousChef tracks what food is at home. Call read_pantry first and reuse its food names, then "
    "suggest_pantry_changes with what you worked out from the person's photos, video, receipt or "
    "message. Suggestions wait for the person to accept them in SousChef, so never say the "
    "pantry has been updated."
)
TOOLS: list[dict[str, Any]] = [
    {
        "name": "read_pantry",
        "title": "Read the pantry",
        "description": (
            "List the food SousChef thinks is at home. Amounts are estimates in g, ml or a count."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "suggest_pantry_changes",
        "title": "Suggest pantry changes",
        "description": (
            "Leave changes for the person to accept or skip in SousChef. Nothing changes until "
            "they do. Send one entry per food you can identify. Leave out food you can't see: "
            f"not seeing it does not mean it is gone. {VIDEO_RULE} {RECEIPT_RULE}"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"changes": CHANGES_SCHEMA},
            "required": ["changes"],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
]


@dataclass(frozen=True)
class Answer:
    status: str
    body: dict[str, Any] | None = None
    headers: list[tuple[str, str]] = field(default_factory=list)


class Refusal(Exception):
    """A JSON-RPC error, with the HTTP status a modern client expects beside it."""

    def __init__(
        self, code: int, message: str, *, status: str = "400 Bad Request", data: Any = None
    ):
        super().__init__(message)
        self.code, self.message, self.status, self.data = code, message, status, data


REFUSED = Answer(
    "401 Unauthorized", {"error": "unauthorized"}, [("WWW-Authenticate", "Bearer")]
)

StartResponse = Callable[[str, list[tuple[str, str]]], Any]


def app(environ: dict[str, Any], start_response: StartResponse) -> Iterable[bytes]:
    try:
        answer = _answer(environ)
    except Exception as exc:
        # The message could quote a request or a connection string; the type cannot.
        print(f"connector failed: {type(exc).__name__}", file=sys.stderr)
        answer = Answer("500 Internal Server Error", {"error": "internal error"})
    body = b"" if answer.body is None else json.dumps(answer.body).encode()
    start_response(
        answer.status,
        [
            ("Content-Type", "application/json"),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("X-Content-Type-Options", "nosniff"),
            *answer.headers,
        ],
    )
    return [] if environ.get("REQUEST_METHOD") == "HEAD" else [body]


def _answer(environ: dict[str, Any]) -> Answer:
    """The token comes first: nothing about the request is read or told apart before it."""
    who = token_owner(environ)
    if who is None:
        return REFUSED
    origin = environ.get("HTTP_ORIGIN")
    if origin and origin not in ORIGINS:
        return Answer("403 Forbidden", {"error": "origin not allowed"})
    if environ.get("PATH_INFO") != "/mcp":
        return Answer("404 Not Found", {"error": "not found"})
    if environ.get("REQUEST_METHOD") != "POST":
        return Answer("405 Method Not Allowed", {"error": "use POST"}, [("Allow", "POST")])
    body = _body(environ)
    if body is None:
        return Answer("413 Content Too Large", {"error": "too large"})
    return _rpc(body, environ, who)


def token_owner(environ: dict[str, Any]) -> str | None:
    """The name the presented token was issued under, or None."""
    header = environ.get("HTTP_AUTHORIZATION")
    if header is not None:
        scheme, _, token = header.partition(" ")
        token = token.strip() if scheme.lower() == "bearer" else ""
    else:
        token = environ.get("HTTP_X_API_KEY", "").strip()
    if not token or len(token) > LONGEST_TOKEN:
        return None
    presented = hashlib.sha256(token.encode("utf-8", "surrogateescape")).hexdigest()
    owner = None
    for name, digest in issued_tokens().items():
        if hmac.compare_digest(digest, presented):
            owner = name
    return owner


def issued_tokens() -> dict[str, str]:
    """Token digests by name. A missing or malformed setting issues none, so refuses everyone."""
    try:
        issued = json.loads(os.environ.get(TOKENS, ""))
    except ValueError:
        return {}
    if not isinstance(issued, dict):
        return {}
    return {
        name: digest
        for name, digest in issued.items()
        if isinstance(digest, str) and len(digest) == 64 and digest.isascii()
    }


def _body(environ: dict[str, Any]) -> bytes | None:
    try:
        length = int(environ.get("CONTENT_LENGTH") or 0)
    except ValueError:
        return None
    if not 0 <= length <= MOST_BODY_BYTES:
        return None
    return environ["wsgi.input"].read(length)


def _rpc(body: bytes, environ: dict[str, Any], who: str) -> Answer:
    request_id: str | int | None = None
    modern = False
    try:
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            raise Refusal(PARSE_ERROR, "The body is not JSON.") from None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            raise Refusal(INVALID_REQUEST, "Send one JSON-RPC 2.0 message.")
        method, params = message.get("method"), message.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            raise Refusal(INVALID_REQUEST, "method has to be text and params an object.")
        if "id" not in message:
            return Answer("202 Accepted")
        if isinstance(message["id"], bool) or not isinstance(message["id"], str | int):
            raise Refusal(INVALID_REQUEST, "id has to be text or a whole number.")
        request_id = message["id"]
        modern = _is_modern(method, params, environ)
        result = _modern(method, params, who) if modern else _legacy(method, params, who)
    except Refusal as refusal:
        error: dict[str, Any] = {"code": refusal.code, "message": refusal.message}
        if refusal.data is not None:
            error["data"] = refusal.data
        # Earlier clients read an error status as a broken connection, not as an answer.
        status = refusal.status if modern or request_id is None else "200 OK"
        if refusal.code in (HEADER_MISMATCH, UNSUPPORTED_VERSION):
            status = refusal.status
        return Answer(status, {"jsonrpc": "2.0", "id": request_id, "error": error})
    return Answer("200 OK", {"jsonrpc": "2.0", "id": request_id, "result": result})


def _is_modern(method: str, params: dict[str, Any], environ: dict[str, Any]) -> bool:
    """Whether this is a request that carries its own version, once that has been checked."""
    meta = params.get("_meta")
    version = meta.get(f"{META}protocolVersion") if isinstance(meta, dict) else None
    declared = environ.get("HTTP_MCP_PROTOCOL_VERSION")
    if version is None:
        if declared == MODERN or method == "server/discover":
            raise Refusal(HEADER_MISMATCH, f"_meta needs {META}protocolVersion.")
        return False
    if version != MODERN:
        supported = [MODERN, *LEGACY]
        raise Refusal(
            UNSUPPORTED_VERSION, "Unsupported protocol version",
            data={"supported": supported, "requested": str(version)[:40]},
        )
    if declared != version:
        raise Refusal(HEADER_MISMATCH, "MCP-Protocol-Version does not match the request.")
    if environ.get("HTTP_MCP_METHOD") != method:
        raise Refusal(HEADER_MISMATCH, "Mcp-Method does not match the request.")
    if method == "tools/call" and _plain(environ.get("HTTP_MCP_NAME")) != params.get("name"):
        raise Refusal(HEADER_MISMATCH, "Mcp-Name does not match the request.")
    return True


def _plain(header: str | None) -> str | None:
    """A header value, out of the wrapper clients put around text that is not plain ASCII."""
    if header is None or not (header.startswith("=?base64?") and header.endswith("?=")):
        return header
    try:
        return base64.b64decode(header[9:-2], validate=True).decode()
    except (binascii.Error, UnicodeDecodeError):
        return None


def _modern(method: str, params: dict[str, Any], who: str) -> dict[str, Any]:
    if not isinstance(params["_meta"].get(f"{META}clientCapabilities"), dict):
        raise Refusal(INVALID_PARAMS, f"_meta needs {META}clientCapabilities.")
    stamp = {"resultType": "complete", "_meta": {f"{META}serverInfo": SERVER_INFO}}
    cached = {"ttlMs": 3_600_000, "cacheScope": "private"}
    if method == "server/discover":
        return stamp | cached | {
            "supportedVersions": [MODERN, *LEGACY],
            "capabilities": {"tools": {}},
            "instructions": INSTRUCTIONS,
        }
    if method == "tools/list":
        return stamp | cached | {"tools": TOOLS}
    if method == "tools/call":
        return stamp | _call(params, who)
    raise Refusal(NO_SUCH_METHOD, "Method not found", status="404 Not Found")


def _legacy(method: str, params: dict[str, Any], who: str) -> dict[str, Any]:
    if method == "initialize":
        asked = params.get("protocolVersion")
        return {
            "protocolVersion": asked if asked in LEGACY else LEGACY[0],
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        return _call(params, who)
    raise Refusal(NO_SUCH_METHOD, "Method not found")


def _call(params: dict[str, Any], who: str) -> dict[str, Any]:
    name, arguments = params.get("name"), params.get("arguments", {})
    if not isinstance(arguments, dict):
        raise Refusal(INVALID_PARAMS, "arguments has to be an object.")
    try:
        if name == "read_pantry":
            said = json.dumps(store.read_pantry(), ensure_ascii=False)
        elif name == "suggest_pantry_changes":
            changes = parse_changes(arguments.get("changes"))
            store.suggest(who, changes)
            what = "1 change" if len(changes) == 1 else f"{len(changes)} changes"
            said = (
                f"{what} waiting in SousChef. The person has to open Pantry there and accept "
                "them before anything counts."
            )
        else:
            raise Refusal(INVALID_PARAMS, "Unknown tool")
    except FormatError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    return {"content": [{"type": "text", "text": said}], "isError": False}
