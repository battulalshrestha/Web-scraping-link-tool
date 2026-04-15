"""
WebPeel — 3-Layer Scraper Service
"""

import asyncio
import logging
import sys

# Windows + Python 3.13 fix for Playwright subprocess support
# Must be set before uvicorn starts its event loop
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
import uvicorn

from app.api.routes import router as api_router
from app.core.config import settings

logging.basicConfig(
    level=logging.DEBUG if settings.DEBUG else logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
)
logger = logging.getLogger("webpeel")

app = FastAPI(
    title="WebPeel",
    description=(
        "Production-grade 3-layer web scraping service.\n\n"
        "**Layer 1** — HTTPX + BeautifulSoup + lxml (fast, async)\n"
        "**Layer 2** — Playwright Chromium (JS-rendered fallback, auto-triggered)\n"
        "**Layer 3** — Scrapy spider for large crawls (AutoThrottle, JSONL export)\n"
        "**Queue** — Celery + Redis for long background jobs\n"
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
    openapi_url="/openapi.json",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled exception on %s %s", request.method, request.url)
    return JSONResponse(
        status_code=500,
        content={"success": False, "error": f"Internal server error: {type(exc).__name__}"},
    )

app.include_router(api_router, prefix="/api/v1")

@app.get("/health", tags=["ops"])
async def health_check() -> dict:
    return {"status": "ok", "service": settings.APP_NAME, "version": "1.0.0"}

if __name__ == "__main__":
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=8000,
        reload=False,
        loop="asyncio",
    )