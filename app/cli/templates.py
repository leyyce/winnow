"""
Code templates for ``winnow project scaffold``.

Templates are Python format strings rather than files on disk so they cannot be
lost by a packaging mistake, and so the generated code is checked by the same
tooling as the rest of the module.  Placeholders use ``$``-style
``string.Template`` substitution to avoid fighting the ``{}`` in the generated
f-strings and dict literals.

Every scaffolded project always receives a ``<ClassPrefix>BasePayload`` class
and one concrete ``<Entity>Payload`` subclass per configured ``entity_type``.
That way even a single-entity project starts with a clean extension point for
shared fields and shared ``ScoringRule[<ClassPrefix>BasePayload]`` rules.

Three invariants every generated entity configuration must satisfy, or
``bootstrap()`` will skip the project with only a logged warning:

1. ``ScoringPipeline`` raises unless the rule weights sum to exactly ``1.0``.
   The template ships one example rule at ``0.5`` plus the generic
   ``TrustLevelRule`` at ``0.5``.
2. ``EntityConfig`` verifies ``issubclass(payload_schema, rule.payload_type)``
   for every rule in the pipeline.
3. ``EntityConfig`` requires the governance policy to cover every score in the
   manual-review band, so the template includes a tier at
   ``confidence_threshold=0.0``.

The generated code is intentionally *runnable but obviously provisional*: it
registers and scores correctly out of the box, and every value a real project
must revisit is marked ``TODO``.
"""
from __future__ import annotations

from string import Template

# ── app/schemas/projects/<module>.py ──────────────────────────────────────────

PAYLOAD_TEMPLATE = Template('''"""
Stage 1 payload schemas for the '$slug' project.

Stage 1 is pure Pydantic validation: structure, types, ranges, completeness.
Anything expressible as a ``Field`` constraint belongs here, not in a scoring
rule — a payload that fails these checks is rejected with 422 before any
scoring runs.

Shared fields live on ``${class_prefix}BasePayload`` so scoring rules that apply
to multiple entity types can type-hint against the base class. Entity-specific
fields belong on the concrete subclasses below.

TODO: replace the example fields below with this project's real measurements.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class ${class_prefix}BasePayload(BaseModel):
    """
    Base payload shared by all entity types in the '$slug' project.

    Put fields common to multiple entity types here so shared scoring rules can
    declare ``ScoringRule[${class_prefix}BasePayload]`` with full type safety.
    """

    model_config = ConfigDict(frozen=True)

    # TODO: replace with fields shared across this project's entity types
    # (or move entity-specific fields down into the concrete subclasses below).
    value: float = Field(
        gt=0,
        le=1000,
        description="Example measured quantity. Replace with real fields.",
    )
    note: str | None = Field(
        default=None,
        max_length=2000,
        description="Optional free-text note supplied by the submitter.",
    )
$entity_subclasses''')


ENTITY_SUBCLASS_TEMPLATE = Template('''

class ${entity_class}(${class_prefix}BasePayload):
    """Validated domain payload for a '$entity_type' submission."""

    # TODO: add fields specific to '$entity_type' submissions here.
    pass
''')


# ── app/scoring/projects/<module>/example_factor.py ───────────────────────────

RULE_TEMPLATE = Template('''"""
ExampleFactorRule — placeholder scoring factor for the '$slug' project.

Normalises the payload's example ``value`` against a project-configured maximum:

    score = min(value / value_max, 1.0)

Because this rule targets ``${class_prefix}BasePayload``, it can be attached to
any entity type whose payload inherits from that base class. Entity-specific
rules should subclass ``ScoringRule[<Specific>Payload]`` instead.

TODO: replace this with the project's real scoring factors. Every numeric
parameter must be injected via ``__init__`` from the ProjectBuilder — no magic
numbers inside a rule (Rule 3: Configuration is King).
"""
from __future__ import annotations

from app.schemas.envelope import UserContext
from app.schemas.projects.$module_name import ${class_prefix}BasePayload
from app.scoring.base import RuleResult, ScoringRule


class ExampleFactorRule(ScoringRule[${class_prefix}BasePayload]):
    """Normalises the example measurement against a configured maximum."""

    def __init__(self, *, weight: float, value_max: float) -> None:
        if value_max <= 0:
            raise ValueError("value_max must be > 0")
        self._weight = weight
        self._value_max = value_max

    @property
    def name(self) -> str:
        return "example_factor"

    @property
    def weight(self) -> float:
        return self._weight

    @property
    def payload_type(self) -> type[${class_prefix}BasePayload]:
        return ${class_prefix}BasePayload

    def _evaluate(
        self,
        payload: ${class_prefix}BasePayload,
        context: UserContext,
    ) -> RuleResult:
        score = min(payload.value / self._value_max, 1.0)
        return RuleResult(
            rule_name=self.name,
            score=score,
            details=f"value={payload.value}, max={self._value_max} -> {score:.4f}",
        )
''')


# ── app/registry/projects/<module>.py ─────────────────────────────────────────

BUILDER_TEMPLATE = Template('''"""
${class_prefix}ProjectBuilder — ProjectBuilder implementation for '$slug'.

This module is the single authoritative "Composer" that wires together:
  - Stage 1 payload schemas  (app.schemas.projects.$module_name)
  - Stage 2/4-input scoring rules  (app.scoring.projects.$module_name.*)
  - Stage 4-output trust advisor  (app.scoring.common.trust_advisor)
  - Governance tiers  (app.governance.base — configuration, not a subclass)

ALL numeric parameters (weights, thresholds, trust scales, penalty values) are
defined here and injected into rule/policy constructors. No magic numbers live
inside rule or policy implementations (Rule 3).

This file defines project *behaviour* only. Identity, credentials, and
operational config (UUID, slug, API key, webhook URL, active flag) live in the
``projects`` table — manage them with ``uv run winnow project ...``.

TODO: every value below is a placeholder. Revisit each one before using this
project for real submissions.
"""
from __future__ import annotations

from app.governance.base import GovernancePolicy, GovernanceTier
from app.registry.base import ProjectBuilder
from app.registry.manager import EntityConfig, ProjectRegistryEntry
from app.schemas.projects.$module_name import (
$entity_class_imports)
from app.schemas.results import RoleConfig, ThresholdConfig
from app.scoring.common.trust_advisor import TrustAdvisor, TrustAdvisorConfig
from app.scoring.common.trust_level import TrustLevelRule
from app.scoring.pipeline import ScoringPipeline
from app.scoring.projects.$module_name.example_factor import ExampleFactorRule


class ${class_prefix}ProjectBuilder(ProjectBuilder):
    """Composes the full ProjectRegistryEntry for the '$slug' project."""

    @property
    def slug(self) -> str:
        return "$slug"

    def build(self) -> ProjectRegistryEntry:
        # ── Scoring weights ──────────────────────────────────────────────────
        # ScoringPipeline validates that each entity's rule weights sum to
        # exactly 1.0 at construction time.
        w_example = 0.5
        w_trust = 0.5

        # ── Trust-level scale ────────────────────────────────────────────────
        trust_mid = 50
        trust_max = 100

        # ── Advisory thresholds (shared or per-entity) ───────────────────────
        thresholds = ThresholdConfig(auto_approve_min=80, manual_review_min=20)

        # ── Stage 4-output: Trust Advisor (project-wide) ─────────────────────
        trust_advisor = TrustAdvisor(
            TrustAdvisorConfig(
                reward_per_approval=1,
                penalty_per_rejection=3,
                streak_bonus=2,
                streak_threshold=3,
                max_trust=trust_max,
            )
        )

        # ── Governance tiers (shared or per-entity) ──────────────────────────
        # Tiers are evaluated cumulatively: every tier whose confidence_threshold
        # the score meets applies. The tier at 0.0 is required — without it, low
        # scores would fall outside every tier and the entry would be rejected.
        BLOCKED = ["guest", "banned"]

        governance_policy = GovernancePolicy(
            tiers=[
                GovernanceTier(
                    confidence_threshold=75.0,
                    review_tier="peer_review",
                    vote_threshold=1,
                    role_configs={
                        "expert": RoleConfig(weight=1, min_trust=0),
                    },
                    default_config=RoleConfig(weight=1, min_trust=30),
                    blocked_roles=BLOCKED,
                ),
                GovernanceTier(
                    confidence_threshold=0.0,
                    review_tier="expert_review",
                    vote_threshold=2,
                    role_configs={
                        "expert": RoleConfig(weight=2, min_trust=0),
                    },
                    default_config=RoleConfig(weight=1, min_trust=50),
                    blocked_roles=BLOCKED,
                ),
            ]
        )

        # ── Per-entity configurations ────────────────────────────────────────
        entities: dict[str, EntityConfig] = {
$entity_config_entries        }

        return ProjectRegistryEntry(
            entities=entities,
            trust_advisor=trust_advisor,
        )
''')


ENTITY_CONFIG_ENTRY_TEMPLATE = Template('''            "$entity_type": EntityConfig(
                payload_schema=${entity_class},
                pipeline=ScoringPipeline(
                    [
                        # TODO: replace with real scoring factors for '$entity_type'.
                        ExampleFactorRule(weight=w_example, value_max=100.0),
                        TrustLevelRule(
                            weight=w_trust,
                            trust_level_mid=trust_mid,
                            trust_level_max=trust_max,
                        ),
                    ]
                ),
                thresholds=thresholds,
                governance_policy=governance_policy,
            ),
''')


# ── app/tests/scoring/test_<module>_rules.py ──────────────────────────────────

TEST_TEMPLATE = Template('''"""
Smoke tests for the '$slug' project.

Generated by ``winnow project scaffold``. These assert the project is wired up
correctly — that it registers, its weights are valid, and its rules score. They
are deliberately thin: add real coverage for each rule's behaviour and its
negative boundaries as you replace the scaffolded placeholders (Rule 13).
"""
from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from app.registry.manager import registry
from app.registry.projects.$module_name import ${class_prefix}ProjectBuilder
from app.schemas.envelope import UserContext
from app.schemas.projects.$module_name import (
$entity_class_imports)
from app.scoring.projects.$module_name.example_factor import ExampleFactorRule


def _context(trust_level: int = 50) -> UserContext:
    """Return a minimal UserContext for rule evaluation."""
    return UserContext(
        user_id=uuid4(),
        username="tester",
        role="citizen",
        trust_level=trust_level,
        account_created_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
    )


def test_project_is_registered() -> None:
    """bootstrap() must discover this project without any manual import."""
    assert "$slug" in registry.registered_projects


def test_entry_builds() -> None:
    """build() must satisfy every EntityConfig and ProjectRegistryEntry invariant."""
    entry = ${class_prefix}ProjectBuilder().build()

    assert entry.valid_entity_types == $entity_types_list
$entity_schema_assertions

def test_weights_sum_to_one() -> None:
    """ScoringPipeline rejects any entity pipeline whose weights do not sum to 1.0."""
    entry = ${class_prefix}ProjectBuilder().build()

    for entity_cfg in entry.entities.values():
        total = sum(rule.weight for rule in entity_cfg.pipeline.rules)
        assert abs(total - 1.0) < 1e-6


def test_governance_covers_the_manual_review_band() -> None:
    """Every score in the manual band must match at least one tier per entity."""
    entry = ${class_prefix}ProjectBuilder().build()

    for entity_cfg in entry.entities.values():
        assert entity_cfg.governance_policy.reaches_threshold(
            entity_cfg.thresholds.manual_review_min
        )


def test_example_rule_scores_within_range() -> None:
    """A rule result must be normalised to [0, 1]."""
    rule = ExampleFactorRule(weight=0.5, value_max=100.0)

    result = rule.evaluate(${primary_entity_class}(value=50.0), _context())

    assert 0.0 <= result.score <= 1.0


def test_example_rule_caps_at_one() -> None:
    """Values beyond the configured maximum must not exceed a score of 1.0."""
    rule = ExampleFactorRule(weight=0.5, value_max=100.0)

    result = rule.evaluate(${primary_entity_class}(value=999.0), _context())

    assert result.score == 1.0
''')


RULE_PACKAGE_INIT = Template(
    '"""Scoring rules for the \'$slug\' project."""\n'
)
