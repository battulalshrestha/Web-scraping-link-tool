"""
Core extraction engine — Layer 1 + Layer 2
==========================================

Layer 1  HTTPX (async, HTTP/2)
         ↓ if JS-shell detected
Layer 2  Playwright Chromium (headless, full JS render)

Public entry point:

    extraction: PageExtraction = await extract_page(url, force_browser=False)

The returned PageExtraction contains:
  • A nested heading tree (h1-h6) with nearby paragraph text
  • Page metadata (title, og:*, canonical, robots meta)
  • Every link on the page with is_internal flag
  • Word count of visible body text
  • Which fetch method was used (httpx | playwright)
  • HTTP status code (when available)
  • Error string on failure (instead of raising)
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup, NavigableString, Tag

from app.api.schemas import HeadingNode, LinkItem, MetaInfo, PageExtraction
from app.core.config import settings
from app.core.robots import is_allowed

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HEADING_RE = re.compile(r"^h([1-6])$", re.IGNORECASE)
NEARBY_TEXT_MAX_CHARS = 400   # max chars of paragraph text stored per heading
_SKIP_TAGS = {"script", "style", "noscript", "head", "meta", "link"}


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

async def extract_page(url: str, force_browser: bool = False) -> PageExtraction:
    """
    Extract headings, metadata, and links from *url*.

    1. Check robots.txt (unless RESPECT_ROBOTS_TXT=false).
    2. Unless force_browser=True, try a plain HTTPX fetch first.
    3. If the result looks like a JavaScript shell, escalate to Playwright.
    4. Return a PageExtraction with error=None on success, error=<msg> on failure.
    """
    # ── robots.txt check ────────────────────────────────────────────────────
    if not await is_allowed(url):
        logger.info("robots.txt blocks %s", url)
        return PageExtraction(
            url=url,
            fetched_at=datetime.now(timezone.utc),
            method="httpx",
            error="Disallowed by robots.txt",
        )

    # ── Layer 1: HTTPX ───────────────────────────────────────────────────────
    if not force_browser:
        extraction, is_shell = await _fetch_httpx(url)
        if extraction.error is None and not is_shell:
            logger.debug("HTTPX succeeded for %s", url)
            return extraction
        if extraction.error:
            logger.info("HTTPX failed for %s: %s — trying Playwright", url, extraction.error)
        else:
            logger.info("JS shell detected for %s — escalating to Playwright", url)

    # ── Layer 2: Playwright ──────────────────────────────────────────────────
    return await _fetch_playwright(url)


# ---------------------------------------------------------------------------
# Layer 1: HTTPX fetch
# ---------------------------------------------------------------------------

async def _fetch_httpx(url: str) -> tuple[PageExtraction, bool]:
    """
    Fetch *url* with HTTPX.
    Returns (PageExtraction, is_js_shell).
    is_js_shell=True means the caller should escalate to Playwright.
    """
    headers = {
        "User-Agent": settings.USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
    }
    try:
        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(settings.REQUEST_TIMEOUT),
            http2=True,
            headers=headers,
        ) as client:
            response = await client.get(url)
            html = response.text
            status_code = response.status_code
            final_url = str(response.url)  # after redirects

        logger.debug("HTTPX %s -> %d (%d bytes)", url, status_code, len(html))

        if status_code >= 400:
            return (
                PageExtraction(
                    url=final_url,
                    fetched_at=datetime.now(timezone.utc),
                    method="httpx",
                    status_code=status_code,
                    error=f"HTTP {status_code}",
                ),
                False,
            )

        extraction = _parse_html(html, final_url, method="httpx", status_code=status_code)
        is_shell = _is_js_shell(html)
        return extraction, is_shell

    except httpx.TimeoutException:
        return (
            PageExtraction(
                url=url,
                fetched_at=datetime.now(timezone.utc),
                method="httpx",
                error=f"Request timed out after {settings.REQUEST_TIMEOUT}s",
            ),
            False,
        )
    except httpx.HTTPError as exc:
        return (
            PageExtraction(
                url=url,
                fetched_at=datetime.now(timezone.utc),
                method="httpx",
                error=f"HTTP error: {exc}",
            ),
            False,
        )
    except Exception as exc:
        logger.exception("Unexpected error fetching %s with HTTPX", url)
        return (
            PageExtraction(
                url=url,
                fetched_at=datetime.now(timezone.utc),
                method="httpx",
                error=f"Unexpected error: {exc}",
            ),
            False,
        )


# ---------------------------------------------------------------------------
# Layer 2: Playwright fetch
# ---------------------------------------------------------------------------
async def _fetch_playwright(url: str) -> PageExtraction:
    """
    Run Playwright in a separate thread with its own ProactorEventLoop.
    This is required on Windows + Python 3.13 where the main asyncio loop
    does not support subprocess creation via async_playwright().
    """
    import concurrent.futures

    def _run_in_thread():
        # Create a brand new ProactorEventLoop in this thread
        loop = asyncio.ProactorEventLoop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(_playwright_fetch_inner(url))
        finally:
            loop.close()

    loop = asyncio.get_event_loop()
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = loop.run_in_executor(pool, _run_in_thread)
        return await future


async def _playwright_fetch_inner(url: str) -> PageExtraction:
    """The actual Playwright logic — runs inside a dedicated ProactorEventLoop thread."""
    try:
        from playwright.async_api import async_playwright, TimeoutError as PWTimeoutError

        async with async_playwright() as pw:
            browser = await pw.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                ],
            )
            context = await browser.new_context(
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/122.0.0.0 Safari/537.36"
                ),
                java_script_enabled=True,
                ignore_https_errors=True,
                viewport={"width": 1280, "height": 900},
            )
            page = await context.new_page()

            await page.route(
                "**/*",
                lambda route: route.abort()
                if route.request.resource_type in ("media", "font")
                else route.continue_(),
            )

            status_code = None
            try:
                response = await page.goto(
                    url,
                    wait_until="networkidle",
                    timeout=settings.PLAYWRIGHT_TIMEOUT,
                )
                status_code = response.status if response else None
            except PWTimeoutError:
                logger.warning("Playwright timeout for %s — using partial render", url)

            try:
                await page.evaluate("""
                    async () => {
                        const delay = ms => new Promise(r => setTimeout(r, ms));
                        const totalHeight = document.body.scrollHeight;
                        const step = Math.floor(totalHeight / 6);
                        for (let pos = 0; pos <= totalHeight; pos += step) {
                            window.scrollTo(0, pos);
                            await delay(400);
                        }
                        window.scrollTo(0, 0);
                    }
                """)
                await page.wait_for_timeout(1500)
            except Exception:
                pass
            html = await page.content()
            final_url = page.url
            await browser.close()

        return _parse_html(html, final_url, method="playwright", status_code=status_code)

    except Exception as exc:
        logger.exception("Playwright inner failed for %s", url)
        return PageExtraction(
            url=url,
            fetched_at=datetime.now(timezone.utc),
            method="playwright",
            error=f"Playwright error: {exc}",
        )

def _parse_html(
    html: str,
    url: str,
    method: str,
    status_code: Optional[int] = None,
) -> PageExtraction:
    """
    Parse raw HTML into a PageExtraction.
    Uses lxml as the BeautifulSoup parser backend.
    """
    soup = BeautifulSoup(html, "html.parser")
    base = _base_url(url)

    return PageExtraction(
        url=url,
        fetched_at=datetime.now(timezone.utc),
        method=method,  # type: ignore[arg-type]
        status_code=status_code,
        headings=_build_heading_tree(soup),
        meta=_extract_meta(soup),
        links=_extract_links(soup, base, url),
        word_count=_visible_word_count(soup),
    )


def _build_heading_tree(soup: BeautifulSoup) -> list[HeadingNode]:
    """
    Walk all h1–h6 tags in document order.

    For each heading we store:
      • level (1-6)
      • text content
      • anchor id (from the heading tag itself or a child <a name="...">)
      • nearby_text: up to NEARBY_TEXT_MAX_CHARS of the paragraph/list text
        that immediately follows the heading (before the next heading tag)

    Returns a flat list — the tree nesting is represented by HeadingNode.children
    which is built as a second pass.
    """
    all_heading_tags = soup.find_all(HEADING_RE)
    flat: list[HeadingNode] = []

    for tag in all_heading_tags:
        level = int(HEADING_RE.match(tag.name).group(1))
        text = tag.get_text(separator=" ", strip=True)
        if not text:
            continue  # skip empty headings (e.g. icon-only anchor targets)

        # Find anchor id
        anchor: Optional[str] = tag.get("id")
        if not anchor:
            a_name = tag.find("a", attrs={"name": True})
            if a_name:
                anchor = a_name.get("name")

        # Collect nearby paragraph/list/blockquote text
        nearby_parts: list[str] = []
        total_chars = 0
        for sibling in tag.next_siblings:
            if isinstance(sibling, NavigableString):
                continue
            if not isinstance(sibling, Tag):
                continue
            if HEADING_RE.match(sibling.name or ""):
                break  # stop at the next heading
            if sibling.name in ("p", "ul", "ol", "dl", "blockquote", "pre", "table"):
                chunk = sibling.get_text(separator=" ", strip=True)
                if chunk:
                    nearby_parts.append(chunk)
                    total_chars += len(chunk)
                    if total_chars >= NEARBY_TEXT_MAX_CHARS:
                        break

        nearby_text: Optional[str] = None
        if nearby_parts:
            raw = " ".join(nearby_parts)
            nearby_text = raw[:NEARBY_TEXT_MAX_CHARS] + ("…" if len(raw) > NEARBY_TEXT_MAX_CHARS else "")

        flat.append(
            HeadingNode(
                level=level,
                text=text,
                anchor=anchor,
                nearby_text=nearby_text,
            )
        )

    return flat


def _extract_meta(soup: BeautifulSoup) -> MetaInfo:
    """Extract <title>, meta description, Open Graph tags, canonical, and robots."""

    def _meta_content(name: str) -> Optional[str]:
        """Try both name= and property= attributes."""
        tag = soup.find("meta", attrs={"name": name}) or \
              soup.find("meta", attrs={"property": name})
        if tag and isinstance(tag, Tag):
            content = tag.get("content")
            return content.strip() if content else None
        return None

    title_tag = soup.find("title")
    title: Optional[str] = None
    if title_tag and isinstance(title_tag, Tag):
        title = title_tag.get_text(strip=True) or None

    canonical_tag = soup.find("link", attrs={"rel": "canonical"})
    canonical: Optional[str] = None
    if canonical_tag and isinstance(canonical_tag, Tag):
        href = canonical_tag.get("href")
        canonical = str(href).strip() if href else None

    return MetaInfo(
        title=title,
        description=_meta_content("description"),
        og_title=_meta_content("og:title"),
        og_description=_meta_content("og:description"),
        og_image=_meta_content("og:image"),
        canonical=canonical,
        robots=_meta_content("robots"),
    )


def _extract_links(
    soup: BeautifulSoup,
    base: str,
    page_url: str,
) -> list[LinkItem]:
    """
    Extract every <a href="..."> link on the page.

    • Resolves relative URLs to absolute using the page base URL.
    • Filters out javascript:, mailto:, tel:, and fragment-only hrefs.
    • Sets is_internal=True when the link points to the same domain.
    """
    page_domain = urlparse(page_url).netloc
    seen: set[str] = set()
    links: list[LinkItem] = []

    for a_tag in soup.find_all("a", href=True):
        if not isinstance(a_tag, Tag):
            continue
        raw_href = str(a_tag["href"]).strip()

        # Skip non-navigable hrefs
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
            continue

        abs_href = urljoin(base, raw_href)
        parsed = urlparse(abs_href)
        if parsed.scheme not in ("http", "https"):
            continue

        # Normalise: strip fragment
        clean_href = abs_href.split("#")[0].rstrip("/") or abs_href
        if clean_href in seen:
            continue
        seen.add(clean_href)

        rel_list = a_tag.get("rel", [])
        rel_value = rel_list[0] if rel_list else None

        links.append(
            LinkItem(
                href=abs_href,
                text=a_tag.get_text(strip=True) or None,
                rel=rel_value,
                is_internal=(parsed.netloc == page_domain),
            )
        )

    return links


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _is_js_shell(html: str) -> bool:
    """
    Heuristically detect a JavaScript-rendered shell page.

    A shell has:
      - Fewer visible words than JS_SHELL_WORD_THRESHOLD
      - At least one <script> tag

    This catches React/Vue/Angular apps where the initial HTML is just
    <div id="root"></div> and a bundle of scripts.
    """
    soup = BeautifulSoup(html, "html.parser")
    has_scripts = bool(soup.find("script"))
    word_count = _visible_word_count(soup)
    is_shell = has_scripts and word_count < settings.JS_SHELL_WORD_THRESHOLD
    if is_shell:
        logger.debug("JS shell detected: %d visible words + script tags present", word_count)
    return is_shell


def _visible_word_count(soup: BeautifulSoup) -> int:
    """Count whitespace-separated tokens in visible body text."""
    body = soup.find("body") or soup
    # Remove script/style nodes from consideration
    for tag in body.find_all(_SKIP_TAGS):
        tag.decompose()
    text = body.get_text(separator=" ", strip=True)
    return len(text.split())


def _base_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"
