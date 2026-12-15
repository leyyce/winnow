"""
Project scaffolding — generate the code files a new project needs.

``bootstrap()`` discovers projects with ``pkgutil``, so registering a new one is
a **create-only** operation: no ``__init__.py`` and no existing module has to be
edited. This module therefore only ever writes new files, and refuses outright
if any target already exists rather than risking a half-overwritten project.

Generated layout for ``winnow project scaffold bird-app``::

    app/schemas/projects/bird_app.py                  BasePayload + per-entity subclasses
    app/scoring/projects/bird_app/__init__.py
    app/scoring/projects/bird_app/example_factor.py   one placeholder rule on BasePayload
    app/registry/projects/bird_app.py                 the ProjectBuilder (EntityConfig map)
    app/tests/scoring/test_bird_app_rules.py          smoke tests

References
----------
* Bootstrap contract: app/bootstrap.py
* Patterns:           docs/architecture/02_architecture_patterns.md §3b
"""
from __future__ import annotations

import re
from collections.abc import Sequence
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

# Lower-case identifier / kebab-case / snake_case entity type names.
_ENTITY_TYPE_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


class ScaffoldError(Exception):
    """Raised when a project cannot be scaffolded."""


@dataclass(frozen=True, slots=True)
class ScaffoldPlan:
    """The files a scaffold run will create, keyed by repo-relative path."""

    slug: str
    module_name: str
    class_prefix: str
    entity_types: tuple[str, ...]
    files: dict[Path, str]

    @property
    def paths(self) -> list[Path]:
        """Repo-relative paths in creation order."""
        return list(self.files)


def _entity_class_name(entity_type: str) -> str:
    """``'tree'`` → ``'TreePayload'``, ``'bird_nest'`` → ``'BirdNestPayload'``."""
    return f"{class_prefix_for(entity_type)}Payload"


def _resolve_entity_types(
    entity_types: Sequence[str] | None,
    *,
    default_entity: str,
    base_class_name: str,
) -> list[tuple[str, str]]:
    """
    Validate and normalize entity types into ``(entity_type, class_name)`` pairs.

    Rejects invalid syntax, duplicate entity types, and generated class-name
    collisions (both between two entities and with ``<ClassPrefix>BasePayload``).
    """
    raw = list(entity_types) if entity_types else [default_entity]

    seen_types: set[str] = set()
    seen_classes: dict[str, str] = {}
    resolved: list[tuple[str, str]] = []

    for et in raw:
        if not et or not _ENTITY_TYPE_RE.match(et):
            raise ScaffoldError(
                f"Invalid entity type {et!r}. Use lower-case letters, digits, "
                "hyphens, or underscores, starting with a letter (e.g. 'bird', 'bird_nest')."
            )
        if et in seen_types:
            raise ScaffoldError(f"Duplicate entity type {et!r}.")
        seen_types.add(et)

        cls_name = _entity_class_name(et)
        if cls_name == base_class_name:
            raise ScaffoldError(
                f"Entity type {et!r} maps to class {cls_name!r}, which collides with "
                f"the project base payload class {base_class_name!r}. Choose another name."
            )
        if cls_name in seen_classes:
            raise ScaffoldError(
                f"Entity types {seen_classes[cls_name]!r} and {et!r} both map to "
                f"payload class {cls_name!r}. Choose distinct names."
            )
        seen_classes[cls_name] = et
        resolved.append((et, cls_name))

    return resolved


def build_plan(
    slug: str,
    *,
    entity_types: Sequence[str] | None = None,
    root: Path | None = None,
) -> ScaffoldPlan:
    """
    Compute the files to generate, without touching the filesystem.

    Kept separate from ``write_plan`` so the CLI can preview, and so tests can
    assert on generated content without writing anything.

    Slug and entity-type validation errors are raised as ``ScaffoldError`` so
    callers only have to handle one exception type from this module.
    """
    try:
        validate_slug(slug)
    except InvalidSlugError as exc:
        raise ScaffoldError(str(exc)) from exc

    module_name = module_name_for(slug)
    class_prefix = class_prefix_for(slug)
    base_class_name = f"{class_prefix}BasePayload"

    resolved = _resolve_entity_types(
        entity_types,
        default_entity=module_name,
        base_class_name=base_class_name,
    )

    entity_subclasses = "".join(
        templates.ENTITY_SUBCLASS_TEMPLATE.substitute(
            class_prefix=class_prefix,
            entity_type=et,
            entity_class=cls_name,
        )
        for et, cls_name in resolved
    )
    entity_class_imports = "".join(f"    {cls_name},\n" for _, cls_name in resolved)
    entity_config_entries = "".join(
        templates.ENTITY_CONFIG_ENTRY_TEMPLATE.substitute(
            entity_type=et,
            entity_class=cls_name,
        )
        for et, cls_name in resolved
    )
    entity_schema_assertions = "".join(
        f'    assert entry.entities["{et}"].payload_schema is {cls_name}\n'
        for et, cls_name in resolved
    )

    resolved_names = tuple(et for et, _ in resolved)

    substitutions = {
        "slug": slug,
        "module_name": module_name,
        "class_prefix": class_prefix,
        "entity_subclasses": entity_subclasses,
        "entity_class_imports": entity_class_imports,
        "entity_config_entries": entity_config_entries,
        "entity_types_list": repr(list(resolved_names)),
        "entity_schema_assertions": entity_schema_assertions,
        "primary_entity_class": resolved[0][1],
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
        entity_types=resolved_names,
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
