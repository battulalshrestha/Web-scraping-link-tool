"""
Scrapy HeadingSpider
====================

Production-grade Scrapy spider for large-scale heading extraction.
Use this instead of the FastAPI /crawl endpoint when you need:
  - 100+ pages
  - AutoThrottle (automatic rate limiting)
  - Scrapy's built-in duplicate filter
  - JSONL / CSV / JSON feed export
  - Optional Playwright integration for JS-rendered pages

Usage examples
--------------

# Basic crawl, JSONL output
scrapy crawl headings -a url=https://example.com -o headings.jsonl

# Limit to 200 pages, filter URLs by pattern, output JSON
scrapy crawl headings \
    -a url=https://docs.example.com \
    -a max_pages=200 \
    -a url_pattern="/docs/" \
    -o docs_headings.json

# JS-rendered site (requires: pip install scrapy-playwright && playwright install chromium)
scrapy crawl headings \
    -a url=https://spa-example.com \
    -a use_playwright=true \
    -o spa_headings.jsonl

# Run from Python (e.g. from a Celery task or script)
from scrapy.crawler import CrawlerProcess
from app.spiders.heading_spider import HeadingSpider

process = CrawlerProcess()
process.crawl(HeadingSpider, url="https://example.com", max_pages=50)
process.start()

Output format (one JSON object per page)
-----------------------------------------
{
  "url": "https://example.com/page",
  "status": 200,
  "title": "Page Title",
  "word_count": 843,
  "crawled_at": "2024-01-15T10:23:45.123456",
  "headings": [
    {"level": 1, "text": "Main heading", "anchor": "main-heading", "nearby_text": "..."},
    {"level": 2, "text": "Sub heading",  "anchor": null,            "nearby_text": "..."}
  ],
  "meta": {
    "description": "...",
    "og_title": "...",
    "og_description": "...",
    "og_image": "...",
    "canonical": "https://example.com/page"
  }
}
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Generator, Optional
from urllib.parse import urlparse

import scrapy
from scrapy import signals
from scrapy.http import Request, Response
from scrapy.linkextractors import LinkExtractor
from scrapy.utils.log import logger as scrapy_logger


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
HEADING_RE = re.compile(r"^h([1-6])$", re.IGNORECASE)
NEARBY_TEXT_MAX_CHARS = 400
SKIP_TAGS = {"script", "style", "noscript"}


class HeadingSpider(scrapy.Spider):
    """
    Scrapy spider that crawls a site and extracts:
      - h1–h6 heading trees with nearby paragraph text
      - Page metadata (title, description, og:*, canonical)
      - Visible word count

    Spider arguments (pass with -a key=value on the command line):
      url          : Seed URL to start from (required)
      max_pages    : Maximum pages to crawl (default 100)
      url_pattern  : Regex to filter which URLs are followed (default: all)
      use_playwright: Set to "true" to use Playwright for JS rendering (default false)
    """

    name = "headings"

    # ── Scrapy settings (override project settings for this spider) ──────────
    custom_settings = {
        # AutoThrottle — polite crawling that adapts to server response times
        "AUTOTHROTTLE_ENABLED": True,
        "AUTOTHROTTLE_START_DELAY": 1.0,      # initial download delay (seconds)
        "AUTOTHROTTLE_MAX_DELAY": 15.0,        # maximum download delay
        "AUTOTHROTTLE_TARGET_CONCURRENCY": 2.0, # desired concurrent requests per server
        "AUTOTHROTTLE_DEBUG": False,

        # Always obey robots.txt
        "ROBOTSTXT_OBEY": True,

        # Concurrent requests
        "CONCURRENT_REQUESTS": 8,
        "CONCURRENT_REQUESTS_PER_DOMAIN": 2,

        # Download timeout
        "DOWNLOAD_TIMEOUT": 30,

        # Retry failed requests up to 2 times
        "RETRY_ENABLED": True,
        "RETRY_TIMES": 2,
        "RETRY_HTTP_CODES": [500, 502, 503, 504, 522, 524, 408, 429],

        # Feed export — outputs one JSON object per page
        "FEEDS": {
            "headings_%(time)s.jsonl": {
                "format": "jsonlines",
                "encoding": "utf8",
                "indent": None,
            },
        },

        # ── Optional Playwright integration ──────────────────────────────────
        # Uncomment these four lines to enable JS rendering for every page:
        #
        # "DOWNLOAD_HANDLERS": {
        #     "http": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        #     "https": "scrapy_playwright.handler.ScrapyPlaywrightDownloadHandler",
        # },
        # "TWISTED_REACTOR": "twisted.internet.asyncioreactor.AsyncioSelectorReactor",
        # "PLAYWRIGHT_BROWSER_TYPE": "chromium",
        # "PLAYWRIGHT_LAUNCH_OPTIONS": {
        #     "headless": True,
        #     "args": ["--no-sandbox", "--disable-setuid-sandbox"],
        # },
        # "PLAYWRIGHT_DEFAULT_NAVIGATION_TIMEOUT": 60_000,
    }

    # ── Constructor ──────────────────────────────────────────────────────────

    def __init__(
        self,
        url: str,
        max_pages: int = 100,
        url_pattern: Optional[str] = None,
        use_playwright: bool = False,
        *args,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.seed_url = url.strip()
        if not self.seed_url.startswith(("http://", "https://")):
            self.seed_url = "https://" + self.seed_url

        self.allowed_domains = [urlparse(self.seed_url).netloc]
        self.start_urls = [self.seed_url]
        self.max_pages = int(max_pages)
        self.url_pattern = re.compile(url_pattern) if url_pattern else None
        self.use_playwright = str(use_playwright).lower() in ("true", "1", "yes")
        self._crawled_count = 0

    # ── Scrapy lifecycle ─────────────────────────────────────────────────────

    @classmethod
    def from_crawler(cls, crawler, *args, **kwargs):
        spider = super().from_crawler(crawler, *args, **kwargs)
        crawler.signals.connect(spider.spider_closed, signal=signals.spider_closed)
        return spider

    def spider_closed(self, spider):
        self.logger.info(
            "Spider closed. Total pages crawled: %d", self._crawled_count
        )

    # ── Request generation ───────────────────────────────────────────────────

    def start_requests(self) -> Generator[Request, None, None]:
        meta = self._playwright_meta() if self.use_playwright else {}
        yield Request(
            url=self.seed_url,
            callback=self.parse,
            meta=meta,
            errback=self.handle_error,
        )

    # ── Main parse callback ──────────────────────────────────────────────────

    def parse(self, response: Response) -> Generator:
        # Hard cap on total pages crawled
        if self._crawled_count >= self.max_pages:
            return
        self._crawled_count += 1

        self.logger.debug(
            "[%d/%d] Parsing %s (status %d)",
            self._crawled_count, self.max_pages, response.url, response.status,
        )

        yield self._extract_item(response)
        yield from self._follow_links(response)

    def handle_error(self, failure) -> None:
        self.logger.error("Request failed: %s  %s", failure.request.url, failure.value)

    # ── Extraction ───────────────────────────────────────────────────────────

    def _extract_item(self, response: Response) -> dict:
        """Extract all structured data from a single Response."""
        headings = self._extract_headings(response)
        meta = self._extract_meta(response)
        body_text = " ".join(response.css("body ::text").getall())
        word_count = len(body_text.split())

        return {
            "url": response.url,
            "status": response.status,
            "title": response.css("title::text").get("").strip() or None,
            "word_count": word_count,
            "crawled_at": datetime.now(timezone.utc).isoformat(),
            "headings": headings,
            "meta": meta,
        }

    def _extract_headings(self, response: Response) -> list[dict]:
        """
        Extract h1–h6 headings in document order.

        For each heading we capture:
          level      : int 1–6
          text       : visible text content
          anchor     : id attribute or <a name="…"> value (nullable)
          nearby_text: up to 400 chars of following paragraph text
        """
        headings: list[dict] = []

        # Use response.xpath for reliable in-order traversal
        heading_nodes = response.xpath(
            "//*[self::h1 or self::h2 or self::h3 "
            "    or self::h4 or self::h5 or self::h6]"
        )

        for node in heading_nodes:
            tag_name = node.xpath("name()").get("")
            match = HEADING_RE.match(tag_name)
            if not match:
                continue
            level = int(match.group(1))

            # Visible text (collapse whitespace)
            text_parts = node.xpath(".//text()").getall()
            text = " ".join(t.strip() for t in text_parts if t.strip())
            if not text:
                continue

            # Anchor id
            anchor = node.attrib.get("id")
            if not anchor:
                a_name = node.xpath(".//a/@name").get()
                anchor = a_name or None

            # Nearby text: following siblings until the next heading
            nearby_parts: list[str] = []
            total_chars = 0
            for sibling in node.xpath(
                "following-sibling::*[not(self::h1 or self::h2 or self::h3 "
                "                        or self::h4 or self::h5 or self::h6)]"
                "[position() <= 5]"  # limit lookahead to 5 siblings for performance
            ):
                sibling_tag = sibling.xpath("name()").get("")
                if sibling_tag in ("p", "ul", "ol", "dl", "blockquote", "pre"):
                    chunk_parts = sibling.xpath(".//text()").getall()
                    chunk = " ".join(c.strip() for c in chunk_parts if c.strip())
                    if chunk:
                        nearby_parts.append(chunk)
                        total_chars += len(chunk)
                        if total_chars >= NEARBY_TEXT_MAX_CHARS:
                            break

            nearby_text: Optional[str] = None
            if nearby_parts:
                raw = " ".join(nearby_parts)
                nearby_text = raw[:NEARBY_TEXT_MAX_CHARS] + (
                    "…" if len(raw) > NEARBY_TEXT_MAX_CHARS else ""
                )

            headings.append({
                "level": level,
                "text": text,
                "anchor": anchor,
                "nearby_text": nearby_text,
            })

        return headings

    def _extract_meta(self, response: Response) -> dict:
        """Extract title, description, og:* tags, and canonical URL."""

        def meta_content(name: str) -> Optional[str]:
            return (
                response.css(f'meta[name="{name}"]::attr(content)').get()
                or response.css(f'meta[property="{name}"]::attr(content)').get()
            )

        return {
            "description": meta_content("description"),
            "og_title": meta_content("og:title"),
            "og_description": meta_content("og:description"),
            "og_image": meta_content("og:image"),
            "canonical": response.css('link[rel="canonical"]::attr(href)').get(),
            "robots": meta_content("robots"),
        }

    # ── Link following ────────────────────────────────────────────────────────

    def _follow_links(self, response: Response) -> Generator[Request, None, None]:
        """
        Extract all internal links and yield new Requests for unvisited ones.
        Respects max_pages limit and optional url_pattern filter.
        """
        if self._crawled_count >= self.max_pages:
            return

        le = LinkExtractor(allow_domains=self.allowed_domains)
        for link in le.extract_links(response):
            if self._crawled_count >= self.max_pages:
                break
            if self.url_pattern and not self.url_pattern.search(link.url):
                continue
            meta = self._playwright_meta() if self.use_playwright else {}
            yield response.follow(
                link,
                callback=self.parse,
                meta=meta,
                errback=self.handle_error,
            )

    # ── Playwright helpers ────────────────────────────────────────────────────

    def _playwright_meta(self) -> dict:
        """
        Meta dict to activate Playwright for a single request.
        Requires scrapy-playwright installed and DOWNLOAD_HANDLERS configured.
        """
        return {
            "playwright": True,
            "playwright_include_page": False,
            "playwright_page_methods": [
                # Wait for network to settle before capturing HTML
                {"method": "wait_for_load_state", "args": ["networkidle"]},
            ],
        }
