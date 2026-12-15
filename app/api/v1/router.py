"""
API v1 router — aggregates all v1 endpoint routers under /api/v1.

All endpoint modules expose a ``router`` object that is included here.
The single ``v1_router`` is then included in ``app/main.py``.

The health router is included here (canonical path: GET /api/v1/health) AND
separately mounted at the application root in ``main.py`` to maintain the
permanent GET /health infrastructure alias.  Both health paths are deliberately
unauthenticated so infrastructure probes need no credential.

References
----------
* Architecture: docs/architecture/01_project_structure.md
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from app.api.deps import require_project
from app.api.v1 import health, results, submissions, tasks, voting
from app.schemas.errors import ProblemDetail

# Every data endpoint requires a valid project API key. Attaching the dependency
# at include-time (rather than on v1_router itself) keeps the entire security
# policy visible in one place while leaving GET /api/v1/health open for probes.
_SECURED = [Depends(require_project)]

# Standard RFC 9457 error responses shared by all secured data endpoints so
# Swagger UI (/docs) and exported OpenAPI schemas reflect Winnow's real
# ProblemDetail contract instead of FastAPI's default HTTPValidationError.
_PROBLEM_RESPONSES: dict[int | str, dict[str, object]] = {
    401: {
        "model": ProblemDetail,
        "description": "Unauthorized — missing or invalid X-API-Key (RFC 9457 Problem Details).",
    },
    403: {
        "model": ProblemDetail,
        "description": "Forbidden — project disabled, scope mismatch, or reviewer not eligible (RFC 9457 Problem Details).",
    },
    422: {
        "model": ProblemDetail,
        "description": "Validation Error — envelope or Stage 1 payload failed validation (RFC 9457 Problem Details).",
    },
}

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(health.router)
v1_router.include_router(submissions.router, dependencies=_SECURED, responses=_PROBLEM_RESPONSES)
v1_router.include_router(voting.router, dependencies=_SECURED, responses=_PROBLEM_RESPONSES)
v1_router.include_router(tasks.router, dependencies=_SECURED, responses=_PROBLEM_RESPONSES)
v1_router.include_router(results.router, dependencies=_SECURED, responses=_PROBLEM_RESPONSES)
