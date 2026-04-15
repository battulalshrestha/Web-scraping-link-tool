"""
API Routes
==========

POST /api/v1/extract          — single-page heading extraction
POST /api/v1/crawl            — deep BFS crawl (sync or async via Celery)
GET  /api/v1/tasks/{task_id}  — poll a background Celery job
"""

import logging
from typing import Union

from fastapi import APIRouter, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from app.api.schemas import (
    AsyncTaskResponse,
    CrawlRequest,
    CrawlResponse,
    ExtractRequest,
    ExtractResponse,
    PageExtraction,
    TaskStatusResponse,
)
from app.core.crawler import crawl
from app.core.extractor import extract_page

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------------------------------------------------------------------------
# POST /extract
# ---------------------------------------------------------------------------

@router.post(
    "/extract",
    response_model=ExtractResponse,
    summary="Extract headings and metadata from a single URL",
    description=(
        "Fetches the target URL with HTTPX (HTTP/2). "
        "If the page is a JavaScript shell (detected by visible word count + script tags), "
        "automatically falls back to a Playwright-rendered browser fetch.\n\n"
        "Set `force_browser=true` to skip the HTTPX step entirely."
    ),
    tags=["extraction"],
)
async def extract_endpoint(body: ExtractRequest) -> ExtractResponse:
    url = str(body.url)
    logger.info("POST /extract  url=%s  force_browser=%s", url, body.force_browser)

    extraction: PageExtraction = await extract_page(url, force_browser=body.force_browser)

    # 403 on robots.txt block so the client can distinguish from a network error
    if extraction.error and "robots.txt" in extraction.error:
        raise HTTPException(status_code=403, detail=extraction.error)

    # Strip fields the caller doesn't want
    if not body.include_links and extraction.links:
        extraction = extraction.model_copy(update={"links": []})
    if not body.include_meta:
        extraction = extraction.model_copy(update={"meta": None})

    return ExtractResponse(
        success=extraction.error is None,
        data=extraction,
        error=extraction.error,
    )


# ---------------------------------------------------------------------------
# POST /crawl
# ---------------------------------------------------------------------------

@router.post(
    "/crawl",
    summary="Crawl a website and extract headings from all discovered pages",
    description=(
        "Starts from the seed URL, follows internal links BFS-style, and "
        "extracts headings + metadata from each page.\n\n"
        "**Sync mode** (default): runs inline and returns the full result. "
        "Suitable for `max_pages` ≤ ~20.\n\n"
        "**Async mode** (`async_mode=true`): queues the job in Celery "
        "and immediately returns a `task_id`. "
        "Poll `GET /api/v1/tasks/{task_id}` for the result. "
        "Requires Redis + a running Celery worker.\n\n"
        "**Large crawls** (hundreds of pages): use the Scrapy HeadingSpider "
        "directly — it has AutoThrottle, JSONL export, and optional Playwright."
    ),
    tags=["crawl"],
    responses={
        200: {
            "description": "Sync result (async_mode=false) or queued task (async_mode=true)",
        },
        503: {"description": "Celery unavailable when async_mode=true"},
    },
)
async def crawl_endpoint(
    body: CrawlRequest,
) -> Union[CrawlResponse, AsyncTaskResponse]:
    url = str(body.url)
    logger.info(
        "POST /crawl  url=%s  depth=%d  pages=%d  async=%s",
        url, body.max_depth, body.max_pages, body.async_mode,
    )

    # ── Async path: hand off to Celery ─────────────────────────────────────
    if body.async_mode:
        try:
            from app.workers.tasks import crawl_task

            task = crawl_task.delay(
                url,
                body.max_depth,
                body.max_pages,
                body.same_domain_only,
                body.url_pattern,
                body.force_browser,
            )
            logger.info("Queued Celery crawl task %s for %s", task.id, url)
            return AsyncTaskResponse(
                task_id=task.id,
                status="queued",
                result_url=f"/api/v1/tasks/{task.id}",
            )
        except Exception as exc:
            logger.exception("Failed to queue Celery task")
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Celery is unavailable ({exc}). "
                    "Start Redis + a Celery worker, or use async_mode=false."
                ),
            ) from exc

    # ── Sync path ───────────────────────────────────────────────────────────
    result: CrawlResponse = await crawl(
        seed_url=url,
        max_depth=body.max_depth,
        max_pages=body.max_pages,
        same_domain_only=body.same_domain_only,
        url_pattern=body.url_pattern,
        force_browser=body.force_browser,
    )
    return result


# ---------------------------------------------------------------------------
# GET /tasks/{task_id}
# ---------------------------------------------------------------------------

@router.get(
    "/tasks/{task_id}",
    response_model=TaskStatusResponse,
    summary="Poll the status of a background crawl job",
    description=(
        "Returns the status of a Celery task created by a previous "
        "`POST /crawl` with `async_mode=true`.\n\n"
        "Status values:\n"
        "- `queued`  — waiting in the queue\n"
        "- `running` — worker has started\n"
        "- `done`    — finished; `result` contains the full CrawlResponse JSON\n"
        "- `failed`  — worker raised an exception; `error` has details\n"
    ),
    tags=["tasks"],
    responses={
        503: {"description": "Celery / Redis unavailable"},
    },
)
async def task_status(
    task_id: str = Path(..., description="Celery task ID returned by POST /crawl"),
) -> TaskStatusResponse:
    try:
        from celery.result import AsyncResult
        from app.workers.celery_app import celery_app

        async_result = AsyncResult(task_id, app=celery_app)
        state = (async_result.state or "PENDING").upper()

        if state == "PENDING":
            return TaskStatusResponse(task_id=task_id, status="queued")
        elif state == "STARTED":
            return TaskStatusResponse(task_id=task_id, status="running")
        elif state == "SUCCESS":
            return TaskStatusResponse(
                task_id=task_id,
                status="done",
                result=async_result.result,
            )
        elif state in ("FAILURE", "REVOKED"):
            return TaskStatusResponse(
                task_id=task_id,
                status="failed",
                error=str(async_result.result),
            )
        else:
            return TaskStatusResponse(task_id=task_id, status="unknown")

    except Exception as exc:
        logger.exception("Error checking task %s", task_id)
        raise HTTPException(
            status_code=503,
            detail=f"Could not reach Celery backend: {exc}",
        ) from exc
