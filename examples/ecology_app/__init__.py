"""
Standalone multi-entity reference project — ``ecology-app``.

This package is kept outside ``app/registry/projects/`` so ``app/bootstrap.py``
does not auto-load it into production or auto-provision a database row for it.
It is split into three modules mirroring Winnow's real layer layout:

* ``schemas.py`` → in a real project: ``app/schemas/projects/<name>.py``
* ``rules.py``   → in a real project: ``app/scoring/projects/<name>/``
* ``builder.py`` → in a real project: ``app/registry/projects/<name>.py``

Imported directly by ``app/tests/api/test_multi_entity.py`` so this example
stays continuously verified by ``uv run pytest``.
"""

from examples.ecology_app.builder import EcologyProjectBuilder
from examples.ecology_app.rules import (
    PhotoEvidenceRule,
    SightingDetailRule,
    TrackClarityRule,
)
from examples.ecology_app.schemas import (
    EcologyBasePayload,
    SightingPayload,
    TrackPayload,
)

__all__ = [
    "EcologyBasePayload",
    "EcologyProjectBuilder",
    "PhotoEvidenceRule",
    "SightingDetailRule",
    "SightingPayload",
    "TrackClarityRule",
    "TrackPayload",
]
