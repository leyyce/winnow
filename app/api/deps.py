"""
FastAPI dependency providers for the Winnow API layer.

Re-exports ``get_db`` from ``app/db/session.py`` as the canonical async
database session dependency.  Tests override this via
``app.dependency_overrides[get_db] = ...`` to inject an in-memory SQLite
session without touching any application code.

Authentication (Sprint 6)
--------------------------
Winnow is a server-to-server service: the only callers are trusted client
backends, never end users.  Each registered project owns an API key, presented
in the ``X-API-Key`` header, which authenticates the *project* — the identity
of the acting human still travels in the envelope's ``user_context``.

Keys live in the ``projects`` table as SHA-256 digests (Sprint 6.1) and
are resolved per request, so rotating or suspending a project takes effect
without a restart.

``require_project`` resolves the key to a project; ``assert_project_scope`` and
``require_submission_scope`` then confirm the request stays inside that
project's data.  Both raise **domain** exceptions from ``app/core/exceptions.py``
rather than ``HTTPException``, so every failure is rendered as RFC 7807 by
``app/api/errors.py`` like any other error (Rule 9's spirit — this module may
import fastapi, but the error contract stays uniform).

References
----------
* API contract: docs/architecture/03_api_contracts.md §0
* Architecture: docs/architecture/02_architecture_patterns.md §3
* Session:      app/db/session.py
"""
from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from fastapi import Depends, Security
from fastapi.security import APIKeyHeader
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    InvalidApiKeyError,
    MissingApiKeyError,
    ProjectDisabledError,
    ProjectScopeMismatchError,
)
from app.db.session import get_db  # re-exported for endpoint imports
from app.registry.manager import Registry, registry
from app.services import project_service, submission_service

# ``auto_error=False`` is essential: with auto_error the scheme raises a raw
# fastapi HTTPException, which has no RFC 7807 handler and would return a bare
# ``{"detail": ...}`` body, breaking the documented error contract. Using
# APIKeyHeader (rather than a plain Header parameter) also publishes an apiKey
# security scheme in the OpenAPI document, so /docs gets an Authorize button.
_api_key_scheme = APIKeyHeader(name=settings.API_KEY_HEADER, auto_error=False)


def get_registry() -> Registry:
    """Return the global project registry singleton."""
    return registry


@dataclass(frozen=True, slots=True)
class AuthenticatedProject:
    """
    The project resolved from the request's API key.

    Carries both identifiers because scope is checked against different ones
    depending on where the value came from: wire values are slugs, while a
    stored ``submissions.project_id`` is the UUID.
    """

    id: UUID
    slug: str


async def require_project(
    api_key: str | None = Security(_api_key_scheme),
    db: AsyncSession = Depends(get_db),
) -> AuthenticatedProject:
    """
    Authenticate the caller by API key and return the project it belongs to.

    The key is matched against its SHA-256 digest in ``projects`` — one
    indexed lookup on the session the endpoint already holds.  Reading per
    request rather than caching at startup is what makes key rotation and
    project suspension take effect immediately, with no restart.

    Raises ``MissingApiKeyError`` (401) when no key is presented,
    ``InvalidApiKeyError`` (401) when it matches no project, and
    ``ProjectDisabledError`` (403) when the owning project is suspended.
    """
    if not api_key:
        raise MissingApiKeyError(settings.API_KEY_HEADER)

    project = await project_service.authenticate(api_key, db)
    if project is None:
        raise InvalidApiKeyError()
    if not project.is_active:
        raise ProjectDisabledError(project.slug)

    return AuthenticatedProject(id=project.id, slug=project.slug)


def assert_project_scope(auth: AuthenticatedProject, requested_slug: str) -> None:
    """
    Confirm ``requested_slug`` is the project the API key authenticates.

    For values that arrive on the wire — ``metadata.project_slug`` and the
    ``project_slug`` query parameter.  Raises ``ProjectScopeMismatchError`` (403)
    otherwise.  Governed by ``API_KEY_ENFORCE_PROJECT_SCOPE`` so the check can be
    disabled for debugging without removing the call sites.
    """
    if not settings.API_KEY_ENFORCE_PROJECT_SCOPE:
        return
    if auth.slug != requested_slug:
        raise ProjectScopeMismatchError(auth.slug, requested_slug)


def assert_project_scope_by_id(auth: AuthenticatedProject, owner_id: UUID) -> None:
    """
    Confirm ``owner_id`` is the project the API key authenticates.

    For values read from the database — a submission's stored ``project_id``
    foreign key — where comparing UUIDs avoids a needless slug lookup.
    The foreign UUID is deliberately omitted from the error detail so internal
    project identifiers never leave Winnow (ADR-DB-012).
    """
    if not settings.API_KEY_ENFORCE_PROJECT_SCOPE:
        return
    if auth.id != owner_id:
        raise ProjectScopeMismatchError(auth.slug)


async def require_submission_scope(
    submission_id: UUID,
    auth: AuthenticatedProject = Depends(require_project),
    db: AsyncSession = Depends(get_db),
) -> AuthenticatedProject:
    """
    Guard routes addressing an existing submission by id.

    A submission carries its own ``project_id`` foreign key, so scope is checked
    against the stored row rather than against user input.  When the submission
    does not exist the guard stays silent and lets the endpoint's service raise
    ``SubmissionNotFoundError`` — a 403 here would reveal whether an id exists.
    """
    owner_id = await submission_service.get_owner_project_id(submission_id, db)
    if owner_id is not None:
        assert_project_scope_by_id(auth, owner_id)
    return auth


__all__ = [
    "AuthenticatedProject",
    "assert_project_scope",
    "assert_project_scope_by_id",
    "get_db",
    "get_registry",
    "require_project",
    "require_submission_scope",
]
