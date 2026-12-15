"""
Winnow FastAPI application factory.

The lifespan handler bootstraps the project registry and sets up structured
logging before the first request is served. ``setup_logging`` is called first
so that all bootstrap log records are emitted as valid JSON from startup.
Exception handlers and the v1 router are registered on the application instance.

The lifespan also owns the background outbox delivery worker (Sprint 6) —
started as an asyncio task after bootstrap and cancelled during shutdown.

Health endpoint routing strategy
---------------------------------
The health router is mounted twice:
  - Inside ``v1_router`` → GET /api/v1/health  (canonical versioned path)
  - At application root  → GET /health         (permanent infrastructure alias)
This zero-breaking-change approach lets Docker HEALTHCHECK, load balancers, and
Kubernetes probes continue using /health while API consumers use the versioned path.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §3
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from fastapi import FastAPI

from app.api.errors import register_exception_handlers
from app.api.v1.health import router as health_router
from app.api.v1.router import v1_router
from app.bootstrap import bootstrap
from app.core.config import settings
from app.core.logging import setup_logging
from app.db.session import session_scope
from app.registry.manager import registry
from app.services import project_service
from app.workers.outbox_worker import OutboxWorker

logger = logging.getLogger(__name__)


async def _provision_projects() -> None:
    """
    Ensure every code-registered project has a ``projects`` row.

    A freshly cloned checkout has no rows, so the first startup mints a key for
    each registered project and logs it once — the plaintext is unrecoverable
    afterwards.  Auto-provisioned keys are flagged in the database and warned
    about on every subsequent boot outside debug mode, so a convenience default
    can never quietly become a production credential.

    Failures here are logged, never raised: an unmigrated or briefly unreachable
    database must not stop the API from serving health probes.
    """
    try:
        async with session_scope() as db:
            for slug in registry.registered_projects:
                project, new_key = await project_service.ensure_project(slug, db)

                if new_key is not None:
                    logger.warning(
                        "Auto-provisioned API key for project '%s': %s — shown once, "
                        "store it now and rotate before deploying "
                        "('winnow project rotate-key %s').",
                        slug,
                        new_key,
                        slug,
                    )
                elif project.auto_provisioned and not settings.DEBUG:
                    logger.warning(
                        "Project '%s' is still using an auto-provisioned API key. "
                        "Rotate it before exposing this service "
                        "('winnow project rotate-key %s').",
                        slug,
                        slug,
                    )
    except Exception:
        logger.exception(
            "Could not provision projects — has 'alembic upgrade head' run? "
            "The API will start, but authenticated endpoints will reject every key."
        )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """
    Application lifespan handler.

    Structured logging is configured first so that bootstrap warnings are
    captured as JSON records, then the project registry is populated via
    fault-tolerant auto-discovery of ProjectBuilders, and finally every
    registered project is guaranteed a ``projects`` row.

    Finally the outbox delivery worker is started as an asyncio task that lives
    for the life of the process and is cancelled on shutdown.  The test suite
    drives the app through ``httpx.ASGITransport``, which does not run lifespan
    events, so no worker starts during tests; ``WEBHOOK_WORKER_ENABLED`` exists
    for deployments that run the API without a delivery loop.
    """
    setup_logging()
    bootstrap()
    await _provision_projects()

    worker: OutboxWorker | None = None
    worker_task: asyncio.Task[None] | None = None
    if settings.WEBHOOK_WORKER_ENABLED:
        worker = OutboxWorker()
        worker_task = asyncio.create_task(worker.run_forever(), name="winnow-outbox-worker")

    app.state.outbox_worker = worker
    app.state.outbox_worker_task = worker_task

    try:
        yield
    finally:
        if worker_task is not None:
            worker_task.cancel()
            # CancelledError is a BaseException, so it propagates out of the
            # worker's `except Exception` guard and lands here.
            with contextlib.suppress(asyncio.CancelledError):
                await worker_task
        if worker is not None:
            await worker.aclose()


app = FastAPI(
    title="Winnow",
    description="QA framework for user submitted data in citizen science projects.",
    version="0.1.0",
    lifespan=lifespan,
)

register_exception_handlers(app)
app.include_router(v1_router)
# Permanent infrastructure alias: GET /health → same handler as GET /api/v1/health.
# Docker HEALTHCHECK, load balancers, and Kubernetes probes target this path.
app.include_router(health_router)

_default_openapi = app.openapi


def _winnow_openapi() -> dict:
    """Advertise ``application/problem+json`` on OpenAPI ProblemDetail error responses."""
    if app.openapi_schema is not None:
        return app.openapi_schema
    schema = _default_openapi()
    problem_ref = {"$ref": "#/components/schemas/ProblemDetail"}
    for path_item in schema.get("paths", {}).values():
        for operation in path_item.values():
            if not isinstance(operation, dict):
                continue
            for resp in operation.get("responses", {}).values():
                content = resp.get("content", {})
                json_media = content.get("application/json")
                if isinstance(json_media, dict) and json_media.get("schema") == problem_ref:
                    content["application/problem+json"] = content.pop("application/json")
    app.openapi_schema = schema
    return schema


app.openapi = _winnow_openapi  # type: ignore[method-assign]
