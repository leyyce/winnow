"""
Project slug format — the one place the rules live.

A project has three identifiers (ADR-DB-012): an internal UUID, a **slug**, and a
display name.  The slug is the stable, human-readable one: clients send it as
``metadata.project_slug``, the registry is keyed by it, and
``winnow project scaffold`` derives file and class names from it.

Format
------
Lower-case kebab-case::

    tree-app    bird-app-2    water        ✓
    Tree-App    tree_app      -tree        ✗
    tree--app   tree-         a            ✗

The constraint is not cosmetic.  A slug is turned into a Python module name
(``bird-app`` → ``app/registry/projects/bird_app.py``) and a class prefix
(``BirdApp``), so anything that does not map cleanly onto both would produce code
that cannot be imported.

The keyword guard
-----------------
The load-bearing check is ``keyword.iskeyword``.  A slug like ``class`` or
``import`` passes the regex but generates ``app/registry/projects/class.py``,
which ``importlib`` cannot load — and ``bootstrap()`` deliberately swallows import
failures, so the project would silently never register.  That is precisely the
class of invisible failure Sprint 6.1 existed to remove, so it is rejected up
front instead.

**Soft** keywords (``match``, ``case``, ``type``) are legal module names and are
deliberately *not* rejected.

Enforcement
-----------
``validate_slug`` is called by ``project_service`` when a project is created, so
the CLI, the API, and startup auto-provisioning all inherit it.  A ``CHECK``
constraint on ``projects.slug`` backs it up at the database level.  The wire
schemas deliberately do **not** re-apply the pattern: an unrecognised slug is an
authentication or scope outcome (401/403), not a validation error.

References
----------
* Database design: docs/architecture/05_database_design.md — ADR-DB-012
* API contract:    docs/architecture/03_api_contracts.md §0
"""
from __future__ import annotations

import keyword
import re

# Lower-case alphanumeric words joined by single hyphens, starting with a letter.
SLUG_PATTERN = r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$"

# 63 matches the DNS label limit and PostgreSQL's identifier length — a sane cap
# for something that appears in URLs, log lines, and file names.
SLUG_MIN_LENGTH = 2
SLUG_MAX_LENGTH = 63

_SLUG_RE = re.compile(SLUG_PATTERN)


class InvalidSlugError(ValueError):
    """Raised when a project slug does not satisfy the required format."""


def module_name_for(slug: str) -> str:
    """``'bird-app'`` → ``'bird_app'`` (a valid Python module name)."""
    return slug.replace("-", "_")


def class_prefix_for(slug: str) -> str:
    """``'bird-app'`` → ``'BirdApp'`` (a valid Python class-name prefix)."""
    return "".join(part.capitalize() for part in re.split(r"[-_]", slug) if part)


def validate_slug(slug: str) -> None:
    """
    Raise ``InvalidSlugError`` unless ``slug`` is a usable project slug.

    Checks run in order of increasing specificity so the error message names the
    actual problem rather than a generic pattern mismatch.
    """
    if not slug:
        raise InvalidSlugError("Project slug cannot be empty.")

    if not (SLUG_MIN_LENGTH <= len(slug) <= SLUG_MAX_LENGTH):
        raise InvalidSlugError(
            f"Project slug {slug!r} must be between {SLUG_MIN_LENGTH} and "
            f"{SLUG_MAX_LENGTH} characters (got {len(slug)})."
        )

    if not _SLUG_RE.match(slug):
        raise InvalidSlugError(
            f"Invalid project slug {slug!r}. Use lower-case kebab-case — "
            "letters, digits, and single hyphens between words, starting with a "
            "letter (e.g. 'bird-app')."
        )

    module_name = module_name_for(slug)
    if keyword.iskeyword(module_name):
        raise InvalidSlugError(
            f"Project slug {slug!r} maps to the Python keyword {module_name!r}, "
            "which cannot be used as a module name. The generated project file "
            "would be impossible to import. Choose another slug."
        )


__all__ = [
    "InvalidSlugError",
    "SLUG_MAX_LENGTH",
    "SLUG_MIN_LENGTH",
    "SLUG_PATTERN",
    "class_prefix_for",
    "module_name_for",
    "validate_slug",
]
