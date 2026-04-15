"""
robots.txt compliance layer.

Uses urllib.robotparser (stdlib) to check whether a URL may be fetched.
Results are cached per robots.txt URL (LRU, max 256 hosts) so we only
fetch robots.txt once per domain per process lifetime.

Toggle off entirely with RESPECT_ROBOTS_TXT=false in .env.
"""

import asyncio
import logging
import urllib.robotparser
from functools import lru_cache
from urllib.parse import urlparse

from app.core.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

@lru_cache(maxsize=256)
def _fetch_robots_sync(robots_url: str) -> urllib.robotparser.RobotFileParser:
    """
    Fetch and parse a robots.txt file synchronously.
    Cached by URL so each host is only fetched once.
    On any network error, returns a permissive parser (allow all).
    """
    rp = urllib.robotparser.RobotFileParser()
    rp.set_url(robots_url)
    try:
        rp.read()
        logger.debug("Fetched robots.txt from %s", robots_url)
    except Exception as exc:
        logger.warning("Could not fetch %s (%s) — assuming allowed", robots_url, exc)
    return rp


def _robots_url(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/robots.txt"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def is_allowed(url: str) -> bool:
    """
    Return True if ``url`` may be fetched according to robots.txt.

    Always returns True when RESPECT_ROBOTS_TXT is False.
    Runs the blocking parser in a thread pool so the async event loop
    is never blocked.
    """
    if not settings.RESPECT_ROBOTS_TXT:
        return True

    robots_url = _robots_url(url)
    loop = asyncio.get_event_loop()
    rp: urllib.robotparser.RobotFileParser = await loop.run_in_executor(
        None, _fetch_robots_sync, robots_url
    )
    allowed = rp.can_fetch(settings.USER_AGENT, url)
    if not allowed:
        logger.info("robots.txt disallows %s", url)
    return allowed
