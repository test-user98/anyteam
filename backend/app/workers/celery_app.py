from celery import Celery
from celery.schedules import crontab

from app.config import settings

celery_app = Celery(
    "anyteam",
    broker=settings.redis_url,
    backend=settings.redis_url,
    include=["app.workers.tasks"],
)

celery_app.conf.update(
    task_serializer="json",
    accept_content=["json"],
    result_serializer="json",
    timezone="UTC",
    enable_utc=True,
    task_acks_late=True,           # Ack only after task completes — safer for retries
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,  # Fair dispatch; prevents one worker hoarding tasks
    task_track_started=True,
    result_expires=86400,          # Keep results 24h
    beat_schedule={
        # Re-enqueues any PENDING jobs older than STALE_JOB_THRESHOLD_MINUTES.
        # Recovers from Redis being briefly unavailable at enqueue time.
        "sweep-stale-workflow-jobs": {
            "task": "app.workers.tasks.sweep_stale_jobs",
            "schedule": crontab(minute="*/2"),  # Every 2 minutes
        },
    },
)
