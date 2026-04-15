# ── Build stage ───────────────────────────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build

# Install build dependencies only in this stage
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    libxml2-dev \
    libxslt-dev \
    libffi-dev \
    libssl-dev \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


# ── Runtime stage ─────────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

# System runtime libraries needed by lxml, Playwright Chromium, and Scrapy
RUN apt-get update && apt-get install -y --no-install-recommends \
    # lxml / lxml-html-clean
    libxml2 \
    libxslt1.1 \
    # Playwright Chromium system deps
    libnss3 \
    libatk1.0-0 \
    libatk-bridge2.0-0 \
    libcups2 \
    libxkbcommon0 \
    libxcomposite1 \
    libxdamage1 \
    libxrandr2 \
    libgbm1 \
    libasound2 \
    libpango-1.0-0 \
    libpangocairo-1.0-0 \
    libxshmfence1 \
    libx11-xcb1 \
    # curl for health probes
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy installed Python packages from builder
COPY --from=builder /install /usr/local

WORKDIR /app

# Copy application code
COPY . .

# Install Playwright browser binaries (Chromium only — ~150 MB)
RUN playwright install chromium --with-deps

# Create a non-root user for running the service
RUN useradd --no-create-home --shell /bin/false webpeel \
    && chown -R webpeel:webpeel /app
USER webpeel

EXPOSE 8000

# Default command: start the FastAPI server
# Override this in docker-compose.yml for the worker and flower containers
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "2"]
