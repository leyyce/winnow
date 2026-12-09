"""
Shared pytest configuration and fixtures for the Winnow test suite.

DB Strategy (Sprint 3)
----------------------
Each test gets a fresh in-memory SQLite database via a function-scoped
``db_engine`` fixture.  Tables are created once per engine and dropped on
teardown.  The ``db_session`` fixture yields an ``AsyncSession`` that is
**rolled back** after every test, giving cheap write isolation without the
complexity of savepoints or a shared connection pool.

The ``async_client`` fixture overrides the FastAPI ``get_db`` dependency to
inject the test ``db_session``, so every HTTP request in a test runs against
the same in-memory SQLite database as direct service calls in that test.

Event-loop
----------
``asyncio_mode = "auto"`` is set in ``pyproject.toml``; all async fixtures
and tests run automatically without ``@pytest.mark.asyncio``.

References
----------
* Database design: docs/architecture/05_database_design.md §6 step 12
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from uuid import UUID, uuid4

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.bootstrap import bootstrap
from app.core.config import settings
from app.db.session import get_db
from app.models.base import Base
from app.models.project import Project
from app.models.submission import Submission
from app.models.webhook_outbox import OutboxStatus, WebhookOutbox
from app.schemas.envelope import UserContext
from app.schemas.projects.trees import (
    SpeciesStats,
    TreeMeasurementPayload,
    TreePayload,
    TreePhotoPayload,
)
from app.scoring.common.trust_advisor import UserSubmissionStats
from app.services import project_service

# ── Session-scoped bootstrap ──────────────────────────────────────────────────

@pytest.fixture(scope="session", autouse=True)
def _populate_registry() -> None:
    """Populate the project registry once per test session."""
    bootstrap()


# ── Per-test async SQLite engine + session ────────────────────────────────────

@pytest.fixture
async def db_engine():
    """
    Function-scoped async SQLite in-memory engine.

    A fresh engine (and therefore a fresh in-memory database) is created for
    every test, so tests are completely isolated with zero shared state.
    Tables are created on setup and the engine is disposed on teardown.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        echo=False,
        # SQLite doesn't need pool_size / max_overflow
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture
async def db_session(db_engine) -> AsyncSession:
    """
    Function-scoped async session backed by the test SQLite engine.

    Rolled back after each test so that any DB writes are discarded, giving
    cheap isolation without recreating the schema on every test.
    """
    factory = async_sessionmaker(
        bind=db_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    async with factory() as session:
        yield session
        await session.rollback()


# ── Project config seeding ────────────────────────────────────────────────────

# Fixed key for the tree-app project in tests. Only its SHA-256 digest is stored,
# exactly as in production — the plaintext lives here so clients can send it.
TEST_API_KEY = "wnw_test_tree_app_key"
TEST_PROJECT_SLUG = "tree-app"
# Fixed UUID so tests can reference the project without a lookup.
TEST_PROJECT_ID = UUID("11111111-1111-4111-8111-111111111111")


@pytest.fixture(autouse=True)
async def seed_projects(db_session: AsyncSession) -> None:
    """
    Give ``tree-app`` a ``projects`` row in every test's database.

    Authentication reads this table per request, and ``submissions.project_id``
    is a foreign key to it, so nothing works without the row. The test database
    is function-scoped, so it is seeded per test rather than once per session.
    Autouse because virtually every test needs it; a test wanting a *missing*
    project can delete the row.
    """
    db_session.add(
        Project(
            id=TEST_PROJECT_ID,
            slug=TEST_PROJECT_SLUG,
            display_name="Tree App",
            api_key_hash=project_service.hash_api_key(TEST_API_KEY),
            api_key_prefix=TEST_API_KEY[:12],
            api_key_created_at=_FIXED_TS,
            is_active=True,
            webhook_url="https://client.example.com/hooks/winnow",
        )
    )
    await db_session.flush()


# ── Async HTTP client fixture ─────────────────────────────────────────────────

@pytest.fixture
async def async_client(db_session: AsyncSession) -> AsyncClient:
    """
    Return an authenticated ``httpx.AsyncClient`` wired to the FastAPI app.

    The ``get_db`` dependency is overridden to inject the test ``db_session``
    so every API request in a test runs against the same in-memory SQLite
    database as any direct service calls made in that test.

    Every request carries the ``X-API-Key`` header for the ``tree-app`` project,
    whose config row is seeded by the autouse ``seed_projects`` fixture.
    Tests that need a different credential can pass a per-request header, and
    ``unauthenticated_client`` covers the no-credential case.
    """
    from app.main import app

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={settings.API_KEY_HEADER: TEST_API_KEY},
    ) as client:
        yield client
    app.dependency_overrides.pop(get_db, None)


@pytest.fixture
async def unauthenticated_client(db_session: AsyncSession) -> AsyncClient:
    """
    Return an ``httpx.AsyncClient`` that sends **no** API key header.

    httpx merges client-level headers into every request and offers no clean
    per-request removal, so "no credential at all" needs its own client.
    """
    from app.main import app

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client
    app.dependency_overrides.pop(get_db, None)


# ── Outbox worker fixtures ────────────────────────────────────────────────────

@pytest.fixture
def session_factory(db_session: AsyncSession):
    """
    Return a ``session_scope``-compatible factory yielding the test session.

    ``OutboxWorker`` acquires a session per cycle via an injected factory; this
    hands it the same in-memory SQLite session the test asserts against.  The
    worker's ``commit()`` calls are real, but ``db_session`` is rolled back on
    teardown, so nothing leaks between tests.

    Rolls back on ``BaseException`` — not just ``Exception`` — so that cancelling
    ``run_forever`` mid-cycle cannot leave the shared session in a broken
    transaction and fail a later assertion. Production has no equivalent hazard:
    ``session_scope`` hands every cycle a *fresh* session and discards it on exit,
    so a cancelled cycle's session is never reused.
    """

    @asynccontextmanager
    async def _factory():
        try:
            yield db_session
        except BaseException:
            await db_session.rollback()
            raise

    return _factory


@pytest.fixture
def mock_webhook_transport():
    """
    Return ``(make_client, captured)`` for faking outbound webhook deliveries.

    ``captured`` accumulates every ``httpx.Request`` the worker sends, so tests
    can assert on the URL, the contract headers, and the JSON body.
    ``make_client(responder)`` builds an ``AsyncClient`` on an
    ``httpx.MockTransport``; ``responder`` receives the request and returns an
    ``httpx.Response`` (or raises ``httpx.HTTPError`` to simulate a transport
    failure).  Uses httpx's own mock transport rather than a mocking library so
    the suite gains no new dependency.
    """
    captured: list[httpx.Request] = []

    def make_client(responder) -> httpx.AsyncClient:
        def _handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return responder(request)

        return httpx.AsyncClient(transport=httpx.MockTransport(_handler))

    return make_client, captured


def _ok_response(_request: httpx.Request) -> httpx.Response:
    """Default 200 responder mimicking the client's acknowledgement contract."""
    return httpx.Response(200, json={"status": "received"})


async def _seed_submission(
    db: AsyncSession, *, project_id: UUID = TEST_PROJECT_ID
) -> Submission:
    """Insert a minimal ``Submission`` to satisfy the outbox FK, and return it."""
    submission = Submission(
        submission_id=uuid4(),
        project_id=project_id,
        entity_type="tree",
        entity_id=uuid4(),
        measurement_id=uuid4(),
        user_id=uuid4(),
        raw_payload={},
    )
    db.add(submission)
    await db.flush()
    return submission


async def _outbox_entry(
    db: AsyncSession,
    *,
    submission: Submission | None = None,
    status: str = OutboxStatus.PENDING,
    attempts: int = 0,
    max_attempts: int = 5,
    target_url: str = "https://client.example.com/hooks/winnow",
    next_retry_at: datetime | None = None,
    event_type: str = "submission.approved",
    created_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> WebhookOutbox:
    """Insert a ``WebhookOutbox`` row with overridable delivery state."""
    if submission is None:
        submission = await _seed_submission(db)

    entry = WebhookOutbox(
        id=uuid4(),
        submission_id=submission.submission_id,
        event_type=event_type,
        payload={
            "event_id": str(uuid4()),
            "event_type": event_type,
            "submission_id": str(submission.submission_id),
            "new_status": "approved",
        },
        target_url=target_url,
        status=status,
        attempts=attempts,
        max_attempts=max_attempts,
        next_retry_at=next_retry_at,
    )
    if created_at is not None:
        entry.created_at = created_at
    if updated_at is not None:
        entry.updated_at = updated_at

    db.add(entry)
    await db.flush()
    return entry


async def _get_outbox(db: AsyncSession, entry_id: UUID) -> WebhookOutbox:
    """Re-read an outbox row, bypassing the identity map's cached state."""
    entry = await db.get(WebhookOutbox, entry_id)
    assert entry is not None
    await db.refresh(entry)
    return entry


# ── Shared timestamp ──────────────────────────────────────────────────────────

_FIXED_TS = datetime(2024, 1, 1, tzinfo=timezone.utc)


# ── Shared helper functions ───────────────────────────────────────────────────

def _ctx(trust_level: int = 50) -> UserContext:
    """Return a minimal ``UserContext`` with a configurable trust level."""
    return UserContext(
        user_id=uuid4(),
        username="tester",
        role="citizen",
        trust_level=trust_level,
        account_created_at=_FIXED_TS,
    )


def _default_stats() -> SpeciesStats:
    """Return a ``SpeciesStats`` instance with sensible default values."""
    return SpeciesStats(
        mean_height=20.0, std_height=5.0,
        mean_inclination=5.0, std_inclination=2.0,
        mean_trunk_diameter=30.0, std_trunk_diameter=10.0,
    )


def _payload(
    height: float = 20.0,
    inclination: int = 5,
    trunk_diameter: int = 30,
    note: str | None = None,
    step_length_measured: bool = True,
    photos: list[TreePhotoPayload] | None = None,
    species_stats: SpeciesStats | None = None,
) -> TreePayload:
    """Return a valid ``TreePayload`` with configurable measurement fields."""
    if photos is None:
        photos = [TreePhotoPayload(path="a.jpg"), TreePhotoPayload(path="b.jpg")]
    return TreePayload(
        species_id=uuid4(),
        measurement=TreeMeasurementPayload(
            height=height,
            inclination=inclination,
            trunk_diameter=trunk_diameter,
            note=note,
        ),
        photos=photos,
        step_length_measured=step_length_measured,
        species_stats=species_stats or _default_stats(),
    )


def _user_stats(consecutive: int = 0) -> UserSubmissionStats:
    """Return a ``UserSubmissionStats`` instance with a configurable streak."""
    return UserSubmissionStats(
        total_finalized=10,
        total_approved=8,
        total_rejected=2,
        consecutive_approvals=consecutive,
    )
