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

# Every data endpoint requires a valid project API key. Attaching the dependency
# at include-time (rather than on v1_router itself) keeps the entire security
# policy visible in one place while leaving GET /api/v1/health open for probes.
_SECURED = [Depends(require_project)]

v1_router = APIRouter(prefix="/api/v1")
v1_router.include_router(health.router)
v1_router.include_router(submissions.router, dependencies=_SECURED)
v1_router.include_router(voting.router, dependencies=_SECURED)
v1_router.include_router(tasks.router, dependencies=_SECURED)
v1_router.include_router(results.router, dependencies=_SECURED)
