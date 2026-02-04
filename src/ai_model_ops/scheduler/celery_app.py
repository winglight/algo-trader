"""Celery application factory for the AI Model Ops service."""

from __future__ import annotations

from typing import Any, Mapping

from .config import SchedulerSettings


def _parse_cron_expression(expression: str) -> Mapping[str, str] | None:
    parts = [part.strip() for part in expression.split() if part.strip()]
    if len(parts) != 5:
        return None
    return {
        "minute": parts[0],
        "hour": parts[1],
        "day_of_month": parts[2],
        "month_of_year": parts[3],
        "day_of_week": parts[4],
    }


def create_celery_app(settings: SchedulerSettings):  # pragma: no cover - thin wrapper around Celery
    from celery import Celery
    from celery.schedules import crontab
    from kombu import Exchange, Queue

    app = Celery("ai_model_ops", broker=settings.broker_url, backend=settings.result_backend)

    queues = (
        Queue(settings.train_queue, Exchange("ai_model_ops"), routing_key=settings.train_queue),
        Queue(settings.optimize_queue, Exchange("ai_model_ops"), routing_key=settings.optimize_queue),
    )

    app.conf.update(  # type: ignore[no-untyped-call]
        task_queues=queues,
        task_default_queue=settings.train_queue,
        task_soft_time_limit=settings.task_soft_time_limit,
        task_time_limit=settings.task_time_limit,
        worker_concurrency=settings.worker_concurrency,
    )
    beat_schedule: dict[str, Mapping[str, object]] = {}
    if settings.scheduled_training_enabled:
        cron = _parse_cron_expression(settings.training_cron)
        if cron is not None:
            beat_schedule["ai_model_ops.scheduled_training"] = {
                "task": "ai_model_ops.run_scheduled_training",
                "schedule": crontab(**cron),
                "options": {"queue": settings.train_queue},
            }
    if beat_schedule:
        app.conf.beat_schedule = beat_schedule
    app.autodiscover_tasks(["src.ai_model_ops.scheduler"])

    return app


def app_from_config(mapping: Mapping[str, Any] | None = None):  # pragma: no cover - thin helper
    settings = SchedulerSettings.from_mapping(mapping or {})
    return create_celery_app(settings)


app = app_from_config()
