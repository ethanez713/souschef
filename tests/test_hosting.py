"""What running on someone else's server needs from the web app."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from souschef.config import REPO_ROOT, get_settings
from souschef.web.static_files import ContentTaggedFiles


def test_only_the_named_hosted_address_is_answered(
    signed_in: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    ours, theirs = {"host": "kitchen.example.test"}, {"host": "other.example.test"}
    assert signed_in.get("/healthz", headers=ours).status_code == 403

    monkeypatch.setattr(get_settings(), "allowed_hosts", "kitchen.example.test")
    assert signed_in.get("/healthz", headers=ours).status_code == 200
    assert signed_in.get("/healthz", headers=theirs).status_code == 403
    cross_site = ours | {"origin": "https://other.example.test"}
    assert signed_in.post("/settings/units", headers=cross_site).status_code == 403


@pytest.mark.parametrize(
    ("host", "origin", "status"),
    [
        ("127.0.0.1:8000", "http://127.0.0.1:8000", 303),
        ("127.0.0.1:8000", "http://127.0.0.1:3000", 403),
        ("127.0.0.1:8000", "http://localhost:8000", 403),
        ("[::1]:8000", "http://[::1]:8000", 303),
        ("kitchen.tail1.ts.net", "https://kitchen.tail1.ts.net", 303),
        ("kitchen.tail1.ts.net", "https://kitchen.tail1.ts.net:443", 303),
        ("kitchen.tail1.ts.net", "https://other.tail1.ts.net", 403),
        ("127.0.0.1:8000", "null", 403),
        ("127.0.0.1:8000", None, 303),
    ],
)
def test_only_a_form_from_this_app_changes_anything(
    signed_in: TestClient, host: str, origin: str | None, status: int
) -> None:
    headers = {"host": host} | ({"origin": origin} if origin is not None else {})
    response = signed_in.post("/settings/theme", data={"theme": "dark"}, headers=headers)
    assert response.status_code == status


def test_a_failing_health_check_keeps_the_database_error_in_the_log(
    signed_in: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    from souschef.db import get_db
    from souschef.web.app import app

    class Unreachable:
        def execute(self, *_args: object) -> None:
            raise RuntimeError("could not connect to db.internal.test")

    app.dependency_overrides[get_db] = Unreachable
    try:
        response = signed_in.get("/healthz")
    finally:
        del app.dependency_overrides[get_db]
    assert response.status_code == 503
    assert "db.internal.test" not in response.text
    assert "db.internal.test" in caplog.text


def test_a_same_length_edit_is_not_served_stale(tmp_path: Path) -> None:
    script = tmp_path / "app.js"
    script.write_text("let timeout = 3")
    os.utime(script, (1, 1))
    client = TestClient(ContentTaggedFiles(directory=tmp_path))
    first = client.get("/app.js")
    seen = {"if-none-match": first.headers["etag"]}
    assert client.get("/app.js", headers=seen).status_code == 304

    script.write_text("let timeout = 8")
    os.utime(script, (1, 1))
    assert client.get("/app.js", headers=seen).text == "let timeout = 8"


def test_the_manifest_is_fetched_with_the_platform_cookie(signed_in: TestClient) -> None:
    """Browsers omit cookies from this one request by default; the platform then refuses it."""
    [link] = re.findall(r'<link rel="manifest"[^>]*>', signed_in.get("/settings").text)
    assert 'crossorigin="use-credentials"' in link


def test_ingredient_lines_parse_with_no_download(tmp_path: Path) -> None:
    script = (
        "import nltk.downloader\n"
        "def refuse(*a, **k): raise AssertionError('tried to download')\n"
        "nltk.downloader.download = refuse\n"
        "import nltk; nltk.data.path[:] = []\n"
        "from souschef.ingest.recipes.parsing import parse_line\n"
        "parsed = parse_line('2 cups chopped onion')\n"
        "assert (parsed.quantity, parsed.name) == (2, 'onion'), parsed\n"
    )
    environment = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]} | {
        "PYTHONPATH": str(REPO_ROOT / "src")
    }
    result = subprocess.run(
        [sys.executable, "-c", script], env=environment, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
