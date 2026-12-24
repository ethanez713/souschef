"""What every page shares: access, headers, navigation, theme and static files."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


def test_home_needs_no_cookie(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert response.is_redirect is False


@pytest.mark.parametrize("path", ["/login", "/setup", "/join", "/logout"])
def test_account_pages_are_gone(client: TestClient, path: str) -> None:
    assert client.get(path).status_code == 404
    assert client.post(path).status_code == 404


def test_receipt_routes_are_gone(client: TestClient) -> None:
    assert client.get("/receipts").status_code == 404
    uploaded = client.post(
        "/receipts/upload",
        headers={"Origin": "http://127.0.0.1"},
    )
    assert uploaded.status_code == 404


def test_a_foreign_host_is_refused(client: TestClient) -> None:
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 403


def test_a_tailscale_host_is_allowed_behind_the_proxy(client: TestClient) -> None:
    response = client.get(
        "/",
        headers={"Host": "x.tailnet.ts.net", "X-Forwarded-For": "100.64.0.2"},
    )
    assert response.status_code == 200


def test_a_cross_site_post_is_refused(client: TestClient) -> None:
    response = client.post("/", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_a_same_origin_post_is_allowed(client: TestClient) -> None:
    response = client.post(
        "/settings/theme",
        data={"theme": "dark"},
        headers={"Origin": "http://127.0.0.1"},
    )
    assert response.status_code == 303


def test_manifest_declares_share_target(client: TestClient) -> None:
    payload = client.get("/manifest.webmanifest").json()
    assert payload["share_target"]["action"] == "/share"
    assert payload["share_target"]["enctype"] == "application/x-www-form-urlencoded"
    assert payload["display"] == "standalone"


def test_manifest_lists_a_maskable_icon_and_pages_link_the_touch_icon(
    client: TestClient,
) -> None:
    assert client.get("/manifest.webmanifest").json()["icons"] == [
        {
            "src": "/static/icon-192.png",
            "sizes": "192x192",
            "type": "image/png",
            "purpose": "any",
        },
        {
            "src": "/static/icon-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "any",
        },
        {
            "src": "/static/icon-maskable-512.png",
            "sizes": "512x512",
            "type": "image/png",
            "purpose": "maskable",
        },
    ]
    page = client.get("/")
    assert '<link rel="apple-touch-icon" href="/static/apple-touch-icon.png">' in page.text


TOP_LEVEL_PAGES = ("/", "/recipes", "/plan", "/shopping", "/pantry", "/settings")


def test_top_level_pages_have_distinct_titles(signed_in: TestClient) -> None:
    titles = []
    for path in TOP_LEVEL_PAGES:
        response = signed_in.get(path)
        assert response.status_code == 200, path
        match = re.search(r"<title>(.*?)</title>", response.text)
        assert match is not None, path
        titles.append(match.group(1))
    assert all(title.endswith(" · SousChef") and title != " · SousChef" for title in titles)
    assert len(set(titles)) == len(TOP_LEVEL_PAGES)


def test_security_headers_are_set(client: TestClient) -> None:
    headers = client.get("/").headers
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert "img-src 'self' data:;" in headers["Content-Security-Policy"]


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


def test_a_missing_page_is_html(signed_in: TestClient) -> None:
    response = signed_in.get("/recipes/99999")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("text/html")
    assert "No such recipe" in response.text
    assert "Not found" in response.text
    assert '"detail"' not in response.text


def test_unknown_paths_and_the_wrong_method_render_html(signed_in: TestClient) -> None:
    missing = signed_in.get("/nope")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/html")
    assert "Not found" in missing.text
    assert '"detail"' not in missing.text

    asked = signed_in.get("/nope", headers={"Accept": "application/json"})
    assert asked.headers["content-type"].startswith("application/json")

    refresh = signed_in.get("/pantry/add")
    assert refresh.status_code == 303
    assert refresh.headers["location"] == "/pantry"
    assert signed_in.get("/settings/staples").headers["location"] == "/settings"

    wrong_method = signed_in.post("/")
    assert wrong_method.status_code == 405
    assert wrong_method.headers["content-type"].startswith("text/html")
    assert '"detail"' not in wrong_method.text


def test_skip_link_and_nav_come_before_the_page(signed_in: TestClient) -> None:
    text = signed_in.get("/pantry").text
    assert 'href="#main"' in text
    assert 'id="main"' in text
    assert text.index("Skip to content") < text.index('aria-label="Main"') < text.index("<main")


def test_theme_defaults_to_light_and_follows_the_cookie(signed_in: TestClient) -> None:
    assert 'data-theme="light"' in signed_in.get("/settings").text

    chosen = signed_in.post("/settings/theme", data={"theme": "dark"})
    assert chosen.headers["location"] == "/settings"
    assert 'data-theme="dark"' in signed_in.get("/").text

    signed_in.post("/settings/theme", data={"theme": "auto"})
    assert 'data-theme="auto"' in signed_in.get("/settings").text


def test_an_unknown_theme_is_ignored(signed_in: TestClient) -> None:
    signed_in.post("/settings/theme", data={"theme": "neon"})
    signed_in.cookies.set("theme", "neon")
    assert 'data-theme="light"' in signed_in.get("/settings").text


def test_service_worker_is_served_at_the_site_root(client: TestClient) -> None:
    response = client.get("/sw.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    base = (Path(__file__).parent.parent / "src/souschef/web/templates/base.html").read_text()
    assert "register('/sw.js')" in base


def test_shopping_and_pantry_record_when_they_were_rendered(signed_in: TestClient) -> None:
    for path in ("/shopping", "/pantry"):
        page = signed_in.get(path).text
        assert 'data-generated-at="' in page
        assert 'data-generated-at=""' not in page
