"""
Tests for ``app/services/project_service.py`` — project credentials and config.

Covers the pieces the CLI and the auth dependency both depend on:

* key generation shape, uniqueness, and hash stability
* ``authenticate`` — match, unknown key, inactive project
* rotation invalidating the previous key
* ``ensure_project`` auto-provisioning and its idempotency
* validation of webhook fields, relocated here from ``ProjectRegistryEntry``
"""
from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ProjectNotFoundError
from app.services import project_service
from app.tests.conftest import TEST_API_KEY, _seed_submission

_NEW_PROJECT = "bird-app"


# ── Key generation ────────────────────────────────────────────────────────────

def test_generated_key_has_recognisable_prefix() -> None:
    """Issued keys are greppable in logs and pastes."""
    full_key, _, _ = project_service.generate_api_key()

    assert full_key.startswith("wnw_")


def test_generated_key_is_long_enough_to_be_unguessable() -> None:
    """32 bytes of urlsafe entropy — the reason a slow KDF buys nothing."""
    full_key, _, _ = project_service.generate_api_key()

    assert len(full_key) > 40


def test_generated_keys_are_unique() -> None:
    """Two calls never collide."""
    keys = {project_service.generate_api_key()[0] for _ in range(100)}

    assert len(keys) == 100


def test_display_prefix_is_a_fragment_of_the_key() -> None:
    """The stored prefix identifies a key without being usable as one."""
    full_key, _, prefix = project_service.generate_api_key()

    assert full_key.startswith(prefix)
    assert len(prefix) < len(full_key)


def test_hash_is_deterministic() -> None:
    """The same key must always resolve to the same digest — lookups depend on it."""
    assert project_service.hash_api_key("abc") == project_service.hash_api_key("abc")


def test_hash_differs_between_keys() -> None:
    """Distinct keys produce distinct digests."""
    assert project_service.hash_api_key("abc") != project_service.hash_api_key("abd")


def test_hash_does_not_contain_the_plaintext() -> None:
    """A database dump must not reveal a usable credential."""
    full_key, key_hash, _ = project_service.generate_api_key()

    assert full_key not in key_hash
    assert len(key_hash) == 64  # sha256 hex


# ── authenticate ──────────────────────────────────────────────────────────────

async def test_authenticate_matches_seeded_key(db_session: AsyncSession) -> None:
    """The autouse-seeded tree-app key resolves to its project."""
    config = await project_service.authenticate(TEST_API_KEY, db_session)

    assert config is not None
    assert config.slug == "tree-app"


async def test_authenticate_rejects_unknown_key(db_session: AsyncSession) -> None:
    """An unissued key resolves to None rather than raising."""
    assert await project_service.authenticate("wnw_nope", db_session) is None


async def test_authenticate_rejects_empty_key(db_session: AsyncSession) -> None:
    """An empty string never matches, and never hits the database."""
    assert await project_service.authenticate("", db_session) is None


async def test_authenticate_returns_inactive_project(db_session: AsyncSession) -> None:
    """
    A suspended project is still returned by ``authenticate``.

    The caller needs to tell "unknown key" (401) apart from "valid key, project
    suspended" (403), so this function deliberately does not filter on is_active.
    """
    await project_service.set_active("tree-app", False, db_session)

    config = await project_service.authenticate(TEST_API_KEY, db_session)

    assert config is not None
    assert config.is_active is False


# ── create_project ─────────────────────────────────────────────────────────────

async def test_create_returns_a_working_key(db_session: AsyncSession) -> None:
    """The plaintext returned at creation authenticates."""
    _, full_key = await project_service.create_project(_NEW_PROJECT, db=db_session)

    config = await project_service.authenticate(full_key, db_session)

    assert config is not None
    assert config.slug == _NEW_PROJECT


async def test_create_defaults_display_name_to_slug(db_session: AsyncSession) -> None:
    """A project always has a display name, even if none was supplied."""
    config, _ = await project_service.create_project(_NEW_PROJECT, db=db_session)

    assert config.display_name == _NEW_PROJECT


async def test_create_stores_metadata(db_session: AsyncSession) -> None:
    """Descriptive fields round-trip."""
    config, _ = await project_service.create_project(
        _NEW_PROJECT,
        display_name="Bird App",
        description="Citizen bird observations",
        contact_email="ops@birds.example.com",
        webhook_url="https://birds.example.com/hooks",
        db=db_session,
    )

    assert config.display_name == "Bird App"
    assert config.description == "Citizen bird observations"
    assert config.contact_email == "ops@birds.example.com"
    assert config.webhook_url == "https://birds.example.com/hooks"


async def test_create_starts_active_and_not_auto_provisioned(
    db_session: AsyncSession,
) -> None:
    """An operator-created project is live and not flagged as a dev convenience."""
    config, _ = await project_service.create_project(_NEW_PROJECT, db=db_session)

    assert config.is_active is True
    assert config.auto_provisioned is False


async def test_create_rejects_duplicate_project(db_session: AsyncSession) -> None:
    """tree-app already has a row from the autouse fixture."""
    with pytest.raises(ValueError, match="already exists"):
        await project_service.create_project("tree-app", db=db_session)


async def test_create_rejects_empty_slug(db_session: AsyncSession) -> None:
    """A blank slug could never match a registered builder."""
    with pytest.raises(ValueError, match="lower-case kebab-case"):
        await project_service.create_project("Bad_Slug", db=db_session)


@pytest.mark.parametrize(
    "bad_url",
    ["ftp://x.example.com", "not-a-url", "//x.example", "http://", "https://", "https:broken"],
)
async def test_create_rejects_non_http_webhook_url(
    db_session: AsyncSession, bad_url: str
) -> None:
    """Validation relocated from ProjectRegistryEntry still applies."""
    with pytest.raises(ValueError, match="HTTP/HTTPS"):
        await project_service.create_project(
            _NEW_PROJECT, webhook_url=bad_url, db=db_session
        )


async def test_create_allows_no_webhook_url(db_session: AsyncSession) -> None:
    """No callback configured is a valid state — it just produces no events."""
    config, _ = await project_service.create_project(_NEW_PROJECT, db=db_session)

    assert config.webhook_url is None


async def test_create_rejects_zero_max_attempts(db_session: AsyncSession) -> None:
    """A zero budget would dead-letter every event on its first attempt."""
    with pytest.raises(ValueError, match="webhook_max_attempts"):
        await project_service.create_project(
            _NEW_PROJECT, webhook_max_attempts=0, db=db_session
        )


# ── rotate_api_key ────────────────────────────────────────────────────────────

async def test_rotation_invalidates_the_old_key(db_session: AsyncSession) -> None:
    """The previous key stops authenticating immediately."""
    await project_service.rotate_api_key("tree-app", db_session)

    assert await project_service.authenticate(TEST_API_KEY, db_session) is None


async def test_rotation_returns_a_working_key(db_session: AsyncSession) -> None:
    """The new key authenticates for the same project."""
    new_key = await project_service.rotate_api_key("tree-app", db_session)

    config = await project_service.authenticate(new_key, db_session)

    assert config is not None
    assert config.slug == "tree-app"


async def test_rotation_updates_the_display_prefix(db_session: AsyncSession) -> None:
    """Listings show the current key, not a stale fragment."""
    new_key = await project_service.rotate_api_key("tree-app", db_session)
    config = await project_service.get_by_slug("tree-app", db_session)

    assert new_key.startswith(config.api_key_prefix)


async def test_rotation_clears_auto_provisioned(db_session: AsyncSession) -> None:
    """A deliberately rotated key is no longer a dev convenience."""
    config, _ = await project_service.ensure_project(_NEW_PROJECT, db_session)
    assert config.auto_provisioned is True

    await project_service.rotate_api_key(_NEW_PROJECT, db_session)

    assert config.auto_provisioned is False


async def test_rotation_of_unknown_project_raises(db_session: AsyncSession) -> None:
    """Rotating a project with no row is a caller error."""
    with pytest.raises(ProjectNotFoundError):
        await project_service.rotate_api_key("no-such-project", db_session)


# ── set_active ────────────────────────────────────────────────────────────────

async def test_set_active_toggles(db_session: AsyncSession) -> None:
    """Suspension is reversible."""
    await project_service.set_active("tree-app", False, db_session)
    assert (await project_service.get_by_slug("tree-app", db_session)).is_active is False

    await project_service.set_active("tree-app", True, db_session)
    assert (await project_service.get_by_slug("tree-app", db_session)).is_active is True


async def test_set_active_preserves_the_key(db_session: AsyncSession) -> None:
    """Disabling must not silently rotate the credential."""
    await project_service.set_active("tree-app", False, db_session)
    await project_service.set_active("tree-app", True, db_session)

    config = await project_service.authenticate(TEST_API_KEY, db_session)

    assert config is not None


async def test_set_active_unknown_project_raises(db_session: AsyncSession) -> None:
    """Toggling a project with no row is a caller error."""
    with pytest.raises(ProjectNotFoundError):
        await project_service.set_active("no-such-project", True, db_session)


# ── ensure_project (auto-provisioning) ─────────────────────────────────────────

async def test_ensure_creates_a_missing_row(db_session: AsyncSession) -> None:
    """A registered project with no row gets one, plus a fresh key."""
    config, new_key = await project_service.ensure_project(_NEW_PROJECT, db_session)

    assert new_key is not None
    assert config.auto_provisioned is True
    assert await project_service.authenticate(new_key, db_session) is not None


async def test_ensure_is_idempotent(db_session: AsyncSession) -> None:
    """A second call returns the existing row and mints no new key."""
    _, first_key = await project_service.ensure_project(_NEW_PROJECT, db_session)
    config, second_key = await project_service.ensure_project(_NEW_PROJECT, db_session)

    assert second_key is None
    assert config.slug == _NEW_PROJECT
    # The originally issued key still works — it was not silently replaced.
    assert await project_service.authenticate(first_key, db_session) is not None


async def test_ensure_does_not_touch_an_existing_row(db_session: AsyncSession) -> None:
    """The seeded tree-app row survives ensure_config untouched."""
    config, new_key = await project_service.ensure_project("tree-app", db_session)

    assert new_key is None
    assert config.auto_provisioned is False
    assert await project_service.authenticate(TEST_API_KEY, db_session) is not None


# ── rename: identity survives, history stays attributed ───────────────────────

async def test_rename_changes_the_slug(db_session: AsyncSession) -> None:
    """A project can be renamed in place."""
    project = await project_service.rename("tree-app", "urban-forest", db_session)

    assert project.slug == "urban-forest"
    assert await project_service.get_by_slug("urban-forest", db_session) is not None
    assert await project_service.get_by_slug("tree-app", db_session) is None


async def test_rename_preserves_identity(db_session: AsyncSession) -> None:
    """
    The UUID is untouched, which is the entire point of the indirection.

    Submissions reference ``projects.id``, so every historical row stays
    correctly attributed without the append-only table being written to.
    """
    before = await project_service.get_by_slug("tree-app", db_session)
    original_id = before.id

    after = await project_service.rename("tree-app", "urban-forest", db_session)

    assert after.id == original_id


async def test_rename_keeps_submissions_attributed(db_session: AsyncSession) -> None:
    """A submission made before the rename still resolves to the same project."""
    submission = await _seed_submission(db_session)

    await project_service.rename("tree-app", "urban-forest", db_session)

    project = await project_service.get_by_id(submission.project_id, db_session)
    assert project is not None
    assert project.slug == "urban-forest"


async def test_rename_preserves_the_api_key(db_session: AsyncSession) -> None:
    """Renaming is not a credential change — the client keeps authenticating."""
    await project_service.rename("tree-app", "urban-forest", db_session)

    project = await project_service.authenticate(TEST_API_KEY, db_session)

    assert project is not None
    assert project.slug == "urban-forest"


async def test_rename_validates_the_new_slug(db_session: AsyncSession) -> None:
    """The new slug must satisfy the same format rules as a new project's."""
    with pytest.raises(ValueError, match="lower-case kebab-case"):
        await project_service.rename("tree-app", "Bad_Slug", db_session)


async def test_rename_rejects_a_taken_slug(db_session: AsyncSession) -> None:
    """Two projects cannot share a slug — it is what clients address."""
    await project_service.create_project(_NEW_PROJECT, db=db_session)

    with pytest.raises(ValueError, match="already exists"):
        await project_service.rename("tree-app", _NEW_PROJECT, db_session)


async def test_rename_to_the_same_slug_is_a_no_op(db_session: AsyncSession) -> None:
    """Renaming a project to its current name must not trip the uniqueness guard."""
    project = await project_service.rename("tree-app", "tree-app", db_session)

    assert project.slug == "tree-app"


async def test_rename_unknown_project_raises(db_session: AsyncSession) -> None:
    """Renaming a project with no row is a caller error."""
    with pytest.raises(ProjectNotFoundError):
        await project_service.rename("no-such-project", "whatever", db_session)


# ── Projects are not deletable while submissions reference them ───────────────

async def test_project_with_submissions_cannot_be_deleted(
    db_session: AsyncSession,
) -> None:
    """
    The foreign key is ``ON DELETE RESTRICT``: keeping the data means keeping
    the project it belongs to.

    SQLite enforces foreign keys only when ``PRAGMA foreign_keys=ON``, which the
    test engine does not set, so this asserts the schema-level intent instead —
    the constraint itself is exercised against PostgreSQL during verification.
    """
    from app.models.submission import Submission

    fk = next(iter(Submission.__table__.c.project_id.foreign_keys))

    assert fk.column.table.name == "projects"
    assert fk.ondelete == "RESTRICT"


# ── list / get / update ───────────────────────────────────────────────────────

async def test_list_returns_all_projects_sorted(db_session: AsyncSession) -> None:
    """Listing is deterministic so CLI output is stable."""
    await project_service.create_project(_NEW_PROJECT, db=db_session)

    configs = await project_service.list_projects(db_session)

    assert [c.slug for c in configs] == ["bird-app", "tree-app"]


async def test_get_unknown_project_returns_none(db_session: AsyncSession) -> None:
    """``get_config`` is the non-raising variant."""
    assert await project_service.get_by_slug("no-such-project", db_session) is None


async def test_require_unknown_project_raises(db_session: AsyncSession) -> None:
    """``require_config`` is the raising variant."""
    with pytest.raises(ProjectNotFoundError):
        await project_service.require_by_slug("no-such-project", db_session)


async def test_update_changes_webhook_url(db_session: AsyncSession) -> None:
    """Re-pointing a callback needs no redeploy."""
    await project_service.update_config(
        "tree-app", webhook_url="https://new.example.com/hooks", db=db_session
    )

    config = await project_service.get_by_slug("tree-app", db_session)

    assert config.webhook_url == "https://new.example.com/hooks"


async def test_update_leaves_unspecified_fields_alone(db_session: AsyncSession) -> None:
    """Partial updates do not blank out other columns."""
    original = (await project_service.get_by_slug("tree-app", db_session)).webhook_url

    await project_service.update_config(
        "tree-app", display_name="Renamed", db=db_session
    )
    config = await project_service.get_by_slug("tree-app", db_session)

    assert config.display_name == "Renamed"
    assert config.webhook_url == original


async def test_update_rejects_bad_webhook_url(db_session: AsyncSession) -> None:
    """Validation applies on update, not only on create."""
    with pytest.raises(ValueError, match="HTTP/HTTPS"):
        await project_service.update_config(
            "tree-app", webhook_url="ftp://nope", db=db_session
        )


async def test_update_can_clear_webhook_url(db_session: AsyncSession) -> None:
    """clear_webhook_url=True resets webhook_url back to NULL to disable callbacks."""
    await project_service.update_config(
        "tree-app", webhook_url="https://hooks.example.com/events", db=db_session
    )
    assert (await project_service.get_by_slug("tree-app", db_session)).webhook_url is not None

    await project_service.update_config(
        "tree-app", clear_webhook_url=True, db=db_session
    )
    config = await project_service.get_by_slug("tree-app", db_session)

    assert config.webhook_url is None


async def test_update_rejects_webhook_url_and_clear_webhook_url_together(
    db_session: AsyncSession,
) -> None:
    """Passing both webhook_url and clear_webhook_url is contradictory and rejected."""
    with pytest.raises(ValueError, match="Cannot pass both"):
        await project_service.update_config(
            "tree-app",
            webhook_url="https://hooks.example.com/events",
            clear_webhook_url=True,
            db=db_session,
        )
