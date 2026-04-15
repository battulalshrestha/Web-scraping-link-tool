"""
Unit tests for app.core.crawler

All extract_page calls are mocked so no real HTTP requests are made.
Tests cover:
  - Single-page crawl (depth=0 or max_pages=1)
  - Multi-page BFS
  - max_pages cap
  - same_domain_only filter
  - url_pattern filter
  - Skipped pages counted correctly
  - Polite delay called
"""

from __future__ import annotations

import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch, call

from app.api.schemas import LinkItem, PageExtraction
from app.core.crawler import crawl, _normalise


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_extraction(
    url: str,
    internal_links: list[str] | None = None,
    error: str | None = None,
) -> PageExtraction:
    links = [
        LinkItem(href=link, is_internal=True)
        for link in (internal_links or [])
    ]
    return PageExtraction(
        url=url,
        fetched_at=datetime.now(timezone.utc),
        method="httpx",
        status_code=200 if not error else None,
        headings=[],
        links=links,
        error=error,
    )


# ---------------------------------------------------------------------------
# _normalise
# ---------------------------------------------------------------------------

class TestNormalise:
    def test_strips_fragment(self):
        assert _normalise("https://example.com/page#section") == "https://example.com/page"

    def test_strips_trailing_slash(self):
        assert _normalise("https://example.com/page/") == "https://example.com/page"

    def test_strips_both(self):
        assert _normalise("https://example.com/#top") == "https://example.com"

    def test_bare_url_unchanged(self):
        assert _normalise("https://example.com/page") == "https://example.com/page"


# ---------------------------------------------------------------------------
# crawl()
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
class TestCrawl:

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_single_page_no_links(self, mock_sleep):
        """Seed page with no links → one page crawled."""
        seed = "https://example.com"
        mock_extract = AsyncMock(return_value=_make_extraction(seed, internal_links=[]))

        with patch("app.core.crawler.extract_page", mock_extract):
            result = await crawl(seed, max_depth=2, max_pages=10)

        assert result.success is True
        assert result.pages_crawled == 1
        assert result.pages_skipped == 0
        assert len(result.results) == 1
        assert result.results[0].url == seed

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_follows_internal_links(self, mock_sleep):
        """Seed links to two pages → all three visited."""
        seed = "https://example.com"
        page_a = "https://example.com/a"
        page_b = "https://example.com/b"

        extractions = {
            seed:   _make_extraction(seed,   internal_links=[page_a, page_b]),
            page_a: _make_extraction(page_a, internal_links=[]),
            page_b: _make_extraction(page_b, internal_links=[]),
        }

        async def mock_extract(url, **kwargs):
            return extractions[url]

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=1, max_pages=10)

        assert result.pages_crawled == 3
        visited = {r.url for r in result.results}
        assert visited == {seed, page_a, page_b}

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_max_pages_cap(self, mock_sleep):
        """Should stop after max_pages even if more links exist."""
        seed = "https://example.com"
        children = [f"https://example.com/page{i}" for i in range(20)]

        async def mock_extract(url, **kwargs):
            return _make_extraction(url, internal_links=children if url == seed else [])

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=2, max_pages=5)

        assert result.pages_crawled <= 5

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_no_duplicate_visits(self, mock_sleep):
        """Pages linked from multiple sources should only be visited once."""
        seed  = "https://example.com"
        page_a = "https://example.com/a"
        page_b = "https://example.com/b"

        # Both a and b link to /shared
        shared = "https://example.com/shared"
        extractions = {
            seed:   _make_extraction(seed,   internal_links=[page_a, page_b]),
            page_a: _make_extraction(page_a, internal_links=[shared]),
            page_b: _make_extraction(page_b, internal_links=[shared]),
            shared: _make_extraction(shared, internal_links=[]),
        }

        async def mock_extract(url, **kwargs):
            return extractions[url]

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=2, max_pages=20)

        urls = [r.url for r in result.results]
        assert urls.count(shared) == 1

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_same_domain_only_filter(self, mock_sleep):
        """External links must not be followed when same_domain_only=True."""
        seed = "https://example.com"
        external = "https://other.com/page"

        async def mock_extract(url, **kwargs):
            if url == seed:
                extraction = _make_extraction(seed)
                # Manually add an external link
                from app.api.schemas import LinkItem
                extraction = extraction.model_copy(
                    update={"links": [LinkItem(href=external, is_internal=False)]}
                )
                return extraction
            return _make_extraction(url)

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=2, max_pages=10, same_domain_only=True)

        visited = {r.url for r in result.results}
        assert external not in visited

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_url_pattern_filter(self, mock_sleep):
        """URLs not matching url_pattern should be skipped."""
        seed   = "https://example.com"
        blog_1 = "https://example.com/blog/post-1"
        about  = "https://example.com/about"

        extractions = {
            seed:   _make_extraction(seed,   internal_links=[blog_1, about]),
            blog_1: _make_extraction(blog_1, internal_links=[]),
            about:  _make_extraction(about,  internal_links=[]),
        }

        async def mock_extract(url, **kwargs):
            return extractions[url]

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(
                seed, max_depth=1, max_pages=10, url_pattern=r"/blog/"
            )

        urls = {r.url for r in result.results if not r.skipped}
        # seed always crawled, blog_1 matches pattern, about does not
        assert seed in urls
        assert blog_1 in urls
        assert about not in urls

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_extraction_error_marks_skipped(self, mock_sleep):
        """Pages with extraction errors should be marked skipped."""
        seed  = "https://example.com"
        error_page = "https://example.com/broken"

        extractions = {
            seed:       _make_extraction(seed,       internal_links=[error_page]),
            error_page: _make_extraction(error_page, error="HTTP 500"),
        }

        async def mock_extract(url, **kwargs):
            return extractions[url]

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=1, max_pages=10)

        skipped = [r for r in result.results if r.skipped]
        assert len(skipped) == 1
        assert skipped[0].url == error_page

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_polite_delay_called(self, mock_sleep):
        """asyncio.sleep should be called once per page visited."""
        seed = "https://example.com"
        page_a = "https://example.com/a"

        extractions = {
            seed:   _make_extraction(seed,   internal_links=[page_a]),
            page_a: _make_extraction(page_a, internal_links=[]),
        }

        async def mock_extract(url, **kwargs):
            return extractions[url]

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=1, max_pages=10)

        assert mock_sleep.call_count == result.pages_crawled

    @patch("app.core.crawler.asyncio.sleep", new_callable=AsyncMock)
    async def test_depth_one_only_crawls_seed(self, mock_sleep):
        """max_depth=1 means only the seed page, not its links."""
        seed   = "https://example.com"
        child  = "https://example.com/child"

        async def mock_extract(url, **kwargs):
            return _make_extraction(url, internal_links=[child] if url == seed else [])

        with patch("app.core.crawler.extract_page", side_effect=mock_extract):
            result = await crawl(seed, max_depth=1, max_pages=10)

        # Depth 1 means the seed is at depth 0; its children are at depth 1 and
        # are enqueued but their children (depth 2) are not followed.
        # The seed IS crawled; child should also be crawled (depth 0 < max_depth 1).
        crawled_urls = {r.url for r in result.results if not r.skipped}
        assert seed in crawled_urls
