"""Fetching the page a recipe is imported from, over a fake network."""

from __future__ import annotations

import functools
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from souschef.config import get_settings
from souschef.core.crypto import encrypt
from souschef.ingest.recipes import importers
from souschef.ingest.recipes.importers import RecipeImportError, fetch_html, import_from_url
from souschef.models import StoredCredential
from souschef.models.settings import CredentialKind

RECIPE = """<script type="application/ld+json">
{"@type": "Recipe", "name": "Soup", "recipeIngredient": ["1 egg"]}
</script>"""

Site = Callable[[Callable[[httpx.Request], httpx.Response]], list[httpx.Request]]


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> Site:
    """Answer every request with a function, and return the requests as they are made."""
    monkeypatch.setattr(get_settings(), "no_external", False)
    monkeypatch.setattr(
        importers, "_is_private_host", lambda host: host in ("localhost", "10.0.0.5")
    )

    def install(respond: Callable[[httpx.Request], httpx.Response]) -> list[httpx.Request]:
        seen: list[httpx.Request] = []

        def answer(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return respond(request)

        client = functools.partial(httpx.Client, transport=httpx.MockTransport(answer))
        monkeypatch.setattr(importers.httpx, "Client", client)
        return seen

    return install


def _redirect(**hops: str) -> Callable[[httpx.Request], httpx.Response]:
    def respond(request: httpx.Request) -> httpx.Response:
        target = hops.get(request.url.path.strip("/"))
        if target:
            return httpx.Response(302, headers={"location": target})
        return httpx.Response(200, text=RECIPE)

    return respond


def _save_nyt_cookie(session: Session, user_id: int) -> None:
    session.add(
        StoredCredential(
            user_id=user_id,
            kind=CredentialKind.NYT_COOKING_COOKIE,
            ciphertext=encrypt("NYT-S=abc; nyt-a=def"),
            label="test",
            is_working=True,
        )
    )
    session.flush()


def test_a_redirect_is_followed_and_mentioned(session: Session, owner: int, site: Site) -> None:
    seen = site(_redirect(typed="https://example.com/landed"))
    result = import_from_url(session, owner, "https://example.com/typed")
    assert seen[0].headers["User-Agent"].startswith("SousChef/")
    assert result.recipe.source_url == "https://example.com/landed"
    assert result.notice is not None
    assert "https://example.com/landed" in result.notice


def test_the_nyt_cookie_stays_on_nyt_over_https(
    session: Session, owner: int, site: Site
) -> None:
    _save_nyt_cookie(session, owner)
    seen = site(
        lambda request: _redirect(
            **{"recipes/1": "/recipes/1-soup", "recipes/1-soup": "https://elsewhere.test/x"}
        )(request)
    )
    import_from_url(session, owner, "http://cooking.nytimes.com/recipes/1")
    sent = [(str(request.url), request.headers.get("cookie")) for request in seen]
    assert sent == [
        ("https://cooking.nytimes.com/recipes/1", "NYT-S=abc; nyt-a=def"),
        ("https://cooking.nytimes.com/recipes/1-soup", "NYT-S=abc; nyt-a=def"),
        ("https://elsewhere.test/x", None),
    ]


@pytest.mark.parametrize("inside", ["http://localhost:11434/api", "http://10.0.0.5/admin"])
def test_a_page_cannot_redirect_the_import_into_the_private_network(
    site: Site, inside: str
) -> None:
    seen = site(_redirect(typed=inside))
    with pytest.raises(RecipeImportError, match="private address"):
        fetch_html("https://example.com/typed")
    assert [request.url.host for request in seen] == ["example.com"]


@pytest.mark.parametrize(
    ("host", "private"),
    [("127.0.0.1", True), ("192.168.1.4", True), ("::1", True), ("93.184.215.14", False)],
)
def test_private_addresses_are_recognised(host: str, private: bool) -> None:
    assert importers._is_private_host(host) is private


def test_an_oversized_page_is_abandoned(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(importers, "MAX_PAGE_BYTES", 100)
    site(lambda _request: httpx.Response(200, text="x" * 101))
    with pytest.raises(RecipeImportError, match="too large"):
        fetch_html("https://example.com/big")


@pytest.mark.parametrize(
    ("url", "blamed"),
    [
        ("https://www.seriouseats.com/recipe", "That site blocks automated imports"),
        ("https://cooking.nytimes.com/recipes/1", "session cookie may have expired"),
    ],
)
def test_a_refusal_blames_the_cookie_only_for_nyt(site: Site, url: str, blamed: str) -> None:
    site(lambda _request: httpx.Response(403))
    with pytest.raises(RecipeImportError, match=blamed):
        fetch_html(url)


def test_a_blocked_import_offers_the_paste_box(signed_in: TestClient, site: Site) -> None:
    site(lambda _request: httpx.Response(403))
    page = signed_in.post("/recipes/import", data={"url": "https://example.com/blocked"})
    assert page.status_code == 200
    assert "That site blocks automated imports." in page.text
    assert "Paste the recipe text instead" in page.text
    assert 'name="text"' in page.text
    assert 'action="/recipes/paste"' in page.text
    assert "<details" not in page.text


def test_rate_limiting_says_so(site: Site) -> None:
    site(lambda _request: httpx.Response(429))
    with pytest.raises(RecipeImportError, match="rate-limiting"):
        fetch_html("https://example.com/r")


@pytest.mark.parametrize("saved", ["abc", "NYT-S=abc", " NYT-S=abc; "])
def test_a_cookie_pasted_without_its_name_still_works(saved: str) -> None:
    assert dict(importers._cookie_jar(saved)) == {"NYT-S": "abc"}


@pytest.mark.parametrize("url", [
        "http://[::1",
        "http://a\tb.com/",
        "http://\u2100.com",
        "https://cooking.nytimes.com/recipes/1\t2",
    ])
def test_a_malformed_address_is_explained(signed_in: TestClient, site: Site, url: str) -> None:
    seen = site(lambda _request: httpx.Response(200, text=RECIPE))
    response = signed_in.post("/recipes/import", data={"url": url})
    assert response.status_code == 200
    assert "web address" in response.text
    assert seen == []


def test_a_host_name_too_long_to_look_up_is_explained(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "no_external", False)
    with pytest.raises(RecipeImportError, match="Could not reach"):
        fetch_html(f"http://{'a' * 70}.test/")


def test_absurdly_nested_markup_is_not_a_recipe(
    session: Session, owner: int, site: Site
) -> None:
    nested = "[" * 200_000
    site(
        lambda _request: httpx.Response(
            200, text=f'<script type="application/ld+json">{nested}</script>'
        )
    )
    with pytest.raises(RecipeImportError, match="No recipe found"):
        import_from_url(session, owner, "https://example.com/deep")


def test_a_cookie_that_no_header_can_carry_is_refused(signed_in: TestClient) -> None:
    response = signed_in.post("/settings/nyt-cookie", data={"cookie": "NYT-S=“abc”"})
    assert response.status_code == 400
