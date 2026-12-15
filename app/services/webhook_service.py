"""
Webhook service — Transactional Outbox for guaranteed delivery.

Sprint 5 (Lifecycle Ledger) changes
-------------------------------------
* Every ``status_ledger`` INSERT triggers ``enqueue_ledger_event`` —
  called within the *same* ``AsyncSession`` transaction so the outbox
  INSERT and the ledger INSERT commit or roll back atomically (Rule 11).
* Payload schema: ``StatusLedgerWebhookPayload`` (replaces the old
  ``WebhookFinalizationPayload`` / ``WebhookEvent`` pair).
* ``event_type`` distinguishes events; ``event_id`` = ``status_ledger.id``
  for client-side idempotency.
* Webhook URL is read from the project registry (``config.webhook_url``).
  If ``webhook_url`` is None the event is silently skipped (test/dev).

Sprint 6 (Delivery Worker) changes
------------------------------------
This module owns the outbox **state machine** — enqueue, claim, deliver,
reclaim — as a set of session-scoped operations that ``flush()`` but never
``commit()``, exactly like every other service.  The scheduling *loop* that
drives them lives in ``app/workers/outbox_worker.py``, which owns the session
and HTTP client lifetimes and issues the commits.

* ``claim_batch`` moves due entries to ``processing`` (``FOR UPDATE SKIP
  LOCKED`` on PostgreSQL) so no transaction is held open across a network call.
* ``deliver_entry`` POSTs a claimed entry: 2xx → ``delivered``; otherwise
  ``failed`` with a jittered back-off, or ``dead`` once the attempt budget
  snapshotted on the row is exhausted.
* ``reclaim_stale_processing`` requeues entries stranded by a worker crash.

Delivery is **at-least-once**: a crash between a 2xx response and the commit
re-delivers the event.  Clients deduplicate on ``event_id`` (= the
``status_ledger`` row id), as documented in ``app/schemas/webhooks.py``.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §5b
* Database:     docs/architecture/05_database_design.md — ADR-DB-011
* Rule 11:      Event-driven state transitions via Transactional Outbox
* Rule 9:       Services never import fastapi / never raise HTTPException
"""
from __future__ import annotations

import logging
import random
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import httpx
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.webhook_outbox import OutboxStatus, WebhookOutbox
from app.schemas.webhooks import StatusLedgerWebhookPayload

logger = logging.getLogger(__name__)


def compute_next_retry(
    attempts: int,
    *,
    now: datetime | None = None,
    jitter_ratio: float | None = None,
) -> datetime:
    """
    Return the timestamp of the next delivery attempt after ``attempts`` failures.

    The back-off schedule is read from ``settings.WEBHOOK_RETRY_SCHEDULE_SECONDS``
    (1-based: ``attempts=1`` selects the first element).  Attempts beyond the end
    of the schedule repeat its final value, which caps the back-off.  A configured
    schedule — rather than a ``base * factor ** n`` formula — is used because the
    documented contract (30s → 1m → 2m → 5m → 15m → 1h) is deliberately not
    geometric, and because Rule 3 forbids magic numbers in framework logic.

    Jitter of +/- ``WEBHOOK_RETRY_JITTER_RATIO`` is applied so that a fleet of
    entries failing against the same endpoint does not retry in lockstep.
    """
    schedule = settings.WEBHOOK_RETRY_SCHEDULE_SECONDS
    index = min(max(attempts, 1), len(schedule)) - 1
    base = schedule[index]

    ratio = settings.WEBHOOK_RETRY_JITTER_RATIO if jitter_ratio is None else jitter_ratio
    delay = base * (1.0 + random.uniform(-ratio, ratio))

    return (now or datetime.now(timezone.utc)) + timedelta(seconds=delay)


def _truncate_error(message: str) -> str:
    """Clamp an error message to ``WEBHOOK_LAST_ERROR_MAX_CHARS`` for storage."""
    limit = settings.WEBHOOK_LAST_ERROR_MAX_CHARS
    return message if len(message) <= limit else message[:limit]


async def enqueue_ledger_event(
    *,
    ledger_entry_id: UUID,
    project_slug: str,
    submission_id: UUID,
    entity_type: str,
    entity_id: UUID,
    measurement_id: UUID,
    user_id: UUID,
    new_status: str,
    supersedes: UUID | None,
    supersede_reason: str | None,
    trust_delta: int,
    confidence_score: float,
    occurred_at: datetime,
    event_type: str,
    webhook_url: str | None,
    max_attempts: int | None = None,
    db: AsyncSession,
) -> None:
    """
    Build a ``StatusLedgerWebhookPayload`` and INSERT it into ``webhook_outbox``.

    Must be called within the same ``AsyncSession`` transaction as the
    ``status_ledger`` INSERT (Transactional Outbox pattern — Rule 11).

    ``webhook_url`` and ``max_attempts`` are **snapshotted** onto the row
    (ADR-DB-011) so the delivery worker never has to consult the project
    registry — later config changes do not retroactively redirect or extend
    events that are already queued.  ``max_attempts`` falls back to
    ``settings.WEBHOOK_MAX_ATTEMPTS`` when the project sets no budget.

    If ``webhook_url`` is None (e.g. project has no configured endpoint in
    dev/test) the function logs a debug message and returns without writing
    to the outbox, avoiding spurious rows in tests that don't configure URLs.
    """
    if not webhook_url:
        logger.debug(
            "No webhook_url configured for project '%s' — skipping outbox enqueue.",
            project_slug,
        )
        return

    payload = StatusLedgerWebhookPayload(
        event_id=ledger_entry_id,
        event_type=event_type,
        occurred_at=occurred_at,
        project_slug=project_slug,
        submission_id=submission_id,
        entity_type=entity_type,
        entity_id=entity_id,
        measurement_id=measurement_id,
        user_id=user_id,
        new_status=new_status,
        supersedes=supersedes,
        supersede_reason=supersede_reason,
        trust_delta=trust_delta,
        confidence_score=confidence_score,
    )

    entry = WebhookOutbox(
        id=uuid4(),
        submission_id=submission_id,
        event_type=event_type,
        payload=payload.model_dump(mode="json"),
        target_url=webhook_url,
        max_attempts=max_attempts or settings.WEBHOOK_MAX_ATTEMPTS,
        status=OutboxStatus.PENDING,
    )
    db.add(entry)
    await db.flush()

    logger.info(
        "Webhook enqueued",
        extra={
            "event_type": event_type,
            "submission_id": str(submission_id),
            "ledger_entry_id": str(ledger_entry_id),
            "webhook_url": webhook_url,
        },
    )


async def get_pending_entries(
    db: AsyncSession,
    *,
    limit: int | None = None,
    now: datetime | None = None,
) -> list[WebhookOutbox]:
    """
    Return outbox entries that are due for a delivery attempt, oldest first.

    "Due" means the entry is ``pending`` (never attempted) or ``failed``
    (attempted and awaiting its back-off window), and its ``next_retry_at``
    is either unset or already in the past.
    """
    cutoff = now or datetime.now(timezone.utc)
    stmt = (
        select(WebhookOutbox)
        .where(
            WebhookOutbox.status.in_([OutboxStatus.PENDING, OutboxStatus.FAILED]),
            (WebhookOutbox.next_retry_at.is_(None)) | (WebhookOutbox.next_retry_at <= cutoff),
        )
        .order_by(WebhookOutbox.created_at.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)

    result = await db.execute(stmt)
    return list(result.scalars().all())


def _is_postgresql(db: AsyncSession) -> bool:
    """Return True when the session is bound to PostgreSQL.

    Row-level locking hints are dialect-specific: ``FOR UPDATE SKIP LOCKED``
    is what makes concurrent workers safe on PostgreSQL, but SQLite (the test
    environment) has no such syntax.  Mirrors the guard rationale of ADR-DB-004.
    """
    bind = db.get_bind()
    return getattr(getattr(bind, "dialect", None), "name", "") == "postgresql"


@dataclass(frozen=True, slots=True)
class DeliveryTarget:
    """In-memory snapshot of a claimed outbox row, safe to use with no DB transaction open."""

    id: UUID
    submission_id: UUID
    event_type: str
    target_url: str
    payload: dict
    attempts: int


async def claim_batch(
    db: AsyncSession,
    *,
    limit: int,
    now: datetime | None = None,
) -> list[UUID]:
    """
    Atomically claim up to ``limit`` due entries for delivery.

    Claimed rows move to ``processing`` and have ``attempts`` incremented
    **before** any HTTP call is made.  Counting the attempt at claim time (not
    after the response) means a process killed mid-POST leaves a row that the
    stale-reclaimer either dead-letters (if the budget is exhausted) or
    requeues with its budget already consumed — so a poisoned endpoint can
    never drive an unbounded retry loop.

    On PostgreSQL the SELECT takes ``FOR UPDATE SKIP LOCKED`` so that multiple
    worker processes (``uvicorn --workers N``, replicated containers) partition
    the backlog instead of colliding on it.

    The caller is responsible for committing — see ``OutboxWorker.run_once``.
    """
    cutoff = now or datetime.now(timezone.utc)
    stmt = (
        select(WebhookOutbox.id)
        .where(
            WebhookOutbox.status.in_([OutboxStatus.PENDING, OutboxStatus.FAILED]),
            WebhookOutbox.attempts < WebhookOutbox.max_attempts,
            (WebhookOutbox.next_retry_at.is_(None)) | (WebhookOutbox.next_retry_at <= cutoff),
        )
        .order_by(WebhookOutbox.created_at.asc())
        .limit(limit)
    )
    if _is_postgresql(db):
        stmt = stmt.with_for_update(skip_locked=True)

    result = await db.execute(stmt)
    entry_ids = list(result.scalars().all())
    if not entry_ids:
        return []

    await db.execute(
        update(WebhookOutbox)
        .where(WebhookOutbox.id.in_(entry_ids))
        .values(
            status=OutboxStatus.PROCESSING,
            attempts=WebhookOutbox.attempts + 1,
            updated_at=cutoff,
        )
    )
    return entry_ids


async def load_delivery_targets(
    entry_ids: list[UUID],
    db: AsyncSession,
) -> list[DeliveryTarget]:
    """
    Materialise claimed entries into plain dataclasses preserving ``entry_ids`` order.

    Called inside the claim transaction so the worker can commit and release its
    database connection *before* performing any HTTP I/O.
    """
    if not entry_ids:
        return []

    result = await db.execute(
        select(WebhookOutbox).where(WebhookOutbox.id.in_(entry_ids))
    )
    by_id = {row.id: row for row in result.scalars().all()}
    targets: list[DeliveryTarget] = []
    for entry_id in entry_ids:
        row = by_id.get(entry_id)
        if row is None or row.status == OutboxStatus.DELIVERED:
            continue
        targets.append(
            DeliveryTarget(
                id=row.id,
                submission_id=row.submission_id,
                event_type=row.event_type,
                target_url=row.target_url,
                payload=row.payload,
                attempts=row.attempts,
            )
        )
    return targets


async def reclaim_stale_processing(
    db: AsyncSession,
    *,
    stale_after_seconds: int | None = None,
    now: datetime | None = None,
) -> int:
    """
    Recover entries stuck in ``processing`` and return how many were recovered.

    An entry is stranded when the worker dies between claiming it and recording
    the delivery outcome.  Because ``get_pending_entries``/``claim_batch`` only
    consider ``pending`` and ``failed``, nothing else would ever pick it up
    again — this is the sole crash-recovery mechanism for the outbox.

    Entries whose attempt budget was already exhausted by the crashed claim
    (``attempts >= max_attempts``) transition directly to ``dead`` rather than
    ``failed``, ensuring a poison-pill crash cannot exceed ``max_attempts``.
    """
    cutoff_age = (
        settings.WEBHOOK_STALE_PROCESSING_SECONDS
        if stale_after_seconds is None
        else stale_after_seconds
    )
    moment = now or datetime.now(timezone.utc)
    cutoff = moment - timedelta(seconds=cutoff_age)

    dead_result = await db.execute(
        update(WebhookOutbox)
        .where(
            WebhookOutbox.status == OutboxStatus.PROCESSING,
            WebhookOutbox.updated_at < cutoff,
            WebhookOutbox.attempts >= WebhookOutbox.max_attempts,
        )
        .values(
            status=OutboxStatus.DEAD,
            next_retry_at=None,
            last_error="Dead: worker crashed or timed out on final delivery attempt.",
            updated_at=moment,
        )
    )
    dead_count = dead_result.rowcount or 0

    requeue_result = await db.execute(
        update(WebhookOutbox)
        .where(
            WebhookOutbox.status == OutboxStatus.PROCESSING,
            WebhookOutbox.updated_at < cutoff,
            WebhookOutbox.attempts < WebhookOutbox.max_attempts,
        )
        .values(
            status=OutboxStatus.FAILED,
            next_retry_at=moment,
            last_error="Reclaimed: worker crashed or timed out mid-delivery.",
            updated_at=moment,
        )
    )
    requeued_count = requeue_result.rowcount or 0

    if dead_count:
        logger.error(
            "Dead-lettered stale outbox entries (attempt budget exhausted)",
            extra={"dead": dead_count, "stale_after_seconds": cutoff_age},
        )
    if requeued_count:
        logger.warning(
            "Reclaimed stale outbox entries",
            extra={"reclaimed": requeued_count, "stale_after_seconds": cutoff_age},
        )
    return dead_count + requeued_count


async def post_webhook(
    target: DeliveryTarget,
    *,
    client: httpx.AsyncClient,
) -> tuple[bool, str | None]:
    """
    Perform the outbound HTTP POST for ``target`` with **no** database session.

    Returns ``(True, None)`` on any 2xx response, or ``(False, error_message)``
    on a non-2xx status or ``httpx.HTTPError``.  Catches ``httpx.HTTPError``
    narrowly so programming bugs surface instead of being swallowed as delivery
    failures.
    """
    try:
        response = await client.post(
            target.target_url,
            json=target.payload,
            headers={
                "X-Winnow-Event": target.event_type,
                "X-Winnow-Delivery": str(target.id),
            },
        )
    except httpx.HTTPError as exc:
        return False, f"{type(exc).__name__}: {exc}"

    if response.is_success:
        logger.info(
            "Webhook delivered",
            extra={
                "entry_id": str(target.id),
                "submission_id": str(target.submission_id),
                "event_type": target.event_type,
                "status_code": response.status_code,
                "attempt": target.attempts,
            },
        )
        return True, None

    return False, f"HTTP {response.status_code}: {response.text}"


async def record_delivery_outcome(
    entry_id: UUID,
    *,
    succeeded: bool,
    error: str | None,
    db: AsyncSession,
) -> bool:
    """
    Persist the delivery outcome for a claimed entry in a short DB write.

    Transitions:
    * ``succeeded=True``            → ``delivered``
    * Failure, budget remaining     → ``failed`` with a jittered ``next_retry_at``
    * Failure, budget exhausted     → ``dead``

    Returns True only when the entry transitioned to ``delivered``.
    """
    entry = await db.get(WebhookOutbox, entry_id)
    if entry is None or entry.status == OutboxStatus.DELIVERED:
        return False

    if succeeded:
        entry.status = OutboxStatus.DELIVERED
        entry.last_error = None
        await db.flush()
        return True

    return await _record_failure(entry, error or "Unknown delivery error", db=db)


async def deliver_entry(
    entry_id: UUID,
    *,
    client: httpx.AsyncClient,
    db: AsyncSession,
) -> bool:
    """
    Deliver a single claimed outbox entry and record the terminal state.

    Convenience wrapper combining target loading, ``post_webhook``, and
    ``record_delivery_outcome`` for direct callers.  ``OutboxWorker.run_once``
    invokes those phases separately so no database transaction is held open
    across network I/O.
    """
    targets = await load_delivery_targets([entry_id], db)
    if not targets:
        return False

    succeeded, error = await post_webhook(targets[0], client=client)
    return await record_delivery_outcome(
        entry_id, succeeded=succeeded, error=error, db=db
    )


async def _record_failure(entry: WebhookOutbox, error: str, *, db: AsyncSession) -> bool:
    """Apply the failure half of the delivery state machine to ``entry``."""
    entry.last_error = _truncate_error(error)

    if entry.attempts >= entry.max_attempts:
        entry.status = OutboxStatus.DEAD
        logger.error(
            "Webhook permanently failed (dead)",
            extra={
                "entry_id": str(entry.id),
                "attempts": entry.attempts,
                "max_attempts": entry.max_attempts,
                "error": entry.last_error,
            },
        )
    else:
        entry.status = OutboxStatus.FAILED
        entry.next_retry_at = compute_next_retry(entry.attempts)
        logger.warning(
            "Webhook delivery failed — will retry",
            extra={
                "entry_id": str(entry.id),
                "attempt": entry.attempts,
                "next_retry_at": entry.next_retry_at.isoformat(),
                "error": entry.last_error,
            },
        )

    await db.flush()
    return False
