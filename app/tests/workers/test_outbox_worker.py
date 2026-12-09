"""
Integration tests for the outbox delivery worker (``app/workers/outbox_worker.py``).

Drives full delivery cycles against the in-memory SQLite database with an
``httpx.MockTransport`` client injected in place of real network I/O, covering:

* the success path and the two failure paths (non-2xx and transport error)
* attempt-budget exhaustion → ``dead``
* the outbound header/body contract from 03_api_contracts.md §10.1
* batching, idempotence, and crash recovery
* cooperative cancellation of ``run_forever`` (lifespan shutdown)
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.webhook_outbox import OutboxStatus
from app.tests.conftest import _ok_response, _outbox_entry, _seed_submission
from app.workers.outbox_worker import OutboxCycleResult, OutboxWorker

_NOW = datetime(2026, 7, 28, 12, 0, tzinfo=timezone.utc)


def _fail_with(status_code: int, body: str = "upstream exploded"):
    """Return a responder that always answers with the given error status."""

    def _responder(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, text=body)

    return _responder


def _raise_transport_error(_request: httpx.Request) -> httpx.Response:
    """Responder simulating a DNS/connect failure."""
    raise httpx.ConnectError("connection refused")


# ── Successful delivery ───────────────────────────────────────────────────────

async def test_successful_delivery_marks_entry_delivered(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A 2xx acknowledgement terminates the entry in the delivered state."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    result = await worker.run_once()

    assert result.delivered == 1
    assert result.failed == 0
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DELIVERED
    assert entry.attempts == 1
    assert entry.last_error is None


@pytest.mark.parametrize("status_code", [200, 201, 202, 204])
async def test_any_2xx_counts_as_acknowledged(
    db_session: AsyncSession, session_factory, mock_webhook_transport, status_code: int
) -> None:
    """The contract accepts any 2xx as acknowledgement, not just 200."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory,
        client=make_client(lambda _r: httpx.Response(status_code)),
    )
    await worker.run_once()

    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DELIVERED


async def test_delivery_posts_to_snapshotted_target_url(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Delivery targets the URL frozen on the row, not a live registry lookup."""
    make_client, captured = mock_webhook_transport
    await _outbox_entry(db_session, target_url="https://elsewhere.example.org/inbox")

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    await worker.run_once()

    assert len(captured) == 1
    assert str(captured[0].url) == "https://elsewhere.example.org/inbox"


async def test_delivery_sends_contract_headers(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """X-Winnow-Event and X-Winnow-Delivery are sent per 03_api_contracts.md §10.1."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(db_session, event_type="submission.rejected")

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    await worker.run_once()

    request = captured[0]
    assert request.headers["X-Winnow-Event"] == "submission.rejected"
    assert request.headers["X-Winnow-Delivery"] == str(entry.id)
    assert request.headers["content-type"] == "application/json"


async def test_delivery_sends_stored_payload_verbatim(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """The request body is exactly the payload committed with the ledger entry."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    await worker.run_once()

    assert json.loads(captured[0].content) == entry.payload


# ── Failure paths ─────────────────────────────────────────────────────────────

async def test_non_2xx_schedules_retry(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A server error leaves the entry failed with a future retry timestamp."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_fail_with(500))
    )
    result = await worker.run_once()

    assert result.delivered == 0
    assert result.failed == 1
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.FAILED
    assert entry.attempts == 1
    assert entry.next_retry_at is not None
    assert "HTTP 500" in entry.last_error


async def test_transport_error_schedules_retry(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A connection failure is recorded by exception type and retried."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_raise_transport_error)
    )
    await worker.run_once()

    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.FAILED
    assert "ConnectError" in entry.last_error


async def test_final_attempt_moves_entry_to_dead(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Exhausting the snapshotted attempt budget is terminal — no further retry."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session, attempts=2, max_attempts=3)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_fail_with(503))
    )
    await worker.run_once()

    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DEAD
    assert entry.attempts == 3
    assert entry.next_retry_at is None


async def test_dead_entry_is_never_retried(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A dead-lettered entry is excluded from all subsequent cycles."""
    make_client, captured = mock_webhook_transport
    await _outbox_entry(db_session, status=OutboxStatus.DEAD, attempts=5)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    result = await worker.run_once()

    assert result == OutboxCycleResult()
    assert captured == []


async def test_repeated_failures_exhaust_budget_over_cycles(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Retries consume exactly max_attempts deliveries before dead-lettering."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(db_session, max_attempts=3)
    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_fail_with(500))
    )

    for _ in range(3):
        # Clear the back-off so the next cycle sees the entry as due.
        await worker.run_once()
        await db_session.refresh(entry)
        entry.next_retry_at = None
        await db_session.commit()

    assert len(captured) == 3
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DEAD


async def test_last_error_is_truncated(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A verbose error page cannot bloat the row beyond the configured limit."""
    make_client, _ = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory,
        client=make_client(_fail_with(500, body="x" * 5000)),
    )
    await worker.run_once()

    await db_session.refresh(entry)
    assert len(entry.last_error) == settings.WEBHOOK_LAST_ERROR_MAX_CHARS


# ── Batching and idle cycles ──────────────────────────────────────────────────

async def test_cycle_processes_at_most_batch_size(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A backlog is drained in batch-sized chunks, bounding per-cycle work."""
    make_client, captured = mock_webhook_transport
    submission = await _seed_submission(db_session)
    for i in range(7):
        await _outbox_entry(
            db_session, submission=submission, created_at=_NOW - timedelta(minutes=10 - i)
        )

    worker = OutboxWorker(
        session_factory=session_factory,
        client=make_client(_ok_response),
        batch_size=3,
    )
    result = await worker.run_once()

    assert result.claimed == 3
    assert result.delivered == 3
    assert len(captured) == 3


async def test_backlog_drains_over_successive_cycles(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Repeated cycles eventually deliver the whole backlog, then go idle."""
    make_client, captured = mock_webhook_transport
    submission = await _seed_submission(db_session)
    for i in range(5):
        await _outbox_entry(
            db_session, submission=submission, created_at=_NOW - timedelta(minutes=10 - i)
        )

    worker = OutboxWorker(
        session_factory=session_factory,
        client=make_client(_ok_response),
        batch_size=2,
    )
    for _ in range(3):
        await worker.run_once()

    assert len(captured) == 5
    assert (await worker.run_once()).is_idle


async def test_idle_cycle_makes_no_requests(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """An empty outbox produces a zeroed result and no network traffic."""
    make_client, captured = mock_webhook_transport

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    result = await worker.run_once()

    assert result.is_idle
    assert result == OutboxCycleResult()
    assert captured == []


async def test_delivered_entry_is_not_redelivered(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Delivery is idempotent across cycles — a delivered entry is never re-sent."""
    make_client, captured = mock_webhook_transport
    await _outbox_entry(db_session)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    await worker.run_once()
    await worker.run_once()

    assert len(captured) == 1


async def test_one_failing_entry_does_not_block_the_batch(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """Per-entry outcomes are independent; a failure does not abort the cycle."""
    make_client, captured = mock_webhook_transport
    submission = await _seed_submission(db_session)
    bad = await _outbox_entry(
        db_session,
        submission=submission,
        target_url="https://bad.example.com/hook",
        created_at=_NOW - timedelta(minutes=5),
    )
    good = await _outbox_entry(
        db_session,
        submission=submission,
        target_url="https://good.example.com/hook",
        created_at=_NOW - timedelta(minutes=4),
    )

    def _responder(request: httpx.Request) -> httpx.Response:
        if "bad" in str(request.url):
            return httpx.Response(500, text="nope")
        return _ok_response(request)

    worker = OutboxWorker(session_factory=session_factory, client=make_client(_responder))
    result = await worker.run_once()

    assert len(captured) == 2
    assert result.delivered == 1
    assert result.failed == 1
    await db_session.refresh(bad)
    await db_session.refresh(good)
    assert bad.status == OutboxStatus.FAILED
    assert good.status == OutboxStatus.DELIVERED


# ── Crash recovery ────────────────────────────────────────────────────────────

async def test_cycle_reclaims_and_redelivers_stranded_entry(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """An entry stranded in processing by a crash is recovered by a later cycle."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=1,
        updated_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    result = await worker.run_once()

    assert result.reclaimed == 1
    assert result.delivered == 1
    assert len(captured) == 1
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DELIVERED
    # The crashed attempt is still counted — the budget is not silently refunded.
    assert entry.attempts == 2


async def test_cycle_dead_letters_stranded_final_attempt_without_exceeding_budget(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """A crash on the final attempt moves the entry straight to dead with zero extra POSTs."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(
        db_session,
        status=OutboxStatus.PROCESSING,
        attempts=3,
        max_attempts=3,
        updated_at=datetime.now(timezone.utc) - timedelta(hours=2),
    )

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_ok_response)
    )
    result = await worker.run_once()

    assert result.reclaimed == 1
    assert result.claimed == 0
    assert result.delivered == 0
    assert captured == []
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DEAD
    assert entry.attempts == 3


async def test_no_database_transaction_is_open_during_http_post(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """The claim transaction must commit before the HTTP POST starts (ADR §5b)."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(db_session)
    in_tx_during_post: list[bool] = []

    def _inspecting_responder(request: httpx.Request) -> httpx.Response:
        in_tx_during_post.append(db_session.in_transaction())
        return _ok_response(request)

    worker = OutboxWorker(
        session_factory=session_factory, client=make_client(_inspecting_responder)
    )
    result = await worker.run_once()

    assert result.delivered == 1
    assert len(captured) == 1
    assert in_tx_during_post == [False]
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DELIVERED


# ── run_forever lifecycle ─────────────────────────────────────────────────────

async def test_run_forever_delivers_then_cancels_cleanly(
    db_session: AsyncSession, session_factory, mock_webhook_transport
) -> None:
    """The loop polls until cancelled and shuts down without raising."""
    make_client, captured = mock_webhook_transport
    entry = await _outbox_entry(db_session)

    # Cancellation must be deterministic. Waiting on `captured` is not enough:
    # the request is recorded during the POST, while the worker still has to
    # write the outcome and commit — cancelling in that window breaks the
    # shared test session. Signalling from the session scope's exit instead
    # guarantees the cycle's database work is fully finished, and the long poll
    # interval guarantees the worker is then parked in asyncio.sleep.
    cycle_done = asyncio.Event()

    @asynccontextmanager
    async def _tracking_factory():
        async with session_factory() as db:
            yield db
        cycle_done.set()

    worker = OutboxWorker(
        session_factory=_tracking_factory,
        client=make_client(_ok_response),
        poll_interval_seconds=30.0,
    )
    task = asyncio.create_task(worker.run_forever())
    await asyncio.wait_for(cycle_done.wait(), timeout=5.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert task.cancelled()
    assert len(captured) == 1
    await db_session.refresh(entry)
    assert entry.status == OutboxStatus.DELIVERED


async def test_run_forever_survives_a_failing_cycle(
    db_session: AsyncSession, mock_webhook_transport
) -> None:
    """A crashing cycle is logged and retried rather than killing the loop."""
    make_client, _ = mock_webhook_transport
    calls = {"n": 0}

    def _exploding_factory():
        calls["n"] += 1
        raise RuntimeError("database unavailable")

    worker = OutboxWorker(
        session_factory=_exploding_factory,
        client=make_client(_ok_response),
        poll_interval_seconds=0.01,
    )
    task = asyncio.create_task(worker.run_forever())
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Still ticking after the first failure — the loop was not killed.
    assert calls["n"] > 1


async def test_worker_closes_only_clients_it_owns(mock_webhook_transport) -> None:
    """An injected client outlives the worker; an owned one is closed."""
    make_client, _ = mock_webhook_transport
    injected = make_client(_ok_response)

    worker = OutboxWorker(client=injected)
    await worker.aclose()

    assert not injected.is_closed
