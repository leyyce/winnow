"""
Governance service — DB-backed review task queue.

Sprint 5 (Lifecycle Ledger) changes
-------------------------------------
* Queries ``status_ledger`` (latest entry per submission) instead of the
  removed ``scoring_results`` table.
* Uses ``scoring_snapshots`` for confidence_score and required_validations.
* Eligibility evaluated via ``governance_policy.get_vote_weight()`` which
  implements the new role_configs / default_config / blocked_roles model.

Sprint 5.1 (Post-Sprint refinements)
------------------------------------
* ``required_validations`` in ``scoring_snapshots`` is now a JSON array of
  tier dicts.  All tiers are parsed into ``list[RequiredValidations]`` and
  exposed as ``review_tiers`` in ``TaskItem``.
* Reviewer eligibility: eligible if they qualify in at least one tier.
* ``active_votes`` list populated from the latest-wins vote resolution.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §3
* API contract: docs/architecture/03_api_contracts.md §6
* Database:     docs/architecture/05_database_design.md §6 step 9 (task list)
* Rule 9:       Services never import fastapi / never raise HTTPException
"""
from __future__ import annotations

import logging
from datetime import timezone
from uuid import UUID

from sqlalchemy import exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.exceptions import InvalidEntityTypeError, NotEligibleError
from app.governance.base import GovernancePolicy
from app.models.scoring_snapshot import ScoringSnapshot
from app.models.status_ledger import StatusLedger, StatusLedgerStatus
from app.models.submission import Submission
from app.registry.manager import registry
from app.schemas.results import RequiredValidations
from app.schemas.tasks import TaskItem, TaskListResponse
from app.services import project_service
from app.services.scoring_service import _get_active_votes

logger = logging.getLogger(__name__)


async def get_available_tasks(
    project_slug: str,
    user_trust: int,
    user_role: str,
    db: AsyncSession,
    page: int = 1,
    per_page: int = 20,
    entity_type: str | None = None,
    user_id: UUID | None = None,
    entity_id: UUID | None = None,
    measurement_id: list[UUID] | None = None,
    review_tier: str | None = None,
) -> TaskListResponse:
    """
    Return the paginated list of pending submissions the reviewer may process.

    Steps
    -----
    1. Resolve project identity from the database and — when ``entity_type``
       is supplied — validate it against the project's registered entities.
    2. Query all active, non-superseded ``pending_review`` submissions for that
       project (optionally narrowed by ``entity_type``, ``entity_id``,
       ``measurement_id`` list, and excluding submissions authored by
       ``user_id`` when provided) by joining to the latest ``status_ledger``
       entry per submission.
    3. Join to ``scoring_snapshots`` for confidence_score and governance data.
    4. Filter via ``GovernancePolicy.get_vote_weight()`` for eligibility
       across all applicable tiers, then collect deduplicated, stably sorted
       ``available_tiers`` before applying the optional ``review_tier`` filter.
    5. Paginate, populate ``active_votes`` for the current page, and return
       ``TaskListResponse``.
    """

    project = await project_service.require_by_slug(project_slug, db)

    if entity_type is not None:
        config = registry.get_config(project_slug)
        if entity_type not in config.entities:
            raise InvalidEntityTypeError(
                entity_type,
                project_slug,
                config.valid_entity_types,
                field="entity_type",
            )

    # Subquery: latest status_ledger created_at per submission
    latest_ledger_subq = (
        select(
            StatusLedger.submission_id,
            func.max(StatusLedger.created_at).label("max_created_at"),
        )
        .group_by(StatusLedger.submission_id)
        .subquery()
    )

    # Subquery: latest scoring_snapshot created_at per submission
    latest_snapshot_subq = (
        select(
            ScoringSnapshot.submission_id,
            func.max(ScoringSnapshot.created_at).label("max_created_at"),
        )
        .group_by(ScoringSnapshot.submission_id)
        .subquery()
    )

    # Exclude ledger entries superseded by a newer chain (edit or reclassification)
    superseded_by = aliased(StatusLedger)
    not_superseded = ~exists(
        select(1).where(superseded_by.supersedes == StatusLedger.id)
    )

    filters = [
        Submission.project_id == project.id,
        StatusLedger.status == StatusLedgerStatus.PENDING_REVIEW,
        not_superseded,
    ]
    if entity_type is not None:
        filters.append(Submission.entity_type == entity_type)
    if user_id is not None:
        filters.append(Submission.user_id != user_id)
    if entity_id is not None:
        filters.append(Submission.entity_id == entity_id)
    if measurement_id:
        filters.append(Submission.measurement_id.in_(measurement_id))

    stmt = (
        select(Submission, StatusLedger, ScoringSnapshot)
        .join(
            StatusLedger,
            StatusLedger.submission_id == Submission.submission_id,
        )
        .join(
            latest_ledger_subq,
            (latest_ledger_subq.c.submission_id == StatusLedger.submission_id)
            & (latest_ledger_subq.c.max_created_at == StatusLedger.created_at),
        )
        .join(
            ScoringSnapshot,
            ScoringSnapshot.submission_id == Submission.submission_id,
        )
        .join(
            latest_snapshot_subq,
            (latest_snapshot_subq.c.submission_id == ScoringSnapshot.submission_id)
            & (latest_snapshot_subq.c.max_created_at == ScoringSnapshot.created_at),
        )
        .where(*filters)
        .order_by(Submission.created_at.asc())
    )

    rows = (await db.execute(stmt)).all()

    # Filter by reviewer eligibility — eligible in at least one applicable tier
    eligible_rows: list[tuple[Submission, ScoringSnapshot, list[RequiredValidations]]] = []
    for submission, _ledger_row, snapshot_row in rows:
        # Parse all tiers from the JSON array snapshot
        all_tiers: list[RequiredValidations] = [
            RequiredValidations.model_validate(r)
            for r in snapshot_row.required_validations
        ]

        # Check eligibility across tiers
        eligible_in_any = False
        for tier in all_tiers:
            try:
                GovernancePolicy.get_vote_weight(tier, user_role, user_trust)
                eligible_in_any = True
                break
            except NotEligibleError:
                continue

        if not eligible_in_any:
            continue

        eligible_rows.append((submission, snapshot_row, all_tiers))

    # Compute available_tiers across all eligible tasks BEFORE applying review_tier
    available_tiers = sorted(
        {tier.review_tier for _, _, tiers in eligible_rows for tier in tiers}
    )

    if review_tier is not None:
        filtered_rows = [
            row
            for row in eligible_rows
            if any(tier.review_tier == review_tier for tier in row[2])
        ]
    else:
        filtered_rows = eligible_rows

    total = len(filtered_rows)
    start = (page - 1) * per_page
    page_rows = filtered_rows[start : start + per_page]

    page_items: list[TaskItem] = []
    for submission, snapshot_row, all_tiers in page_rows:
        submitted_at = submission.created_at
        if submitted_at.tzinfo is None:
            submitted_at = submitted_at.replace(tzinfo=timezone.utc)

        active_votes = await _get_active_votes(submission.submission_id, db)

        page_items.append(
            TaskItem(
                submission_id=submission.submission_id,
                project_slug=project.slug,
                entity_type=submission.entity_type,
                entity_id=submission.entity_id,
                measurement_id=submission.measurement_id,
                confidence_score=snapshot_row.confidence_score,
                review_tiers=all_tiers,
                active_votes=active_votes,
                submitted_at=submitted_at,
            )
        )

    logger.info(
        "Task list requested",
        extra={
            "project_slug": project_slug,
            "user_trust": user_trust,
            "user_role": user_role,
            "user_id": str(user_id) if user_id is not None else None,
            "entity_id": str(entity_id) if entity_id is not None else None,
            "measurement_id_count": len(measurement_id) if measurement_id else 0,
            "review_tier": review_tier,
            "eligible_total": total,
            "page": page,
        },
    )

    return TaskListResponse(
        tasks=page_items,
        total=total,
        page=page,
        per_page=per_page,
        available_tiers=available_tiers,
    )
