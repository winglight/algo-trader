"""FastAPI UI mounting helpers for the optimizer service."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Callable

from fastapi import APIRouter, FastAPI
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from src.optimizer_service.config import OptimizerServiceSettings

__all__ = ["mount_optimizer_ui"]

LOGGER = logging.getLogger(__name__)
_ASSETS_ROOT = Path(__file__).resolve().parent


def _normalise_path(path: str, *, default: str) -> str:
    candidate = path.strip() or default
    if not candidate.startswith("/"):
        candidate = f"/{candidate}"
    if len(candidate) > 1 and candidate.endswith("/"):
        candidate = candidate.rstrip("/")
    return candidate


def _template_response_factory(
    template_name: str,
    *,
    fallback_message: str,
    static_path: str,
) -> Callable[[], HTMLResponse]:
    template_path = _ASSETS_ROOT / "templates" / template_name

    async def _render() -> HTMLResponse:
        try:
            html = template_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            LOGGER.warning("Optimizer UI template %s missing", template_name)
            return HTMLResponse(fallback_message, status_code=200)
        except OSError as exc:  # pragma: no cover - filesystem failure
            LOGGER.warning("Failed to read optimizer template %s: %s", template_name, exc)
            return HTMLResponse(fallback_message, status_code=200)

        rendered = html.replace("__STATIC_PATH__", static_path)
        return HTMLResponse(rendered, status_code=200)

    return _render


def mount_optimizer_ui(app: FastAPI, settings: OptimizerServiceSettings) -> None:
    """Register the packaged optimizer UI templates and static assets."""

    if not settings.ui_enabled:
        LOGGER.info("Optimizer UI disabled via settings; skipping mount")
        return

    templates_dir = _ASSETS_ROOT / "templates"
    if not templates_dir.exists():
        LOGGER.warning("Optimizer UI templates directory missing; skipping mount")
        return

    static_dir = _ASSETS_ROOT / "static"
    static_mount = _normalise_path(settings.ui_static_mount, default="/optimizer-static")
    if static_dir.exists():
        try:
            app.mount(static_mount, StaticFiles(directory=str(static_dir)), name="optimizer_static")
        except RuntimeError as exc:  # pragma: no cover - duplicate mount guard
            LOGGER.warning("Optimizer UI static mount failed: %s", exc)
    else:
        LOGGER.warning("Optimizer UI static directory missing; skipping mount")

    index_path = _normalise_path(settings.ui_index_path, default="/")
    compare_path = _normalise_path(settings.ui_compare_path, default="/compare")

    router = APIRouter(include_in_schema=False)

    index_handler = _template_response_factory(
        "index.html",
        fallback_message="<h3>Optimizer UI is under construction.</h3>",
        static_path=static_mount,
    )
    router.add_api_route(index_path, index_handler, methods=["GET"], response_class=HTMLResponse)

    if compare_path != index_path:
        compare_handler = _template_response_factory(
            "compare.html",
            fallback_message="<h3>横评页面暂未配置。</h3>",
            static_path=static_mount,
        )
        router.add_api_route(compare_path, compare_handler, methods=["GET"], response_class=HTMLResponse)

    app.include_router(router)
