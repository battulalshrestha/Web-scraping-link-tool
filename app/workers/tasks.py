"""
Celery tasks
============

webpeel.crawl           — background deep crawl (queued by POST /crawl?async_mode=true)
webpeel.extract_single  — background single-page extraction (utility task)

Both tasks run async coroutines in a fresh event loop because Celery workers
are synchronous by default.  We create one event loop per task call and
close it cleanly when done.

Worker startup command:
    celery -A app.workers.celery_app worker \\
        --loglevel=info \\
        -Q crawl,extract \\
        --concurrency=4

Retry policy:
    - max_retries=2
    - Exponential backoff: 10s, then 30s
    - Only retried on unexpected exceptions (not on application-level errors
      like robots.txt blocks, which are returned as error strings in the result)
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from celery import Task
from celery.utils.log import get_task_logger

from app.workers.celery_app import celery_app

logger = get_task_logger(__name__)


# ---------------------------------------------------------------------------
# Helper: run async code in a dedicated event loop
# ---------------------------------------------------------------------------

def _run_async(coro):
    """
    Run *coro* in a fresh event loop.
    Safe to call from a synchronous Celery worker context.
    """
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro)
    finally:
        try:
            # Cancel any lingering tasks (e.g. from Playwright background tasks)
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        finally:
            loop.close()
            asyncio.set_event_loop(None)


# ---------------------------------------------------------------------------
# Task: deep crawl
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    name="webpeel.crawl",
    queue="crawl",
    max_retries=2,
    default_retry_delay=10,
    autoretry_for=(ConnectionError, TimeoutError),
    retry_backoff=True,
    retry_backoff_max=30,
    acks_late=True,
)
def crawl_task(
    self: Task,
    url: str,
    max_depth: int = 2,
    max_pages: int = 20,
    same_domain_only: bool = True,
    url_pattern: Optional[str] = None,
    force_browser: bool = False,
) -> dict:
    """
    Background deep-crawl task.

    Returns the serialised CrawlResponse dict.
    The caller can retrieve it via GET /api/v1/tasks/{task_id} once status=done.
    """
    logger.info(
        "crawl_task starting: url=%s  depth=%d  pages=%d  task_id=%s",
        url, max_depth, max_pages, self.request.id,
    )
    self.update_state(
        state="STARTED",
        meta={"url": url, "max_depth": max_depth, "max_pages": max_pages},
    )

    from app.core.crawler import crawl

    try:
        result = _run_async(
            crawl(
                seed_url=url,
                max_depth=max_depth,
                max_pages=max_pages,
                same_domain_only=same_domain_only,
                url_pattern=url_pattern,
                force_browser=force_browser,
            )
        )
        serialised = result.model_dump(mode="json")
        logger.info(
            "crawl_task done: url=%s  crawled=%d  skipped=%d",
            url, result.pages_crawled, result.pages_skipped,
        )
        return serialised

    except Exception as exc:
        logger.exception("crawl_task failed: url=%s", url)
        raise self.retry(exc=exc) from exc


# ---------------------------------------------------------------------------
# Task: single-page extraction
# ---------------------------------------------------------------------------

@celery_app.task(
    bind=True,
    name="webpeel.extract_single",
    queue="extract",
    max_retries=2,
    default_retry_delay=5,
    autoretry_for=(ConnectionError, TimeoutError),
    retry_backoff=True,
    acks_late=True,
)
def extract_task(
    self: Task,
    url: str,
    force_browser: bool = False,
) -> dict:
    """
    Background single-page extraction task.

    Returns the serialised PageExtraction dict.
    """
    logger.info("extract_task starting: url=%s  task_id=%s", url, self.request.id)
    self.update_state(state="STARTED", meta={"url": url})

    from app.core.extractor import extract_page

    try:
        result = _run_async(extract_page(url, force_browser=force_browser))
        serialised = result.model_dump(mode="json")
        logger.info(
            "extract_task done: url=%s  method=%s  headings=%d",
            url, result.method, len(result.headings),
        )
        return serialised

    except Exception as exc:
        logger.exception("extract_task failed: url=%s", url)
        raise self.retry(exc=exc) from exc
