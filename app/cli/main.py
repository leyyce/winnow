"""
``winnow`` CLI entry point.

Operator commands for managing projects: scaffolding their code and
administering the identity, credentials, and operational config in ``projects``.

    uv run winnow project --help

Design notes
------------
* Commands are thin. Every mutation goes through ``app/services/project_service.py``
  — the CLI is a third entry point alongside ``api/`` and ``workers/``, and like
  them it never touches models directly.
* Each command owns one ``session_scope()``, which commits on clean exit and
  rolls back on error, so a failed command leaves nothing half-applied.
* ``typer`` commands are synchronous, so each wraps its async body in
  ``asyncio.run``.
* **A full API key is printed only by ``create``, ``rotate-key``, and
  ``scaffold``.** ``list`` and ``show`` print the stored prefix, never anything
  usable — keys are held as SHA-256 digests and cannot be recovered.
"""
from __future__ import annotations

import asyncio
import os
import socket
from collections.abc import Coroutine
from pathlib import Path
from typing import Any, TypeVar

import click
import typer
from sqlalchemy.exc import SQLAlchemyError

from app.bootstrap import bootstrap
from app.cli import scaffold as scaffold_mod
from app.core.config import settings
from app.core.exceptions import ProjectNotFoundError
from app.db.session import session_scope
from app.models.project import Project
from app.registry.manager import registry
from app.services import project_service

T = TypeVar("T")

app = typer.Typer(
    name="winnow",
    help="Operator tooling for the Winnow QA & governance service.",
    no_args_is_help=True,
)

project_app = typer.Typer(
    name="project",
    help="Create, inspect, and administer registered projects.",
    no_args_is_help=True,
)
app.add_typer(project_app)


# ── Output & execution helpers ────────────────────────────────────────────────

def _echo_key(slug: str, api_key: str) -> None:
    """Print a freshly issued key with an unmissable one-time warning."""
    typer.echo("")
    typer.secho(f"  API key for '{slug}':", bold=True)
    typer.secho(f"  {api_key}", fg=typer.colors.GREEN, bold=True)
    typer.secho(
        "  Shown once — only a SHA-256 hash is stored. Save it now; if it is\n"
        "  lost the only recovery is 'winnow project rotate-key'.",
        fg=typer.colors.YELLOW,
    )
    typer.echo("")


def _registered_entity_types(slug: str) -> list[str] | None:
    """Return configured entity types for a code-registered project, or None."""
    if slug not in registry.registered_projects:
        return None
    return registry.get_config(slug).valid_entity_types


def _echo_config(
    project: Project,
    *,
    registered: bool,
    entity_types: list[str] | None = None,
) -> None:
    """Print one project's configuration as aligned key/value lines."""
    rows = [
        # The three identifiers, deliberately shown separately (ADR-DB-012):
        # the UUID is internal, the slug is what clients send, the display name
        # is a label.
        ("ID", str(project.id)),
        ("Slug", project.slug),
        ("Display name", project.display_name),
        ("Description", project.description or "—"),
        ("Contact", project.contact_email or "—"),
        ("Status", "active" if project.is_active else "DISABLED"),
        ("Code registered", "yes" if registered else "NO — no ProjectBuilder found"),
        ("Entity types", ", ".join(entity_types) if entity_types else "—"),
        ("API key", f"{project.api_key_prefix}… (hashed)"),
        ("Key created", project.api_key_created_at.isoformat()),
        ("Auto-provisioned", "yes — rotate before deploying" if project.auto_provisioned else "no"),
        ("Webhook URL", project.webhook_url or "— (no callbacks configured)"),
        ("Webhook attempts", project.webhook_max_attempts or "default"),
    ]
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        typer.echo(f"  {label.ljust(width)}  {value}")


def _fail(message: str) -> None:
    """Print an error and exit non-zero."""
    typer.secho(f"Error: {message}", fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


def _current_command_hint() -> str:
    """Return the invoked CLI command path (e.g. ``winnow project list``) for hints."""
    ctx = click.get_current_context(silent=True)
    if ctx is not None and ctx.command_path:
        return ctx.command_path
    return "winnow project list"


def _fail_dns_resolution() -> None:
    """Emit a friendly, actionable error when ``POSTGRES_HOST`` cannot be resolved."""
    cmd = _current_command_hint()
    typer.secho(
        f"Error: Could not resolve database host '{settings.POSTGRES_HOST}' "
        f"(port {settings.POSTGRES_PORT}).",
        fg=typer.colors.RED,
        err=True,
    )
    typer.secho(
        "\nHint: If winnow runs in Docker Compose, the service hostname "
        f"'{settings.POSTGRES_HOST}' is only reachable inside the Docker network.\n"
        f"  Inside Docker:  docker compose exec api {cmd}\n"
        f'  On PowerShell:  $env:POSTGRES_HOST="localhost"; uv run {cmd}\n'
        f"  On Bash/zsh:    POSTGRES_HOST=localhost uv run {cmd}",
        fg=typer.colors.YELLOW,
        err=True,
    )
    raise typer.Exit(code=1)


def _run_db(coro: Coroutine[Any, Any, T]) -> T:
    """
    Execute an async database operation with operator-friendly connection errors.

    Translates low-level DNS, TCP, and SQLAlchemy failures into concise messages
    without tracebacks and without ever printing database passwords or full URLs.
    Domain errors (``ValueError``, ``ProjectNotFoundError``) pass through untouched.
    """
    try:
        return asyncio.run(coro)
    except socket.gaierror:
        _fail_dns_resolution()
    except (ConnectionError, TimeoutError, OSError) as exc:
        typer.secho(
            f"Error: Could not connect to PostgreSQL at "
            f"{settings.POSTGRES_HOST}:{settings.POSTGRES_PORT} ({exc}).",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "\nHint: Ensure PostgreSQL is running (e.g. 'docker compose up -d db') "
            "and verify POSTGRES_HOST / POSTGRES_PORT in .env.",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)
    except SQLAlchemyError as exc:
        orig = getattr(exc, "orig", None)
        if isinstance(orig, socket.gaierror):
            _fail_dns_resolution()
        detail = str(orig or exc).splitlines()[0]
        typer.secho(
            f"Error: Database operation failed ({type(exc).__name__}): {detail}",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "\nHint: Check database credentials in .env and ensure migrations are "
            "applied ('uv run alembic -c app/db/migrations/alembic.ini upgrade head').",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)


# ── Commands ──────────────────────────────────────────────────────────────────

@project_app.command("create")
def create_project(
    slug: str = typer.Argument(..., help="Project identifier, e.g. 'bird-app'."),
    display_name: str = typer.Option(None, help="Human-readable name."),
    description: str = typer.Option(None, help="What this project collects."),
    contact_email: str = typer.Option(None, help="Operator contact address."),
    webhook_url: str = typer.Option(None, help="Client callback URL for events."),
    webhook_max_attempts: int = typer.Option(
        None, help="Delivery attempt budget; omit to use the global default."
    ),
) -> None:
    """Create a project's config row and issue its first API key."""

    async def _run() -> str:
        async with session_scope() as db:
            _, api_key = await project_service.create_project(
                slug,
                display_name=display_name,
                description=description,
                contact_email=contact_email,
                webhook_url=webhook_url,
                webhook_max_attempts=webhook_max_attempts,
                db=db,
            )
            return api_key

    try:
        api_key = _run_db(_run())
    except ValueError as exc:
        _fail(str(exc))
        return

    typer.secho(f"Created project '{slug}'.", fg=typer.colors.GREEN)
    _echo_key(slug, api_key)

    bootstrap()
    if slug not in registry.registered_projects:
        typer.secho(
            f"Note: no ProjectBuilder found for '{slug}'. Submissions "
            f"will be rejected until one exists — run "
            f"'winnow project scaffold {slug}' to generate it.",
            fg=typer.colors.YELLOW,
        )


@project_app.command("list")
def list_projects() -> None:
    """List every project with its status and key prefix."""

    async def _run() -> list[Project]:
        async with session_scope() as db:
            return await project_service.list_projects(db)

    projects = _run_db(_run())
    if not projects:
        typer.echo("No projects configured. Create one with 'winnow project create'.")
        return

    bootstrap()
    registered = set(registry.registered_projects)

    header = f"  {'SLUG'.ljust(20)} {'KEY'.ljust(16)} {'STATUS'.ljust(10)} CODE"
    typer.secho(header, bold=True)
    for project in projects:
        status = "active" if project.is_active else "disabled"
        code = "ok" if project.slug in registered else "missing builder"
        typer.echo(
            f"  {project.slug.ljust(20)} "
            f"{(project.api_key_prefix + '…').ljust(16)} "
            f"{status.ljust(10)} {code}"
        )

    orphans = registered - {p.slug for p in projects}
    if orphans:
        typer.secho(
            f"\n  {len(orphans)} project(s) in code without a config row: "
            f"{', '.join(sorted(orphans))}.\n"
            "  They are auto-provisioned on next startup, or run "
            "'winnow project create <id>'.",
            fg=typer.colors.YELLOW,
        )


@project_app.command("show")
def show_project(
    slug: str = typer.Argument(..., help="Project identifier."),
) -> None:
    """Show one project's configuration. Never prints a usable key."""

    async def _run() -> Project:
        async with session_scope() as db:
            return await project_service.require_by_slug(slug, db)

    try:
        project = _run_db(_run())
    except ProjectNotFoundError as exc:
        _fail(str(exc))
        return

    bootstrap()
    typer.echo("")
    _echo_config(
        project,
        registered=slug in registry.registered_projects,
        entity_types=_registered_entity_types(slug),
    )
    typer.echo("")


@project_app.command("update")
def update_project(
    slug: str = typer.Argument(..., help="Project identifier."),
    display_name: str = typer.Option(None, help="Human-readable name."),
    description: str = typer.Option(None, help="What this project collects."),
    contact_email: str = typer.Option(None, help="Operator contact address."),
    webhook_url: str = typer.Option(None, help="Client callback URL for events."),
    clear_webhook_url: bool = typer.Option(
        False,
        "--clear-webhook-url",
        help="Remove the configured webhook URL (sets it to NULL; disables outbound callbacks).",
    ),
    webhook_max_attempts: int = typer.Option(
        None, help="Delivery attempt budget for outbound webhooks."
    ),
) -> None:
    """Update a project's metadata or webhook settings without touching its key."""
    if (
        all(
            v is None
            for v in (
                display_name,
                description,
                contact_email,
                webhook_url,
                webhook_max_attempts,
            )
        )
        and not clear_webhook_url
    ):
        _fail("No fields specified to update. Pass at least one option (see --help).")
        return

    if clear_webhook_url and webhook_url is not None:
        _fail("Cannot pass both --webhook-url and --clear-webhook-url.")
        return

    async def _run() -> Project:
        async with session_scope() as db:
            return await project_service.update_config(
                slug,
                display_name=display_name,
                description=description,
                contact_email=contact_email,
                webhook_url=webhook_url,
                clear_webhook_url=clear_webhook_url,
                webhook_max_attempts=webhook_max_attempts,
                db=db,
            )

    try:
        project = _run_db(_run())
    except (ProjectNotFoundError, ValueError) as exc:
        _fail(str(exc))
        return

    bootstrap()
    typer.secho(f"Updated project '{slug}'.", fg=typer.colors.GREEN)
    typer.echo("")
    _echo_config(
        project,
        registered=slug in registry.registered_projects,
        entity_types=_registered_entity_types(slug),
    )
    typer.echo("")


@project_app.command("rename")
def rename_project(
    slug: str = typer.Argument(..., help="Current project identifier."),
    new_slug: str = typer.Argument(..., help="New project identifier (lower-case kebab-case)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Rename a project's slug while preserving its UUID, API key, and history."""
    if not yes:
        typer.confirm(
            f"Renaming '{slug}' to '{new_slug}' changes the identifier clients "
            "must send and requires updating ProjectBuilder.slug in code before "
            "restarting Winnow. Historical submissions stay attributed by UUID. Continue?",
            abort=True,
        )

    async def _run() -> Project:
        async with session_scope() as db:
            return await project_service.rename(slug, new_slug, db)

    try:
        project = _run_db(_run())
    except (ProjectNotFoundError, ValueError) as exc:
        _fail(str(exc))
        return

    bootstrap()
    registered = set(registry.registered_projects)
    typer.secho(f"Renamed project '{slug}' -> '{new_slug}'.", fg=typer.colors.GREEN)
    typer.echo("")
    _echo_config(
        project,
        registered=new_slug in registered,
        entity_types=_registered_entity_types(new_slug),
    )
    typer.echo("")

    if slug != new_slug and slug in registered:
        typer.secho(
            f"WARNING: ProjectBuilder for the old slug '{slug}' is still registered "
            "in code.\n"
            f"  Update ProjectBuilder.slug from '{slug}' to '{new_slug}' BEFORE "
            "restarting Winnow —\n"
            f"  otherwise startup auto-provisioning will silently create a duplicate "
            f"'{slug}' row in 'projects'.",
            fg=typer.colors.YELLOW,
            bold=True,
        )
    if new_slug not in registered:
        typer.secho(
            f"Note: no ProjectBuilder is registered for '{new_slug}' yet. "
            f"Submissions for '{new_slug}' will be rejected until the builder's "
            "slug matches and Winnow is restarted.",
            fg=typer.colors.YELLOW,
        )
    elif slug == new_slug or slug not in registered:
        typer.secho(
            f"Code registry check: ProjectBuilder for '{new_slug}' is registered — "
            "ready to restart Winnow.",
            fg=typer.colors.GREEN,
        )


@project_app.command("rotate-key")
def rotate_key(
    slug: str = typer.Argument(..., help="Project identifier."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip the confirmation prompt."),
) -> None:
    """Issue a new API key, immediately invalidating the current one."""
    if not yes:
        typer.confirm(
            f"Rotating '{slug}' invalidates its current key immediately. "
            "Any client still using it will start receiving 401s. Continue?",
            abort=True,
        )

    async def _run() -> str:
        async with session_scope() as db:
            return await project_service.rotate_api_key(slug, db)

    try:
        api_key = _run_db(_run())
    except ProjectNotFoundError as exc:
        _fail(str(exc))
        return

    typer.secho(f"Rotated API key for '{slug}'.", fg=typer.colors.GREEN)
    _echo_key(slug, api_key)


@project_app.command("enable")
def enable_project(
    slug: str = typer.Argument(..., help="Project identifier."),
) -> None:
    """Restore a suspended project's API access."""
    _set_active(slug, True)


@project_app.command("disable")
def disable_project(
    slug: str = typer.Argument(..., help="Project identifier."),
) -> None:
    """Suspend a project's API access without deleting any of its data."""
    _set_active(slug, False)


def _set_active(slug: str, active: bool) -> None:
    """Shared body for ``enable`` / ``disable``."""

    async def _run() -> None:
        async with session_scope() as db:
            await project_service.set_active(slug, active, db)

    try:
        _run_db(_run())
    except ProjectNotFoundError as exc:
        _fail(str(exc))
        return

    verb = "Enabled" if active else "Disabled"
    typer.secho(f"{verb} project '{slug}'.", fg=typer.colors.GREEN)
    if not active:
        typer.echo(
            "  Its API key now returns 403 project-disabled. Submission history "
            "is untouched."
        )


def _is_in_container() -> bool:
    """Return True when running inside a Docker/OCI container."""
    return (
        os.environ.get("WINNOW_IN_CONTAINER") == "1"
        or Path("/.dockerenv").exists()
    )


def _echo_scaffold_next_steps(module_name: str) -> None:
    """Print the post-scaffold checklist for implementing a new project."""
    typer.echo(
        "\nNext steps:\n"
        f"  1. Replace the TODOs in app/schemas/projects/{module_name}.py\n"
        f"  2. Replace the example rule in app/scoring/projects/{module_name}/\n"
        f"  3. Set the real weights and governance tiers in "
        f"app/registry/projects/{module_name}.py\n"
        "  4. Run 'uv run pytest' — the generated smoke tests must stay green."
    )


@project_app.command("scaffold")
def scaffold_project(
    slug: str = typer.Argument(..., help="Project identifier, e.g. 'bird-app'."),
    entity_type: list[str] | None = typer.Option(
        None,
        "--entity-type",
        help=(
            "Entity type(s) this project validates (repeatable, e.g. "
            "--entity-type bird --entity-type nest). Defaults to the module name."
        ),
    ),
    display_name: str = typer.Option(None, help="Human-readable name."),
    webhook_url: str = typer.Option(None, help="Client callback URL for events."),
    no_db: bool = typer.Option(
        False, "--no-db", help="Generate code only; skip creating the config row."
    ),
) -> None:
    """Generate a new project's code files, and by default its config row too."""
    if _is_in_container():
        typer.secho(
            "Error: 'winnow project scaffold' generates source files and must be "
            "run on your host machine, not inside a container.",
            fg=typer.colors.RED,
            err=True,
        )
        typer.secho(
            "\nHint: Run this on your host machine instead:\n"
            f"  uv run winnow project scaffold {slug}\n\n"
            "  Or generate the files without DB access (--no-db) and register "
            "the project later where PostgreSQL is reachable:\n"
            f"    uv run winnow project scaffold {slug} --no-db\n\n"
            "    Then register the project:\n"
            f"      On host:        uv run winnow project create {slug}\n"
            f"      Inside Docker:  docker compose exec api winnow project create {slug}",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        plan = scaffold_mod.build_plan(slug, entity_types=entity_type)
        written = scaffold_mod.write_plan(plan)
    except (scaffold_mod.ScaffoldError, OSError) as exc:
        _fail(str(exc))
        return

    typer.secho(f"Scaffolded project '{slug}':", fg=typer.colors.GREEN)
    for path in written:
        typer.echo(f"  + {path.relative_to(Path.cwd()) if path.is_relative_to(Path.cwd()) else path}")

    if no_db:
        typer.secho(
            "\nSkipped creating the database row and API key (--no-db).\n"
            "Register the project where PostgreSQL is reachable before using it:\n"
            f"  On host:        uv run winnow project create {slug}\n"
            f"  Inside Docker:  docker compose exec api winnow project create {slug}",
            fg=typer.colors.YELLOW,
        )
        _echo_scaffold_next_steps(plan.module_name)
        return

    async def _run() -> str:
        async with session_scope() as db:
            _, api_key = await project_service.create_project(
                slug,
                display_name=display_name,
                webhook_url=webhook_url,
                db=db,
            )
            return api_key

    try:
        api_key = _run_db(_run())
    except ValueError as exc:
        typer.secho(
            f"Code generated, but the config row was not created: {exc}",
            fg=typer.colors.YELLOW,
            err=True,
        )
        raise typer.Exit(code=1)

    _echo_key(slug, api_key)
    _echo_scaffold_next_steps(plan.module_name)


if __name__ == "__main__":  # pragma: no cover
    app()
