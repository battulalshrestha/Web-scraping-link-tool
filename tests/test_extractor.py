"""
Unit tests for app.core.extractor

Uses respx to mock HTTPX calls so no real HTTP requests are made.
Tests cover:
  - Successful HTTPX extraction (headings, meta, links, word count)
  - JS shell detection → Playwright escalation flag
  - robots.txt disallow → error returned instead of raising
  - HTTP 4xx / 5xx error handling
  - force_browser=True bypasses HTTPX
  - Heading anchor extraction
  - nearby_text extraction
  - Link deduplication and is_internal flag
"""

from __future__ import annotations

import pytest
import respx
import httpx
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.extractor import (
    _build_heading_tree,
    _extract_links,
    _extract_meta,
    _is_js_shell,
    _visible_word_count,
    extract_page,
)
from app.api.schemas import PageExtraction


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

SIMPLE_HTML = """
<!DOCTYPE html>
<html>
<head>
  <title>Test Page</title>
  <meta name="description" content="A test page description">
  <meta property="og:title" content="OG Test Title">
  <link rel="canonical" href="https://example.com/page">
</head>
<body>
  <h1 id="main">Main Heading</h1>
  <p>This is the first paragraph with some words in it.</p>
  <h2>Sub Heading One</h2>
  <p>Content under sub heading one. More text here to add up the word count.</p>
  <ul><li>Item one</li><li>Item two</li></ul>
  <h3 id="sub-sub">Sub Sub Heading</h3>
  <p>Paragraph text after sub sub heading.</p>
  <a href="/internal-page">Internal link</a>
  <a href="https://external.com/page">External link</a>
  <a href="https://example.com/another">Another internal</a>
</body>
</html>
"""

JS_SHELL_HTML = """
<!DOCTYPE html>
<html>
<head><title>App</title></head>
<body>
  <div id="root"></div>
  <script src="/static/bundle.js"></script>
  <script>window.__INITIAL_STATE__ = {};</script>
</body>
</html>
"""

ERROR_HTML = """
<!DOCTYPE html>
<html><head><title>404 Not Found</title></head>
<body><h1>Not Found</h1><p>The page does not exist.</p></body>
</html>
"""


# ---------------------------------------------------------------------------
# _is_js_shell
# ---------------------------------------------------------------------------

class TestIsJsShell:
    def test_normal_page_not_shell(self):
        assert _is_js_shell(SIMPLE_HTML) is False

    def test_js_shell_detected(self):
        assert _is_js_shell(JS_SHELL_HTML) is True

    def test_no_scripts_not_shell(self):
        html = "<html><body>" + " ".join(["word"] * 10) + "</body></html>"
        assert _is_js_shell(html) is False

    def test_many_words_not_shell_even_with_scripts(self):
        # >60 words + scripts = NOT a shell (real content present)
        words = " ".join(["word"] * 100)
        html = f"<html><body><script>x=1</script><p>{words}</p></body></html>"
        assert _is_js_shell(html) is False


# ---------------------------------------------------------------------------
# _build_heading_tree
# ---------------------------------------------------------------------------

class TestBuildHeadingTree:
    def _soup(self, html: str):
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "lxml")

    def test_extracts_all_heading_levels(self):
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        levels = [n.level for n in nodes]
        assert levels == [1, 2, 3]

    def test_heading_text(self):
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        assert nodes[0].text == "Main Heading"
        assert nodes[1].text == "Sub Heading One"
        assert nodes[2].text == "Sub Sub Heading"

    def test_anchor_from_id(self):
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        assert nodes[0].anchor == "main"
        assert nodes[2].anchor == "sub-sub"

    def test_anchor_none_when_no_id(self):
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        assert nodes[1].anchor is None

    def test_nearby_text_captured(self):
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        assert nodes[0].nearby_text is not None
        assert "first paragraph" in nodes[0].nearby_text

    def test_nearby_text_stops_at_next_heading(self):
        # The nearby_text for h1 should not contain text from under h2
        nodes = _build_heading_tree(self._soup(SIMPLE_HTML))
        assert "Content under sub heading" not in (nodes[0].nearby_text or "")

    def test_empty_headings_skipped(self):
        html = "<html><body><h1>   </h1><h2>Real heading</h2></body></html>"
        nodes = _build_heading_tree(self._soup(html))
        assert len(nodes) == 1
        assert nodes[0].text == "Real heading"

    def test_anchor_name_fallback(self):
        html = '<html><body><h2><a name="ref">Heading</a></h2></body></html>'
        nodes = _build_heading_tree(self._soup(html))
        assert nodes[0].anchor == "ref"


# ---------------------------------------------------------------------------
# _extract_meta
# ---------------------------------------------------------------------------

class TestExtractMeta:
    def _soup(self, html: str):
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "lxml")

    def test_title(self):
        meta = _extract_meta(self._soup(SIMPLE_HTML))
        assert meta.title == "Test Page"

    def test_description(self):
        meta = _extract_meta(self._soup(SIMPLE_HTML))
        assert meta.description == "A test page description"

    def test_og_title(self):
        meta = _extract_meta(self._soup(SIMPLE_HTML))
        assert meta.og_title == "OG Test Title"

    def test_canonical(self):
        meta = _extract_meta(self._soup(SIMPLE_HTML))
        assert meta.canonical == "https://example.com/page"

    def test_missing_fields_are_none(self):
        html = "<html><head><title>Minimal</title></head><body></body></html>"
        meta = _extract_meta(self._soup(html))
        assert meta.description is None
        assert meta.og_title is None
        assert meta.canonical is None


# ---------------------------------------------------------------------------
# _extract_links
# ---------------------------------------------------------------------------

class TestExtractLinks:
    def _soup(self, html: str):
        from bs4 import BeautifulSoup
        return BeautifulSoup(html, "lxml")

    def test_internal_link_flagged(self):
        links = _extract_links(
            self._soup(SIMPLE_HTML),
            base="https://example.com",
            page_url="https://example.com/",
        )
        internal = [l for l in links if l.is_internal]
        assert len(internal) == 2  # /internal-page and /another

    def test_external_link_flagged(self):
        links = _extract_links(
            self._soup(SIMPLE_HTML),
            base="https://example.com",
            page_url="https://example.com/",
        )
        external = [l for l in links if not l.is_internal]
        assert len(external) == 1
        assert "external.com" in external[0].href

    def test_anchor_only_hrefs_skipped(self):
        html = '<html><body><a href="#section">Jump</a><a href="/page">Page</a></body></html>'
        links = _extract_links(
            self._soup(html),
            base="https://example.com",
            page_url="https://example.com/",
        )
        hrefs = [l.href for l in links]
        assert all("#section" not in h for h in hrefs)
        assert any("/page" in h for h in hrefs)

    def test_mailto_hrefs_skipped(self):
        html = '<html><body><a href="mailto:x@y.com">Email</a></body></html>'
        links = _extract_links(
            self._soup(html),
            base="https://example.com",
            page_url="https://example.com/",
        )
        assert len(links) == 0

    def test_duplicate_links_deduplicated(self):
        html = """
        <html><body>
          <a href="/page">Link 1</a>
          <a href="/page">Link 2 same URL</a>
        </body></html>
        """
        links = _extract_links(
            self._soup(html),
            base="https://example.com",
            page_url="https://example.com/",
        )
        assert len(links) == 1

    def test_relative_url_resolved(self):
        html = '<html><body><a href="/about">About</a></body></html>'
        links = _extract_links(
            self._soup(html),
            base="https://example.com",
            page_url="https://example.com/",
        )
        assert links[0].href == "https://example.com/about"

    def test_link_text_captured(self):
        html = '<html><body><a href="/page">Click here</a></body></html>'
        links = _extract_links(
            self._soup(html),
            base="https://example.com",
            page_url="https://example.com/",
        )
        assert links[0].text == "Click here"


# ---------------------------------------------------------------------------
# extract_page (integration-level with mocked HTTP)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestExtractPage:

    @respx.mock
    async def test_successful_httpx_extraction(self):
        respx.get("https://example.com/").mock(
            return_value=httpx.Response(200, text=SIMPLE_HTML)
        )
        with patch("app.core.robots.is_allowed", return_value=True):
            result = await extract_page("https://example.com/")

        assert result.error is None
        assert result.method == "httpx"
        assert result.status_code == 200
        assert len(result.headings) == 3
        assert result.headings[0].text == "Main Heading"
        assert result.meta is not None
        assert result.meta.title == "Test Page"
        assert result.word_count > 0

    @respx.mock
    async def test_robots_disallow_returns_error(self):
        with patch("app.core.robots.is_allowed", return_value=False):
            result = await extract_page("https://example.com/disallowed")

        assert result.error is not None
        assert "robots.txt" in result.error

    @respx.mock
    async def test_http_404_returns_error(self):
        respx.get("https://example.com/missing").mock(
            return_value=httpx.Response(404, text=ERROR_HTML)
        )
        with patch("app.core.robots.is_allowed", return_value=True):
            result = await extract_page("https://example.com/missing")

        assert result.error is not None
        assert "404" in result.error

    @respx.mock
    async def test_js_shell_escalates_to_playwright(self):
        """When HTTPX returns a JS shell, extract_page must call Playwright."""
        respx.get("https://spa.example.com/").mock(
            return_value=httpx.Response(200, text=JS_SHELL_HTML)
        )

        mock_extraction = PageExtraction(
            url="https://spa.example.com/",
            fetched_at=datetime.now(timezone.utc),
            method="playwright",
            status_code=200,
            headings=[],
        )

        with patch("app.core.robots.is_allowed", return_value=True):
            with patch(
                "app.core.extractor._fetch_playwright",
                return_value=mock_extraction,
            ) as mock_pw:
                result = await extract_page("https://spa.example.com/")

        mock_pw.assert_called_once_with("https://spa.example.com/")
        assert result.method == "playwright"

    @respx.mock
    async def test_force_browser_skips_httpx(self):
        """force_browser=True must go directly to Playwright without calling HTTPX."""
        mock_extraction = PageExtraction(
            url="https://example.com/",
            fetched_at=datetime.now(timezone.utc),
            method="playwright",
            status_code=200,
            headings=[],
        )

        with patch("app.core.robots.is_allowed", return_value=True):
            with patch(
                "app.core.extractor._fetch_playwright",
                return_value=mock_extraction,
            ) as mock_pw:
                with patch("app.core.extractor._fetch_httpx") as mock_httpx:
                    result = await extract_page("https://example.com/", force_browser=True)

        mock_httpx.assert_not_called()
        mock_pw.assert_called_once()
        assert result.method == "playwright"

    @respx.mock
    async def test_httpx_timeout_returns_error(self):
        respx.get("https://slow.example.com/").mock(
            side_effect=httpx.TimeoutException("timed out")
        )
        with patch("app.core.robots.is_allowed", return_value=True):
            with patch(
                "app.core.extractor._fetch_playwright",
                return_value=PageExtraction(
                    url="https://slow.example.com/",
                    fetched_at=datetime.now(timezone.utc),
                    method="playwright",
                    error="Playwright error: also failed",
                ),
            ):
                result = await extract_page("https://slow.example.com/")

        # Either HTTPX timeout error or Playwright error — there should be some error
        assert result.error is not None
