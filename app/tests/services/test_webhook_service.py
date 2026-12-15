"""
Unit tests for the outbox state machine in ``app/services/webhook_service.py``.

Covers the session-scoped operations that the delivery worker composes:

* ``enqueue_ledger_event`` — target_url / max_attempts snapshotting (ADR-DB-011)
* ``compute_next_retry``   — the configured back-off schedule and its jitter
* ``claim_batch``          — due-entry selection, ordering, limit, attempt count
* ``reclaim_stale_processing`` — crash recovery for stranded entries
* ``get_pending_entries``  — retained for the Sprint 5 outbox assertions

The loop that drives these lives in ``app/tests/workers/test_outbox_worker.py``.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.webhook_outbox import OutboxStatus, WebhookOutbox
from app.services import webhook_service
from app.tests.conftest import _outbox_entry, _seed_submission

_NOW = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)


# ── next_retry_at comparison across dialects ──────────────────────────────────

async def test_future_next_retry_is_not_due(db_session: AsyncSession) -> None:
    """An entry inside its back-off window must not be selected.

    Guards the SQLite/PostgreSQL timestamp divergence: SQLite returns
    ``TIMESTAMPTZ`` columns as naive datetimes, so a broken comparison here
    would silently invalidate every other worker test.
    """
    await _outbox_entry(
        db_session,
        status=OutboxStatus.FAILED,
        attempts=1,
        next_retry_at=_NOW + timedelta(hours=1),
    )

    due = await webhook_service.get_pending_entries(db_session, now=_NOW)

    assert due == []


async def test_past_next_retry_is_due(db_session: AsyncSession) -> None:
    """An entry whose back-off window has elapsed is selected."""
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.FAILED,
        attempts=1,
        next_retry_at=_NOW - timedelta(hours=1),
    )

    due = await webhook_service.get_pending_entries(db_session, now=_NOW)

    assert [e.id for e in due] == [entry.id]


async def test_null_next_retry_is_due(db_session: AsyncSession) -> None:
    """A never-attempted entry (``next_retry_at IS NULL``) is delivered immediately."""
    entry = await _outbox_entry(db_session, next_retry_at=None)

    due = await webhook_service.get_pending_entries(db_session, now=_NOW)

    assert [e.id for e in due] == [entry.id]


# ── enqueue_ledger_event — snapshotting ───────────────────────────────────────

async def _enqueue(db: AsyncSession, **overrides) -> None:
    """Call ``enqueue_ledger_event`` with a complete set of default arguments."""
    submission = overrides.pop("submission", None) or await _seed_submission(db)
    kwargs = {
        "ledger_entry_id": uuid4(),
        "project_slug": "tree-app",
        "submission_id": submission.submission_id,
        "entity_type": "tree",
        "entity_id": submission.entity_id,
        "measurement_id": submission.measurement_id,
        "user_id": submission.user_id,
        "new_status": "approved",
        "supersedes": None,
        "supersede_reason": None,
        "trust_delta": 2,
        "confidence_score": 87.5,
        "occurred_at": _NOW,
        "event_type": "submission.approved",
        "webhook_url": "https://client.example.com/hooks/winnow",
        "db": db,
    }
    kwargs.update(overrides)
    await webhook_service.enqueue_ledger_event(**kwargs)


async def _only_entry(db: AsyncSession) -> WebhookOutbox:
    """Return the single outbox row, asserting exactly one exists."""
    rows = list((await db.execute(select(WebhookOutbox))).scalars().all())
    assert len(rows) == 1
    return rows[0]


async def test_enqueue_snapshots_target_url(db_session: AsyncSession) -> None:
    """The project's webhook_url is frozen onto the row at enqueue time."""
    await _enqueue(db_session, webhook_url="https://a.example.com/hook")

    entry = await _only_entry(db_session)

    assert entry.target_url == "https://a.example.com/hook"


async def test_enqueue_starts_pending_with_zero_attempts(db_session: AsyncSession) -> None:
    """A freshly enqueued entry is pending and unattempted."""
    await _enqueue(db_session)

    entry = await _only_entry(db_session)

    assert entry.status == OutboxStatus.PENDING
    assert entry.attempts == 0
    assert entry.next_retry_at is None
    assert entry.last_error is None


async def test_enqueue_includes_submitting_user_id(db_session: AsyncSession) -> None:
    """The serialized StatusLedgerWebhookPayload carries the submitting user's UUID."""
    submission = await _seed_submission(db_session)
    await _enqueue(db_session, submission=submission)

    entry = await _only_entry(db_session)

    assert entry.payload["user_id"] == str(submission.user_id)


async def test_enqueue_uses_project_max_attempts(db_session: AsyncSession) -> None:
    """A project-configured attempt budget is snapshotted onto the row."""
    await _enqueue(db_session, max_attempts=9)

    entry = await _only_entry(db_session)

    assert entry.max_attempts == 9


async def test_enqueue_falls_back_to_settings_max_attempts(db_session: AsyncSession) -> None:
    """Without a project budget the global settings fallback applies (Rule 3)."""
    await _enqueue(db_session, max_attempts=None)

    entry = await _only_entry(db_session)

    assert entry.max_attempts == settings.WEBHOOK_MAX_ATTEMPTS


async def test_enqueue_skipped_without_webhook_url(db_session: AsyncSession) -> None:
    """A project with no configured endpoint produces no outbox row."""
    await _enqueue(db_session, webhook_url=None)

    rows = list((await db_session.execute(select(WebhookOutbox))).scalars().all())

    assert rows == []


async def test_enqueue_serialises_full_payload(db_session: AsyncSession) -> None:
    """The row carries the complete event body so delivery needs no other table."""
    await _enqueue(db_session, trust_delta=3, confidence_score=64.25)

    entry = await _only_entry(db_session)

    assert entry.payload["new_status"] == "approved"
    assert entry.payload["trust_delta"] == 3
    assert entry.payload["confidence_score"] == 64.25
    assert entry.payload["event_type"] == "submission.approved"


# ── compute_next_retry ────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("attempts", "expected"),
    [(1, 30), (2, 60), (3, 120), (4, 300), (5, 900), (6, 3600)],
)
def test_retry_schedule_matches_documented_contract(attempts: int, expected: int) -> None:
    """Back-off follows the documented 30s → 1m → 2m → 5m → 15m → 1h schedule."""
    result = webhook_service.compute_next_retry(attempts, now=_NOW, jitter_ratio=0.0)

    assert result == _NOW + timedelta(seconds=expected)


@pytest.mark.parametrize("attempts", [7, 12, 100])
def test_retry_schedule_caps_at_final_entry(attempts: int) -> None:
    """Attempts past the end of the schedule repeat its final (capped) delay."""
    result = webhook_service.compute_next_retry(attempts, now=_NOW, jitter_ratio=0.0)

    assert result == _NOW + timedelta(seconds=settings.WEBHOOK_RETRY_SCHEDULE_SECONDS[-1])


@pytest.mark.parametrize("attempts", [0, -1])
def test_retry_schedule_clamps_non_positive_attempts(attempts: int) -> None:
    """A nonsensical attempt count clamps to the first delay rather than crashing."""
    result = webhook_service.compute_next_retry(attempts, now=_NOW, jitter_ratio=0.0)

    assert result == _NOW + timedelta(seconds=settings.WEBHOOK_RETRY_SCHEDULE_SECONDS[0])


def test_retry_jitter_stays_within_configured_band() -> None:
    """Jitter perturbs the delay by at most +/- the configured ratio."""
    base = settings.WEBHOOK_RETRY_SCHEDULE_SECONDS[0]

    for _ in range(100):
        result = webhook_service.compute_next_retry(1, now=_NOW, jitter_ratio=0.25)
        delay = (result - _NOW).total_seconds()
        assert base * 0.75 <= delay <= base * 1.25


def test_retry_jitter_actually_varies() -> None:
    """Successive calls do not return an identical delay (no thundering herd)."""
    delays = {
        webhook_service.compute_next_retry(3, now=_NOW, jitter_ratio=0.5)
        for _ in range(25)
    }

    assert len(delays) > 1


# ── claim_batch ───────────────────────────────────────────────────────────────

async def test_claim_marks_processing_and_counts_attempt(db_session: AsyncSession) -> None:
    """Claiming moves an entry to processing and consumes one attempt up front."""
    entry = await _outbox_entry(db_session)

    claimed = await webhook_service.claim_batch(db_session, limit=10, now=_NOW)

    assert claimed == [entry.id]
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.PROCESSING
    assert entry.attempts == 1


async def test_claim_respects_limit(db_session: AsyncSession) -> None:
    """A backlog larger than the batch size is claimed in batch-sized chunks."""
    submission = await _seed_submission(db_session)
    for i in range(5):
        await _outbox_entry(
            db_session,
            submission=submission,
            created_at=_NOW - timedelta(minutes=10 - i),
        )

    claimed = await webhook_service.claim_batch(db_session, limit=3, now=_NOW)

    assert len(claimed) == 3


async def test_claim_orders_oldest_first(db_session: AsyncSession) -> None:
    """Entries are drained in creation order so events arrive roughly in sequence."""
    submission = await _seed_submission(db_session)
    older = await _outbox_entry(
        db_session, submission=submission, created_at=_NOW - timedelta(hours=2)
    )
    newer = await _outbox_entry(
        db_session, submission=submission, created_at=_NOW - timedelta(hours=1)
    )

    claimed = await webhook_service.claim_batch(db_session, limit=2, now=_NOW)

    assert claimed == [older.id, newer.id]


@pytest.mark.parametrize(
    "status",
    [OutboxStatus.DELIVERED, OutboxStatus.DEAD, OutboxStatus.PROCESSING],
)
async def test_claim_ignores_non_due_statuses(
    db_session: AsyncSession, status: str
) -> None:
    """Terminal and in-flight entries are never re-claimed."""
    await _outbox_entry(db_session, status=status)

    claimed = await webhook_service.claim_batch(db_session, limit=10, now=_NOW)

    assert claimed == []


async def test_claim_skips_entries_inside_backoff_window(db_session: AsyncSession) -> None:
    """A failed entry awaiting its back-off is left alone."""
    await _outbox_entry(
        db_session,
        status=OutboxStatus.FAILED,
        attempts=2,
        next_retry_at=_NOW + timedelta(minutes=30),
    )

    claimed = await webhook_service.claim_batch(db_session, limit=10, now=_NOW)

    assert claimed == []


async def test_claim_on_empty_outbox_returns_empty(db_session: AsyncSession) -> None:
    """An empty outbox yields no claims and issues no UPDATE."""
    assert await webhook_service.claim_batch(db_session, limit=10, now=_NOW) == []


async def test_claim_ignores_failed_entry_with_exhausted_budget(
    db_session: AsyncSession,
) -> None:
    """Defensive guard: a failed row whose attempts >= max_attempts is never claimed."""
    await _outbox_entry(
        db_session,
        status=OutboxStatus.FAILED,
        attempts=3,
        max_attempts=3,
        next_retry_at=_NOW - timedelta(minutes=5),
    )

    claimed = await webhook_service.claim_batch(db_session, limit=10, now=_NOW)

    assert claimed == []


# ── reclaim_stale_processing ──────────────────────────────────────────────────

async def test_reclaim_requeues_stranded_entry(db_session: AsyncSession) -> None:
    """An entry stuck in processing past the threshold is requeued as failed."""
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=1,
        updated_at=_NOW - timedelta(hours=1),
    )

    reclaimed = await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )

    assert reclaimed == 1
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.FAILED
    assert entry.last_error is not None
    assert "Reclaimed" in entry.last_error


async def test_reclaim_dead_letters_stranded_entry_at_max_attempts(
    db_session: AsyncSession,
) -> None:
    """A stale processing entry that already consumed its final attempt becomes dead."""
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=3,
        max_attempts=3,
        updated_at=_NOW - timedelta(hours=1),
    )

    reclaimed = await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )

    assert reclaimed == 1
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DEAD
    assert entry.next_retry_at is None
    assert entry.attempts == 3
    assert entry.last_error is not None
    assert "Dead" in entry.last_error


async def test_reclaim_splits_exhausted_and_retryable_entries(
    db_session: AsyncSession,
) -> None:
    """One reclaim pass dead-letters exhausted rows and requeues retryable rows."""
    submission = await _seed_submission(db_session)
    exhausted = await _outbox_entry(
        db_session,
        submission=submission,
        status=OutboxStatus.PROCESSING,
        attempts=3,
        max_attempts=3,
        updated_at=_NOW - timedelta(hours=1),
    )
    retryable = await _outbox_entry(
        db_session,
        submission=submission,
        status=OutboxStatus.PROCESSING,
        attempts=1,
        max_attempts=3,
        updated_at=_NOW - timedelta(hours=1),
    )

    reclaimed = await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )

    assert reclaimed == 2
    await db_session.refresh(exhausted)
    await db_session.refresh(retryable)
    assert exhausted.status == OutboxStatus.DEAD
    assert retryable.status == OutboxStatus.FAILED


async def test_reclaim_leaves_fresh_processing_alone(db_session: AsyncSession) -> None:
    """An entry claimed moments ago is still in flight and must not be disturbed."""
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=1,
        updated_at=_NOW - timedelta(seconds=5),
    )

    reclaimed = await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )

    assert reclaimed == 0
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.PROCESSING


@pytest.mark.parametrize(
    "status",
    [OutboxStatus.PENDING, OutboxStatus.FAILED, OutboxStatus.DELIVERED, OutboxStatus.DEAD],
)
async def test_reclaim_only_touches_processing(
    db_session: AsyncSession, status: str
) -> None:
    """Reclaim is scoped strictly to the processing state."""
    await _outbox_entry(
        db_session, status=status, updated_at=_NOW - timedelta(days=1)
    )

    reclaimed = await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )

    assert reclaimed == 0


async def test_reclaimed_entry_is_immediately_due(db_session: AsyncSession) -> None:
    """A reclaimed entry is retried on the next cycle, not after a fresh back-off."""
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=1,
        updated_at=_NOW - timedelta(hours=1),
    )

    await webhook_service.reclaim_stale_processing(
        db_session, stale_after_seconds=300, now=_NOW
    )
    claimed = await webhook_service.claim_batch(db_session, limit=10, now=_NOW)

    assert claimed == [entry.id]


async def test_reclaim_uses_settings_default(db_session: AsyncSession) -> None:
    """Omitting the threshold falls back to WEBHOOK_STALE_PROCESSING_SECONDS."""
    await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        updated_at=_NOW - timedelta(seconds=settings.WEBHOOK_STALE_PROCESSING_SECONDS + 60),
    )

    reclaimed = await webhook_service.reclaim_stale_processing(db_session, now=_NOW)

    assert reclaimed == 1
