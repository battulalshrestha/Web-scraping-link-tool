"""
Application configuration.

All values can be overridden via environment variables or a .env file.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # ── General ────────────────────────────────────────────────────────────────
    APP_NAME: str = "WebPeel"
    DEBUG: bool = False

    # ── Redis / Celery ─────────────────────────────────────────────────────────
    REDIS_URL: str = "redis://localhost:6379/0"
    CELERY_BROKER_URL: str = "redis://localhost:6379/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/1"

    # ── Crawler limits ─────────────────────────────────────────────────────────
    MAX_CRAWL_DEPTH: int = 3
    MAX_PAGES_PER_CRAWL: int = 50
    REQUEST_TIMEOUT: int = 30          # seconds, HTTPX
    PLAYWRIGHT_TIMEOUT: int = 60_000   # milliseconds, Playwright goto()

    # ── Ethics / compliance ────────────────────────────────────────────────────
    RESPECT_ROBOTS_TXT: bool = True
    USER_AGENT: str = (
        "WebPeel/1.0 (+https://github.com/yourorg/webpeel; "
        "commercial scraper; respects robots.txt)"
    )

    # ── JS-shell detection ─────────────────────────────────────────────────────
    # If visible word count in the response body is below this threshold AND
    # <script> tags are present, we treat the page as a JS shell and escalate
    # to the Playwright layer automatically.
    JS_SHELL_WORD_THRESHOLD: int = 60

    # ── Polite crawl delay between pages (seconds) ─────────────────────────────
    CRAWL_DELAY: float = 0.5


settings = Settings()
