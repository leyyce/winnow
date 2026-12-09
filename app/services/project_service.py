"""
Project service — identity, credentials, and operational config.

Owns everything about the ``projects`` table: key generation and verification,
authentication lookups, and the CRUD the ``winnow`` CLI drives.  Behavioural
configuration (payload schema, scoring rules, governance tiers) is *not* here —
that lives in code, in the project registry.

Two lookup paths, deliberately distinct (ADR-DB-012)
-----------------------------------------------------
``get_by_slug``  for values arriving on the wire and for the code registry.
``get_by_id``    for resolving a stored ``submissions.project_id`` back to a
                 project. Submissions reference the immutable UUID, which is
                 what makes ``rename`` possible without touching the ledger.

Key handling
------------
A key is ``wnw_`` + ``secrets.token_urlsafe(32)`` and is stored **only** as a
SHA-256 digest.  The plaintext is returned once by the function that generates it
and is unrecoverable afterwards.

Plain SHA-256 rather than bcrypt/argon2 is deliberate.  Those algorithms are
designed to be slow because human-chosen passwords have little entropy and must
resist offline guessing.  An API key here is 256 bits from a CSPRNG — there is
nothing to guess, so a slow KDF buys no security while destroying the indexed
O(1) lookup by forcing a per-row scan on every authenticated request.  This is
the same reasoning behind GitHub- and Stripe-style tokens.

Service contract
----------------
Every function receives a session and ``flush()``es; none commit.  The caller
owns the transaction boundary — ``get_db`` for requests, ``session_scope`` for
the CLI and startup provisioning.

References
----------
* Database design: docs/architecture/05_database_design.md — ADR-DB-012
* API contract:    docs/architecture/03_api_contracts.md §0
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import datetime, timezone
from urllib.parse import urlparse
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ProjectNotFoundError
from app.core.slug import validate_slug
from app.models.project import Project

logger = logging.getLogger(__name__)

# Recognisable, greppable prefix on every issued key.
_KEY_PREFIX = "wnw_"
# Characters of the key retained in plaintext for identification in listings.
# Long enough to be unambiguous, far too short to be usable.
_DISPLAY_PREFIX_LENGTH = 12


# ── Key primitives ────────────────────────────────────────────────────────────

def generate_api_key() -> tuple[str, str, str]:
    """
    Mint a new API key.

    Returns ``(full_key, key_hash, display_prefix)``.  The full key is the only
    time the plaintext exists — the caller must surface it to the operator
    immediately, because it cannot be recovered from the stored hash.
    """
    full_key = f"{_KEY_PREFIX}{secrets.token_urlsafe(32)}"
    return full_key, hash_api_key(full_key), full_key[:_DISPLAY_PREFIX_LENGTH]


def hash_api_key(api_key: str) -> str:
    """Return the SHA-256 hex digest used to store and look up ``api_key``."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _validate_webhook_url(webhook_url: str | None) -> None:
    """Reject a non-HTTP(S) callback URL or one without a host. ``None`` means 'no callbacks'."""
    if webhook_url is None:
        return
    parsed = urlparse(webhook_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            f"webhook_url must be a valid HTTP/HTTPS URL with a host. Got: '{webhook_url}'"
        )


def _validate_max_attempts(webhook_max_attempts: int | None) -> None:
    """Reject an attempt budget that would dead-letter every event immediately."""
    if webhook_max_attempts is not None and webhook_max_attempts < 1:
        raise ValueError(
            f"webhook_max_attempts must be >= 1 when set. Got: {webhook_max_attempts}"
        )


# ── Queries ───────────────────────────────────────────────────────────────────

async def authenticate(api_key: str, db: AsyncSession) -> Project | None:
    """
    Return the project owning ``api_key``, or ``None`` if no project does.

    Looks up the digest, never the plaintext.  An **inactive** project is still
    returned — the caller distinguishes "unknown key" from "suspended project",
    which are different HTTP responses (401 vs 403).
    """
    if not api_key:
        return None

    result = await db.execute(
        select(Project).where(Project.api_key_hash == hash_api_key(api_key))
    )
    return result.scalar_one_or_none()


async def get_by_slug(slug: str, db: AsyncSession) -> Project | None:
    """Return the project with this ``slug``, or ``None``.

    The slug is what arrives on the wire and what keys the code registry, so
    this is the lookup used on the request path.
    """
    result = await db.execute(select(Project).where(Project.slug == slug))
    return result.scalar_one_or_none()


async def get_by_id(project_id: UUID, db: AsyncSession) -> Project | None:
    """Return the project with this UUID, or ``None``.

    Used when resolving a stored ``submissions.project_id`` back to a project —
    for scope checks and for putting the slug into a response.
    """
    return await db.get(Project, project_id)


async def require_by_slug(slug: str, db: AsyncSession) -> Project:
    """Return the project with this ``slug`` or raise ``ProjectNotFoundError``."""
    project = await get_by_slug(slug, db)
    if project is None:
        raise ProjectNotFoundError(slug)
    return project


async def list_projects(db: AsyncSession) -> list[Project]:
    """Return every project, ordered by slug."""
    result = await db.execute(select(Project).order_by(Project.slug.asc()))
    return list(result.scalars().all())


# ── Mutations ─────────────────────────────────────────────────────────────────

async def create_project(
    slug: str,
    *,
    display_name: str | None = None,
    description: str | None = None,
    contact_email: str | None = None,
    webhook_url: str | None = None,
    webhook_max_attempts: int | None = None,
    auto_provisioned: bool = False,
    db: AsyncSession,
) -> tuple[Project, str]:
    """
    Create a project with this ``slug`` and mint its first API key.

    Returns ``(project, full_api_key)`` — the plaintext key is returned here and
    nowhere else.

    ``validate_slug`` runs first, so the CLI, the API, and startup
    auto-provisioning all inherit the same format rules.
    """
    validate_slug(slug)
    if await get_by_slug(slug, db) is not None:
        raise ValueError(f"Project {slug!r} already exists.")

    _validate_webhook_url(webhook_url)
    _validate_max_attempts(webhook_max_attempts)

    full_key, key_hash, prefix = generate_api_key()
    project = Project(
        id=uuid4(),
        slug=slug,
        display_name=display_name or slug,
        description=description,
        contact_email=contact_email,
        api_key_hash=key_hash,
        api_key_prefix=prefix,
        api_key_created_at=datetime.now(timezone.utc),
        is_active=True,
        webhook_url=webhook_url,
        webhook_max_attempts=webhook_max_attempts,
        auto_provisioned=auto_provisioned,
    )
    db.add(project)
    await db.flush()

    logger.info(
        "Project created",
        extra={"slug": slug, "auto_provisioned": auto_provisioned},
    )
    return project, full_key


async def rotate_api_key(slug: str, db: AsyncSession) -> str:
    """
    Issue a new API key for the project and return the plaintext.

    The previous key stops working the moment this commits — there is no overlap
    window, so coordinate the rollout with the client (tracked as R12).
    """
    config = await require_by_slug(slug, db)

    full_key, key_hash, prefix = generate_api_key()
    config.api_key_hash = key_hash
    config.api_key_prefix = prefix
    config.api_key_created_at = datetime.now(timezone.utc)
    # A rotated key was chosen deliberately, so it is no longer auto-provisioned.
    config.auto_provisioned = False
    await db.flush()

    logger.info("Project API key rotated", extra={"slug": slug})
    return full_key


async def set_active(slug: str, active: bool, db: AsyncSession) -> Project:
    """Enable or suspend a project's API access without touching its history."""
    config = await require_by_slug(slug, db)
    config.is_active = active
    await db.flush()

    logger.info(
        "Project active flag changed",
        extra={"slug": slug, "is_active": active},
    )
    return config


async def rename(slug: str, new_slug: str, db: AsyncSession) -> Project:
    """
    Change a project's slug, preserving its identity.

    Submissions reference the immutable UUID, so every historical row stays
    correctly attributed and the append-only ledger is never touched (Rule 10).
    The client must start sending the new slug, and the project's code module
    should be renamed to match.
    """
    project = await require_by_slug(slug, db)

    validate_slug(new_slug)
    if new_slug != slug and await get_by_slug(new_slug, db) is not None:
        raise ValueError(f"Project {new_slug!r} already exists.")

    project.slug = new_slug
    await db.flush()

    logger.info("Project renamed", extra={"slug": slug, "new_slug": new_slug})
    return project


async def update_config(
    slug: str,
    *,
    display_name: str | None = None,
    description: str | None = None,
    contact_email: str | None = None,
    webhook_url: str | None = None,
    clear_webhook_url: bool = False,
    webhook_max_attempts: int | None = None,
    db: AsyncSession,
) -> Project:
    """Update descriptive and webhook fields. ``None`` leaves a field unchanged.

    Pass ``clear_webhook_url=True`` to reset ``webhook_url`` to ``None``
    (disabling outbound callbacks for subsequent events).
    """
    if clear_webhook_url and webhook_url is not None:
        raise ValueError("Cannot pass both webhook_url and clear_webhook_url.")

    config = await require_by_slug(slug, db)

    if clear_webhook_url:
        config.webhook_url = None
    elif webhook_url is not None:
        _validate_webhook_url(webhook_url)
        config.webhook_url = webhook_url
    if webhook_max_attempts is not None:
        _validate_max_attempts(webhook_max_attempts)
        config.webhook_max_attempts = webhook_max_attempts
    if display_name is not None:
        config.display_name = display_name
    if description is not None:
        config.description = description
    if contact_email is not None:
        config.contact_email = contact_email

    await db.flush()
    return config


async def ensure_project(
    slug: str,
    db: AsyncSession,
) -> tuple[Project, str | None]:
    """
    Return the project for ``slug``, creating an auto-provisioned one if absent.

    Returns ``(project, full_api_key)`` where the key is ``None`` when the row
    already existed.  Used at startup so a freshly cloned checkout is usable
    without an explicit provisioning step; the generated key is flagged
    ``auto_provisioned`` and warned about.
    """
    existing = await get_by_slug(slug, db)
    if existing is not None:
        return existing, None

    return await create_project(slug, auto_provisioned=True, db=db)


__all__ = [
    "authenticate",
    "create_project",
    "ensure_project",
    "generate_api_key",
    "get_by_id",
    "get_by_slug",
    "hash_api_key",
    "list_projects",
    "rename",
    "require_by_slug",
    "rotate_api_key",
    "set_active",
    "update_config",
]
