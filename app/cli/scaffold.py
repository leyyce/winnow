"""
Project scaffolding — generate the code files a new project needs.

``bootstrap()`` discovers projects with ``pkgutil``, so registering a new one is
a **create-only** operation: no ``__init__.py`` and no existing module has to be
edited. This module therefore only ever writes new files, and refuses outright
if any target already exists rather than risking a half-overwritten project.

Generated layout for ``winnow project scaffold bird-app``::

    app/schemas/projects/bird_app.py                  Stage 1 payload schema
    app/scoring/projects/bird_app/__init__.py
    app/scoring/projects/bird_app/example_factor.py   one placeholder rule
    app/registry/projects/bird_app.py                 the ProjectBuilder
    app/tests/scoring/test_bird_app_rules.py          smoke tests

References
----------
* Bootstrap contract: app/bootstrap.py
* Patterns:           docs/architecture/02_architecture_patterns.md §3b
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.cli import templates
from app.core.slug import (
    InvalidSlugError,
    class_prefix_for,
    module_name_for,
    validate_slug,
)

# Repo root, derived from this file: app/cli/scaffold.py → up three levels.
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


class ScaffoldError(Exception):
    """Raised when a project cannot be scaffolded."""


@dataclass(frozen=True, slots=True)
class ScaffoldPlan:
    """The files a scaffold run will create, keyed by repo-relative path."""

    slug: str
    module_name: str
    class_prefix: str
    entity_type: str
    files: dict[Path, str]

    @property
    def paths(self) -> list[Path]:
        """Repo-relative paths in creation order."""
        return list(self.files)


def build_plan(
    slug: str,
    *,
    entity_type: str | None = None,
    root: Path | None = None,
) -> ScaffoldPlan:
    """
    Compute the files to generate, without touching the filesystem.

    Kept separate from ``write_plan`` so the CLI can preview, and so tests can
    assert on generated content without writing anything.

    Slug validation is re-raised as ``ScaffoldError`` so callers only have to
    handle one exception type from this module.
    """
    try:
        validate_slug(slug)
    except InvalidSlugError as exc:
        raise ScaffoldError(str(exc)) from exc

    module_name = module_name_for(slug)
    class_prefix = class_prefix_for(slug)
    resolved_entity = entity_type or module_name

    substitutions = {
        "slug": slug,
        "module_name": module_name,
        "class_prefix": class_prefix,
        "entity_type": resolved_entity,
    }

    files = {
        Path("app/schemas/projects") / f"{module_name}.py":
            templates.PAYLOAD_TEMPLATE.substitute(substitutions),
        Path("app/scoring/projects") / module_name / "__init__.py":
            templates.RULE_PACKAGE_INIT.substitute(substitutions),
        Path("app/scoring/projects") / module_name / "example_factor.py":
            templates.RULE_TEMPLATE.substitute(substitutions),
        Path("app/registry/projects") / f"{module_name}.py":
            templates.BUILDER_TEMPLATE.substitute(substitutions),
        Path("app/tests/scoring") / f"test_{module_name}_rules.py":
            templates.TEST_TEMPLATE.substitute(substitutions),
    }

    return ScaffoldPlan(
        slug=slug,
        module_name=module_name,
        class_prefix=class_prefix,
        entity_type=resolved_entity,
        files=files,
    )


def write_plan(plan: ScaffoldPlan, *, root: Path | None = None) -> list[Path]:
    """
    Write a plan to disk and return the absolute paths created.

    Refuses if **any** target exists, checked up front so a partial project is
    never left behind.
    """
    base = root or _PROJECT_ROOT

    existing = [rel for rel in plan.files if (base / rel).exists()]
    if existing:
        listed = ", ".join(str(p) for p in existing)
        raise ScaffoldError(
            f"Refusing to overwrite existing file(s): {listed}. "
            f"Is project {plan.slug!r} already scaffolded?"
        )

    written: list[Path] = []
    for rel, content in plan.files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(target)

    return written


__all__ = [
    "ScaffoldError",
    "ScaffoldPlan",
    "build_plan",
    "write_plan",
]
