"""
API-key authentication and project-scope tests (Sprint 6).

Covers the contract in docs/architecture/03_api_contracts.md §0:

* every data endpoint rejects a missing or unknown ``X-API-Key`` with 401
* both health paths stay open for infrastructure probes
* RFC 7807 shape, ``WWW-Authenticate``, and header case-insensitivity
* project scoping — an API key may only address its own project's data
* 404 beats 403 for submissions that do not exist
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.project import Project
from app.registry.manager import registry
from app.registry.projects.trees import TreeProjectBuilder
from app.services import project_service
from app.tests.conftest import TEST_API_KEY, _ctx, _payload

# Deliberately not a plausible real project id: this fixture registers into the
# session-scoped registry singleton, so a name someone might actually scaffold
# (e.g. 'bird-app') would collide with bootstrap and break these tests.
_OTHER_SLUG = "scope-test-project"
_OTHER_PROJECT_ID = UUID("22222222-2222-4222-8222-222222222222")
_OTHER_API_KEY = "wnw_scope_test_project_key"


# ── Helpers ───────────────────────────────────────────────────────────────────

def _valid_envelope(project_slug: str = "tree-app") -> dict:
    """Return a serialisable dict representing a valid SubmissionEnvelope."""
    ctx = _ctx()
    return {
        "metadata": {
            "project_slug": project_slug,
            "entity_type": "tree",
            "submission_id": str(uuid4()),
            "entity_id": str(uuid4()),
            "measurement_id": str(uuid4()),
            "submitted_at": datetime.now(timezone.utc).isoformat(),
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


def _vote_body() -> dict:
    """Return a minimal valid vote request body."""
    return {
        "user_id": str(uuid4()),
        "user_role": "expert",
        "trust_level": 90,
        "vote": "approve",
    }


async def _create_submission(client: AsyncClient) -> str:
    """Create a submission via the API and return its id."""
    response = await client.post("/api/v1/submissions", json=_valid_envelope())
    assert response.status_code == 201
    return response.json()["submission_id"]


@pytest.fixture
async def second_project(db_session: AsyncSession):
    """
    Register a temporary second project — in the registry *and* the database.

    A project needs both halves to be usable: behaviour from a
    ``ProjectBuilder`` in the registry, identity and credentials from a
    ``projects`` row. Re-using the tree builder's behaviour is fine — only the
    identity has to differ.

    The registry is a module-level, session-scoped singleton, so a leaked entry
    would corrupt unrelated tests (bootstrap assertions, health's
    ``registry_loaded``). Registry teardown is unconditional; the DB row needs
    no cleanup because ``db_session`` is rolled back per test.
    """
    registry.register(_OTHER_SLUG, TreeProjectBuilder().build())
    db_session.add(
        Project(
            id=_OTHER_PROJECT_ID,
            slug=_OTHER_SLUG,
            display_name="Scope Test Project",
            api_key_hash=project_service.hash_api_key(_OTHER_API_KEY),
            api_key_prefix=_OTHER_API_KEY[:12],
            api_key_created_at=datetime.now(timezone.utc),
            is_active=True,
        )
    )
    await db_session.flush()
    try:
        yield
    finally:
        registry.unregister(_OTHER_SLUG)


# Every endpoint behind the API-key requirement, as (method, path, body).
_SECURED_ROUTES = [
    ("post", "/api/v1/submissions", _valid_envelope()),
    ("post", f"/api/v1/submissions/{uuid4()}/votes", _vote_body()),
    ("patch", f"/api/v1/submissions/{uuid4()}/withdraw", None),
    ("patch", f"/api/v1/submissions/{uuid4()}/override", _vote_body()),
    ("get", "/api/v1/tasks/available?project_slug=tree-app&user_trust=50", None),
    ("get", f"/api/v1/results/{uuid4()}", None),
]


# ── Missing API key ───────────────────────────────────────────────────────────

@pytest.mark.parametrize(("method", "path", "body"), _SECURED_ROUTES)
async def test_missing_api_key_rejected(
    unauthenticated_client: AsyncClient, method: str, path: str, body: dict | None
) -> None:
    """Every data endpoint refuses an unauthenticated request."""
    response = await getattr(unauthenticated_client, method)(
        path, **({"json": body} if body is not None else {})
    )

    assert response.status_code == 401


async def test_missing_api_key_returns_problem_details(
    unauthenticated_client: AsyncClient,
) -> None:
    """The 401 body is an RFC 7807 problem document, not a bare detail string."""
    response = await unauthenticated_client.post(
        "/api/v1/submissions", json=_valid_envelope()
    )
    body = response.json()

    assert response.headers["content-type"].startswith("application/problem+json")
    assert body["type"].endswith("/errors/missing-api-key")
    assert body["title"] == "Missing API Key"
    assert body["status"] == 401
    assert body["instance"] == "/api/v1/submissions"


async def test_missing_api_key_sets_www_authenticate(
    unauthenticated_client: AsyncClient,
) -> None:
    """RFC 9110 requires a WWW-Authenticate challenge on every 401."""
    response = await unauthenticated_client.get(f"/api/v1/results/{uuid4()}")

    assert response.headers["WWW-Authenticate"].startswith("ApiKey")


async def test_missing_api_key_names_the_expected_header(
    unauthenticated_client: AsyncClient,
) -> None:
    """The detail message tells the client which header to send."""
    response = await unauthenticated_client.get(f"/api/v1/results/{uuid4()}")

    assert settings.API_KEY_HEADER in response.json()["detail"]


# ── Invalid API key ───────────────────────────────────────────────────────────

@pytest.mark.parametrize(("method", "path", "body"), _SECURED_ROUTES)
async def test_invalid_api_key_rejected(
    unauthenticated_client: AsyncClient, method: str, path: str, body: dict | None
) -> None:
    """An unknown key is rejected on every data endpoint."""
    kwargs = {"headers": {settings.API_KEY_HEADER: "totally-wrong-key"}}
    if body is not None:
        kwargs["json"] = body

    response = await getattr(unauthenticated_client, method)(path, **kwargs)

    assert response.status_code == 401


async def test_invalid_api_key_uses_distinct_slug(
    unauthenticated_client: AsyncClient,
) -> None:
    """A wrong key is distinguishable from a missing one by its type URI."""
    response = await unauthenticated_client.post(
        "/api/v1/submissions",
        json=_valid_envelope(),
        headers={settings.API_KEY_HEADER: "totally-wrong-key"},
    )
    body = response.json()

    assert response.status_code == 401
    assert body["type"].endswith("/errors/invalid-api-key")
    assert body["title"] == "Invalid API Key"


async def test_empty_api_key_is_rejected(unauthenticated_client: AsyncClient) -> None:
    """An empty header value counts as no credential at all."""
    response = await unauthenticated_client.get(
        f"/api/v1/results/{uuid4()}",
        headers={settings.API_KEY_HEADER: ""},
    )

    assert response.status_code == 401
    assert response.json()["type"].endswith("/errors/missing-api-key")


async def test_api_key_header_is_case_insensitive(
    unauthenticated_client: AsyncClient,
) -> None:
    """HTTP header names are case-insensitive (RFC 9110 §5.1)."""
    response = await unauthenticated_client.get(
        "/api/v1/tasks/available?project_slug=tree-app&user_trust=50",
        headers={settings.API_KEY_HEADER.lower(): TEST_API_KEY},
    )

    assert response.status_code == 200


async def test_auth_runs_before_body_validation(
    unauthenticated_client: AsyncClient,
) -> None:
    """A bad key plus a malformed body yields 401, not 422 — auth is evaluated first."""
    response = await unauthenticated_client.post(
        "/api/v1/submissions",
        json={"nonsense": True},
        headers={settings.API_KEY_HEADER: "totally-wrong-key"},
    )

    assert response.status_code == 401


# ── Valid API key ─────────────────────────────────────────────────────────────

async def test_valid_api_key_allows_submission(async_client: AsyncClient) -> None:
    """The configured tree-app key authenticates successfully."""
    response = await async_client.post("/api/v1/submissions", json=_valid_envelope())

    assert response.status_code == 201


async def test_valid_api_key_allows_task_query(async_client: AsyncClient) -> None:
    """A valid key reaches the governance-filtered task queue."""
    response = await async_client.get(
        "/api/v1/tasks/available", params={"project_slug": "tree-app", "user_trust": 50}
    )

    assert response.status_code == 200


async def test_valid_key_unknown_submission_still_404(async_client: AsyncClient) -> None:
    """Authentication does not mask the canonical not-found response."""
    response = await async_client.get(f"/api/v1/results/{uuid4()}")

    assert response.status_code == 404
    assert response.json()["type"].endswith("/errors/submission-not-found")


# ── Health endpoints stay open ────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/health", "/api/v1/health"])
async def test_health_requires_no_api_key(
    unauthenticated_client: AsyncClient, path: str
) -> None:
    """Both health paths stay open so container/K8s probes need no credential."""
    response = await unauthenticated_client.get(path)

    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ── Project scoping ───────────────────────────────────────────────────────────

async def test_key_cannot_submit_for_another_project(
    async_client: AsyncClient, second_project
) -> None:
    """The tree-app key may not create submissions under bird-app."""
    response = await async_client.post(
        "/api/v1/submissions", json=_valid_envelope(project_slug=_OTHER_SLUG)
    )
    body = response.json()

    assert response.status_code == 403
    assert body["type"].endswith("/errors/project-scope-mismatch")
    assert _OTHER_SLUG in body["detail"]


async def test_key_cannot_query_another_projects_tasks(
    async_client: AsyncClient, second_project
) -> None:
    """The tasks query is scoped to the authenticated project."""
    response = await async_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": _OTHER_SLUG, "user_trust": 50},
    )

    assert response.status_code == 403
    assert response.json()["type"].endswith("/errors/project-scope-mismatch")


async def test_foreign_key_cannot_read_result(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """A bird-app key may not read a tree-app submission's result."""
    submission_id = await _create_submission(async_client)

    response = await unauthenticated_client.get(
        f"/api/v1/results/{submission_id}",
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403
    assert response.json()["type"].endswith("/errors/project-scope-mismatch")


async def test_foreign_key_cannot_vote(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """Cross-tenant voting is refused before the vote is recorded."""
    submission_id = await _create_submission(async_client)

    response = await unauthenticated_client.post(
        f"/api/v1/submissions/{submission_id}/votes",
        json=_vote_body(),
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403


async def test_foreign_key_cannot_withdraw(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """Cross-tenant withdrawal is refused."""
    submission_id = await _create_submission(async_client)

    response = await unauthenticated_client.patch(
        f"/api/v1/submissions/{submission_id}/withdraw",
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403


async def test_foreign_key_cannot_override(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """Cross-tenant admin override is refused — the strongest action is scoped too."""
    submission_id = await _create_submission(async_client)

    response = await unauthenticated_client.patch(
        f"/api/v1/submissions/{submission_id}/override",
        json={**_vote_body(), "is_override": True},
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403


async def test_foreign_key_403_does_not_leak_internal_project_uuid(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """Internal projects.id UUIDs must never leave Winnow in 403 responses (ADR-DB-012)."""
    from app.tests.conftest import TEST_PROJECT_ID

    submission_id = await _create_submission(async_client)

    response = await unauthenticated_client.get(
        f"/api/v1/results/{submission_id}",
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403
    detail = response.json()["detail"]
    assert str(TEST_PROJECT_ID) not in detail
    assert str(_OTHER_PROJECT_ID) not in detail


async def test_foreign_key_cannot_read_submission_via_idempotent_post(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, second_project
) -> None:
    """
    Re-submitting another project's submission_id under one's own project_slug
    must fail with 403 instead of returning the foreign project's stored result.
    """
    submission_id = await _create_submission(async_client)
    envelope = _valid_envelope(project_slug=_OTHER_SLUG)
    envelope["metadata"]["submission_id"] = submission_id

    response = await unauthenticated_client.post(
        "/api/v1/submissions",
        json=envelope,
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 403
    body = response.json()
    assert body["type"].endswith("/errors/project-scope-mismatch")
    assert _OTHER_SLUG in body["detail"]
    assert "tree-app" not in body["detail"]


async def test_owning_key_may_read_its_own_result(async_client: AsyncClient) -> None:
    """Scoping does not obstruct the legitimate owner."""
    submission_id = await _create_submission(async_client)

    response = await async_client.get(f"/api/v1/results/{submission_id}")

    assert response.status_code == 200


async def test_unknown_submission_is_404_not_403(
    unauthenticated_client: AsyncClient, second_project
) -> None:
    """A nonexistent id must not be distinguishable from a foreign one via 403."""
    response = await unauthenticated_client.get(
        f"/api/v1/results/{uuid4()}",
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert response.status_code == 404


async def test_scope_check_can_be_disabled(
    async_client: AsyncClient, second_project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """API_KEY_ENFORCE_PROJECT_SCOPE=False relaxes scoping without code changes."""
    monkeypatch.setattr(settings, "API_KEY_ENFORCE_PROJECT_SCOPE", False)

    response = await async_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": _OTHER_SLUG, "user_trust": 50},
    )

    assert response.status_code == 200


# ── Disabled projects ─────────────────────────────────────────────────────────

async def test_disabled_project_is_refused(
    async_client: AsyncClient, db_session: AsyncSession
) -> None:
    """A suspended project is refused with 403, not a misleading 401."""
    await project_service.set_active("tree-app", False, db_session)

    response = await async_client.get("/api/v1/tasks/available", params={
        "project_slug": "tree-app", "user_trust": 50,
    })
    body = response.json()

    assert response.status_code == 403
    assert body["type"].endswith("/errors/project-disabled")
    assert "tree-app" in body["detail"]


async def test_re_enabling_restores_access(
    async_client: AsyncClient, db_session: AsyncSession
) -> None:
    """Re-enabling takes effect immediately — no restart, no cache to bust."""
    await project_service.set_active("tree-app", False, db_session)
    await project_service.set_active("tree-app", True, db_session)

    response = await async_client.get("/api/v1/tasks/available", params={
        "project_slug": "tree-app", "user_trust": 50,
    })

    assert response.status_code == 200


async def test_disabled_project_still_blocks_writes(
    async_client: AsyncClient, db_session: AsyncSession
) -> None:
    """Suspension covers writes, not just reads."""
    await project_service.set_active("tree-app", False, db_session)

    response = await async_client.post("/api/v1/submissions", json=_valid_envelope())

    assert response.status_code == 403


# ── Key rotation ──────────────────────────────────────────────────────────────

async def test_rotating_invalidates_the_previous_key(
    async_client: AsyncClient, unauthenticated_client: AsyncClient, db_session: AsyncSession
) -> None:
    """The old key stops working the moment a new one is issued."""
    new_key = await project_service.rotate_api_key("tree-app", db_session)

    old = await async_client.get(f"/api/v1/results/{uuid4()}")
    new = await unauthenticated_client.get(
        f"/api/v1/results/{uuid4()}",
        headers={settings.API_KEY_HEADER: new_key},
    )

    assert old.status_code == 401
    assert old.json()["type"].endswith("/errors/invalid-api-key")
    # 404 rather than 401 — the new key authenticated, the submission just does
    # not exist.
    assert new.status_code == 404


# ── Multi-project isolation (Sprint 6.1 regression) ───────────────────────────

async def test_two_projects_authenticate_independently(
    unauthenticated_client: AsyncClient, second_project
) -> None:
    """
    Two projects on one instance each authenticate with their own key.

    This is the regression test for the Sprint 6 defect: both builders drew the
    same key from a single global setting, so the second project silently failed
    to register and every request for it returned 401.
    """
    tree = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": "tree-app", "user_trust": 50},
        headers={settings.API_KEY_HEADER: TEST_API_KEY},
    )
    bird = await unauthenticated_client.get(
        "/api/v1/tasks/available",
        params={"project_slug": _OTHER_SLUG, "user_trust": 50},
        headers={settings.API_KEY_HEADER: _OTHER_API_KEY},
    )

    assert tree.status_code == 200
    assert bird.status_code == 200
