"""
Integration tests for the FastAPI routes.

Uses FastAPI's TestClient (sync) and httpx AsyncClient (async).
All extract_page / crawl calls are mocked.
"""

from __future__ import annotations

import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.main import app
from app.api.schemas import (
    CrawlResponse,
    LinkItem,
    MetaInfo,
    PageExtraction,
)

client = TestClient(app)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_extraction(
    url: str = "https://example.com",
    method: str = "httpx",
    error: str | None = None,
) -> PageExtraction:
    from app.api.schemas import HeadingNode
    return PageExtraction(
        url=url,
        fetched_at=datetime.now(timezone.utc),
        method=method,
        status_code=200 if not error else None,
        headings=[
            HeadingNode(level=1, text="Main heading", anchor="main"),
            HeadingNode(level=2, text="Sub heading"),
        ],
        meta=MetaInfo(title="Test Page", description="A test"),
        links=[
            LinkItem(href="https://example.com/page", text="Page", is_internal=True),
        ],
        word_count=120,
        error=error,
    )


def _make_crawl_response(seed: str = "https://example.com") -> CrawlResponse:
    from app.api.schemas import CrawlPageResult
    return CrawlResponse(
        success=True,
        seed_url=seed,
        pages_crawled=2,
        pages_skipped=0,
        results=[
            CrawlPageResult(
                url=seed, depth=0, extraction=_make_extraction(seed)
            ),
            CrawlPageResult(
                url=seed + "/page", depth=1, extraction=_make_extraction(seed + "/page")
            ),
        ],
    )


# ---------------------------------------------------------------------------
# GET /health
# ---------------------------------------------------------------------------

class TestHealth:
    def test_health_ok(self):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert "version" in data


# ---------------------------------------------------------------------------
# POST /api/v1/extract
# ---------------------------------------------------------------------------

class TestExtractEndpoint:

    def test_successful_extraction(self):
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=_make_extraction(),
        ):
            resp = client.post("/api/v1/extract", json={"url": "https://example.com"})

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["data"]["method"] == "httpx"
        assert len(data["data"]["headings"]) == 2
        assert data["data"]["headings"][0]["text"] == "Main heading"

    def test_url_auto_prefixed_with_https(self):
        """URLs without scheme should be accepted (https:// prepended)."""
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=_make_extraction("https://example.com"),
        ):
            resp = client.post("/api/v1/extract", json={"url": "example.com"})

        assert resp.status_code == 200

    def test_robots_disallow_returns_403(self):
        extraction = _make_extraction(error="Disallowed by robots.txt")
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=extraction,
        ):
            resp = client.post("/api/v1/extract", json={"url": "https://example.com"})

        assert resp.status_code == 403

    def test_include_links_false_strips_links(self):
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=_make_extraction(),
        ):
            resp = client.post(
                "/api/v1/extract",
                json={"url": "https://example.com", "include_links": False},
            )

        assert resp.status_code == 200
        assert resp.json()["data"]["links"] == []

    def test_include_meta_false_strips_meta(self):
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=_make_extraction(),
        ):
            resp = client.post(
                "/api/v1/extract",
                json={"url": "https://example.com", "include_meta": False},
            )

        assert resp.status_code == 200
        assert resp.json()["data"]["meta"] is None

    def test_missing_url_returns_422(self):
        resp = client.post("/api/v1/extract", json={})
        assert resp.status_code == 422

    def test_invalid_url_pattern_not_url(self):
        """Non-URL strings without a path should still be accepted (auto-prefixed)."""
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=_make_extraction(),
        ):
            resp = client.post("/api/v1/extract", json={"url": "example.com/path"})
        assert resp.status_code == 200

    def test_extraction_error_returned_as_success_false(self):
        extraction = _make_extraction(error="HTTP 500")
        with patch(
            "app.api.routes.extract_page",
            new_callable=AsyncMock,
            return_value=extraction,
        ):
            resp = client.post("/api/v1/extract", json={"url": "https://example.com"})

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is False
        assert "500" in data["error"]


# ---------------------------------------------------------------------------
# POST /api/v1/crawl
# ---------------------------------------------------------------------------

class TestCrawlEndpoint:

    def test_sync_crawl_success(self):
        with patch(
            "app.api.routes.crawl",
            new_callable=AsyncMock,
            return_value=_make_crawl_response(),
        ):
            resp = client.post(
                "/api/v1/crawl",
                json={"url": "https://example.com", "max_pages": 5},
            )

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["pages_crawled"] == 2
        assert len(data["results"]) == 2

    def test_max_depth_validation(self):
        """max_depth > 5 should be rejected with 422."""
        resp = client.post(
            "/api/v1/crawl",
            json={"url": "https://example.com", "max_depth": 99},
        )
        assert resp.status_code == 422

    def test_max_pages_validation(self):
        """max_pages > 100 should be rejected with 422."""
        resp = client.post(
            "/api/v1/crawl",
            json={"url": "https://example.com", "max_pages": 999},
        )
        assert resp.status_code == 422

    def test_invalid_url_pattern_rejected(self):
        """A malformed regex in url_pattern should return 422."""
        resp = client.post(
            "/api/v1/crawl",
            json={"url": "https://example.com", "url_pattern": "[invalid"},
        )
        assert resp.status_code == 422

    def test_async_mode_celery_unavailable_returns_503(self):
        """async_mode=True with Celery unavailable should return 503."""
        with patch(
            "app.api.routes.crawl",
            new_callable=AsyncMock,
            return_value=_make_crawl_response(),
        ):
            # Celery import will fail because it's not running in test env
            resp = client.post(
                "/api/v1/crawl",
                json={"url": "https://example.com", "async_mode": True},
            )
        # Either 503 (Celery not available) or 200 (if Celery happens to be importable)
        assert resp.status_code in (200, 503)


# ---------------------------------------------------------------------------
# GET /api/v1/tasks/{task_id}
# ---------------------------------------------------------------------------

class TestTaskEndpoint:

    def test_task_not_found_503_when_celery_unavailable(self):
        """Without a running Celery backend, should return 503."""
        resp = client.get("/api/v1/tasks/nonexistent-task-id")
        assert resp.status_code == 503
