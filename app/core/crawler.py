"""
Async BFS deep crawler
======================

Crawls a seed URL by following internal links breadth-first up to
``max_depth`` hops and ``max_pages`` total pages.

Each page is processed by the core extractor (HTTPX → Playwright fallback).
A polite crawl delay of ``settings.CRAWL_DELAY`` seconds is inserted between
requests.

For very large crawls (hundreds of pages) use the Scrapy HeadingSpider
in app/spiders/heading_spider.py instead — it has AutoThrottle, distributed
queues, and JSONL feed export built in.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import deque
from urllib.parse import urlparse, urljoin

from app.api.schemas import CrawlPageResult, CrawlResponse
from app.core.config import settings
from app.core.extractor import extract_page

logger = logging.getLogger(__name__)


async def crawl(
    seed_url: str,
    max_depth: int = 2,
    max_pages: int = 20,
    same_domain_only: bool = True,
    url_pattern: str | None = None,
    force_browser: bool = False,
) -> CrawlResponse:
    """
    Crawl *seed_url* and return a CrawlResponse with per-page extractions.

    Parameters
    ----------
    seed_url        : Starting URL.
    max_depth       : Maximum BFS depth (1 = seed page only).
    max_pages       : Hard cap on total pages visited (including seed).
    same_domain_only: When True, only follow links to the same hostname.
    url_pattern     : Optional regex; discovered URLs that don't match are
                      skipped (the seed URL is always processed regardless).
    force_browser   : Pass through to extract_page — skip HTTPX entirely.
    """
    seed_domain = urlparse(seed_url).netloc
    compiled_pattern = re.compile(url_pattern) if url_pattern else None

    visited: set[str] = set()
    # Each queue entry: (absolute_url, depth)
    queue: deque[tuple[str, int]] = deque([(seed_url, 0)])
    results: list[CrawlPageResult] = []

    logger.info(
        "Crawl start: %s  depth=%d  max_pages=%d  same_domain=%s",
        seed_url, max_depth, max_pages, same_domain_only,
    )

    while queue:
        if len(visited) >= max_pages:
            logger.info("Crawl hit max_pages limit (%d)", max_pages)
            break

        url, depth = queue.popleft()

        # Normalise URL (strip trailing slash, fragment)
        url = _normalise(url)

        if url in visited:
            continue
        visited.add(url)

        # ── URL pattern filter (not applied to the seed itself) ──────────────
        if compiled_pattern and url != seed_url and not compiled_pattern.search(url):
            logger.debug("Skipped (pattern mismatch): %s", url)
            results.append(
                CrawlPageResult(
                    url=url, depth=depth,
                    skipped=True, skip_reason="url_pattern_mismatch",
                )
            )
            continue

        # ── Extract page ─────────────────────────────────────────────────────
        logger.debug("Extracting depth=%d  %s", depth, url)
        extraction = await extract_page(url, force_browser=force_browser)

        result = CrawlPageResult(url=url, depth=depth, extraction=extraction)
        if extraction.error:
            result.skipped = True
            result.skip_reason = extraction.error
        results.append(result)

        # ── Enqueue discovered internal links ────────────────────────────────
        if not extraction.error and depth < max_depth and extraction.links:
            for link in extraction.links:
                href = _normalise(link.href)
                if href in visited:
                    continue
                if same_domain_only and urlparse(href).netloc != seed_domain:
                    continue
                queue.append((href, depth + 1))

        # ── Polite delay ─────────────────────────────────────────────────────
        await asyncio.sleep(settings.CRAWL_DELAY)

    pages_crawled = sum(1 for r in results if not r.skipped)
    pages_skipped = sum(1 for r in results if r.skipped)

    logger.info(
        "Crawl done: %s  crawled=%d  skipped=%d",
        seed_url, pages_crawled, pages_skipped,
    )

    return CrawlResponse(
        success=True,
        seed_url=seed_url,
        pages_crawled=pages_crawled,
        pages_skipped=pages_skipped,
        results=results,
    )


def _normalise(url: str) -> str:
    """Strip URL fragment and trailing slash for deduplication."""
    url = url.split("#")[0]          # remove fragment
    url = url.rstrip("/")            # strip trailing slash
    return url or "/"
