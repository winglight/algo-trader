"""Celery application factory for the AI Model Ops service."""

from __future__ import annotations

from typing import Any, Mapping

from .config import SchedulerSettings


def create_celery_app(settings: SchedulerSettings):  # pragma: no cover - thin wrapper around Celery
    from celery import Celery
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
    app.autodiscover_tasks(["ai_model_ops.scheduler"])

    return app


def app_from_config(mapping: Mapping[str, Any] | None = None):  # pragma: no cover - thin helper
    settings = SchedulerSettings.from_mapping(mapping or {})
    return create_celery_app(settings)


app = app_from_config()
