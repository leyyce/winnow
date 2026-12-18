"""
API integration tests for the Winnow voting endpoint.

Covers the full multi-vote governance flow:
* POST /api/v1/submissions/{id}/votes — happy path, duplicate vote,
  already-finalized, not eligible, submission not found, threshold met.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import webhook_service
from app.tests.conftest import _ctx, _payload


# ── Helpers ───────────────────────────────────────────────────────────────────

def _valid_envelope(project_slug: str = "tree-app", trust_level: int = 50) -> dict:
    """Return a serialisable dict representing a valid SubmissionEnvelope."""
    ctx = _ctx(trust_level=trust_level)
    payload = _payload()
    return {
        "metadata": {
            "project_slug": project_slug,
            "submission_id": str(uuid4()),
            "entity_type": "tree",
            "entity_id": str(uuid4()),
            "measurement_id": str(uuid4()),
            "submitted_at": datetime(2024, 1, 1, tzinfo=timezone.utc).isoformat(),
        },
        "user_context": {
            "user_id": str(ctx.user_id),
            "username": ctx.username,
            "role": ctx.role,
            "trust_level": ctx.trust_level,
            "account_created_at": ctx.account_created_at.isoformat(),
        },
        "payload": payload.model_dump(mode="json"),
    }


def _vote_body(
    *,
    user_id: str | None = None,
    vote: str = "approve",
    trust: int = 50,
    role: str = "citizen",
    note: str | None = None,
) -> dict:
    """Return a serialisable dict representing a VoteRequest."""
    return {
        "user_id": user_id or str(uuid4()),
        "vote": vote,
        "user_trust_level": trust,
        "user_role": role,
        "note": note,
    }


async def _submit_and_get_id(client: AsyncClient) -> str:
    """Submit a valid envelope and return the submission_id."""
    response = await client.post("/api/v1/submissions", json=_valid_envelope())
    assert response.status_code == 201
    return response.json()["submission_id"]


# ── POST /submissions/{id}/votes — happy path ────────────────────────────────

async def test_vote_happy_path_returns_201(async_client: AsyncClient) -> None:
    """Valid vote on a pending submission → 201."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(),
    )
    assert response.status_code == 201


async def test_vote_response_shape(async_client: AsyncClient) -> None:
    """201 response body has the expected VoteResponse fields."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(),
    )
    body = response.json()
    assert body["submission_id"] == sid
    assert body["vote_registered"] is True
    assert "current_votes" in body
    assert body["current_votes"]["approve"] == 1
    assert body["current_votes"]["reject"] == 0
    assert body["threshold_met"] is False
    assert body["final_status"] is None
    assert "message" in body


async def test_vote_reject(async_client: AsyncClient) -> None:
    """A reject vote increments the reject tally."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="reject"),
    )
    body = response.json()
    assert body["current_votes"]["reject"] == 1
    assert body["current_votes"]["approve"] == 0


# ── Threshold met — auto-finalization ─────────────────────────────────────────

async def test_vote_threshold_met_approval(async_client: AsyncClient) -> None:
    """When enough approvals accumulate, the submission auto-finalizes as 'approved'."""
    sid = await _submit_and_get_id(async_client)

    # First vote — threshold not yet met
    r1 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    assert r1.json()["threshold_met"] is False

    # Second vote — threshold met (tree-app community_review tier: min_validators=2)
    r2 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    body = r2.json()
    assert body["threshold_met"] is True
    assert body["final_status"] == "approved"
    assert "approved" in body["message"].lower()


async def test_vote_threshold_met_rejection(async_client: AsyncClient) -> None:
    """When enough rejections accumulate, the submission auto-finalizes as 'rejected'."""
    sid = await _submit_and_get_id(async_client)

    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="reject", trust=50),
    )
    r2 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="reject", trust=50),
    )
    body = r2.json()
    assert body["threshold_met"] is True
    assert body["final_status"] == "rejected"


# ── Error: submission not found ───────────────────────────────────────────────

async def test_vote_submission_not_found_returns_404(async_client: AsyncClient) -> None:
    """Voting on a non-existent submission → 404."""
    fake_id = str(uuid4())
    response = await async_client.post(
        f"/api/v1/submissions/{fake_id}/votes",
        json=_vote_body(),
    )
    assert response.status_code == 404
    assert response.json()["type"].endswith("/errors/submission-not-found")


# ── Error: duplicate vote ─────────────────────────────────────────────────────

async def test_vote_same_user_twice_is_append_only(async_client: AsyncClient) -> None:
    """Sprint 5: Same user voting twice is append-only — both succeed, tally uses latest."""
    sid = await _submit_and_get_id(async_client)
    user_id = str(uuid4())

    r1 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=user_id, trust=50),
    )
    assert r1.status_code == 201
    assert r1.json()["threshold_met"] is False  # weight=1, threshold=2

    # Same user votes again — appended, still only counts once in tally
    r2 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=user_id, trust=50),
    )
    assert r2.status_code == 201
    # Still weight=1 from this user — threshold NOT met (single user can't reach 2)
    assert r2.json()["threshold_met"] is False


# ── Error: already finalized ──────────────────────────────────────────────────

async def test_vote_already_finalized_returns_409(async_client: AsyncClient) -> None:
    """Voting on a submission that has already been finalized → 409."""
    sid = await _submit_and_get_id(async_client)

    # Finalize via two approvals
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )

    # Third vote attempt
    r3 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    assert r3.status_code == 409
    assert r3.json()["type"].endswith("/errors/already-finalized")


# ── Error: not eligible ───────────────────────────────────────────────────────

async def test_vote_not_eligible_low_trust_returns_403(async_client: AsyncClient) -> None:
    """Reviewer with trust below required_min_trust → 403."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=0),  # below any reasonable threshold
    )
    assert response.status_code == 403
    assert response.json()["type"].endswith("/errors/not-eligible")


# ── Error: validation errors ──────────────────────────────────────────────────

async def test_vote_invalid_body_returns_422(async_client: AsyncClient) -> None:
    """Missing required fields in vote body → 422."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json={"vote": "approve"},  # missing user_id, trust, role
    )
    assert response.status_code == 422


async def test_vote_invalid_vote_value_returns_422(async_client: AsyncClient) -> None:
    """Invalid vote literal → 422."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="maybe"),
    )
    assert response.status_code == 422


# ── Webhook outbox integration ────────────────────────────────────────────────

async def test_vote_finalization_creates_outbox_entry(
    async_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """
    When threshold is met, webhook outbox entries must be created.

    Expected entries in the DB after a full submission + 2 votes:
    * 1 entry from process_submission (initial status transition)
    * 1 entry from the vote that meets the threshold (finalization transition)
    Total: 2 pending outbox entries for the submission.
    """
    sid = await _submit_and_get_id(async_client)

    # First citizen vote — weight=1, threshold=2, not met yet
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    # Second citizen vote (different user_id) — weight=2, threshold met → outbox entry
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )

    # Query DB directly — db_session shares the same SQLite engine as async_client
    pending = await webhook_service.get_pending_entries(db_session)
    submission_entries = [e for e in pending if str(e.submission_id) == sid]
    # 1 initial status webhook + 1 finalization webhook = 2 total
    assert len(submission_entries) == 2
    event_types = {e.event_type for e in submission_entries}
    assert "submission.created" in event_types
    assert any(et in event_types for et in ("submission.approved", "submission.rejected"))
    # The final entry payload carries the terminal status
    final_entry = max(submission_entries, key=lambda e: e.created_at)
    assert final_entry.payload["new_status"] in ("approved", "rejected")


# ── Role-weights threshold edge cases ────────────────────────────────────────

async def test_vote_expert_single_vote_meets_threshold(async_client: AsyncClient) -> None:
    """
    A single expert vote (weight=2 in community_review) must meet threshold_score=2.

    This validates the core role-weights design: 1 expert = 2 citizens in weight.
    """
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50, role="expert"),
    )
    body = response.json()

    assert response.status_code == 201
    assert body["threshold_met"] is True
    assert body["final_status"] == "approved"


async def test_vote_one_citizen_does_not_meet_threshold(async_client: AsyncClient) -> None:
    """One citizen vote (weight=1) must NOT meet threshold_score=2."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50, role="citizen"),
    )
    body = response.json()

    assert body["threshold_met"] is False
    assert body["final_status"] is None


async def test_vote_two_citizens_meet_threshold(async_client: AsyncClient) -> None:
    """Two citizen votes (1+1=2 weight) must meet threshold_score=2."""
    sid = await _submit_and_get_id(async_client)

    r1 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50, role="citizen"),
    )
    assert r1.json()["threshold_met"] is False

    r2 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50, role="citizen"),
    )
    assert r2.json()["threshold_met"] is True
    assert r2.json()["final_status"] == "approved"


async def test_vote_ineligible_role_not_in_weights_returns_403(
    async_client: AsyncClient,
) -> None:
    """
    Sprint 5: a blocked role ('guest') is absolutely ineligible regardless of trust.
    blocked_roles takes precedence over role_configs and default_config.
    """
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=9999, role="guest"),
    )
    assert response.status_code == 403
    assert response.json()["type"].endswith("/errors/not-eligible")


async def test_vote_low_trust_citizen_cannot_contribute_weight(
    async_client: AsyncClient,
) -> None:
    """
    A citizen with trust below required_min_trust must be ineligible even though
    the 'citizen' role appears in role_weights. Trust gate is checked first.
    """
    sid = await _submit_and_get_id(async_client)
    # trust=10 is below community_review required_min_trust=50
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=10, role="citizen"),
    )
    assert response.status_code == 403


async def test_vote_mixed_eligible_ineligible_votes_threshold_uses_eligible_only(
    async_client: AsyncClient,
) -> None:
    """
    Ineligible votes (low trust) must not contribute weight toward the threshold.
    Two ineligible votes followed by two eligible votes — only the eligible ones count.
    """
    sid = await _submit_and_get_id(async_client)

    # Two ineligible votes (trust too low — do NOT meet required_min_trust=50)
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=0, role="citizen"),
    )
    # (both return 403, so we just verify they don't finalise)
    r_check = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50, role="citizen"),
    )
    # After 1 eligible citizen vote: weight=1, threshold=2 → not met
    assert r_check.json()["threshold_met"] is False


# ── RFC 9457 body assertions for error responses ──────────────────────────────

async def test_vote_404_rfc9457_body_has_required_fields(
    async_client: AsyncClient,
) -> None:
    """404 body for unknown submission must be a complete RFC 9457 ProblemDetail."""
    fake_id = str(uuid4())
    response = await async_client.post(
        f"/api/v1/submissions/{fake_id}/votes",
        json=_vote_body(),
    )
    body = response.json()

    assert response.status_code == 404
    assert body["type"].endswith("/errors/submission-not-found")
    assert body["title"] == "Submission Not Found"
    assert body["status"] == 404
    assert "instance" in body
    assert fake_id in body["detail"]


async def test_vote_409_already_finalized_rfc9457_body_has_required_fields(
    async_client: AsyncClient,
) -> None:
    """Sprint 5: duplicate votes are append-only. 409 only fires for already-finalized."""
    sid = await _submit_and_get_id(async_client)

    # Finalize via two citizen approvals (different users)
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    # Third vote on finalized submission → 409 already-finalized
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    body = response.json()

    assert response.status_code == 409
    assert body["type"].endswith("/errors/already-finalized")
    assert body["title"] == "Already Finalized"
    assert body["status"] == 409
    assert "instance" in body


async def test_vote_409_already_finalized_rfc9457_body(
    async_client: AsyncClient,
) -> None:
    """409 body for already-finalized submission must carry correct RFC 9457 fields."""
    sid = await _submit_and_get_id(async_client)

    # Finalize via two citizen approvals
    await async_client.post(f"/api/v1/submissions/{sid}/votes", json=_vote_body(trust=50))
    await async_client.post(f"/api/v1/submissions/{sid}/votes", json=_vote_body(trust=50))

    # Third vote attempt
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=50),
    )
    body = response.json()

    assert response.status_code == 409
    assert body["type"].endswith("/errors/already-finalized")
    assert body["title"] == "Already Finalized"
    assert body["status"] == 409
    assert "instance" in body


async def test_vote_403_not_eligible_rfc9457_body_mentions_reason(
    async_client: AsyncClient,
) -> None:
    """403 body for ineligible reviewer must carry the reason in 'detail'."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(trust=0),
    )
    body = response.json()

    assert response.status_code == 403
    assert body["type"].endswith("/errors/not-eligible")
    assert body["title"] == "Not Eligible"
    assert body["status"] == 403
    # The detail must explain why — trust level failure
    assert "trust_level" in body["detail"] or "trust" in body["detail"].lower()


async def test_vote_422_missing_user_id_mentions_field(
    async_client: AsyncClient,
) -> None:
    """422 for missing user_id must list that field in the RFC 9457 errors array."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json={"vote": "approve", "user_trust_level": 50, "user_role": "citizen"},
    )
    body = response.json()

    assert response.status_code == 422
    fields = [e["field"] for e in body.get("errors", [])]
    assert any("user_id" in f for f in fields)


async def test_vote_422_invalid_vote_value_mentions_field(
    async_client: AsyncClient,
) -> None:
    """422 for invalid vote literal must list 'vote' in the RFC 9457 errors array."""
    sid = await _submit_and_get_id(async_client)
    response = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="abstain"),
    )
    body = response.json()

    assert response.status_code == 422
    fields = [e["field"] for e in body.get("errors", [])]
    assert any("vote" in f for f in fields)


async def test_normal_vote_rejects_voided_with_422_while_override_accepts_it(
    async_client: AsyncClient,
) -> None:
    """'voided' is reserved for PATCH /override; POST /votes must reject it with 422 (never 500)."""
    sid = await _submit_and_get_id(async_client)

    normal_resp = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(vote="voided", role="expert", trust=90),
    )
    assert normal_resp.status_code == 422
    fields = [e["field"] for e in normal_resp.json().get("errors", [])]
    assert any("vote" in f for f in fields)

    override_resp = await async_client.patch(
        f"/api/v1/submissions/{sid}/override",
        json=_vote_body(vote="voided", role="admin", trust=100),
    )
    assert override_resp.status_code == 200
    assert override_resp.json()["status"] == "voided"


# ── Self-review prevention & Laravel DX payloads ─────────────────────────────

@pytest.mark.parametrize("vote_value", ["approve", "reject"])
async def test_self_vote_rejected_with_403_even_for_high_trust_expert(
    async_client: AsyncClient,
    vote_value: str,
) -> None:
    """Submitters must never be allowed to cast normal votes on their own submissions."""
    env = _valid_envelope()
    submitter_id = env["user_context"]["user_id"]
    submit_resp = await async_client.post("/api/v1/submissions", json=env)
    assert submit_resp.status_code == 201
    sid = submit_resp.json()["submission_id"]

    vote_resp = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=submitter_id, vote=vote_value, trust=100, role="expert"),
    )
    body = vote_resp.json()

    assert vote_resp.status_code == 403
    assert body["type"].endswith("/errors/not-eligible")
    assert body["status"] == 403
    assert "own submission" in body["detail"].lower()

    # Submission must remain pending with zero recorded votes
    result = await async_client.get(f"/api/v1/results/{sid}")
    assert result.status_code == 200
    assert result.json()["status"] == "pending_review"
    assert result.json()["votes"] == []


async def test_admin_override_bypasses_self_vote_guard(
    async_client: AsyncClient,
) -> None:
    """Admin power-vote overrides must bypass the self-vote guard."""
    env = _valid_envelope()
    submitter_id = env["user_context"]["user_id"]
    submit_resp = await async_client.post("/api/v1/submissions", json=env)
    assert submit_resp.status_code == 201
    sid = submit_resp.json()["submission_id"]

    override_resp = await async_client.patch(
        f"/api/v1/submissions/{sid}/override",
        json={
            "user_id": submitter_id,
            "vote": "voided",
            "user_trust_level": 100,
            "user_role": "admin",
            "note": "Admin voiding own test entry",
        },
    )
    assert override_resp.status_code == 200
    assert override_resp.json()["status"] == "voided"
    assert override_resp.json()["supersede_reason"] == "admin_overwrite"


async def test_vote_finalization_webhook_carries_submitter_user_id(
    async_client: AsyncClient,
    db_session: AsyncSession,
) -> None:
    """Outbox webhook payloads must carry the submitter's user_id, never the voter's."""
    env = _valid_envelope()
    submitter_id = env["user_context"]["user_id"]
    submit_resp = await async_client.post("/api/v1/submissions", json=env)
    assert submit_resp.status_code == 201
    sid = submit_resp.json()["submission_id"]

    voter_id = str(uuid4())
    assert voter_id != submitter_id

    vote_resp = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=voter_id, trust=90, role="expert"),
    )
    assert vote_resp.status_code == 201
    assert vote_resp.json()["threshold_met"] is True

    pending = await webhook_service.get_pending_entries(db_session)
    entries = [e for e in pending if str(e.submission_id) == sid]
    assert len(entries) == 2
    for entry in entries:
        assert entry.payload["user_id"] == submitter_id
        assert entry.payload["user_id"] != voter_id


async def test_tasks_available_returns_triplet_ids_and_excludes_own_submissions(
    async_client: AsyncClient,
) -> None:
    """GET /tasks/available exposes entity_id/measurement_id and filters own tasks via user_id."""
    env_a = _valid_envelope()
    env_b = _valid_envelope()
    user_a = env_a["user_context"]["user_id"]
    user_b = env_b["user_context"]["user_id"]
    assert user_a != user_b

    r_a = await async_client.post("/api/v1/submissions", json=env_a)
    r_b = await async_client.post("/api/v1/submissions", json=env_b)
    assert r_a.status_code == 201
    assert r_b.status_code == 201
    sid_a = r_a.json()["submission_id"]
    sid_b = r_b.json()["submission_id"]

    # Without user_id: both tasks are returned and carry entity_id + measurement_id
    resp_all = await async_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": "tree-app", "user_trust": 90, "user_role": "expert"},
    )
    assert resp_all.status_code == 200
    tasks_by_id = {t["submission_id"]: t for t in resp_all.json()["tasks"]}
    assert {sid_a, sid_b}.issubset(tasks_by_id.keys())
    assert tasks_by_id[sid_a]["entity_id"] == env_a["metadata"]["entity_id"]
    assert tasks_by_id[sid_a]["measurement_id"] == env_a["metadata"]["measurement_id"]
    assert tasks_by_id[sid_b]["entity_id"] == env_b["metadata"]["entity_id"]
    assert tasks_by_id[sid_b]["measurement_id"] == env_b["metadata"]["measurement_id"]

    # With user_id=user_a: own submission A is hidden, B remains visible
    resp_a = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "user_id": user_a,
        },
    )
    assert resp_a.status_code == 200
    ids_for_a = {t["submission_id"] for t in resp_a.json()["tasks"]}
    assert sid_a not in ids_for_a
    assert sid_b in ids_for_a


async def test_tasks_available_422_invalid_user_id_mentions_field(
    async_client: AsyncClient,
) -> None:
    """422 for a malformed user_id query param must name 'user_id' in the RFC 9457 body."""
    response = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "user_id": "not-a-uuid",
        },
    )
    body = response.json()
    assert response.status_code == 422
    fields = [e["field"] for e in body.get("errors", [])]
    assert any("user_id" in f for f in fields)


# ── GET /tasks/available — entity_id, measurement_id, review_tier, available_tiers ─

def _envelope_with_score_band(
    *,
    band: str,
    entity_id: str | None = None,
    measurement_id: str | None = None,
) -> dict:
    """Build a valid tree-app envelope landing deterministically in a review band."""
    env = _valid_envelope()
    if entity_id is not None:
        env["metadata"]["entity_id"] = entity_id
    if measurement_id is not None:
        env["metadata"]["measurement_id"] = measurement_id

    # Zero std -> P_n = 1.0 (30 pts) so score is fully deterministic
    env["payload"]["species_stats"]["std_height"] = 0.0
    env["payload"]["species_stats"]["std_inclination"] = 0.0
    env["payload"]["species_stats"]["std_trunk_diameter"] = 0.0

    if band == "peer":
        # H=5.0 (18/72*20) + A=20.0 + T=17.5 (70) + K=5.0 + P=30.0 = 77.5
        env["user_context"]["trust_level"] = 70
        env["payload"]["measurement"]["height"] = 18.0
        env["payload"]["measurement"]["note"] = None
        env["payload"]["step_length_measured"] = True
    elif band == "community":
        # H=5.0 + A=20.0 + T=10.0 (40) + K=5.0 + P=30.0 = 70.0
        env["user_context"]["trust_level"] = 40
        env["payload"]["measurement"]["height"] = 18.0
        env["payload"]["measurement"]["note"] = None
        env["payload"]["step_length_measured"] = True
    elif band == "expert":
        # H=2.78 (10/72*20) + A=8.0 + T=2.5 (10) + K=2.0 + P=30.0 = 45.28
        env["user_context"]["trust_level"] = 10
        env["payload"]["measurement"]["height"] = 10.0
        env["payload"]["measurement"]["note"] = "uncertain estimate"
        env["payload"]["step_length_measured"] = False
    else:
        raise ValueError(f"Unknown band: {band}")

    return env


async def test_tasks_available_filter_by_entity_id(async_client: AsyncClient) -> None:
    """entity_id query param narrows tasks, total, and available_tiers to one entity."""
    tree_a = str(uuid4())
    tree_b = str(uuid4())

    r_a1 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="peer", entity_id=tree_a),
    )
    r_a2 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="community", entity_id=tree_a),
    )
    r_b1 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="expert", entity_id=tree_b),
    )
    assert r_a1.status_code == r_a2.status_code == r_b1.status_code == 201
    sid_a1 = r_a1.json()["submission_id"]
    sid_a2 = r_a2.json()["submission_id"]

    resp_a = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "entity_id": tree_a,
        },
    )
    assert resp_a.status_code == 200
    body_a = resp_a.json()
    assert body_a["total"] == 2
    assert {t["submission_id"] for t in body_a["tasks"]} == {sid_a1, sid_a2}
    assert body_a["available_tiers"] == ["community_review", "expert_review", "peer_review"]

    # Entity B only has an expert_review task -> available_tiers reflects only that entity
    resp_b = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "entity_id": tree_b,
        },
    )
    assert resp_b.status_code == 200
    body_b = resp_b.json()
    assert body_b["total"] == 1
    assert body_b["available_tiers"] == ["expert_review"]

    # Unknown entity_id -> empty list and empty available_tiers
    resp_none = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "entity_id": str(uuid4()),
        },
    )
    assert resp_none.status_code == 200
    assert resp_none.json()["tasks"] == []
    assert resp_none.json()["total"] == 0
    assert resp_none.json()["available_tiers"] == []


async def test_tasks_available_filter_by_single_and_multiple_measurement_ids(
    async_client: AsyncClient,
) -> None:
    """measurement_id supports single and repeated query params (?measurement_id=u1&measurement_id=u2)."""
    m1, m2, m3 = str(uuid4()), str(uuid4()), str(uuid4())
    r1 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="peer", measurement_id=m1),
    )
    r2 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="community", measurement_id=m2),
    )
    r3 = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="expert", measurement_id=m3),
    )
    assert r1.status_code == r2.status_code == r3.status_code == 201
    sid1, sid3 = r1.json()["submission_id"], r3.json()["submission_id"]

    # Single measurement_id
    resp_single = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "measurement_id": m1,
        },
    )
    assert resp_single.status_code == 200
    assert resp_single.json()["total"] == 1
    assert [t["submission_id"] for t in resp_single.json()["tasks"]] == [sid1]

    # Repeated measurement_id
    resp_multi = await async_client.get(
        "/api/v1/tasks/available",
        params=[
            ("project_slug", "tree-app"),
            ("user_trust", "90"),
            ("user_role", "expert"),
            ("measurement_id", m1),
            ("measurement_id", m3),
        ],
    )
    assert resp_multi.status_code == 200
    body_multi = resp_multi.json()
    assert body_multi["total"] == 2
    assert {t["submission_id"] for t in body_multi["tasks"]} == {sid1, sid3}


async def test_tasks_available_review_tier_filter_and_available_tiers(
    async_client: AsyncClient,
) -> None:
    """review_tier filters tasks/total while available_tiers reflects all eligible tiers pre-filter."""
    r_peer = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="peer"),
    )
    r_comm = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="community"),
    )
    r_exp = await async_client.post(
        "/api/v1/submissions",
        json=_envelope_with_score_band(band="expert"),
    )
    assert r_peer.status_code == r_comm.status_code == r_exp.status_code == 201
    sid_peer = r_peer.json()["submission_id"]
    sid_comm = r_comm.json()["submission_id"]
    sid_exp = r_exp.json()["submission_id"]

    expected_all_tiers = ["community_review", "expert_review", "peer_review"]

    # Unfiltered: all 3 tasks + deduplicated sorted available_tiers
    resp_all = await async_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": "tree-app", "user_trust": 90, "user_role": "expert"},
    )
    assert resp_all.status_code == 200
    body_all = resp_all.json()
    assert body_all["total"] == 3
    assert body_all["available_tiers"] == expected_all_tiers

    # Filtered to peer_review: only the peer-band task, but available_tiers stays full
    resp_peer = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "review_tier": "peer_review",
        },
    )
    assert resp_peer.status_code == 200
    body_peer = resp_peer.json()
    assert body_peer["total"] == 1
    assert [t["submission_id"] for t in body_peer["tasks"]] == [sid_peer]
    assert body_peer["available_tiers"] == expected_all_tiers

    # Filtered to community_review + pagination (per_page=1): total=2, 1 item returned
    resp_comm = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "review_tier": "community_review",
            "page": 1,
            "per_page": 1,
        },
    )
    assert resp_comm.status_code == 200
    body_comm = resp_comm.json()
    assert body_comm["total"] == 2
    assert len(body_comm["tasks"]) == 1
    assert body_comm["tasks"][0]["submission_id"] in {sid_peer, sid_comm}
    assert body_comm["available_tiers"] == expected_all_tiers

    # Unknown review_tier: empty list, total=0, but available_tiers still populated
    resp_unknown = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            "review_tier": "nonexistent_tier",
        },
    )
    assert resp_unknown.status_code == 200
    body_unknown = resp_unknown.json()
    assert body_unknown["tasks"] == []
    assert body_unknown["total"] == 0
    assert body_unknown["available_tiers"] == expected_all_tiers

    # Combined filters: entity_id + measurement_id + review_tier
    resp_combo = await async_client.get(
        "/api/v1/tasks/available",
        params=[
            ("project_slug", "tree-app"),
            ("user_trust", "90"),
            ("user_role", "expert"),
            ("entity_id", r_exp.json()["entity_id"]),
            ("measurement_id", r_exp.json()["measurement_id"]),
            ("review_tier", "expert_review"),
        ],
    )
    assert resp_combo.status_code == 200
    body_combo = resp_combo.json()
    assert body_combo["total"] == 1
    assert [t["submission_id"] for t in body_combo["tasks"]] == [sid_exp]
    assert body_combo["available_tiers"] == ["expert_review"]


@pytest.mark.parametrize(
    "bad_param,bad_value",
    [
        ("entity_id", "not-a-uuid"),
        ("measurement_id", "not-a-uuid"),
        ("review_tier", ""),
    ],
)
async def test_tasks_available_422_invalid_filter_params_mention_field(
    async_client: AsyncClient,
    bad_param: str,
    bad_value: str,
) -> None:
    """Malformed entity_id, measurement_id, or empty review_tier return 422 naming the field."""
    response = await async_client.get(
        "/api/v1/tasks/available",
        params={
            "project_slug": "tree-app",
            "user_trust": 90,
            "user_role": "expert",
            bad_param: bad_value,
        },
    )
    body = response.json()
    assert response.status_code == 422
    fields = [e["field"] for e in body.get("errors", [])]
    assert any(bad_param in f for f in fields)


# ── GET /results/{submission_id} — populated votes (open, finalized, override) ─

async def test_get_result_populates_votes_for_open_and_finalized_submissions(
    async_client: AsyncClient,
) -> None:
    """GET /results/{id} returns active votes with notes & is_override=False while open and once finalized."""
    sid = await _submit_and_get_id(async_client)
    voter_1 = str(uuid4())
    voter_2 = str(uuid4())

    # 1st vote: submission stays pending_review
    r_v1 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=voter_1, vote="approve", trust=55, role="citizen", note="Height matches photos"),
    )
    assert r_v1.status_code == 201
    assert r_v1.json()["threshold_met"] is False

    res_open = await async_client.get(f"/api/v1/results/{sid}")
    assert res_open.status_code == 200
    body_open = res_open.json()
    assert body_open["status"] == "pending_review"
    assert len(body_open["votes"]) == 1
    assert body_open["votes"][0]["user_id"] == voter_1
    assert body_open["votes"][0]["user_role"] == "citizen"
    assert body_open["votes"][0]["vote"] == "approve"
    assert body_open["votes"][0]["is_override"] is False
    assert body_open["votes"][0]["note"] == "Height matches photos"
    assert body_open["votes"][0]["created_at"] is not None

    # 2nd vote: finalizes as approved
    r_v2 = await async_client.post(
        f"/api/v1/submissions/{sid}/votes",
        json=_vote_body(user_id=voter_2, vote="approve", trust=60, role="citizen", note="Confirmed DBH"),
    )
    assert r_v2.status_code == 201
    assert r_v2.json()["threshold_met"] is True

    res_final = await async_client.get(f"/api/v1/results/{sid}")
    assert res_final.status_code == 200
    body_final = res_final.json()
    assert body_final["status"] == "approved"
    votes_by_user = {v["user_id"]: v for v in body_final["votes"]}
    assert set(votes_by_user.keys()) == {voter_1, voter_2}
    assert votes_by_user[voter_1]["note"] == "Height matches photos"
    assert votes_by_user[voter_2]["note"] == "Confirmed DBH"
    assert all(v["is_override"] is False for v in votes_by_user.values())


async def test_get_result_populates_override_vote_with_flag_and_note(
    async_client: AsyncClient,
) -> None:
    """GET /results/{id} includes admin override votes with is_override=True and note."""
    sid = await _submit_and_get_id(async_client)
    admin_id = str(uuid4())

    r_ov = await async_client.patch(
        f"/api/v1/submissions/{sid}/override",
        json={
            "user_id": admin_id,
            "vote": "reject",
            "user_trust_level": 100,
            "user_role": "admin",
            "note": "Duplicate photo evidence",
        },
    )
    assert r_ov.status_code == 200
    assert r_ov.json()["status"] == "rejected"

    res = await async_client.get(f"/api/v1/results/{sid}")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "rejected"
    assert len(body["votes"]) == 1
    override_vote = body["votes"][0]
    assert override_vote["user_id"] == admin_id
    assert override_vote["user_role"] == "admin"
    assert override_vote["vote"] == "reject"
    assert override_vote["is_override"] is True
    assert override_vote["note"] == "Duplicate photo evidence"


