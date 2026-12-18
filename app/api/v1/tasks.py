"""
Tasks endpoint — GET /api/v1/tasks/available.

Returns the paginated list of pending submissions the requesting reviewer is
eligible to process, as determined by Winnow's governance policy.

References
----------
* API contract: docs/architecture/03_api_contracts.md §6
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    AuthenticatedProject,
    assert_project_scope,
    get_db,
    require_project,
)
from app.core.config import settings
from app.schemas.tasks import TaskListResponse
from app.services import governance_service

router = APIRouter(tags=["tasks"])


@router.get(
    "/tasks/available",
    response_model=TaskListResponse,
    status_code=200,
    summary="List review tasks available to the requesting reviewer",
    description=(
        "Winnow is the Governance Authority: it filters pending submissions "
        "based on the reviewer's trust level and role, returning only those "
        "the reviewer is eligible to process."
    ),
)
async def get_available_tasks(
    project_slug: str = Query(
        min_length=1,
        description="Registered project slug, e.g. 'tree-app'.",
    ),
    user_trust: int = Query(
        ge=0,
        description="Reviewer's current trust level.",
    ),
    user_role: str = Query(
        default="citizen",
        min_length=1,
        description="Reviewer's role in the client application.",
    ),
    user_id: UUID | None = Query(
        default=None,
        description=(
            "Optional reviewer UUID. When supplied, submissions authored by "
            "this user are excluded from the queue (self-review prevention)."
        ),
    ),
    entity_type: str | None = Query(
        default=None,
        min_length=1,
        description="Optional entity type filter within the project, e.g. 'tree'.",
    ),
    entity_id: UUID | None = Query(
        default=None,
        description="Optional domain entity UUID filter, e.g. a specific tree.",
    ),
    measurement_id: list[UUID] | None = Query(
        default=None,
        description=(
            "Optional measurement UUID filter. May be repeated to match any of "
            "multiple measurements (?measurement_id=uuid1&measurement_id=uuid2)."
        ),
    ),
    review_tier: str | None = Query(
        default=None,
        min_length=1,
        description=(
            "Optional governance review tier filter, e.g. 'peer_review', "
            "'community_review', or 'expert_review'. Matches tasks where at least "
            "one entry in review_tiers has this exact name."
        ),
    ),
    page: int = Query(
        default=1,
        ge=1,
        description="Page number (1-based).",
    ),
    per_page: int = Query(
        default=20,
        ge=1,
        le=settings.TASK_PAGE_SIZE_MAX,
        description="Maximum number of tasks per page.",
    ),
    auth: AuthenticatedProject = Depends(require_project),
    db: AsyncSession = Depends(get_db),
) -> TaskListResponse:
    """Return available review tasks for the given reviewer."""
    assert_project_scope(auth, project_slug)
    return await governance_service.get_available_tasks(
        project_slug=project_slug,
        user_trust=user_trust,
        user_role=user_role,
        db=db,
        page=page,
        per_page=per_page,
        entity_type=entity_type,
        user_id=user_id,
        entity_id=entity_id,
        measurement_id=measurement_id,
        review_tier=review_tier,
    )
