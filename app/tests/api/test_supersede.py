"""
API integration tests for withdraw, override, and auto-supersede lifecycle.

Covered endpoints
-----------------
* PATCH /api/v1/submissions/{id}/withdraw  — user-initiated withdrawal
* PATCH /api/v1/submissions/{id}/override  — admin override (power-vote)
* POST  /api/v1/submissions                — auto-supersede + 409 conflict

References
----------
* API contract: docs/architecture/03_api_contracts.md §3
* Issue:        Refinement Sprint — Immutable Audit-Log & Governance Authority
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from httpx import AsyncClient

from app.tests.conftest import _ctx, _payload


# ── Helpers ───────────────────────────────────────────────────────────────────

def _valid_envelope(
    *,
    project_slug: str = "tree-app",
    entity_id: str | None = None,
    measurement_id: str | None = None,
    submission_id: str | None = None,
    trust_level: int = 50,
) -> dict:
    """Return a valid SubmissionEnvelope dict with configurable identity triplet."""
    ctx = _ctx(trust_level=trust_level)
    return {
        "metadata": {
            "project_slug": project_slug,
            "submission_id": submission_id or str(uuid4()),
            "entity_type": "tree",
            "entity_id": entity_id or str(uuid4()),
            "measurement_id": measurement_id or str(uuid4()),
            "submitted_at": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
        },
        "user_context": {
            "user_id": str(ctx.user_id),
            "username": ctx.username,
            "role": ctx.role,
            "trust_level": ctx.trust_level,
            "account_created_at": ctx.account_created_at.isoformat(),
        },
        "payload": _payload().model_dump(mode="json"),
    }


async def _submit(client: AsyncClient, **kwargs) -> dict:
    """Submit an envelope and return the parsed response body (asserts 201)."""
    response = await client.post("/api/v1/submissions", json=_valid_envelope(**kwargs))
    assert response.status_code == 201, response.text
    return response.json()


# ── PATCH /submissions/{id}/withdraw ─────────────────────────────────────────

async def test_withdraw_pending_returns_200(async_client: AsyncClient) -> None:
    """Withdrawing a pending_review submission returns 200 with status 'voided'."""
    body = await _submit(async_client)
    sid = body["submission_id"]

    # Only pending_review submissions can be withdrawn; skip if auto-approved/rejected
    if body["status"] != "pending_review":
        pytest.skip("Submission was auto-finalized by threshold — cannot test withdraw")

    response = await async_client.patch(f"/api/v1/submissions/{sid}/withdraw")

    assert response.status_code == 200
    assert response.json()["status"] == "voided"


async def test_withdraw_unknown_submission_returns_404(async_client: AsyncClient) -> None:
    """Withdrawing a non-existent submission UUID returns 404."""
    response = await async_client.patch(f"/api/v1/submissions/{uuid4()}/withdraw")

    assert response.status_code == 404


async def test_withdraw_already_voided_returns_409(async_client: AsyncClient) -> None:
    """Withdrawing an already-voided submission returns 409 (AlreadyFinalized)."""
    body = await _submit(async_client)
    sid = body["submission_id"]

    if body["status"] != "pending_review":
        pytest.skip("Submission was auto-finalized — cannot test double-withdraw")

    # First withdrawal succeeds
    r1 = await async_client.patch(f"/api/v1/submissions/{sid}/withdraw")
    assert r1.status_code == 200

    # Second withdrawal must fail
    r2 = await async_client.patch(f"/api/v1/submissions/{sid}/withdraw")
    assert r2.status_code == 409


async def test_withdraw_response_is_rfc9457_on_not_found(async_client: AsyncClient) -> None:
    """404 on withdraw must be RFC 9457 ProblemDetail."""
    response = await async_client.patch(f"/api/v1/submissions/{uuid4()}/withdraw")

    body = response.json()
    assert response.status_code == 404
    assert "type" in body
    assert "title" in body
    assert "status" in body


# ── PATCH /submissions/{id}/override ─────────────────────────────────────────

async def test_override_approve_returns_200_approved(async_client: AsyncClient) -> None:
    """Admin override with vote='approve' forces status to 'approved'."""
    body = await _submit(async_client)
    sid = body["submission_id"]

    if body["status"] != "pending_review":
        pytest.skip("Submission was auto-finalized — cannot test override")

    override_request = {
        "user_id": str(uuid4()),
        "vote": "approve",
        "is_override": True,
        "user_trust_level": 99,
        "user_role": "admin",
    }
    response = await async_client.patch(
        f"/api/v1/submissions/{sid}/override", json=override_request
    )

    assert response.status_code == 200
    assert response.json()["status"] == "approved"


async def test_override_reject_returns_200_rejected(async_client: AsyncClient) -> None:
    """Admin override with vote='reject' forces status to 'rejected'."""
    body = await _submit(async_client)
    sid = body["submission_id"]

    if body["status"] != "pending_review":
        pytest.skip("Submission was auto-finalized — cannot test override")

    override_request = {
        "user_id": str(uuid4()),
        "vote": "reject",
        "is_override": True,
        "user_trust_level": 99,
        "user_role": "admin",
    }
    response = await async_client.patch(
        f"/api/v1/submissions/{sid}/override", json=override_request
    )

    assert response.status_code == 200
    assert response.json()["status"] == "rejected"


async def test_override_unknown_submission_returns_404(async_client: AsyncClient) -> None:
    """Override on a non-existent submission returns 404."""
    override_request = {
        "user_id": str(uuid4()),
        "vote": "approve",
        "is_override": True,
        "user_trust_level": 99,
        "user_role": "admin",
    }
    response = await async_client.patch(
        f"/api/v1/submissions/{uuid4()}/override", json=override_request
    )

    assert response.status_code == 404


async def test_override_already_finalized_succeeds(async_client: AsyncClient) -> None:
    """Admin override on an already-finalized submission must succeed (200).

    Per the Post-Sprint 5 spec: admins can cast override votes regardless of
    the current terminal status.  A second override (e.g. voiding an approved
    submission) must be accepted, not rejected with 409.
    """
    body = await _submit(async_client)
    sid = body["submission_id"]

    if body["status"] != "pending_review":
        pytest.skip("Submission was auto-finalized — cannot test double-override")

    # First override: pending_review → approved
    r1 = await async_client.patch(
        f"/api/v1/submissions/{sid}/override",
        json={
            "user_id": str(uuid4()),
            "vote": "approve",
            "is_override": True,
            "user_trust_level": 99,
            "user_role": "admin",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["status"] == "approved"

    # Second override: approved → voided (admin can always override)
    r2 = await async_client.patch(
        f"/api/v1/submissions/{sid}/override",
        json={
            "user_id": str(uuid4()),
            "vote": "voided",
            "is_override": True,
            "user_trust_level": 99,
            "user_role": "admin",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["status"] == "voided"


# ── Auto-supersede via POST /submissions ─────────────────────────────────────

async def test_auto_supersede_pending_submission(async_client: AsyncClient) -> None:
    """
    Submitting a new envelope for the same (project, entity, measurement)
    triplet auto-supersedes the prior pending_review submission.
    """
    shared_entity_id = str(uuid4())
    shared_measurement_id = str(uuid4())

    first = await _submit(
        async_client,
        entity_id=shared_entity_id,
        measurement_id=shared_measurement_id,
    )
    if first["status"] != "pending_review":
        pytest.skip("First submission was auto-finalized — cannot test auto-supersede")

    first_sid = first["submission_id"]

    # Same triplet — should auto-supersede the first
    second_response = await async_client.post(
        "/api/v1/submissions",
        json=_valid_envelope(
            entity_id=shared_entity_id,
            measurement_id=shared_measurement_id,
        ),
    )
    assert second_response.status_code == 201

    # Sprint 5: old chain is NEVER modified — it stays pending_review.
    # Supersession is tracked by the new chain's backward pointer (supersedes FK).
    get_first = await async_client.get(f"/api/v1/results/{first_sid}")
    assert get_first.status_code == 200
    assert get_first.json()["status"] == "pending_review"

    # New submission carries supersede_reason='edited' confirming the cross-chain link
    second_body = second_response.json()
    assert second_body["supersede_reason"] == "edited"


async def test_auto_supersede_terminal_returns_409(async_client: AsyncClient) -> None:
    """
    Submitting for the same triplet when the prior submission is already in a
    terminal state must return 409 Conflict.
    """
    shared_entity_id = str(uuid4())
    shared_measurement_id = str(uuid4())

    first = await _submit(
        async_client,
        entity_id=shared_entity_id,
        measurement_id=shared_measurement_id,
    )
    first_sid = first["submission_id"]

    if first["status"] != "pending_review":
        pytest.skip("First submission was auto-finalized — cannot test 409 via override")

    # Force terminal state via admin override
    override_request = {
        "user_id": str(uuid4()),
        "vote": "approve",
        "is_override": True,
        "user_trust_level": 99,
        "user_role": "admin",
    }
    r = await async_client.patch(
        f"/api/v1/submissions/{first_sid}/override", json=override_request
    )
    assert r.status_code == 200

    # Now a new submission for the same triplet must return 409
    conflict_response = await async_client.post(
        "/api/v1/submissions",
        json=_valid_envelope(
            entity_id=shared_entity_id,
            measurement_id=shared_measurement_id,
        ),
    )
    assert conflict_response.status_code == 409
    body = conflict_response.json()
    assert "type" in body
    assert body["status"] == 409


async def test_invalid_entity_type_returns_422_with_field(async_client: AsyncClient) -> None:
    """Unknown entity_type must return 422 with the failing field in RFC 9457 errors."""
    envelope = _valid_envelope()
    envelope["metadata"]["entity_type"] = "unknown_entity"

    response = await async_client.post("/api/v1/submissions", json=envelope)

    assert response.status_code == 422
    body = response.json()
    assert "errors" in body
    assert any("entity_type" in e["field"] for e in body["errors"])


async def test_old_supersede_route_returns_404(async_client: AsyncClient) -> None:
    """The old PATCH /supersede route must no longer exist (404)."""
    response = await async_client.patch(
        f"/api/v1/submissions/{uuid4()}/supersede",
        json={"status": "superseded", "superseded_by": str(uuid4())},
    )
    assert response.status_code == 404


# ── Chained edits (A → B → C) & entity_type reclassification ──────────────────

async def test_chained_auto_supersede_three_versions_succeeds(
    async_client: AsyncClient,
) -> None:
    """Editing the same triplet twice (A → B → C) must chain cleanly without 500."""
    shared_entity_id = str(uuid4())
    shared_measurement_id = str(uuid4())

    first = await _submit(
        async_client,
        entity_id=shared_entity_id,
        measurement_id=shared_measurement_id,
    )
    assert first["status"] == "pending_review"

    second = await _submit(
        async_client,
        entity_id=shared_entity_id,
        measurement_id=shared_measurement_id,
    )
    assert second["supersedes"] == first["ledger_entry_id"]
    assert second["supersede_reason"] == "edited"

    third = await _submit(
        async_client,
        entity_id=shared_entity_id,
        measurement_id=shared_measurement_id,
    )
    assert third["supersedes"] == second["ledger_entry_id"]
    assert third["supersede_reason"] == "edited"


async def test_reclassify_pending_submission_sets_reclassified_reason_and_webhook(
    unauthenticated_client: AsyncClient,
    db_session,
) -> None:
    """
    Submitting a new envelope for the same triplet with a different entity_type
    supersedes the pending chain with reason='reclassified' and enqueues
    event_type='submission.reclassified'.
    """
    from pydantic import BaseModel, ConfigDict, Field
    from sqlalchemy import select

    from app.governance.base import GovernancePolicy, GovernanceTier
    from app.models.webhook_outbox import WebhookOutbox
    from app.registry.manager import EntityConfig, ProjectRegistryEntry, registry
    from app.schemas.envelope import UserContext
    from app.schemas.results import RoleConfig, ThresholdConfig
    from app.scoring.base import RuleResult, ScoringRule
    from app.scoring.common.trust_advisor import TrustAdvisor, TrustAdvisorConfig
    from app.scoring.common.trust_level import TrustLevelRule
    from app.scoring.pipeline import ScoringPipeline
    from app.services import project_service

    class _BasePayload(BaseModel):
        model_config = ConfigDict(frozen=True)
        note: str | None = None

    class _TypeAPayload(_BasePayload):
        height: float = Field(gt=0)

    class _TypeBPayload(_BasePayload):
        spread: float = Field(gt=0)

    class _TypeARule(ScoringRule[_TypeAPayload]):
        def __init__(self, weight: float) -> None:
            self._weight = weight

        @property
        def name(self) -> str:
            return "type_a_height"

        @property
        def weight(self) -> float:
            return self._weight

        @property
        def payload_type(self) -> type[_TypeAPayload]:
            return _TypeAPayload

        def _evaluate(self, payload: _TypeAPayload, context: UserContext) -> RuleResult:
            return RuleResult(rule_name=self.name, score=min(payload.height / 100.0, 1.0))

    class _TypeBRule(ScoringRule[_TypeBPayload]):
        def __init__(self, weight: float) -> None:
            self._weight = weight

        @property
        def name(self) -> str:
            return "type_b_spread"

        @property
        def weight(self) -> float:
            return self._weight

        @property
        def payload_type(self) -> type[_TypeBPayload]:
            return _TypeBPayload

        def _evaluate(self, payload: _TypeBPayload, context: UserContext) -> RuleResult:
            return RuleResult(rule_name=self.name, score=min(payload.spread / 10.0, 1.0))

    gov = GovernancePolicy(
        tiers=[
            GovernanceTier(
                confidence_threshold=0.0,
                review_tier="review",
                vote_threshold=1,
                role_configs={"expert": RoleConfig(weight=1, min_trust=0)},
                default_config=RoleConfig(weight=1, min_trust=0),
            )
        ]
    )
    thresholds = ThresholdConfig(auto_approve_min=95, manual_review_min=10)
    advisor = TrustAdvisor(
        TrustAdvisorConfig(
            reward_per_approval=2,
            penalty_per_rejection=3,
            streak_bonus=1,
            streak_threshold=3,
            max_trust=100,
        )
    )
    entry = ProjectRegistryEntry(
        entities={
            "type_a": EntityConfig(
                payload_schema=_TypeAPayload,
                pipeline=ScoringPipeline(
                    [
                        _TypeARule(weight=0.5),
                        TrustLevelRule(weight=0.5, trust_level_mid=50, trust_level_max=100),
                    ]
                ),
                thresholds=thresholds,
                governance_policy=gov,
            ),
            "type_b": EntityConfig(
                payload_schema=_TypeBPayload,
                pipeline=ScoringPipeline(
                    [
                        _TypeBRule(weight=0.5),
                        TrustLevelRule(weight=0.5, trust_level_mid=50, trust_level_max=100),
                    ]
                ),
                thresholds=thresholds,
                governance_policy=gov,
            ),
        },
        trust_advisor=advisor,
    )

    slug = "reclassify-test-app"
    registry.register(slug, entry, allow_overwrite=True)
    try:
        _, api_key = await project_service.create_project(
            slug,
            webhook_url="https://client.example.test/webhooks/winnow",
            db=db_session,
        )
        headers = {"X-API-Key": api_key}
        shared_entity_id = str(uuid4())
        shared_measurement_id = str(uuid4())
        ctx = _ctx(trust_level=50)

        def _env(entity_type: str, payload: dict) -> dict:
            return {
                "metadata": {
                    "project_slug": slug,
                    "submission_id": str(uuid4()),
                    "entity_type": entity_type,
                    "entity_id": shared_entity_id,
                    "measurement_id": shared_measurement_id,
                    "submitted_at": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
                },
                "user_context": {
                    "user_id": str(ctx.user_id),
                    "username": ctx.username,
                    "role": ctx.role,
                    "trust_level": ctx.trust_level,
                    "account_created_at": ctx.account_created_at.isoformat(),
                },
                "payload": payload,
            }

        # 1. Initial submission as type_a
        r1 = await unauthenticated_client.post(
            "/api/v1/submissions",
            json=_env("type_a", {"height": 50.0}),
            headers=headers,
        )
        assert r1.status_code == 201, r1.text
        first = r1.json()
        assert first["entity_type"] == "type_a"
        assert first["status"] == "pending_review"
        assert {b["rule"] for b in first["breakdown"]} == {"type_a_height", "trust_level"}

        # 2. Reclassify same triplet to type_b with type_b's schema & rules
        r2 = await unauthenticated_client.post(
            "/api/v1/submissions",
            json=_env("type_b", {"spread": 6.0}),
            headers=headers,
        )
        assert r2.status_code == 201, r2.text
        second = r2.json()
        assert second["entity_type"] == "type_b"
        assert second["supersedes"] == first["ledger_entry_id"]
        assert second["supersede_reason"] == "reclassified"
        assert {b["rule"] for b in second["breakdown"]} == {"type_b_spread", "trust_level"}

        # Old submission remains immutable
        get_first = await unauthenticated_client.get(
            f"/api/v1/results/{first['submission_id']}", headers=headers
        )
        assert get_first.status_code == 200
        assert get_first.json()["entity_type"] == "type_a"
        assert get_first.json()["status"] == "pending_review"

        # Outbox carries submission.reclassified event
        outbox_rows = (
            await db_session.execute(
                select(WebhookOutbox).where(
                    WebhookOutbox.event_type == "submission.reclassified"
                )
            )
        ).scalars().all()
        assert len(outbox_rows) == 1
        assert outbox_rows[0].payload["entity_type"] == "type_b"
        assert outbox_rows[0].payload["supersede_reason"] == "reclassified"

        # 3. Subsequent same-type edit on type_b uses reason='edited'
        r3 = await unauthenticated_client.post(
            "/api/v1/submissions",
            json=_env("type_b", {"spread": 7.0}),
            headers=headers,
        )
        assert r3.status_code == 201, r3.text
        third = r3.json()
        assert third["supersedes"] == second["ledger_entry_id"]
        assert third["supersede_reason"] == "edited"

        # 4. Finalize third via vote -> subsequent reclassification attempt returns 409
        vote_r = await unauthenticated_client.post(
            f"/api/v1/submissions/{third['submission_id']}/votes",
            json={
                "user_id": str(uuid4()),
                "vote": "approve",
                "user_trust_level": 80,
                "user_role": "expert",
            },
            headers=headers,
        )
        assert vote_r.status_code == 201
        assert vote_r.json()["final_status"] == "approved"

        r4 = await unauthenticated_client.post(
            "/api/v1/submissions",
            json=_env("type_a", {"height": 40.0}),
            headers=headers,
        )
        assert r4.status_code == 409
    finally:
        registry.unregister(slug)

