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
    assert scaffold_mod.build_plan("bird-app").entity_type == "bird_app"


def test_entity_type_can_be_overridden() -> None:
    """The domain noun is usually not the project name."""
    plan = scaffold_mod.build_plan("bird-app", entity_type="bird")

    assert plan.entity_type == "bird"
    assert 'valid_entity_types=["bird"]' in plan.files[
        Path("app/registry/projects/bird_app.py")
    ]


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

def test_generated_builder_satisfies_registry_invariants() -> None:
    """
    Import a generated builder and build it for real.

    This is the test that matters. ``bootstrap()`` swallows a builder that raises,
    logging a warning and moving on, so a template producing weights that sum to
    0.9 — or governance tiers that miss the manual-review band — would leave every
    scaffolded project silently unregistered. Generating into the real tree is
    what makes the relative imports resolve; cleanup is unconditional.
    """
    project_id = "scaffold-selftest"
    module_name = slug_mod.module_name_for(project_id)
    plan = scaffold_mod.build_plan(project_id, entity_type="widget")
    written = scaffold_mod.write_plan(plan, root=_REPO_ROOT)

    try:
        builder_module = importlib.import_module(f"app.registry.projects.{module_name}")
        builder = builder_module.ScaffoldSelftestProjectBuilder()

        entry = builder.build()  # raises if any invariant is violated

        assert builder.slug == project_id
        assert entry.valid_entity_types == ["widget"]
        assert abs(sum(r.weight for r in entry.pipeline.rules) - 1.0) < 1e-6
        assert entry.governance_policy.reaches_threshold(
            entry.thresholds.manual_review_min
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
    """show surfaces the operational fields an operator needs."""
    result = runner.invoke(cli_main.app, ["project", "show", "tree-app"])

    assert result.exit_code == 0
    assert "tree-app" in _out(result)
    assert "hashed" in _out(result)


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
