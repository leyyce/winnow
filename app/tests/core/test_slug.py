"""
Tests for ``app/core/slug.py`` — project slug format rules.

The slug is not just a label: it becomes a Python module name and a class
prefix when a project is scaffolded, and it is what clients send on the wire.
These tests pin down exactly which strings are usable.
"""
from __future__ import annotations

import keyword

import pytest

from app.core.slug import (
    SLUG_MAX_LENGTH,
    InvalidSlugError,
    class_prefix_for,
    module_name_for,
    validate_slug,
)


# ── Identifier derivation ─────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("slug", "module", "prefix"),
    [
        ("bird-app", "bird_app", "BirdApp"),
        ("water", "water", "Water"),
        ("air-quality-monitor", "air_quality_monitor", "AirQualityMonitor"),
        ("x2", "x2", "X2"),
    ],
)
def test_identifier_derivation(slug: str, module: str, prefix: str) -> None:
    """A slug maps unambiguously onto a module name and a class prefix."""
    assert module_name_for(slug) == module
    assert class_prefix_for(slug) == prefix


# ── Accepted slugs ────────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "slug",
    ["tree-app", "bird-app-2", "water", "a1", "air-quality-monitor", "x" * SLUG_MAX_LENGTH],
)
def test_valid_slugs_are_accepted(slug: str) -> None:
    """Lower-case kebab-case within the length bounds is valid."""
    validate_slug(slug)  # must not raise


@pytest.mark.parametrize("slug", ["match", "case", "type"])
def test_soft_keywords_are_accepted(slug: str) -> None:
    """
    Soft keywords are legal module names and must not be rejected.

    ``match``/``case``/``type`` are contextual in Python's grammar — a module
    called ``match.py`` imports perfectly well.
    """
    assert not keyword.iskeyword(slug)
    validate_slug(slug)


# ── Rejected formats ──────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    ("slug", "reason"),
    [
        ("Tree-App", "upper case"),
        ("tree_app", "underscore — would collide with tree-app's module name"),
        ("-tree", "leading hyphen"),
        ("tree-", "trailing hyphen"),
        ("tree--app", "double hyphen"),
        ("1bird", "leading digit — invalid class prefix"),
        ("bird app", "space"),
        ("bird.app", "dot"),
        ("bird/app", "slash"),
    ],
)
def test_malformed_slugs_are_rejected(slug: str, reason: str) -> None:
    """Anything that would not map cleanly onto a module and class name."""
    with pytest.raises(InvalidSlugError):
        validate_slug(slug)


@pytest.mark.parametrize("slug", ["", "a", "x" * (SLUG_MAX_LENGTH + 1)])
def test_length_bounds_are_enforced(slug: str) -> None:
    """Empty, single-character, and over-long slugs are refused."""
    with pytest.raises(InvalidSlugError):
        validate_slug(slug)


# ── The keyword guard ─────────────────────────────────────────────────────────

@pytest.mark.parametrize(
    "slug",
    ["class", "import", "lambda", "def", "return", "try", "for", "if", "in", "not"],
)
def test_python_keywords_are_rejected(slug: str) -> None:
    """
    A slug that is a Python keyword would generate an unimportable module.

    ``winnow project scaffold class`` would write
    ``app/registry/projects/class.py``; ``bootstrap()`` swallows import failures,
    so the project would silently never register — exactly the invisible failure
    mode Sprint 6.1 existed to remove. Rejecting up front is the whole point.
    """
    assert keyword.iskeyword(slug)

    with pytest.raises(InvalidSlugError, match="keyword"):
        validate_slug(slug)


def test_keyword_only_rejected_when_it_is_the_whole_slug() -> None:
    """``class-app`` maps to ``class_app``, which is a fine module name."""
    validate_slug("class-app")
    validate_slug("import-export")


def test_every_python_keyword_that_looks_like_a_slug_is_caught() -> None:
    """
    Exhaustive guard rather than a hand-maintained list.

    Any lower-case keyword would pass the regex, so the check must be derived
    from ``keyword.kwlist`` — not from an enumeration that drifts as the
    language evolves.
    """
    slug_shaped = [k for k in keyword.kwlist if k.islower() and k.isalpha()]

    for kw in slug_shaped:
        if len(kw) < 2:
            continue
        with pytest.raises(InvalidSlugError):
            validate_slug(kw)
