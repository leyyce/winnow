"""
Registry manager — container and lookup for all registered projects.

``ProjectRegistryEntry`` is a fully assembled configuration bundle for one
project. ``Registry`` is the singleton that stores and resolves entries by
slug.

Design notes
------------
* The registry itself is **value-agnostic**: it stores whatever a
  ``ProjectBuilder`` hands it and never inspects numeric parameters.
* Projects are loaded at application startup via ``app/bootstrap.py``.
* Configuration source is **split** (see 02_architecture_patterns.md §3):
  *behaviour* — payload schema, scoring rules and weights, thresholds,
  governance tiers — lives here, in code, where it is type-checked and reviewable
  in git.  *Identity, credentials, and operational config* — UUID, slug, API key,
  webhook URL, active flag — live in the ``projects`` table and are read per
  request via ``app/services/project_service.py``.  This registry therefore holds
  no secrets and needs no database access.
* Entries are keyed by the project **slug**, matching ``projects.slug``.

Architectural Trade-off — Pragmatic Domain Imports (W2)
--------------------------------------------------------
``ProjectRegistryEntry`` imports concrete types from the scoring and governance
layers (``ScoringPipeline``, ``TrustAdvisor``, ``GovernancePolicy``).
Architecturally the registry should be fully domain-agnostic; however,
removing these imports would require replacing the typed dataclass fields with
``Any``, destroying IDE type-hinting and auto-complete for every service and
test that consumes ``ProjectRegistryEntry``.

Decision: accept this pragmatic trade-off.
* Only **abstract base types / concrete infrastructure classes** are imported —
  never project-specific rule implementations.
* The registry never inspects or calls any domain logic; it is a typed
  container only.
* This decision is documented here and in
  ``docs/architecture/02_architecture_patterns.md`` §3.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Type

from pydantic import BaseModel

from app.core.exceptions import InvalidEntityTypeError, ProjectNotFoundError
from app.governance.base import GovernancePolicy
from app.schemas.results import ThresholdConfig
from app.scoring.common.trust_advisor import TrustAdvisor
from app.scoring.pipeline import ScoringPipeline

if TYPE_CHECKING:
    from app.registry.base import ProjectBuilder


@dataclass(frozen=True)
class EntityConfig:
    """
    Behavioural configuration for a single ``entity_type`` within a project.

    Bundles the Stage 1 payload schema, Stage 2/4-input scoring pipeline,
    advisory thresholds, and governance policy for one entity variant.
    All cross-component invariants are enforced at construction time so
    misconfigured projects fail fast during ``bootstrap()``.
    """

    payload_schema: Type[BaseModel]      # Stage 1 validation schema class
    pipeline: ScoringPipeline            # Stage 2 + 4-input scoring pipeline
    thresholds: ThresholdConfig          # advisory score thresholds for routing
    governance_policy: GovernancePolicy  # review tiers + reviewer eligibility

    def __post_init__(self) -> None:
        # 1. Check payload schema is a concrete Pydantic BaseModel subclass
        if not (isinstance(self.payload_schema, type) and issubclass(self.payload_schema, BaseModel)):
            raise TypeError(
                f"payload_schema must be a Pydantic BaseModel subclass, got {self.payload_schema!r}"
            )

        # 2. Ensure required components are initialized
        if self.pipeline is None or self.thresholds is None or self.governance_policy is None:
            raise ValueError(
                "EntityConfig requires pipeline, thresholds, and governance_policy to be initialized."
            )

        # 3. Verify every rule in the pipeline accepts this entity's payload_schema.
        #    Context-only rules declare payload_type=BaseModel (always compatible);
        #    shared project rules declare a common BasePayload; entity-specific
        #    rules declare the concrete payload subclass.
        for rule in self.pipeline.rules:
            if not issubclass(self.payload_schema, rule.payload_type):
                raise TypeError(
                    f"Rule {rule.name!r} expects payload type {rule.payload_type.__name__}, "
                    f"which is incompatible with payload_schema {self.payload_schema.__name__}."
                )

        # 4. Ensure every confidence score in the manual vote range is reachable by a governance tier
        if not self.governance_policy.reaches_threshold(self.thresholds.manual_review_min):
            raise ValueError(
                "Manual vote range not fully covered by governance policies. "
                f"manual_review_min: {self.thresholds.manual_review_min}"
            )


@dataclass
class ProjectRegistryEntry:
    """
    Fully assembled behavioural configuration for a registered project.

    Resolved by the registry on every scoring / governance service call.
    Per-entity behaviour (schema, scoring pipeline, thresholds, governance)
    lives in ``entities`` keyed by ``entity_type``; the ``trust_advisor`` is
    project-wide because each client maintains a single trust scale per user.
    """

    entities: dict[str, EntityConfig]
    trust_advisor: TrustAdvisor          # Stage 4-output trust adjustment advisor (project-wide)

    def __post_init__(self) -> None:
        if not isinstance(self.entities, dict) or not self.entities:
            raise ValueError(
                "ProjectRegistryEntry requires a non-empty 'entities' dict mapping "
                "entity_type -> EntityConfig."
            )

        for entity_type, entity_cfg in self.entities.items():
            if not isinstance(entity_type, str) or not entity_type.strip():
                raise ValueError(
                    f"Entity type key must be a non-empty string, got {entity_type!r}."
                )
            if not isinstance(entity_cfg, EntityConfig):
                raise TypeError(
                    f"Entity '{entity_type}' configuration must be an EntityConfig, "
                    f"got {type(entity_cfg).__name__}."
                )

        if self.trust_advisor is None:
            raise ValueError("ProjectRegistryEntry requires 'trust_advisor' to be initialized.")

    @property
    def valid_entity_types(self) -> list[str]:
        """Return the ordered list of accepted ``entity_type`` keys for this project."""
        return list(self.entities)

    def get_entity_config(self, entity_type: str, project_slug: str) -> EntityConfig:
        """
        Resolve the ``EntityConfig`` for ``entity_type`` within this project.

        Raises ``InvalidEntityTypeError`` if ``entity_type`` is not registered
        for this project.
        """
        entity_cfg = self.entities.get(entity_type)
        if entity_cfg is None:
            raise InvalidEntityTypeError(entity_type, project_slug, self.valid_entity_types)
        return entity_cfg


class Registry:
    """
    Project registry singleton. Projects are loaded at startup by the bootstrap
    module. The registry is deliberately ignorant of any project-specific logic.
    """

    def __init__(self) -> None:
        self._entries: dict[str, ProjectRegistryEntry] = {}

    def load(self, builder: "ProjectBuilder", *, allow_overwrite: bool = False) -> None:
        """
        Build and register a project using the provided ``ProjectBuilder``.

        Parameters
        ----------
        builder:
            A ``ProjectBuilder`` whose ``build()`` method assembles the full
            ``ProjectRegistryEntry``.
        allow_overwrite:
            If ``False`` (default) and a project with the same ``slug``
            is already registered, raises ``ValueError`` to prevent silent
            double-registration at bootstrap time (§2.1 collision guard).
            Set to ``True`` in test fixtures that re-register the same project
            across multiple test cases for idempotency.
        """
        self.register(builder.slug, builder.build(), allow_overwrite=allow_overwrite)

    def register(
        self,
        slug: str,
        entry: ProjectRegistryEntry,
        *,
        allow_overwrite: bool = False,
    ) -> None:
        """
        Low-level registration — prefer ``load(builder)`` for new projects.

        Parameters
        ----------
        slug:
            Unique string identifier for the project (matches the value in
            ``UNIQUE(slug)`` on the ``projects`` DB table).
        entry:
            Fully assembled ``ProjectRegistryEntry`` to store.
        allow_overwrite:
            Controls collision behaviour.  ``False`` by default so that
            production bootstrap calls fail loudly on duplicate IDs rather
            than silently clobbering an existing registration.  Pass
            ``allow_overwrite=True`` in test fixtures that need idempotent
            re-registration.  See docs/architecture/05_database_design.md §2.1.
        """
        if not allow_overwrite and slug in self._entries:
            raise ValueError(
                f"Project {slug!r} is already registered. "
                "Pass allow_overwrite=True to replace it intentionally "
                "(e.g. in test fixtures), or check for duplicate bootstrap calls."
            )

        self._entries[slug] = entry

    def unregister(self, slug: str) -> None:
        """
        Remove a project from the registry.

        Exists for test fixtures that register a temporary second project: the
        registry is a module-level singleton shared across the whole session, so
        a leaked entry would corrupt unrelated tests.
        """
        self._entries.pop(slug, None)

    def get_config(self, slug: str) -> ProjectRegistryEntry:
        """
        Return the ``ProjectRegistryEntry`` for the given slug.
        Raises ``ProjectNotFoundError`` with a descriptive message if not registered.
        """
        try:
            return self._entries[slug]
        except KeyError:
            raise ProjectNotFoundError(slug)

    @property
    def registered_projects(self) -> list[str]:
        """Return a list of all registered project identifiers."""
        return list(self._entries)


# ── Module-level singleton — consumed by services via dependency injection ───
registry = Registry()
