"""
Pydantic v2 request / response schemas.

All API request bodies and response objects are defined here.
FastAPI uses these for automatic OpenAPI documentation and strict validation.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ExtractRequest(BaseModel):
    """
    Body for POST /api/v1/extract.

    url          : The page to scrape. Must be http:// or https://.
    include_links: Whether to return the links list (default True).
    include_meta : Whether to return meta tags (default True).
    force_browser: Skip HTTPX entirely and go straight to Playwright.
                   Useful for pages you know are JS-heavy.
    """
    url: str = Field(..., description="Fully qualified URL to extract from.")
    include_links: bool = Field(True, description="Include discovered links in response.")
    include_meta: bool = Field(True, description="Include page metadata in response.")
    force_browser: bool = Field(
        False,
        description="Skip HTTPX and use Playwright directly.",
    )

    @field_validator("url", mode="before")
    @classmethod
    def normalise_url(cls, v: str) -> str:
        v = str(v).strip()
        if not v.startswith(("http://", "https://")):
            v = "https://" + v
        return v


class CrawlRequest(BaseModel):
    """
    Body for POST /api/v1/crawl.

    url             : Seed URL to start crawling from.
    max_depth       : How many hops to follow from the seed (1–5).
    max_pages       : Total page cap (1–100).
    same_domain_only: Only follow links on the same hostname.
    url_pattern     : Optional regex; only URLs matching this are crawled.
    force_browser   : Use Playwright for all pages instead of HTTPX.
    async_mode      : Queue the job in Celery and return a task_id immediately.
    """
    url: str = Field(..., description="Seed URL to begin crawling.")
    max_depth: int = Field(2, ge=1, le=5, description="Maximum BFS depth.")
    max_pages: int = Field(20, ge=1, le=100, description="Maximum pages to visit.")
    same_domain_only: bool = Field(True, description="Restrict crawl to the seed domain.")
    url_pattern: Optional[str] = Field(
        None,
        description="Regex pattern; only matching URLs are crawled.",
    )
    force_browser: bool = Field(False, description="Use Playwright for every page.")
    async_mode: bool = Field(
        False,
        description="Return a task_id immediately and run the crawl in the background.",
    )

    @field_validator("url", mode="before")
    @classmethod
    def normalise_url(cls, v: str) -> str:
        v = str(v).strip()
        if not v.startswith(("http://", "https://")):
            v = "https://" + v
        return v

    @field_validator("url_pattern")
    @classmethod
    def validate_regex(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            try:
                re.compile(v)
            except re.error as exc:
                raise ValueError(f"url_pattern is not a valid regex: {exc}") from exc
        return v


# ---------------------------------------------------------------------------
# Content models
# ---------------------------------------------------------------------------

class HeadingNode(BaseModel):
    """
    A single heading tag (h1–h6) with optional nested children and nearby text.

    ``children`` is populated if you use a tree-building helper;
    the extractor currently returns a flat list (children=[]).
    """
    level: int = Field(..., ge=1, le=6, description="Heading level (1=h1 … 6=h6).")
    text: str = Field(..., description="Visible text content of the heading.")
    anchor: Optional[str] = Field(None, description="id attribute or <a name> value.")
    nearby_text: Optional[str] = Field(
        None,
        description="First ~400 chars of paragraph/list text immediately following this heading.",
    )
    children: list["HeadingNode"] = Field(
        default_factory=list,
        description="Nested sub-headings (unused in flat extraction mode).",
    )


HeadingNode.model_rebuild()


class MetaInfo(BaseModel):
    """HTML <head> metadata extracted from the page."""
    title: Optional[str] = None
    description: Optional[str] = None
    og_title: Optional[str] = None
    og_description: Optional[str] = None
    og_image: Optional[str] = None
    canonical: Optional[str] = None
    robots: Optional[str] = None


class LinkItem(BaseModel):
    """A single <a href="…"> link extracted from the page."""
    href: str = Field(..., description="Absolute URL of the link.")
    text: Optional[str] = Field(None, description="Visible anchor text.")
    rel: Optional[str] = Field(None, description="rel= attribute value if present.")
    is_internal: bool = Field(..., description="True if the link points to the same domain.")


# ---------------------------------------------------------------------------
# Per-page extraction result
# ---------------------------------------------------------------------------

class PageExtraction(BaseModel):
    """
    Complete extraction result for a single page.
    Used as the inner data object in ExtractResponse and in CrawlPageResult.
    """
    url: str
    fetched_at: datetime
    method: Literal["httpx", "playwright"]
    status_code: Optional[int] = None
    headings: list[HeadingNode] = Field(default_factory=list)
    meta: Optional[MetaInfo] = None
    links: list[LinkItem] = Field(default_factory=list)
    word_count: int = 0
    error: Optional[str] = Field(None, description="Non-None when extraction failed.")


# ---------------------------------------------------------------------------
# API response models
# ---------------------------------------------------------------------------

class ExtractResponse(BaseModel):
    """Response body for POST /api/v1/extract."""
    success: bool
    data: Optional[PageExtraction] = None
    error: Optional[str] = None


class CrawlPageResult(BaseModel):
    """Per-page result inside a CrawlResponse."""
    url: str
    depth: int
    extraction: Optional[PageExtraction] = None
    skipped: bool = False
    skip_reason: Optional[str] = None


class CrawlResponse(BaseModel):
    """Response body for POST /api/v1/crawl (sync mode)."""
    success: bool
    seed_url: str
    pages_crawled: int
    pages_skipped: int
    results: list[CrawlPageResult] = Field(default_factory=list)
    error: Optional[str] = None


class AsyncTaskResponse(BaseModel):
    """Response body for POST /api/v1/crawl (async_mode=true)."""
    task_id: str
    status: Literal["queued", "running", "done", "failed"]
    result_url: str = Field(..., description="Poll this URL to get the result.")


class TaskStatusResponse(BaseModel):
    """Response body for GET /api/v1/tasks/{task_id}."""
    task_id: str
    status: Literal["queued", "running", "done", "failed", "unknown"]
    result: Optional[dict] = None
    error: Optional[str] = None
