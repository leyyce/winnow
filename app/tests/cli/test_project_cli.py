"""
Tests for the ``winnow`` CLI (``app/cli/``).

Two concerns:

* **Scaffolding** — the generated code must be valid *and* satisfy the registry's
  invariants. The decisive test actually imports a generated builder and calls
  ``build()``, because a template that merely parses but produces weights summing
  to 0.9 would leave every scaffolded project silently unregistered.
* **Commands** — driven through typer's ``CliRunner`` with ``session_scope``
  redirected at the test database. The key assertion throughout is that a full
  API key is printed *only* by the commands that mint one.
"""
from __future__ import annotations

import ast
import importlib
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

from app.cli import main as cli_main
from app.cli import scaffold as scaffold_mod
from app.core import slug as slug_mod
from app.tests.conftest import TEST_API_KEY

runner = CliRunner()

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _out(result) -> str:
    """
    Return a command's combined output.

    ``CliRunner`` keeps stderr separate, and errors are deliberately written
    there, so assertions need both streams.
    """
    return result.stdout + (result.stderr or "")


def _printed_key(result) -> str:
    """Extract the single full API key a command printed."""
    for line in _out(result).splitlines():
        token = line.strip()
        if token.startswith("wnw_") and " " not in token:
            return token
    raise AssertionError(f"No API key found in output:\n{_out(result)}")


@pytest.fixture
def cli_db(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
    """
    Point the CLI's ``session_scope`` at the test database.

    The CLI owns its own sessions in production; tests substitute the
    function-scoped SQLite session so commands operate on the same data the
    assertions read. ``commit`` is a no-op here because ``db_session`` is rolled
    back on teardown.
    """

    @asynccontextmanager
    async def _scope():
        yield db_session

    monkeypatch.setattr(cli_main, "session_scope", _scope)
    return db_session


# ── Scaffolding: naming and validation ────────────────────────────────────────

@pytest.mark.parametrize(
    ("project_id", "module", "prefix"),
    [
        ("bird-app", "bird_app", "BirdApp"),
        ("water", "water", "Water"),
        ("air-quality-monitor", "air_quality_monitor", "AirQualityMonitor"),
    ],
)
def test_identifier_derivation(project_id: str, module: str, prefix: str) -> None:
    """project_id maps unambiguously onto a module name and a class prefix."""
    assert slug_mod.module_name_for(project_id) == module
    assert slug_mod.class_prefix_for(project_id) == prefix


@pytest.mark.parametrize(
    "bad_id",
    ["Bird-App", "bird app", "bird_app", "-bird", "bird-", "1bird", "bird--app", ""],
)
def test_invalid_project_ids_are_rejected(bad_id: str) -> None:
    """Ids that would produce invalid modules are refused up front."""
    with pytest.raises(slug_mod.InvalidSlugError):
        slug_mod.validate_slug(bad_id)


def test_plan_covers_every_required_file() -> None:
    """A scaffolded project needs all five files to register and be testable."""
    plan = scaffold_mod.build_plan("bird-app")
    generated = {str(p).replace("\\", "/") for p in plan.paths}

    assert generated == {
        "app/schemas/projects/bird_app.py",
        "app/scoring/projects/bird_app/__init__.py",
        "app/scoring/projects/bird_app/example_factor.py",
        "app/registry/projects/bird_app.py",
        "app/tests/scoring/test_bird_app_rules.py",
    }


def test_entity_type_defaults_to_module_name() -> None:
    """Omitting --entity-type yields a sensible default rather than failing."""
    assert scaffold_mod.build_plan("bird-app").entity_types == ("bird_app",)


def test_entity_type_can_be_overridden() -> None:
    """The domain noun is usually not the project name."""
    plan = scaffold_mod.build_plan("bird-app", entity_types=["bird"])

    assert plan.entity_types == ("bird",)
    schema_src = plan.files[Path("app/schemas/projects/bird_app.py")]
    builder_src = plan.files[Path("app/registry/projects/bird_app.py")]
    assert "class BirdAppBasePayload(BaseModel):" in schema_src
    assert "class BirdPayload(BirdAppBasePayload):" in schema_src
    assert '"bird": EntityConfig(' in builder_src


def test_multiple_entity_types_generate_shared_base_and_subclasses() -> None:
    """Passing multiple entity types generates BasePayload + one EntityConfig each."""
    plan = scaffold_mod.build_plan("wildlife-app", entity_types=["bird", "mammal"])

    assert plan.entity_types == ("bird", "mammal")
    schema_src = plan.files[Path("app/schemas/projects/wildlife_app.py")]
    builder_src = plan.files[Path("app/registry/projects/wildlife_app.py")]
    assert "class WildlifeAppBasePayload(BaseModel):" in schema_src
    assert "class BirdPayload(WildlifeAppBasePayload):" in schema_src
    assert "class MammalPayload(WildlifeAppBasePayload):" in schema_src
    assert '"bird": EntityConfig(' in builder_src
    assert '"mammal": EntityConfig(' in builder_src


@pytest.mark.parametrize(
    "bad_entities",
    [
        [""],
        ["Bird"],
        ["1bird"],
        ["bird nest"],
        ["bird", "bird"],
        ["bird_nest", "bird-nest"],  # class-name collision -> BirdNestPayload
    ],
)
def test_invalid_or_colliding_entity_types_are_rejected(bad_entities: list[str]) -> None:
    """Entity types that would generate invalid or colliding Python classes fail up front."""
    with pytest.raises(scaffold_mod.ScaffoldError):
        scaffold_mod.build_plan("bird-app", entity_types=bad_entities)


@pytest.mark.parametrize(
    "rel_path",
    [
        "app/schemas/projects/bird_app.py",
        "app/scoring/projects/bird_app/example_factor.py",
        "app/registry/projects/bird_app.py",
        "app/tests/scoring/test_bird_app_rules.py",
    ],
)
def test_generated_files_are_valid_python(rel_path: str) -> None:
    """Every template must parse — a broken template fails silently at bootstrap."""
    plan = scaffold_mod.build_plan("bird-app")

    ast.parse(plan.files[Path(rel_path)])


def test_generated_code_does_not_reference_deleted_modules() -> None:
    """
    Guards against copying trees.py's stale docstring.

    ``app.governance.projects`` was deleted in Sprint 5.1; a template referencing
    it would mislead every future project author.
    """
    plan = scaffold_mod.build_plan("bird-app")

    for content in plan.files.values():
        assert "governance.projects" not in content


def test_scaffold_writes_files(tmp_path: Path) -> None:
    """write_plan creates the full tree, including package directories."""
    plan = scaffold_mod.build_plan("bird-app")

    written = scaffold_mod.write_plan(plan, root=tmp_path)

    assert len(written) == 5
    for path in written:
        assert path.exists()


def test_scaffold_refuses_to_overwrite(tmp_path: Path) -> None:
    """A second run must not clobber work in progress."""
    plan = scaffold_mod.build_plan("bird-app")
    scaffold_mod.write_plan(plan, root=tmp_path)

    with pytest.raises(scaffold_mod.ScaffoldError, match="Refusing to overwrite"):
        scaffold_mod.write_plan(plan, root=tmp_path)


def test_scaffold_is_atomic_on_conflict(tmp_path: Path) -> None:
    """A pre-existing file blocks the whole run — no half-generated project."""
    plan = scaffold_mod.build_plan("bird-app")
    clash = tmp_path / "app/registry/projects/bird_app.py"
    clash.parent.mkdir(parents=True)
    clash.write_text("# pre-existing", encoding="utf-8")

    with pytest.raises(scaffold_mod.ScaffoldError):
        scaffold_mod.write_plan(plan, root=tmp_path)

    assert not (tmp_path / "app/schemas/projects/bird_app.py").exists()
    assert clash.read_text(encoding="utf-8") == "# pre-existing"


# ── Scaffolding: the generated project actually works ─────────────────────────

@pytest.mark.parametrize(
    ("project_id", "entity_types"),
    [
        ("scaffold-selftest", ["widget"]),
        ("scaffold-multi-selftest", ["bird", "nest"]),
    ],
)
def test_generated_builder_satisfies_registry_invariants(
    project_id: str,
    entity_types: list[str],
) -> None:
    """
    Import a generated builder (single- and multi-entity) and build it for real.

    This is the test that matters. ``bootstrap()`` swallows a builder that raises,
    logging a warning and moving on, so a template producing weights that sum to
    0.9, incompatible rule payload types, or governance tiers that miss the
    manual-review band would leave every scaffolded project silently unregistered.
    Generating into the real tree is what makes the relative imports resolve;
    cleanup is unconditional.
    """
    module_name = slug_mod.module_name_for(project_id)
    class_prefix = slug_mod.class_prefix_for(project_id)
    plan = scaffold_mod.build_plan(project_id, entity_types=entity_types)
    written = scaffold_mod.write_plan(plan, root=_REPO_ROOT)

    try:
        builder_module = importlib.import_module(f"app.registry.projects.{module_name}")
        builder_cls = getattr(builder_module, f"{class_prefix}ProjectBuilder")
        builder = builder_cls()

        entry = builder.build()  # raises if any invariant is violated

        assert builder.slug == project_id
        assert entry.valid_entity_types == entity_types
        for et in entity_types:
            entity_cfg = entry.entities[et]
            assert abs(sum(r.weight for r in entity_cfg.pipeline.rules) - 1.0) < 1e-6
            assert entity_cfg.governance_policy.reaches_threshold(
                entity_cfg.thresholds.manual_review_min
            )
    finally:
        for path in written:
            path.unlink(missing_ok=True)
        for path in written:
            parent = path.parent
            if parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()
        for name in list(sys.modules):
            if module_name in name:
                del sys.modules[name]


# ── Commands: list / show never leak a key ────────────────────────────────────

def test_list_shows_projects(cli_db) -> None:
    """The seeded tree-app project appears with its status."""
    result = runner.invoke(cli_main.app, ["project", "list"])

    assert result.exit_code == 0
    assert "tree-app" in _out(result)
    assert "active" in _out(result)


def test_list_never_prints_a_usable_key(cli_db) -> None:
    """Only the stored prefix is shown — the full key is unrecoverable."""
    result = runner.invoke(cli_main.app, ["project", "list"])

    assert TEST_API_KEY not in _out(result)
    assert TEST_API_KEY[:12] in _out(result)


def test_show_displays_configuration(cli_db) -> None:
    """show surfaces the operational fields and registered entity types."""
    result = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert result.exit_code == 0
    out = _out(result)
    assert "tree-app" in out
    assert "Entity types" in out
    assert "tree" in out
    assert "hashed" in out


def test_show_never_prints_a_usable_key(cli_db) -> None:
    """Same guarantee as list."""
    result = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert TEST_API_KEY not in _out(result)


def test_show_unknown_project_exits_non_zero(cli_db) -> None:
    """A missing project is an error, not empty output."""
    result = runner.invoke(cli_main.app, ["project", "show", "no-such-project"])

    assert result.exit_code == 1
    assert "no-such-project" in _out(result)


# ── Commands: create / rotate print the key exactly once ──────────────────────

def test_create_prints_the_new_key(cli_db) -> None:
    """The plaintext is surfaced at creation — it can never be retrieved later."""
    result = runner.invoke(cli_main.app, ["project", "create", "bird-app"])

    assert result.exit_code == 0
    assert "wnw_" in _out(result)
    assert "Shown once" in _out(result)


def test_create_persists_the_project(cli_db) -> None:
    """The created row is visible to a subsequent command, keyed as printed.

    Verified through the CLI rather than the service so the assertion exercises
    the same path an operator would; that the key authenticates is covered by
    ``test_project_service.test_create_returns_a_working_key``.
    """
    created = runner.invoke(cli_main.app, ["project", "create", "bird-app"])
    printed = _printed_key(created)

    shown = runner.invoke(cli_main.app, ["project", "show", "bird-app"])

    assert shown.exit_code == 0
    assert printed[:12] in _out(shown)
    assert printed not in _out(shown)


def test_create_rejects_a_duplicate(cli_db) -> None:
    """tree-app already exists from the autouse fixture."""
    result = runner.invoke(cli_main.app, ["project", "create", "tree-app"])

    assert result.exit_code == 1
    assert "already exists" in _out(result)


def test_create_rejects_a_bad_webhook_url(cli_db) -> None:
    """Validation surfaces as a clean CLI error, not a traceback."""
    result = runner.invoke(
        cli_main.app,
        ["project", "create", "bird-app", "--webhook-url", "ftp://nope"],
    )

    assert result.exit_code == 1
    assert "HTTP/HTTPS" in _out(result)


def test_rotate_requires_confirmation(cli_db) -> None:
    """Rotation is destructive to any live client, so it prompts by default."""
    result = runner.invoke(cli_main.app, ["project", "rotate-key", "tree-app"], input="n\n")

    assert result.exit_code != 0
    assert "wnw_" not in _out(result)


def test_rotate_with_yes_issues_a_new_key(cli_db) -> None:
    """--yes skips the prompt and issues a key different from the current one."""
    result = runner.invoke(cli_main.app, ["project", "rotate-key", "tree-app", "--yes"])

    assert result.exit_code == 0
    assert "Shown once" in _out(result)
    assert _printed_key(result) != TEST_API_KEY


def test_rotate_updates_the_stored_prefix(cli_db) -> None:
    """After rotation, listings identify the new key rather than the old one."""
    rotated = runner.invoke(cli_main.app, ["project", "rotate-key", "tree-app", "--yes"])
    new_key = _printed_key(rotated)

    shown = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert new_key[:12] in _out(shown)
    assert TEST_API_KEY[:12] not in _out(shown)


def test_rotate_unknown_project_exits_non_zero(cli_db) -> None:
    """Rotating a nonexistent project is an error."""
    result = runner.invoke(
        cli_main.app, ["project", "rotate-key", "no-such-project", "--yes"]
    )

    assert result.exit_code == 1


# ── Commands: enable / disable ────────────────────────────────────────────────

def test_disable_suspends_the_project(cli_db) -> None:
    """disable flips is_active, which show and list then reflect."""
    result = runner.invoke(cli_main.app, ["project", "disable", "tree-app"])
    shown = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert result.exit_code == 0
    assert "DISABLED" in _out(shown)


def test_disable_preserves_the_key(cli_db) -> None:
    """Suspension must not silently rotate the credential."""
    runner.invoke(cli_main.app, ["project", "disable", "tree-app"])

    shown = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert TEST_API_KEY[:12] in _out(shown)


def test_enable_restores_the_project(cli_db) -> None:
    """enable is the inverse of disable."""
    runner.invoke(cli_main.app, ["project", "disable", "tree-app"])
    result = runner.invoke(cli_main.app, ["project", "enable", "tree-app"])
    shown = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert result.exit_code == 0
    assert "active" in _out(shown)
    assert "DISABLED" not in _out(shown)


def test_disable_unknown_project_exits_non_zero(cli_db) -> None:
    """Disabling a nonexistent project is an error."""
    result = runner.invoke(cli_main.app, ["project", "disable", "no-such-project"])

    assert result.exit_code == 1


# ── Commands: update ──────────────────────────────────────────────────────────

def test_update_changes_metadata_and_webhook_settings(cli_db) -> None:
    """update modifies operational fields without rotating or printing the key."""
    result = runner.invoke(
        cli_main.app,
        [
            "project",
            "update",
            "tree-app",
            "--display-name",
            "Urban Tree Census",
            "--description",
            "City-wide tree measurements",
            "--contact-email",
            "ops@trees.example",
            "--webhook-url",
            "https://hooks.trees.example/winnow",
            "--webhook-max-attempts",
            "5",
        ],
    )

    assert result.exit_code == 0
    out = _out(result)
    assert "Urban Tree Census" in out
    assert "City-wide tree measurements" in out
    assert "ops@trees.example" in out
    assert "https://hooks.trees.example/winnow" in out
    assert "5" in out
    assert TEST_API_KEY[:12] in out
    assert TEST_API_KEY not in out


def test_update_clear_webhook_url_disables_callbacks(cli_db) -> None:
    """--clear-webhook-url resets webhook_url to NULL."""
    runner.invoke(
        cli_main.app,
        ["project", "update", "tree-app", "--webhook-url", "https://hooks.example/ev"],
    )

    result = runner.invoke(
        cli_main.app,
        ["project", "update", "tree-app", "--clear-webhook-url"],
    )

    assert result.exit_code == 0
    assert "no callbacks configured" in _out(result)


def test_update_rejects_webhook_url_and_clear_flag_together(cli_db) -> None:
    """Passing both --webhook-url and --clear-webhook-url is rejected cleanly."""
    result = runner.invoke(
        cli_main.app,
        [
            "project",
            "update",
            "tree-app",
            "--webhook-url",
            "https://hooks.example/ev",
            "--clear-webhook-url",
        ],
    )

    assert result.exit_code == 1
    assert "Cannot pass both" in _out(result)


def test_update_requires_at_least_one_option(cli_db) -> None:
    """Calling update with no flags fails with an actionable error."""
    result = runner.invoke(cli_main.app, ["project", "update", "tree-app"])

    assert result.exit_code == 1
    assert "No fields specified" in _out(result)


def test_update_rejects_invalid_webhook_url(cli_db) -> None:
    """Malformed webhook URLs fail cleanly on update as well as create."""
    result = runner.invoke(
        cli_main.app,
        ["project", "update", "tree-app", "--webhook-url", "https://"],
    )

    assert result.exit_code == 1
    assert "HTTP/HTTPS" in _out(result)


def test_update_unknown_project_exits_non_zero(cli_db) -> None:
    """Updating a nonexistent project exits non-zero."""
    result = runner.invoke(
        cli_main.app,
        ["project", "update", "no-such-project", "--display-name", "Nope"],
    )

    assert result.exit_code == 1
    assert "no-such-project" in _out(result)


# ── Commands: rename ──────────────────────────────────────────────────────────

def test_rename_requires_confirmation(cli_db) -> None:
    """Renaming prompts by default and leaves the slug unchanged when declined."""
    result = runner.invoke(
        cli_main.app, ["project", "rename", "tree-app", "urban-forest"], input="n\n"
    )
    shown = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert result.exit_code != 0
    assert shown.exit_code == 0


def test_rename_warns_about_auto_provisioning_when_old_builder_still_exists(cli_db) -> None:
    """Renaming a slug whose old ProjectBuilder is still in code warns loudly."""
    result = runner.invoke(
        cli_main.app,
        ["project", "rename", "tree-app", "urban-forest", "--yes"],
    )

    assert result.exit_code == 0
    out = _out(result)
    assert "urban-forest" in out
    assert "WARNING" in out
    assert "auto-provisioning" in out
    assert "duplicate" in out
    assert TEST_API_KEY[:12] in out
    assert TEST_API_KEY not in out


def test_rename_confirms_ready_when_new_builder_is_registered(cli_db) -> None:
    """When the target slug matches a registered ProjectBuilder, confirm readiness."""
    runner.invoke(
        cli_main.app, ["project", "rename", "tree-app", "urban-forest", "--yes"]
    )

    result = runner.invoke(
        cli_main.app, ["project", "rename", "urban-forest", "tree-app", "--yes"]
    )

    assert result.exit_code == 0
    out = _out(result)
    assert "ready to restart" in out
    assert "WARNING" not in out


def test_rename_rejects_invalid_and_duplicate_slugs(cli_db) -> None:
    """Validation and uniqueness guards surface cleanly as exit code 1."""
    bad = runner.invoke(
        cli_main.app, ["project", "rename", "tree-app", "Bad_Slug", "--yes"]
    )
    assert bad.exit_code == 1
    assert "lower-case kebab-case" in _out(bad)

    runner.invoke(cli_main.app, ["project", "create", "bird-app"])
    dup = runner.invoke(
        cli_main.app, ["project", "rename", "tree-app", "bird-app", "--yes"]
    )
    assert dup.exit_code == 1
    assert "already exists" in _out(dup)


def test_rename_unknown_project_exits_non_zero(cli_db) -> None:
    """Renaming a nonexistent project fails cleanly."""
    result = runner.invoke(
        cli_main.app, ["project", "rename", "no-such-project", "new-slug", "--yes"]
    )

    assert result.exit_code == 1
    assert "no-such-project" in _out(result)


# ── DB connection error handling ──────────────────────────────────────────────

def test_dns_error_prints_actionable_docker_and_host_hints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unresolvable POSTGRES_HOST (e.g. Docker 'db' on host) prints copy-paste fixes."""
    import socket

    from app.core.config import settings

    secret = "s3cr3t-db-password-sentinel"
    monkeypatch.setattr(settings, "POSTGRES_PASSWORD", secret)

    @asynccontextmanager
    async def _failing_scope():
        raise socket.gaierror(11001, "getaddrinfo failed")
        yield  # pragma: no cover

    monkeypatch.setattr(cli_main, "session_scope", _failing_scope)

    result = runner.invoke(cli_main.app, ["project", "list"])

    assert result.exit_code == 1
    out = _out(result)
    assert "Could not resolve database host" in out
    assert "docker compose exec api winnow project list" in out
    assert '$env:POSTGRES_HOST="localhost"; uv run winnow project list' in out
    assert "POSTGRES_HOST=localhost uv run winnow project list" in out
    assert "Traceback" not in out
    assert secret not in out


def test_connection_refused_prints_clean_error_without_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TCP refusal surfaces host/port and a Compose hint, never a password."""
    from app.core.config import settings

    secret = "s3cr3t-db-password-sentinel"
    monkeypatch.setattr(settings, "POSTGRES_PASSWORD", secret)

    @asynccontextmanager
    async def _failing_scope():
        raise ConnectionRefusedError("Connection refused")
        yield  # pragma: no cover

    monkeypatch.setattr(cli_main, "session_scope", _failing_scope)

    result = runner.invoke(cli_main.app, ["project", "list"])

    assert result.exit_code == 1
    out = _out(result)
    assert "Could not connect to PostgreSQL" in out
    assert "docker compose up -d db" in out
    assert "Traceback" not in out
    assert secret not in out


def test_sqlalchemy_error_prints_clean_error_and_migration_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SQLAlchemy failures print a single concise line plus a migration hint."""
    from sqlalchemy.exc import OperationalError

    from app.core.config import settings

    secret = "s3cr3t-db-password-sentinel"
    monkeypatch.setattr(settings, "POSTGRES_PASSWORD", secret)

    @asynccontextmanager
    async def _failing_scope():
        raise OperationalError("SELECT 1", {}, Exception("relation projects does not exist"))
        yield  # pragma: no cover

    monkeypatch.setattr(cli_main, "session_scope", _failing_scope)

    result = runner.invoke(cli_main.app, ["project", "list"])

    assert result.exit_code == 1
    out = _out(result)
    assert "Database operation failed" in out
    assert "alembic" in out
    assert "Traceback" not in out
    assert secret not in out


def test_sqlalchemy_wrapping_gaierror_uses_dns_hint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gaierror wrapped inside SQLAlchemyError still emits the Docker/Host hint."""
    import socket

    from sqlalchemy.exc import OperationalError

    @asynccontextmanager
    async def _failing_scope():
        raise OperationalError("SELECT 1", {}, socket.gaierror(11001, "getaddrinfo failed"))
        yield  # pragma: no cover

    monkeypatch.setattr(cli_main, "session_scope", _failing_scope)

    result = runner.invoke(cli_main.app, ["project", "list"])

    assert result.exit_code == 1
    out = _out(result)
    assert "Could not resolve database host" in out
    assert "docker compose exec api" in out


# ── Commands: scaffold guards & --no-db guidance ──────────────────────────────

def test_scaffold_refuses_to_run_inside_container(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Running scaffold inside Docker exits cleanly with host + create hints."""
    monkeypatch.setenv("WINNOW_IN_CONTAINER", "1")
    monkeypatch.setattr(scaffold_mod, "_PROJECT_ROOT", tmp_path)

    result = runner.invoke(cli_main.app, ["project", "scaffold", "bird-app"])

    assert result.exit_code == 1
    out = _out(result)
    assert "not inside a container" in out
    assert "uv run winnow project scaffold bird-app\n" in out
    assert "uv run winnow project scaffold bird-app --no-db" in out
    assert "uv run winnow project create bird-app" in out
    assert "docker compose exec api winnow project create bird-app" in out
    assert list(tmp_path.iterdir()) == []


def test_scaffold_no_db_prints_create_reminder_and_next_steps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--no-db skips DB access, reminds to run project create, and lists next steps."""
    monkeypatch.delenv("WINNOW_IN_CONTAINER", raising=False)
    monkeypatch.setattr(scaffold_mod, "_PROJECT_ROOT", tmp_path)

    result = runner.invoke(
        cli_main.app, ["project", "scaffold", "bird-app", "--no-db"]
    )

    assert result.exit_code == 0
    out = _out(result)
    assert "Skipped creating the database row and API key (--no-db)" in out
    assert "uv run winnow project create bird-app" in out
    assert "docker compose exec api winnow project create bird-app" in out
    assert "Next steps:" in out
    assert (tmp_path / "app/registry/projects/bird_app.py").exists()


def test_scaffold_cli_accepts_multiple_entity_type_flags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--entity-type is repeatable and generates all entity configs."""
    monkeypatch.delenv("WINNOW_IN_CONTAINER", raising=False)
    monkeypatch.setattr(scaffold_mod, "_PROJECT_ROOT", tmp_path)

    result = runner.invoke(
        cli_main.app,
        [
            "project",
            "scaffold",
            "wildlife-app",
            "--entity-type",
            "bird",
            "--entity-type",
            "nest",
            "--no-db",
        ],
    )

    assert result.exit_code == 0, _out(result)
    builder_src = (tmp_path / "app/registry/projects/wildlife_app.py").read_text(encoding="utf-8")
    schema_src = (tmp_path / "app/schemas/projects/wildlife_app.py").read_text(encoding="utf-8")
    assert '"bird": EntityConfig(' in builder_src
    assert '"nest": EntityConfig(' in builder_src
    assert "class WildlifeAppBasePayload(BaseModel):" in schema_src
    assert "class BirdPayload(WildlifeAppBasePayload):" in schema_src
    assert "class NestPayload(WildlifeAppBasePayload):" in schema_src

