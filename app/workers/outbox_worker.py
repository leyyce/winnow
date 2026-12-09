"""
Outbox delivery worker — the async task loop behind the Transactional Outbox.

Enqueueing a webhook is synchronous and transactional (Rule 11): the outbox row
and the ``status_ledger`` row commit together, so an event can never be lost by
a failed HTTP call.  This module is the other half — the loop that drains those
rows and actually POSTs them to the client's callback URL.

Why an in-process asyncio task rather than Celery/RQ + Redis
-------------------------------------------------------------
The queue is already the database, and it is already transactional.  A broker
would add a second durable store to operate, a second process type to deploy,
and a genuine consistency problem (a broker enqueue cannot join the ledger's
transaction) in exchange for throughput this workload does not need.  Full
rationale, rejected alternatives, and accepted consequences:
docs/architecture/02_architecture_patterns.md §5b.

Cycle structure (``run_once``)
--------------------------------
    reclaim stale 'processing'  → commit
    claim a batch → 'processing' → commit      ← before any network I/O
    per entry: POST, record outcome → commit   ← one commit per entry

The session is acquired *inside* ``run_once``, not around ``run_forever``, so an
idle worker does not pin one of the engine's five pooled connections while it
sleeps.  Entries are delivered sequentially: ``AsyncSession`` is not safe for
concurrent use, and fanning out with ``asyncio.gather`` over one session raises
``MissingGreenlet``.  Bounded concurrency would need a session per task — a
documented follow-up, not a Sprint 6 requirement.

References
----------
* Architecture: docs/architecture/02_architecture_patterns.md §5b
* API contract: docs/architecture/03_api_contracts.md §10.3
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import session_scope
from app.services import webhook_service

logger = logging.getLogger(__name__)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


@dataclass(frozen=True, slots=True)
class OutboxCycleResult:
    """Outcome counters for a single ``run_once`` pass."""

    reclaimed: int = 0
    claimed: int = 0
    delivered: int = 0
    failed: int = 0

    @property
    def is_idle(self) -> bool:
        """True when the cycle found no work at all."""
        return self.reclaimed == 0 and self.claimed == 0


class OutboxWorker:
    """
    Polls ``webhook_outbox`` and delivers due entries to client callback URLs.

    Every collaborator is injectable so the loop can be driven deterministically
    from tests: ``session_factory`` swaps in the in-memory SQLite session, and
    ``client`` swaps in an ``httpx.MockTransport`` client. When no client is
    supplied the worker creates and owns one, reusing its connection pool for
    the worker's entire lifetime.
    """

    def __init__(
        self,
        *,
        session_factory: SessionFactory = session_scope,
        client: httpx.AsyncClient | None = None,
        poll_interval_seconds: float | None = None,
        batch_size: int | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._client = client
        self._owns_client = client is None
        self._poll_interval = (
            settings.WEBHOOK_WORKER_POLL_INTERVAL_SECONDS
            if poll_interval_seconds is None
            else poll_interval_seconds
        )
        self._batch_size = (
            settings.WEBHOOK_WORKER_BATCH_SIZE if batch_size is None else batch_size
        )

    # ── Client lifetime ───────────────────────────────────────────────────────

    def _get_client(self) -> httpx.AsyncClient:
        """Return the HTTP client, creating an owned one on first use."""
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=settings.WEBHOOK_DELIVERY_TIMEOUT_SECONDS
            )
        return self._client

    async def aclose(self) -> None:
        """Close the HTTP client if this worker created it."""
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    # ── Cycle ─────────────────────────────────────────────────────────────────

    async def run_once(self) -> OutboxCycleResult:
        """
        Run one reclaim → claim → deliver cycle and return its counters.

        Each phase commits before the next begins; in particular the claim
        commits *before* any HTTP request, so a slow or hanging endpoint never
        holds a database connection or blocks concurrent writers.
        """
        client = self._get_client()

        async with self._session_factory() as db:
            reclaimed = await webhook_service.reclaim_stale_processing(db)
            await db.commit()

            entry_ids = await webhook_service.claim_batch(db, limit=self._batch_size)
            targets = await webhook_service.load_delivery_targets(entry_ids, db)
            await db.commit()

            delivered = 0
            for target in targets:
                # Deliver defensively: one poisoned entry must not abort the batch.
                # The claim transaction above has already committed, so no DB
                # transaction or connection is held open during HTTP I/O.
                try:
                    succeeded, error = await webhook_service.post_webhook(
                        target, client=client
                    )
                    if await webhook_service.record_delivery_outcome(
                        target.id, succeeded=succeeded, error=error, db=db
                    ):
                        delivered += 1
                    await db.commit()
                except Exception:
                    await db.rollback()
                    logger.exception(
                        "Unexpected error delivering outbox entry",
                        extra={"entry_id": str(target.id)},
                    )

        result = OutboxCycleResult(
            reclaimed=reclaimed,
            claimed=len(entry_ids),
            delivered=delivered,
            failed=len(entry_ids) - delivered,
        )
        if not result.is_idle:
            logger.info(
                "Outbox cycle complete",
                extra={
                    "reclaimed": result.reclaimed,
                    "claimed": result.claimed,
                    "delivered": result.delivered,
                    "failed": result.failed,
                },
            )
        return result

    async def run_forever(self) -> None:
        """
        Poll until cancelled.

        A failing cycle is logged and retried on the next tick rather than
        killing the loop — a transient DB outage must not permanently disable
        webhook delivery for the life of the process.  ``asyncio.CancelledError``
        derives from ``BaseException``, so the ``except Exception`` guard below
        does *not* swallow it and shutdown remains prompt.
        """
        logger.info(
            "Outbox worker started",
            extra={
                "poll_interval_seconds": self._poll_interval,
                "batch_size": self._batch_size,
            },
        )
        try:
            while True:
                try:
                    await self.run_once()
                except Exception:
                    logger.exception("Outbox delivery cycle failed — retrying next tick")
                await asyncio.sleep(self._poll_interval)
        finally:
            await self.aclose()
            logger.info("Outbox worker stopped")


__all__ = ["OutboxCycleResult", "OutboxWorker"]
