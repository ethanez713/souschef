"""Fetch recipes from the web and turn them into library entries.

Design constraints worth stating, because they shaped the code:

**NYT Cooking has no public API**, and its terms prohibit automated scraping. So
this is built as an *on-demand, one-recipe-at-a-time* importer: you hand it a URL
you are looking at, it fetches that single page with your own session, and it
stops. There is no crawler, no search backend, and no bulk job. That keeps the
behaviour equivalent to your browser loading a page you pay for.

**Only the session cookie is stored, never the password.** NYT gates login
behind bot detection, so automating it is fragile and risks locking the account,
and a stored password would be a far bigger prize for anyone who got hold of
the database.

Every fetch is gated on ``settings.no_external``, which the test suite turns on
so a test can never quietly reach a real service.
"""

from __future__ import annotations

import ipaddress
import re
import socket
from dataclasses import dataclass

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from souschef.config import get_settings
from souschef.core.crypto import CredentialError, decrypt
from souschef.ingest.recipes.jsonld import RawRecipe, extract_recipe, page_key, unescape_text
from souschef.logconfig import get_logger
from souschef.models import RecipeSource, StoredCredential
from souschef.models.settings import CredentialKind

log = get_logger("souschef.import")

# A browser-shaped User-Agent from a non-browser TLS stack is what Cloudflare
# rejects. Identifying the client honestly is accepted by the sites that were
# refusing the import; pretending to be Chrome is what produced the 403.
USER_AGENT = "SousChef/1.0 (single-page recipe import)"
REQUEST_TIMEOUT = 20.0
MAX_PAGE_BYTES = 10_000_000

_NYT_HOST = re.compile(r"(^|\.)cooking\.nytimes\.com$", re.IGNORECASE)
_NYT_RECIPE_ID = re.compile(r"/recipes/(\d+)")


class RecipeImportError(RuntimeError):
    """Import failed for a reason worth showing the user."""


class ExternalCallBlocked(RecipeImportError):
    """A network call was attempted while external access is disabled."""


@dataclass
class ImportResult:
    recipe: RawRecipe
    source: RecipeSource
    external_id: str | None = None
    # Set when the site sent the fetch somewhere other than the URL that was typed.
    notice: str | None = None


def is_nyt_url(url: str) -> bool:
    try:
        host = httpx.URL(url).host or ""
    except Exception:  # malformed URL is simply not NYT
        return False
    return bool(_NYT_HOST.search(host))


def _guard_external(what: str) -> None:
    if get_settings().no_external:
        raise ExternalCallBlocked(
            f"Refusing to {what}: external calls are disabled. "
            "Set SOUSCHEF_NO_EXTERNAL=false to allow live fetches."
        )


def get_nyt_cookie(session: Session, user_id: int) -> str | None:
    """Decrypt this user's stored NYT session cookie, if they configured one.

    Strictly per-user: it is someone's paid subscription, and lending it to
    another account would both leak the credential and risk NYT revoking it for
    concurrent use.
    """
    credential = session.scalar(
        select(StoredCredential).where(
            StoredCredential.user_id == user_id,
            StoredCredential.kind == CredentialKind.NYT_COOKING_COOKIE,
        )
    )
    if credential is None:
        return None
    try:
        return decrypt(credential.ciphertext)
    except CredentialError:
        # A key rotation shouldn't take the whole importer down; the caller
        # falls back to an unauthenticated fetch and the UI flags re-entry.
        log.error(
            "Stored NYT cookie could not be decrypted -- SOUSCHEF_SECRET_KEY may have "
            "changed. Re-enter the cookie in Settings."
        )
        credential.is_working = False
        return None


def _cookie_jar(header: str) -> httpx.Cookies:
    """The saved cookie, sent to nytimes.com over HTTPS and nowhere a redirect may lead."""
    jar = httpx.Cookies()
    for pair in filter(None, (part.strip() for part in header.split(";"))):
        name, named, value = pair.partition("=")
        if not named:
            name, value = "NYT-S", pair
        jar.set(name, value, domain=".nytimes.com")
    for cookie in jar.jar:
        cookie.secure = True
    return jar


def _is_private_host(host: str) -> bool:
    try:
        found = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    return any(not ipaddress.ip_address(entry[4][0]).is_global for entry in found)


def fetch_html(url: str, *, cookie: str | None = None) -> tuple[str, str]:
    """Fetch one page. The only place this module touches the network.

    Returns the HTML and the URL after redirects. A renamed recipe often comes
    back as a different page, and that final address is the recipe we saved.
    """
    _guard_external(f"fetch {url}")
    try:
        typed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise RecipeImportError("That isn't a web address.") from exc

    def refuse_redirect_inwards(request: httpx.Request) -> None:
        # A page on the internet has no business sending this machine to its own network.
        if request.url.host != typed.host and _is_private_host(request.url.host):
            raise RecipeImportError(
                "That page redirects to a private address, so it was not opened."
            )

    log.info("Fetching %s (authenticated=%s)", url, bool(cookie))
    body = bytearray()
    try:
        with (
            httpx.Client(
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "en-US,en;q=0.9",
                },
                cookies=_cookie_jar(cookie) if cookie else None,
                timeout=REQUEST_TIMEOUT,
                follow_redirects=True,
                event_hooks={"request": [refuse_redirect_inwards]},
            ) as client,
            client.stream("GET", typed) as response,
        ):
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_PAGE_BYTES:
                    raise RecipeImportError("That page is too large to be a recipe.")
    except (httpx.HTTPError, httpx.InvalidURL, UnicodeError) as exc:
        log.warning("Fetch failed for %s: %s", url, exc)
        raise RecipeImportError(f"Could not reach {url}: {exc}") from exc

    if response.status_code == 403:
        log.warning("403 from %s (cookie present=%s)", url, bool(cookie))
        if is_nyt_url(url):
            raise RecipeImportError(
                "NYT refused the request (403). Your saved session cookie may have "
                "expired — re-enter it in Settings."
            )
        raise RecipeImportError("That site blocks automated imports.")
    if response.status_code == 429:
        log.warning("429 from %s", url)
        raise RecipeImportError(
            "That site is rate-limiting requests. Wait a bit and try the same URL again."
        )
    if response.status_code >= 400:
        log.warning("HTTP %d from %s", response.status_code, url)
        raise RecipeImportError(f"{url} returned HTTP {response.status_code}")

    final_url = str(response.url)
    log.info("Fetched %s (%d bytes)", final_url, len(body))
    return body.decode(response.encoding or "utf-8", errors="replace"), final_url


def import_from_url(session: Session, user_id: int, url: str) -> ImportResult:
    """Import a single recipe from any URL, on behalf of one user.

    Tries JSON-LD first because it is the most stable target, then falls back to
    ``recipe-scrapers``, which carries site-specific rules for pages whose markup
    is incomplete.
    """
    url = url.strip()
    if not url.lower().startswith(("http://", "https://")):
        raise RecipeImportError("Enter a full URL starting with http:// or https://")

    nyt = is_nyt_url(url)
    cookie = get_nyt_cookie(session, user_id) if nyt else None
    if nyt:
        url = str(httpx.URL(url).copy_with(scheme="https", port=None))

    if nyt and not cookie:
        raise RecipeImportError(
            "NYT Cooking recipes need your session cookie. Add it in Settings -- "
            "SousChef stores the cookie only, never your password."
        )

    html, final_url = fetch_html(url, cookie=cookie)
    notice = None
    if page_key(url) != page_key(final_url):
        notice = (
            "That link redirected. The saved recipe is the page it landed on: "
            f"{final_url}"
        )

    recipe = extract_recipe(html, source_url=final_url)
    if recipe is None:
        # Worth a warning: JSON-LD is the stable path, so falling through to
        # site-specific scraping is the first sign a source changed its markup.
        log.warning("No JSON-LD recipe found at %s; trying recipe-scrapers", final_url)
        recipe = _scrape_fallback(html, final_url)

    if recipe is None or not recipe.is_usable:
        log.warning("No usable recipe extracted from %s", final_url)
        raise RecipeImportError(
            "No recipe found on that page. If it is behind a paywall, check that "
            "your session cookie is current."
        )

    log.info(
        "Imported %r: %d ingredients, %d servings",
        recipe.title, len(recipe.ingredients), recipe.servings or 0,
    )

    if nyt:
        match = _NYT_RECIPE_ID.search(url)
        return ImportResult(
            recipe=recipe,
            source=RecipeSource.NYT,
            external_id=match.group(1) if match else None,
            notice=notice,
        )
    return ImportResult(
        recipe=recipe, source=RecipeSource.URL, external_id=None, notice=notice
    )


def _scrape_fallback(html: str, url: str) -> RawRecipe | None:
    """Second attempt via recipe-scrapers' site-specific rules."""
    try:
        from recipe_scrapers import scrape_html
    except ImportError:
        return None

    try:
        scraper = scrape_html(html, org_url=url)
    except Exception:  # unsupported site is an expected outcome
        return None

    def safe(getter, default=None):
        try:
            return getter()
        except Exception:  # scrapers raise for absent fields
            return default

    ingredients = safe(scraper.ingredients, []) or []
    if not ingredients:
        return None

    title = unescape_text(safe(scraper.title, "Untitled recipe")) or "Untitled recipe"
    return RawRecipe(
        title=title,
        ingredients=[unescape_text(item) or item for item in ingredients],
        instructions=unescape_text(safe(scraper.instructions)),
        servings=_first_int(safe(scraper.yields)),
        total_minutes=safe(scraper.total_time),
        image_url=safe(scraper.image),
        author=unescape_text(safe(scraper.author)),
        description=unescape_text(safe(scraper.description)),
        source_url=url,
    )


def _first_int(value: object) -> int | None:
    if value is None:
        return None
    match = re.search(r"\d+", str(value))
    return int(match.group()) if match else None
