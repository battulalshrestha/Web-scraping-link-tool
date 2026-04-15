"""
Celery application factory.

Import this module wherever you need the Celery app object:

    from app.workers.celery_app import celery_app

Start a worker:
    celery -A app.workers.celery_app worker --loglevel=info -Q crawl,extract

Monitor with Flower:
    celery -A app.workers.celery_app flower --port=5555
"""

from celery import Celery
from app.core.config import settings

celery_app = Celery(
    "webpeel",
    broker=settings.CELERY_BROKER_URL,
    backend=settings.CELERY_RESULT_BACKEND,
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    # Serialisation
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],

    # Timezone
    timezone="UTC",
    enable_utc=True,

    # Worker behaviour
    task_track_started=True,        # STARTED state is visible via GET /tasks/{id}
    task_acks_late=True,            # re-queue if worker crashes mid-task
    worker_prefetch_multiplier=1,   # one task at a time per worker (fair for long crawls)

    # Result storage
    result_expires=3600,            # clean up results after 1 hour

    # Queues
    task_default_queue="default",
    task_routes={
        "webpeel.crawl": {"queue": "crawl"},
        "webpeel.extract_single": {"queue": "extract"},
    },

    # Retry policy for transient broker errors
    broker_connection_retry_on_startup=True,
    broker_connection_max_retries=5,
)
