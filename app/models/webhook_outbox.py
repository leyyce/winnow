"""
WebhookOutbox ORM model.
Implements the Transactional Outbox Pattern (ADR-DB-006, Rule 11).
When a submission is auto-finalized by the governance engine, a row is
inserted into this table within the *same* database transaction as the
status update.  A background poller then reads pending rows and delivers
HTTP callbacks to the client system.
The ``status`` lifecycle: pending → processing → delivered | failed → dead.
``SELECT … FOR UPDATE SKIP LOCKED`` on the poller query prevents concurrent
workers from picking up the same row.
References
----------
* Database design: docs/architecture/05_database_design.md §1.6, ADR-DB-006, ADR-DB-011
* Outbox worker:   docs/architecture/02_architecture_patterns.md §5b
"""
from __future__ import annotations

import uuid
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING

import sqlalchemy as sa
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import JSON

from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.submission import Submission


class OutboxStatus(StrEnum):
    """Delivery lifecycle states for a webhook outbox entry."""

    PENDING = "pending"
    PROCESSING = "processing"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD = "dead"


class WebhookOutbox(Base, TimestampMixin):
    """
    Persistent webhook delivery record (Transactional Outbox Pattern).

    ``payload`` holds the full serialised webhook event body and ``target_url``
    the destination, so the poller can deliver an entry without reconstructing
    any state from other tables or from the in-memory project registry.  Both
    are snapshots taken at enqueue time: re-pointing a project's ``webhook_url``
    never silently redirects an in-flight backlog (ADR-DB-011).  ``target_url``
    is NOT NULL — an entry with nowhere to go could never be delivered.

    ``next_retry_at`` drives the retry schedule; the poller filters on
    ``next_retry_at <= now()`` to avoid hammering unavailable endpoints.

    ``max_attempts`` comes from the project config (Rule 3) and is
    snapshotted here at creation time.
    """

    __tablename__ = "webhook_outbox"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    submission_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("submissions.submission_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    event_type: Mapped[str] = mapped_column(sa.Text, nullable=False)

    # Full serialised webhook event body
    payload: Mapped[dict] = mapped_column(
        JSONB().with_variant(JSON(), "sqlite"),
        nullable=False,
    )
    # Snapshot of the project's webhook_url at enqueue time (ADR-DB-011).
    # NOT NULL: an entry with no destination is undeliverable by definition, so
    # the invariant belongs in the schema rather than in a runtime guard.
    target_url: Mapped[str] = mapped_column(sa.Text, nullable=False)
    status: Mapped[str] = mapped_column(
        sa.Text,
        nullable=False,
        default=OutboxStatus.PENDING,
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Snapshotted at creation time from project config (Rule 3)
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    # NULL means "deliver immediately"; set to future time on retry back-off
    next_retry_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
        default=None,
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ── Table-level indexes and constraints ──────────────────────────────────
    __table_args__ = (
        # Poller query: pending/failed rows ready for delivery
        Index(
            "ix_webhook_outbox_status_retry",
            "status",
            "next_retry_at",
        ),
        CheckConstraint(
            "status IN ('pending', 'processing', 'delivered', 'failed', 'dead')",
            name="ck_webhook_outbox_status",
        ),
    )

    # ── Relationship ──────────────────────────────────────────────────────────
    submission: Mapped[Submission] = relationship(
        "Submission",
        back_populates="outbox_events",
    )

    def __repr__(self) -> str:
        return (
            f"<WebhookOutbox id={self.id!s} "
            f"submission_id={self.submission_id!s} status={self.status!r}>"
        )


__all__ = ["OutboxStatus", "WebhookOutbox"]
