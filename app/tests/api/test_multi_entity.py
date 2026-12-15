"""
End-to-end API integration tests for multi-entity projects, task entity-type
filtering, per-entity governance, and multi-project entity-type isolation.

Uses the standalone reference package ``examples.ecology_app``
(``ecology-app`` with ``sighting`` and ``track``) directly so the example stays
continuously verified by ``uv run pytest`` without polluting ``app/registry/projects/``.
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.governance.base import GovernancePolicy, GovernanceTier
from app.models.project import Project
from app.models.webhook_outbox import WebhookOutbox
from app.registry.base import ProjectBuilder
from app.registry.manager import EntityConfig, ProjectRegistryEntry, registry
from app.schemas.envelope import UserContext
from app.schemas.results import RoleConfig, ThresholdConfig
from app.scoring.base import RuleResult, ScoringRule
from app.scoring.common.trust_advisor import TrustAdvisor, TrustAdvisorConfig
from app.scoring.common.trust_level import TrustLevelRule
from app.scoring.pipeline import ScoringPipeline
from app.services import project_service
from app.tests.conftest import TEST_API_KEY, _FIXED_TS, _ctx, _payload
from examples.ecology_app import EcologyProjectBuilder

ECOLOGY_SLUG = "ecology-app"
ECOLOGY_API_KEY = "wnw_test_ecology_app_key"
ECOLOGY_PROJECT_ID = UUID("22222222-2222-4222-8222-222222222222")

URBAN_SLUG = "urban-trees"
URBAN_API_KEY = "wnw_test_urban_trees_key"
URBAN_PROJECT_ID = UUID("33333333-3333-4333-8333-333333333333")


# ── Helpers ───────────────────────────────────────────────────────────────────

def _ecology_headers() -> dict[str, str]:
    return {settings.API_KEY_HEADER: ECOLOGY_API_KEY}


def _urban_headers() -> dict[str, str]:
    return {settings.API_KEY_HEADER: URBAN_API_KEY}


def _tree_headers() -> dict[str, str]:
    return {settings.API_KEY_HEADER: TEST_API_KEY}


def _sighting_payload(**overrides) -> dict:
    data = {
        "habitat": "forest",
        "photo_count": 2,
        "species_name": "Vulpes vulpes",
        "duration_seconds": 30,
        "self_confidence": 0.6,
    }
    data.update(overrides)
    return data


def _track_payload(**overrides) -> dict:
    data = {
        "habitat": "forest",
        "photo_count": 2,
        "track_length_cm": 7.5,
        "substrate": "sand",
        "scale_reference_visible": False,
    }
    data.update(overrides)
    return data


def _envelope(
    *,
    project_slug: str,
    entity_type: str,
    payload: dict,
    entity_id: str | None = None,
    measurement_id: str | None = None,
    submission_id: str | None = None,
    trust_level: int = 50,
    role: str = "citizen",
) -> dict:
    ctx = _ctx(trust_level=trust_level)
    return {
        "metadata": {
            "project_slug": project_slug,
            "submission_id": submission_id or str(uuid4()),
            "entity_type": entity_type,
            "entity_id": entity_id or str(uuid4()),
            "measurement_id": measurement_id or str(uuid4()),
            "submitted_at": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
        },
        "user_context": {
            "user_id": str(ctx.user_id),
            "username": ctx.username,
            "role": role,
            "trust_level": ctx.trust_level,
            "account_created_at": ctx.account_created_at.isoformat(),
        },
        "payload": payload,
    }


def _error_fields(body: dict) -> set[str]:
    return {err["field"] for err in body.get("errors", [])}


# ── Temporary second project that also uses entity_type="tree" ────────────────

class UrbanTreePayload(BaseModel):
    model_config = ConfigDict(frozen=True)

    canopy_width_m: float = Field(gt=0.0, le=50.0)
    street_name: str = Field(min_length=1, max_length=120)


class CanopyRule(ScoringRule[UrbanTreePayload]):
    def __init__(self, *, weight: float) -> None:
        self._weight = weight

    @property
    def name(self) -> str:
        return "canopy_factor"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[UrbanTreePayload]:
        return UrbanTreePayload

    def _evaluate(self, payload: UrbanTreePayload, context: UserContext) -> RuleResult:
        score = min(payload.canopy_width_m / 20.0, 1.0)
        return RuleResult(rule_name=self.name, score=score)


class UrbanTreesProjectBuilder(ProjectBuilder):
    @property
    def slug(self) -> str:
        return URBAN_SLUG

    def build(self) -> ProjectRegistryEntry:
        pipeline = ScoringPipeline(
            [
                CanopyRule(weight=0.70),
                TrustLevelRule(weight=0.30, trust_level_mid=50, trust_level_max=100),
            ]
        )
        thresholds = ThresholdConfig(auto_approve_min=95, manual_review_min=10)
        governance = GovernancePolicy(
            tiers=[
                GovernanceTier(
                    confidence_threshold=0.0,
                    review_tier="urban_review",
                    vote_threshold=1,
                    role_configs={"expert": RoleConfig(weight=1, min_trust=0)},
                    default_config=RoleConfig(weight=1, min_trust=0),
                    blocked_roles=[],
                )
            ]
        )
        trust_advisor = TrustAdvisor(
            TrustAdvisorConfig(
                reward_per_approval=1,
                penalty_per_rejection=2,
                streak_bonus=0,
                streak_threshold=5,
                max_trust=100,
            )
        )
        return ProjectRegistryEntry(
            entities={
                "tree": EntityConfig(
                    payload_schema=UrbanTreePayload,
                    pipeline=pipeline,
                    thresholds=thresholds,
                    governance_policy=governance,
                )
            },
            trust_advisor=trust_advisor,
        )


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture
async def ecology_project(db_session: AsyncSession):
    """Register ``ecology-app`` in registry + DB for a single test, then clean up."""
    registry.load(EcologyProjectBuilder(), allow_overwrite=True)
    db_session.add(
        Project(
            id=ECOLOGY_PROJECT_ID,
            slug=ECOLOGY_SLUG,
            display_name="Ecology App",
            api_key_hash=project_service.hash_api_key(ECOLOGY_API_KEY),
            api_key_prefix=ECOLOGY_API_KEY[:12],
            api_key_created_at=_FIXED_TS,
            is_active=True,
            webhook_url="https://ecology.example.com/hooks/winnow",
        )
    )
    await db_session.flush()
    try:
        yield
    finally:
        registry.unregister(ECOLOGY_SLUG)


@pytest.fixture
async def urban_trees_project(db_session: AsyncSession):
    """Register ``urban-trees`` (also defining entity_type='tree') alongside ``tree-app``."""
    registry.load(UrbanTreesProjectBuilder(), allow_overwrite=True)
    db_session.add(
        Project(
            id=URBAN_PROJECT_ID,
            slug=URBAN_SLUG,
            display_name="Urban Trees",
            api_key_hash=project_service.hash_api_key(URBAN_API_KEY),
            api_key_prefix=URBAN_API_KEY[:12],
            api_key_created_at=_FIXED_TS,
            is_active=True,
            webhook_url="https://urban.example.com/hooks/winnow",
        )
    )
    await db_session.flush()
    try:
        yield
    finally:
        registry.unregister(URBAN_SLUG)


# ── Bootstrap isolation ───────────────────────────────────────────────────────

def test_examples_project_is_not_auto_loaded_by_bootstrap() -> None:
    """``examples/ecology_app/`` must stay outside production bootstrap."""
    assert ECOLOGY_SLUG not in registry.registered_projects
    assert "tree-app" in registry.registered_projects


# ── Stage 1: Per-entity schema validation ─────────────────────────────────────

async def test_multi_entity_accepts_both_valid_entity_payloads(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """Both ``sighting`` and ``track`` validate against their own Stage 1 schemas."""
    r_sighting = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_sighting_payload(),
        ),
    )
    r_track = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_track_payload(),
        ),
    )

    assert r_sighting.status_code == 201, r_sighting.text
    assert r_track.status_code == 201, r_track.text
    assert r_sighting.json()["entity_type"] == "sighting"
    assert r_track.json()["entity_type"] == "track"


async def test_cross_entity_payload_mismatch_returns_422_with_missing_fields(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """Submitting a ``track`` payload as ``sighting`` (and vice versa) fails Stage 1."""
    r1 = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_track_payload(),
        ),
    )
    assert r1.status_code == 422
    body1 = r1.json()
    assert body1["type"].endswith("/errors/validation-error")
    assert {"species_name", "duration_seconds", "self_confidence"}.issubset(
        _error_fields(body1)
    )

    r2 = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_sighting_payload(),
        ),
    )
    assert r2.status_code == 422
    body2 = r2.json()
    assert body2["type"].endswith("/errors/validation-error")
    assert {"track_length_cm", "substrate", "scale_reference_visible"}.issubset(
        _error_fields(body2)
    )


@pytest.mark.parametrize(
    ("entity_type", "payload", "expected_field"),
    [
        ("sighting", _sighting_payload(duration_seconds=0), "duration_seconds"),
        ("sighting", _sighting_payload(self_confidence=1.2), "self_confidence"),
        ("sighting", _sighting_payload(photo_count=-1), "photo_count"),
        ("track", _track_payload(track_length_cm=-3.5), "track_length_cm"),
        ("track", _track_payload(substrate="lava"), "substrate"),
        ("track", _track_payload(photo_count=25), "photo_count"),
    ],
)
async def test_per_entity_negative_boundary_returns_422_naming_field(
    unauthenticated_client: AsyncClient,
    ecology_project,
    entity_type: str,
    payload: dict,
    expected_field: str,
) -> None:
    """Stage 1 boundary violations return RFC 9457 422 naming the exact failing field."""
    response = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type=entity_type,
            payload=payload,
        ),
    )

    assert response.status_code == 422
    body = response.json()
    assert body["type"].endswith("/errors/validation-error")
    assert expected_field in _error_fields(body)


async def test_unknown_entity_type_on_multi_entity_project_returns_422(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """An unregistered entity_type returns 422 /errors/invalid-entity-type."""
    response = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="nest",
            payload=_sighting_payload(),
        ),
    )

    assert response.status_code == 422
    body = response.json()
    assert body["type"].endswith("/errors/invalid-entity-type")
    assert "metadata.entity_type" in _error_fields(body)


# ── Stage 2: Per-entity scoring, weights, thresholds & governance ─────────────

async def test_per_entity_scoring_weights_shared_rule_and_thresholds(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """
    Each entity runs its own pipeline, weights, thresholds, and governance tiers,
    while sharing ``PhotoEvidenceRule`` with entity-specific ``target_photos``.
    """
    r_sighting = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_sighting_payload(photo_count=2, duration_seconds=30, self_confidence=0.6),
            trust_level=50,
        ),
    )
    r_track = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_track_payload(photo_count=2, substrate="sand", scale_reference_visible=False),
            trust_level=50,
        ),
    )

    assert r_sighting.status_code == 201
    assert r_track.status_code == 201

    sighting = r_sighting.json()
    track = r_track.json()

    # Different rule sets & weights
    s_rules = {item["rule"]: item for item in sighting["breakdown"]}
    t_rules = {item["rule"]: item for item in track["breakdown"]}
    assert set(s_rules) == {"sighting_detail", "photo_evidence", "trust_level"}
    assert set(t_rules) == {"track_clarity", "photo_evidence", "trust_level"}

    assert s_rules["sighting_detail"]["weight"] == pytest.approx(0.45)
    assert s_rules["photo_evidence"]["weight"] == pytest.approx(0.25)
    assert s_rules["trust_level"]["weight"] == pytest.approx(0.30)

    assert t_rules["track_clarity"]["weight"] == pytest.approx(0.50)
    assert t_rules["photo_evidence"]["weight"] == pytest.approx(0.30)
    assert t_rules["trust_level"]["weight"] == pytest.approx(0.20)

    # Shared PhotoEvidenceRule behaves according to each entity's target_photos (2 vs 3)
    assert s_rules["photo_evidence"]["score"] == pytest.approx(1.0)
    assert t_rules["photo_evidence"]["score"] == pytest.approx(2 / 3, abs=1e-4)

    # Per-entity thresholds
    assert sighting["thresholds"] == {"auto_approve_min": 85, "manual_review_min": 20}
    assert track["thresholds"] == {"auto_approve_min": 90, "manual_review_min": 25}

    # Per-entity governance tiers
    assert {t["review_tier"] for t in sighting["required_validations"]} == {
        "community_review",
        "expert_review",
    }
    assert {t["review_tier"] for t in track["required_validations"]} == {
        "track_expert_review",
    }


# ── Reclassification across entity types ──────────────────────────────────────

async def test_reclassify_sighting_to_track_chains_with_reclassified_webhook(
    unauthenticated_client: AsyncClient,
    db_session: AsyncSession,
    ecology_project,
) -> None:
    """Re-submitting a pending triplet under another entity_type records 'reclassified'."""
    entity_id = str(uuid4())
    measurement_id = str(uuid4())

    r1 = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_sighting_payload(),
            entity_id=entity_id,
            measurement_id=measurement_id,
        ),
    )
    assert r1.status_code == 201
    old = r1.json()
    assert old["status"] == "pending_review"

    r2 = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_track_payload(),
            entity_id=entity_id,
            measurement_id=measurement_id,
        ),
    )
    assert r2.status_code == 201
    new = r2.json()
    assert new["entity_type"] == "track"
    assert new["supersedes"] == old["ledger_entry_id"]
    assert new["supersede_reason"] == "reclassified"

    # Old submission remains immutable in the append-only ledger
    old_result = await unauthenticated_client.get(
        f"/api/v1/results/{old['submission_id']}",
        headers=_ecology_headers(),
    )
    assert old_result.status_code == 200
    assert old_result.json()["entity_type"] == "sighting"
    assert old_result.json()["status"] == "pending_review"

    # Outbox carries submission.reclassified on the new submission
    outbox_rows = (
        await db_session.execute(
            select(WebhookOutbox).where(
                WebhookOutbox.submission_id == UUID(new["submission_id"])
            )
        )
    ).scalars().all()
    assert any(
        row.event_type == "submission.reclassified"
        and row.payload["entity_type"] == "track"
        and row.payload["supersede_reason"] == "reclassified"
        for row in outbox_rows
    )

    # Task queue shows only the active reclassified track (not the superseded sighting)
    r_tasks = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={"project_slug": ECOLOGY_SLUG, "user_trust": 80, "user_role": "expert"},
    )
    assert r_tasks.status_code == 200
    assert [t["submission_id"] for t in r_tasks.json()["tasks"]] == [new["submission_id"]]


# ── Step 3: Task queue filtering by entity_type & per-entity governance ───────

async def test_tasks_available_filters_by_entity_type_and_per_entity_governance(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """
    ``GET /api/v1/tasks/available`` respects both per-entity governance eligibility
    and the optional ``entity_type`` query filter.
    """
    r_sighting = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_sighting_payload(),
        ),
    )
    r_track = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_track_payload(),
        ),
    )
    assert r_sighting.status_code == 201
    assert r_track.status_code == 201
    sighting_id = r_sighting.json()["submission_id"]
    track_id = r_track.json()["submission_id"]

    # Expert (trust=80) unfiltered sees both
    r_expert_all = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={"project_slug": ECOLOGY_SLUG, "user_trust": 80, "user_role": "expert"},
    )
    assert r_expert_all.status_code == 200
    assert r_expert_all.json()["total"] == 2
    assert {t["submission_id"] for t in r_expert_all.json()["tasks"]} == {
        sighting_id,
        track_id,
    }

    # Citizen (trust=40) unfiltered sees ONLY sighting (track is expert-only)
    r_citizen_all = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={"project_slug": ECOLOGY_SLUG, "user_trust": 40, "user_role": "citizen"},
    )
    assert r_citizen_all.status_code == 200
    assert r_citizen_all.json()["total"] == 1
    assert [t["submission_id"] for t in r_citizen_all.json()["tasks"]] == [sighting_id]

    # Expert filtered by entity_type=sighting
    r_expert_sighting = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={
            "project_slug": ECOLOGY_SLUG,
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "sighting",
        },
    )
    assert r_expert_sighting.status_code == 200
    assert r_expert_sighting.json()["total"] == 1
    assert [t["submission_id"] for t in r_expert_sighting.json()["tasks"]] == [sighting_id]

    # Expert filtered by entity_type=track
    r_expert_track = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={
            "project_slug": ECOLOGY_SLUG,
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "track",
        },
    )
    assert r_expert_track.status_code == 200
    assert r_expert_track.json()["total"] == 1
    assert [t["submission_id"] for t in r_expert_track.json()["tasks"]] == [track_id]

    # Citizen filtered by valid entity_type=track gets empty list (200), not 422
    r_citizen_track = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={
            "project_slug": ECOLOGY_SLUG,
            "user_trust": 40,
            "user_role": "citizen",
            "entity_type": "track",
        },
    )
    assert r_citizen_track.status_code == 200
    assert r_citizen_track.json()["total"] == 0
    assert r_citizen_track.json()["tasks"] == []


async def test_tasks_available_unknown_entity_type_returns_422_naming_query_param(
    async_client: AsyncClient,
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """Unknown ``?entity_type`` returns 422 /errors/invalid-entity-type with field='entity_type'."""
    r_eco = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_ecology_headers(),
        params={
            "project_slug": ECOLOGY_SLUG,
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "bogus",
        },
    )
    assert r_eco.status_code == 422
    body_eco = r_eco.json()
    assert body_eco["type"].endswith("/errors/invalid-entity-type")
    assert "entity_type" in _error_fields(body_eco)

    # Same check on single-entity tree-app
    r_tree_bad = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "shrub",
        },
    )
    assert r_tree_bad.status_code == 422
    body_tree = r_tree_bad.json()
    assert body_tree["type"].endswith("/errors/invalid-entity-type")
    assert "entity_type" in _error_fields(body_tree)

    # Valid filter on tree-app succeeds
    r_tree_ok = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "tree",
        },
    )
    assert r_tree_ok.status_code == 200


# ── Per-entity voting governance & project-wide TrustAdvisor ──────────────────

async def test_per_entity_voting_eligibility_and_project_wide_trust_delta(
    unauthenticated_client: AsyncClient,
    ecology_project,
) -> None:
    """
    Citizens can vote on ``sighting`` but are rejected (403) on ``track``;
    expert finalization of ``track`` applies the project-wide TrustAdvisor reward.
    """
    r_sighting = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="sighting",
            payload=_sighting_payload(),
        ),
    )
    r_track = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_ecology_headers(),
        json=_envelope(
            project_slug=ECOLOGY_SLUG,
            entity_type="track",
            payload=_track_payload(),
        ),
    )
    sighting_id = r_sighting.json()["submission_id"]
    track_id = r_track.json()["submission_id"]

    # Citizen (trust=40) is eligible on sighting (min_trust=30, weight=1)
    r_vote_sighting = await unauthenticated_client.post(
        f"/api/v1/submissions/{sighting_id}/votes",
        headers=_ecology_headers(),
        json={
            "user_id": str(uuid4()),
            "vote": "approve",
            "user_trust_level": 40,
            "user_role": "citizen",
        },
    )
    assert r_vote_sighting.status_code == 201
    assert r_vote_sighting.json()["vote_registered"] is True
    assert r_vote_sighting.json()["threshold_met"] is False

    # Same citizen is NOT eligible on track (expert-only, no default_config)
    r_vote_track_denied = await unauthenticated_client.post(
        f"/api/v1/submissions/{track_id}/votes",
        headers=_ecology_headers(),
        json={
            "user_id": str(uuid4()),
            "vote": "approve",
            "user_trust_level": 40,
            "user_role": "citizen",
        },
    )
    assert r_vote_track_denied.status_code == 403
    assert r_vote_track_denied.json()["type"].endswith("/errors/not-eligible")

    # Expert (trust=80, weight=2 >= threshold=2) finalizes track in one vote
    r_vote_track_ok = await unauthenticated_client.post(
        f"/api/v1/submissions/{track_id}/votes",
        headers=_ecology_headers(),
        json={
            "user_id": str(uuid4()),
            "vote": "approve",
            "user_trust_level": 80,
            "user_role": "expert",
        },
    )
    assert r_vote_track_ok.status_code == 201
    assert r_vote_track_ok.json()["threshold_met"] is True
    assert r_vote_track_ok.json()["final_status"] == "approved"

    # Project-wide TrustAdvisor awards reward_per_approval (+2)
    r_result = await unauthenticated_client.get(
        f"/api/v1/results/{track_id}",
        headers=_ecology_headers(),
    )
    assert r_result.status_code == 200
    assert r_result.json()["status"] == "approved"
    assert r_result.json()["trust_delta"] == 2


# ── Multi-project isolation when two projects share the same entity_type ──────

async def test_two_projects_with_same_entity_type_are_strictly_isolated(
    unauthenticated_client: AsyncClient,
    urban_trees_project,
) -> None:
    """
    ``tree-app`` and ``urban-trees`` both define ``entity_type='tree'`` with
    completely different schemas, pipelines, triplets, and task queues.
    """
    shared_entity_id = str(uuid4())
    shared_measurement_id = str(uuid4())

    # 1. Each project validates against its own 'tree' schema and rejects the other's
    r_tree_app_bad = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_tree_headers(),
        json=_envelope(
            project_slug="tree-app",
            entity_type="tree",
            payload={"canopy_width_m": 8.0, "street_name": "Oak Ave"},
        ),
    )
    assert r_tree_app_bad.status_code == 422
    assert "species_id" in _error_fields(r_tree_app_bad.json())

    r_urban_bad = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_urban_headers(),
        json=_envelope(
            project_slug=URBAN_SLUG,
            entity_type="tree",
            payload=_payload().model_dump(mode="json"),
        ),
    )
    assert r_urban_bad.status_code == 422
    assert {"canopy_width_m", "street_name"}.issubset(_error_fields(r_urban_bad.json()))

    # 2. Both accept the same (entity_id, measurement_id) without cross-project supersede
    r_tree_ok = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_tree_headers(),
        json=_envelope(
            project_slug="tree-app",
            entity_type="tree",
            payload=_payload(height=20.0).model_dump(mode="json"),
            entity_id=shared_entity_id,
            measurement_id=shared_measurement_id,
            trust_level=50,
        ),
    )
    r_urban_ok = await unauthenticated_client.post(
        "/api/v1/submissions",
        headers=_urban_headers(),
        json=_envelope(
            project_slug=URBAN_SLUG,
            entity_type="tree",
            payload={"canopy_width_m": 10.0, "street_name": "Oak Ave"},
            entity_id=shared_entity_id,
            measurement_id=shared_measurement_id,
            trust_level=50,
        ),
    )
    assert r_tree_ok.status_code == 201, r_tree_ok.text
    assert r_urban_ok.status_code == 201, r_urban_ok.text

    tree_sub_id = r_tree_ok.json()["submission_id"]
    urban_sub_id = r_urban_ok.json()["submission_id"]

    # Distinct pipelines ran
    assert len(r_tree_ok.json()["breakdown"]) == 5
    assert {b["rule"] for b in r_urban_ok.json()["breakdown"]} == {
        "canopy_factor",
        "trust_level",
    }

    # Neither superseded the other
    assert r_urban_ok.json()["supersedes"] is None
    r_tree_check = await unauthenticated_client.get(
        f"/api/v1/results/{tree_sub_id}",
        headers=_tree_headers(),
    )
    assert r_tree_check.status_code == 200
    assert r_tree_check.json()["status"] == "pending_review"

    # 3. Task queues stay isolated per project even with identical entity_type='tree'
    r_urban_tasks = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        headers=_urban_headers(),
        params={
            "project_slug": URBAN_SLUG,
            "user_trust": 80,
            "user_role": "expert",
            "entity_type": "tree",
        },
    )
    assert r_urban_tasks.status_code == 200
    assert [t["submission_id"] for t in r_urban_tasks.json()["tasks"]] == [urban_sub_id]
