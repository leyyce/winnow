"""
Project ORM model — identity, credentials, and operational configuration.

Winnow splits a project's configuration in two (ADR-DB-012):

* **Behaviour** — payload schema, scoring rules and weights, thresholds,
  governance tiers — lives in code, in a ``ProjectBuilder`` under
  ``app/registry/projects/``, where it is type-checked and reviewable in git.
* **Identity and operational config** — this table — so a key can be rotated, a
  webhook re-pointed, or a project suspended without a redeploy.

Three identifiers, deliberately distinct
-----------------------------------------
``id``            UUID, internal, immutable. What ``submissions`` references.
``slug``          Stable human-readable identifier, e.g. ``'tree-app'``. Sent by
                  clients as ``metadata.project_slug`` and used to key the code
                  registry. **Mutable** — renaming a project changes only this,
                  leaving every historical submission correctly attributed.
``display_name``  A label for humans, e.g. ``'Tree App'``. Never an identifier.

Why not the client's domain?
----------------------------
Rule 5 forbids tables for data another system owns (trees, users) because a copy
would drift from the system of record.  No other system has the concept of "a
project registered with Winnow": the client stores a *reference* to this row, not
a copy of it, so there is nothing to drift against.  Winnow sits on both sides of
this relationship by design — that is the boundary, not a leak in it.

Mutability
----------
This is the second table in Winnow that is ``UPDATE``d, alongside
``webhook_outbox`` (Rule 10).  Both are operational state, not domain data and
not an audit trail: rotating a key, renaming a project, or suspending one is a
configuration change, and preserving superseded credentials would be a liability
rather than a record.

Projects are **not deletable while submissions reference them** — the foreign key
on ``submissions.project_id`` is ``ON DELETE RESTRICT``.  Keeping the data means
keeping the project it belongs to.

References
----------
* Database design: docs/architecture/05_database_design.md — ADR-DB-012
* Slug format:     app/core/slug.py
* API contract:    docs/architecture/03_api_contracts.md §0
"""
from __future__ import annotations

import uuid
from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, Integer
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin


class Project(Base, TimestampMixin):
    """A project registered with Winnow: its identity and operational config."""

    __tablename__ = "projects"

    # Internal identity. Never leaves Winnow; referenced by submissions so that
    # renaming a project cannot require touching the append-only ledger.
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)

    # Stable public identifier. UNIQUE because it is what clients authenticate
    # against and what the code registry is keyed by.
    slug: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)

    # ── Descriptive metadata (no behavioural effect) ─────────────────────────
    display_name: Mapped[str] = mapped_column(sa.Text, nullable=False)
    description: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    contact_email: Mapped[str | None] = mapped_column(sa.Text, nullable=True)

    # ── Credentials ──────────────────────────────────────────────────────────
    # UNIQUE is the collision guard: two projects cannot share a key, enforced
    # by the database rather than by in-memory bookkeeping.
    api_key_hash: Mapped[str] = mapped_column(sa.Text, nullable=False, unique=True)
    # Non-secret identifier for listings, e.g. 'wnw_xY3kQ2mP'.
    api_key_prefix: Mapped[str] = mapped_column(sa.Text, nullable=False)
    api_key_created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    # ── Operational configuration ────────────────────────────────────────────
    # False suspends API access without deleting the project or its history.
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # NULL means no callback endpoint configured — webhook_service skips the
    # outbox enqueue entirely rather than inventing a placeholder URL.
    webhook_url: Mapped[str | None] = mapped_column(sa.Text, nullable=True)
    # NULL falls back to settings.WEBHOOK_MAX_ATTEMPTS (Rule 3).
    webhook_max_attempts: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # True when the row was generated automatically at startup rather than by an
    # operator — such keys are insecure by construction and warned about.
    auto_provisioned: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )

    # NOTE: the slug-format CHECK constraint (``ck_projects_slug_format``, named
    # ``slug_format`` before the metadata naming convention prefixes it) is
    # declared in the Alembic migration rather than here. It uses PostgreSQL's
    # ``~`` regex operator, which SQLite — the test database — cannot parse, and
    # a CheckConstraint has no ``with_variant`` escape hatch. Since migrations
    # only ever run against PostgreSQL this costs nothing: the application
    # validates every write via ``app/core/slug.py``, and the constraint is the
    # backstop for hand-written SQL in production.
    #
    # The keyword guard (``class``, ``import``, …) is necessarily
    # application-level — SQL cannot know what a Python keyword is.

    def __repr__(self) -> str:
        return (
            f"<Project id={self.id!s} slug={self.slug!r} "
            f"key={self.api_key_prefix!r} active={self.is_active!r}>"
        )


__all__ = ["Project"]
